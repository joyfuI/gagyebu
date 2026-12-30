import json
import re
from copy import copy
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseRedirect, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe
from oauth2_provider import cimd
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken
from oauth2_provider.oauth2_backends import _add_iss_to_redirect
from oauth2_provider.views.base import RevokeTokenView, TokenView
from oauth2_provider.views.mixins import OAuthLibMixin

from ..models import McpBookAccess, McpConnection
from ..views import memberships


class MetadataPermission:
    def has_permission(self, request, client_id):
        # 승인·발급 중 캐시가 만료돼도 SQLite 쓰기 잠금을 잡은 채 외부 요청을 하지 않는다.
        return not transaction.get_connection().in_atomic_block


def issuer(request):
    return request.build_absolute_uri("/").rstrip("/")


@login_not_required
@require_safe
def metadata(request, *, protected=False):
    base = issuer(request)
    if protected:
        return JsonResponse({
            "resource": base + "/mcp", "authorization_servers": [base],
            "bearer_methods_supported": ["header"], "scopes_supported": ["ledger"],
        })
    return JsonResponse({
        "issuer": base, "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token", "revocation_endpoint": base + "/oauth/revoke",
        "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"], "scopes_supported": ["ledger"],
        "token_endpoint_auth_methods_supported": ["none"], "revocation_endpoint_auth_methods_supported": ["none"],
        "client_id_metadata_document_supported": True, "authorization_response_iss_parameter_supported": True,
    })


def revoke(connection):
    if connection.family:
        RefreshToken.revoke_family(connection.family)
    if connection.grant_id:
        connection.grant.delete()
    connection.delete()


def choices(user, connection=None):
    if connection:
        return [(p.membership, "write" if p.writable else "read") for p in connection.permissions()]
    return [(m, "") for m in memberships(user)]


def selection(data, options):
    selected = {}
    allowed = set()
    for member, current in options:
        key = f"book_{member.pk}"
        allowed.add(key)
        value = data.get(key)
        if not value:
            continue
        if value not in ("read", "write") or value == "write" and (
            member.role != "editor" or current == "read"
        ):
            raise ValidationError("선택할 수 없는 권한입니다. 권한을 늘리려면 앱에서 다시 승인하세요.")
        selected[member.book_id] = (member, value == "write")
    if any(k.startswith("book_") and k not in allowed and data[k] for k in data):
        raise ValidationError("장부 참여 정보가 변경되었습니다. 다시 확인해 주세요.")
    if not selected:
        raise ValidationError("장부를 하나 이상 선택하세요. 모든 접근을 막으려면 연결을 해제하세요.")
    default = next((pk for pk in selected if str(pk) == data.get("default")), None)
    if not default:
        raise ValidationError("접근을 허용한 장부 중에서 기본 장부를 선택하세요.")
    return default, selected.values()


def save_permissions(connection, default, permissions):
    connection.default_book_id = default
    connection.save()
    connection.access.all().delete()
    McpBookAccess.objects.bulk_create([
        McpBookAccess(connection=connection, membership=m, can_write=write) for m, write in permissions
    ])


def invalid(error="invalid_request"):
    return JsonResponse({"error": error}, status=400)


@never_cache
@require_http_methods(["GET", "POST"])
def authorize(request):
    params = request.GET
    resource = issuer(request) + "/mcp"
    if (params.getlist("resource") != [resource] or params.get("response_type") != "code"
            or not params.get("redirect_uri") or params.get("code_challenge_method") != "S256"
            or not re.fullmatch(r"[\w-]{43}", params.get("code_challenge", ""), re.ASCII)
            or any(len(values) != 1 for _, values in params.lists())):
        return invalid()
    # 승인 시에도 원래 URL을 다시 검사한다. 선택한 장부 값은 OAuth 파라미터와 분리한다.
    oauth = OAuthLibMixin()
    auth = copy(request)
    auth.method, auth.POST = "GET", QueryDict()
    try:
        scopes, credentials = oauth.validate_authorization_request(auth)
    except OAuthToolkitError:
        return invalid()
    app = Application.objects.filter(
        client_id=credentials["client_id"], registration_source=Application.RegistrationSource.CIMD,
        cimd_expires_at__gt=timezone.now(), client_type=Application.CLIENT_PUBLIC,
    ).first()
    if not app or scopes != ["ledger"]:
        return invalid()
    previous = McpConnection.objects.filter(user=request.user, application=app, resource=resource)
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("allow", "deny"):
            return invalid()
        if action == "deny":
            try:
                oauth.create_authorization_response(auth, "ledger", credentials, False)
            except OAuthToolkitError as error:
                allowed, response = oauth.error_response(error)
                if allowed:
                    return HttpResponseRedirect(_add_iss_to_redirect(response["url"], issuer(request)))
            return invalid()
        try:
            with transaction.atomic():
                default, permissions = selection(request.POST, choices(request.user))
                old = None
                if target := request.POST.get("replace"):
                    old = next((c for c in previous if str(c.pk) == target), None)
                    if not old:
                        return invalid()
                credentials["resource"] = [resource]
                url, _, _, _ = oauth.create_authorization_response(auth, "ledger", credentials, True)
                code = parse_qs(urlsplit(url).query)["code"][-1]
                grant = Grant.objects.get(code=code, user=request.user, application=app)
                save_permissions(McpConnection(user=request.user, application=app, grant=grant,
                                               resource=resource), default, permissions)
                if old:
                    revoke(old)
                return HttpResponseRedirect(url)
        except ValidationError as error:
            messages.error(request, error.messages[0])
        except OAuthToolkitError:
            return invalid()
    return render(request, "ledger/mcp.html", {
        "title": "MCP 연결 승인", "app": app, "domain": urlsplit(app.client_id).netloc,
        "callback": credentials["redirect_uri"], "previous": previous, "options": choices(request.user),
    })


@never_cache
@require_http_methods(["GET", "POST"])
def connections(request):
    own = McpConnection.objects.filter(user=request.user).select_related("application").order_by("-pk")
    if request.method == "POST":
        with transaction.atomic():
            target = request.POST.get("connection", "")
            if not re.fullmatch(r"[1-9][0-9]{0,17}", target):
                return invalid()
            connection = get_object_or_404(own, pk=target)
            if request.POST.get("action") == "revoke":
                revoke(connection)
                messages.success(request, "연결을 해제했습니다.")
            elif request.POST.get("action") == "save":
                try:
                    save_permissions(connection, *selection(request.POST, choices(request.user, connection)))
                    messages.success(request, "장부 권한과 기본 장부를 변경했습니다.")
                except ValidationError as error:
                    messages.error(request, error.messages[0])
            else:
                return invalid()
        return redirect("mcp_connections")
    return render(request, "ledger/mcp.html", {
        "title": "내 MCP 연결", "endpoint": issuer(request) + "/mcp",
        "connections": [(c, choices(request.user, c)) for c in own],
    })


def checksum(token):
    return sha256(token.encode()).hexdigest()


class Token(TokenView):
    def post(self, request):
        data = request.POST
        resource = issuer(request) + "/mcp"
        if (request.GET or any(len(values) != 1 for _, values in data.lists())
                or data.get("resource", resource) != resource or data.get("scope", "ledger") != "ledger"):
            return invalid()
        active = McpConnection.objects.filter(
            resource=resource, user__is_active=True, application__client_id=data.get("client_id"),
        )
        if data.get("grant_type") == "authorization_code":
            if data.get("resource") != resource or not data.get("code_verifier") or not data.get("redirect_uri"):
                return invalid()
            active = active.filter(grant__code=data.get("code", ""), grant__isnull=False)
        elif data.get("grant_type") == "refresh_token":
            families = RefreshToken.objects.filter(token_checksum=checksum(data.get("refresh_token", "")))
            active = active.filter(family__in=families.values("token_family"))
        else:
            return invalid("unsupported_grant_type")
        candidate = active.select_related("application").first()
        if not candidate:
            return invalid("invalid_grant")
        cimd.refresh_if_stale(candidate.application, request)
        return self.issue(request, active.filter(pk=candidate.pk))

    @transaction.atomic
    def issue(self, request, active):
        # 외부 문서를 가져오는 동안 연결이 해제되거나 코드가 사용됐을 수 있다.
        connection = active.first()
        if not connection:
            return invalid("invalid_grant")
        response = super().post(request)
        if response.status_code == 200 and connection.family is None:
            access = json.loads(response.content)["access_token"]
            token = AccessToken.objects.get(token_checksum=checksum(access), user=connection.user,
                                            application=connection.application)
            connection.family = token.refresh_token.token_family
            connection.save(update_fields=["family"])
        return response


class Revoke(RevokeTokenView):
    @transaction.atomic
    def post(self, request):
        key = checksum(request.POST.get("token", ""))
        families = RefreshToken.objects.filter(token_checksum=key) | RefreshToken.objects.filter(
            access_token__token_checksum=key)
        connection = McpConnection.objects.filter(
            resource=issuer(request) + "/mcp", application__client_id=request.POST.get("client_id"),
            family__in=families.values("token_family"),
        ).first()
        if connection:
            revoke(connection)
        return JsonResponse({})
