import asyncio
from base64 import urlsafe_b64encode
from datetime import timedelta
from hashlib import sha256
from time import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from asgiref.sync import async_to_sync
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.db.models import Sum
from django.test import Client, TransactionTestCase
from django.utils import timezone
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ElicitResult
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken

from ..models import Account, Book, McpConnection, Membership
from .. import services, views
from ..mcp import queries
from ..mcp.mutations import Changes, Entry
from ..mcp.oauth import checksum
from ..mcp.server import authenticate, mutate, query
from .base import DAY, LedgerFixtures, User


class OAuthTests(LedgerFixtures, TransactionTestCase):
    app = "https://client.example/app.json"
    callback = "https://client.example/return"
    verifier = "s" * 48
    resource = "https://testserver/mcp"

    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.member = self.book.members.get()
        self.second = Book.objects.create(name="가족")
        self.viewer = Membership.objects.create(book=self.second, user=self.user, role="viewer")
        self.data = {f"book_{self.member.pk}": "write", f"book_{self.viewer.pk}": "read",
                     "default": self.book.pk, "action": "allow"}
        self.oauth = dict(client_id=self.app, redirect_uri=self.callback, resource=self.resource,
                          code_challenge_method="S256", response_type="code", state="state",
                          code_challenge=urlsafe_b64encode(sha256(self.verifier.encode()).digest()).decode()[:-1])
        self.url = "/oauth/authorize?" + urlencode(self.oauth)
        fetch = patch("oauth2_provider.cimd.SafeMetadataFetcher.fetch", return_value=(
            dict(client_id=self.app, redirect_uris=[self.callback], token_endpoint_auth_method="none",
                 client_name="시험 앱", grant_types=["authorization_code", "refresh_token"]), 3600))
        self.addCleanup(fetch.stop)
        self.fetch = fetch.start()

    def post(self, **params):
        return Client().post("/oauth/token", urlencode(dict(client_id=self.app, resource=self.resource) | params),
                             content_type="application/x-www-form-urlencoded", secure=True)

    def code(self, **changes):
        response = self.client.post(self.url, self.data | changes, secure=True)
        self.assertEqual(response.status_code, 302, response.content[:500])
        query = parse_qs(urlsplit(response.url).query)
        self.assertEqual(query["state"], ["state"])
        self.assertEqual(query["iss"], ["https://testserver"])
        return dict(code=query["code"][0], code_verifier=self.verifier, redirect_uri=self.callback,
                    grant_type="authorization_code")

    def connect(self, **changes):
        response = self.post(**self.code(**changes))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_approval(self):
        self.assertContains(self.client.get(self.url, secure=True), "시험 앱")
        self.assertEqual(self.fetch.call_count, 1)
        code = self.code()
        self.assertEqual(self.post(**(code | {"code_verifier": "x" * 48})).status_code, 400)
        response = self.post(**code)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.post(**code).status_code, 400)
        connection = McpConnection.objects.get()
        self.assertTrue(connection.family)
        self.assertEqual(list(connection.permissions().order_by("pk").values_list("can_write", flat=True)),
                         [True, False])
        refresh = dict(grant_type="refresh_token", refresh_token=response.json()["refresh_token"])
        new = self.post(**refresh)
        self.assertEqual(new.status_code, 200, new.content)
        self.assertEqual(self.post(**refresh).status_code, 400)
        self.assertEqual(self.post(grant_type="refresh_token",
                                   refresh_token=new.json()["refresh_token"]).status_code, 400)

    def test_metadata_refresh_outside_write_transaction(self):
        code = self.code()
        locks = []

        def fetch(client_id):
            locks.append(connection.in_atomic_block)
            return self.fetch.return_value

        self.fetch.side_effect = fetch
        for grant in ("authorization_code", "refresh_token"):
            Application.objects.update(cimd_expires_at=timezone.now() - timedelta(seconds=1))
            response = self.post(**code)
            self.assertEqual(response.status_code, 200, grant)
            code = dict(grant_type="refresh_token", refresh_token=response.json()["refresh_token"])
        self.assertEqual(locks, [False, False])

    def test_revoked_while_refreshing_metadata(self):
        credentials = self.connect()
        Application.objects.update(cimd_expires_at=timezone.now() - timedelta(seconds=1))

        def revoke_during_fetch(client_id):
            McpConnection.objects.all().delete()
            return self.fetch.return_value

        self.fetch.side_effect = revoke_during_fetch
        response = self.post(grant_type="refresh_token", refresh_token=credentials["refresh_token"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(RefreshToken.objects.count(), 1)

    def test_http(self):
        import httpx2
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        from config.asgi import application
        from ..mcp.server import server

        token = self.connect()["access_token"]
        readonly = self.connect(**{f"book_{self.member.pk}": "read"})["access_token"]

        async def run():
            async with server.session_manager.run(), httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=application), base_url="https://testserver",
            ) as client:
                response = await client.post("/mcp")
                self.assertEqual(response.status_code, 401)
                self.assertIn(self.resource.replace("/mcp", "/.well-known/oauth-protected-resource/mcp"),
                              response.headers["www-authenticate"])
                headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
                listing = await client.post("/mcp", headers=headers | {"Authorization": f"Bearer {readonly}"},
                                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(len(listing.json()["result"]["tools"]), 8)
                self.assertEqual((await client.post("/mcp", headers=headers | {
                    "Origin": "https://foreign.example"})).status_code, 403)
                response = await client.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "list_books", "arguments": {}},
                })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("structuredContent", response.json()["result"], response.text)
                books = response.json()["result"]["structuredContent"]["books"]
                self.assertEqual([b["permission"] for b in books], ["write", "read"])
                client.headers["Authorization"] = headers["Authorization"]
                async with streamable_http_client(self.resource, http_client=client) as streams:
                    async with ClientSession(*streams) as sdk:
                        await sdk.discover()
                        tools = await sdk.list_tools()
                        self.assertEqual(len(tools.tools), 11)
                        listed = await sdk.call_tool("list_books", {})
                        self.assertEqual(listed.structured_content["books"], books)

                async def call(name, arguments, *, expired=False, **params):
                    version = "2026-07-28"
                    response = await client.post("/mcp", headers=headers | {
                        "MCP-Protocol-Version": version, "Mcp-Method": "tools/call", "Mcp-Name": name,
                    }, json={
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": name, "arguments": arguments, "_meta": {
                            "io.modelcontextprotocol/protocolVersion": version,
                            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
                            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                        }, **params},
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()
                    if expired:
                        self.assertEqual(result["error"]["code"], -32602)
                        return
                    self.assertIn("result", result, result)
                    return result["result"]

                entry = {"date": "2026-12-12", "kind": "expense", "amount": 50000,
                         "left": [{"key": f"a{self.food.pk}"}], "right": [{"key": f"c{self.card.pk}"}],
                         "discount": 2000, "months": 3, "rate": "9.5", "memo": "점심"}
                payload = dict(request_id="create", entry=entry)
                created, retried = await asyncio.gather(*(call("create_transaction", payload) for _ in range(2)))
                self.assertIn("structuredContent", created, created)
                self.assertEqual(created["structuredContent"], retried["structuredContent"])
                self.assertTrue((await call("create_transaction", payload | {"request_id": "invalid",
                                  "entry": entry | {"amount": 1.25}}))["isError"])
                result = created["structuredContent"]
                target = dict(transaction_id=result["transaction_id"], version=result["version"])
                for tool, args in [
                    ("search_transactions", {"bookId": self.second.pk}),
                    ("get_assets", {"day": "2026-12-01"}),
                    ("list_books", {"book_id": self.second.pk}),
                    ("get_report", {"report": "annual", "years": 2026}),
                ]:
                    self.assertTrue((await call(tool, args))["isError"], tool)
                detail = (await call("get_transaction", {"transaction_id": target["transaction_id"]}))["structuredContent"]
                line = next(p for p in detail["postings"] if p["statement_id"])
                self.assertRegex(line["month"], r"^\d{4}-\d{2}$")
                bill = (await call("get_bill", {"bill_id": line["statement_id"]}))["structuredContent"]
                self.assertEqual(bill["month"], line["month"])
                bills = (await call("list_bills", {"month": bill["month"]}))["structuredContent"]
                self.assertEqual(bills["month"], bill["month"])
                self.assertRegex(bill["due"], r"^\d{4}-\d{2}-\d{2}$")
                self.assertRegex(bills["other_unpaid"][0]["month"], r"^\d{4}-\d{2}$")
                for tool, args in [
                    ("list_options", {}), ("list_options", {"kind": "expense"}),
                    ("search_transactions", {"period": "all"}), ("get_assets", {}),
                    *(("get_report", {"report": report}) for report in
                      ("spending", "transactions", "annual", "assets", "cards")),
                ]:
                    data = await call(tool, args)
                    self.assertIn("structuredContent", data, (tool, data))
                update = await call("update_transaction", dict(**target, request_id="edit", changes={"memo": "식사"}))
                self.assertIn("structuredContent", update, update)
                target.update(version=update["structuredContent"]["version"], request_id="delete")
                self.assertTrue((await call("delete_transaction", target | {"confirmed": True}))["isError"])
                before = await call("delete_transaction", target)
                self.assertEqual(before.get("resultType"), "input_required", before)
                self.assertIn("2,000원", before["inputRequests"]["confirm"]["params"]["message"])
                answer = {"confirm": {"action": "accept", "content": {"approve": True}}}
                with self.assertLogs("mcp.server.request_state", level="WARNING"), patch(
                    "mcp.server.request_state.time.time", return_value=time() + 610,
                ):
                    await call("delete_transaction", target, expired=True, requestState=before["requestState"],
                               inputResponses=answer)
                deleted = await call("delete_transaction", target, requestState=before["requestState"],
                                     inputResponses=answer)
                self.assertTrue(deleted.get("structuredContent", {}).get("deleted"), deleted)
                self.assertEqual((await call("delete_transaction", target))["structuredContent"],
                                 deleted["structuredContent"])
        async_to_sync(run)()
        self.assertFalse(self.book.entries.exists())

    def test_discovery_and_approval_guards(self):
        guest = Client()
        metadata = guest.get("/.well-known/oauth-authorization-server", secure=True).json()
        self.assertEqual(metadata["issuer"], "https://testserver")
        self.assertTrue(metadata["client_id_metadata_document_supported"])
        protected = guest.get("/.well-known/oauth-protected-resource/mcp", secure=True).json()
        self.assertEqual(protected["resource"], self.resource)
        self.assertEqual(guest.get(self.url).status_code, 302)
        self.assertEqual(guest.get("/connections/").status_code, 302)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        self.assertEqual(browser.post(self.url, self.data, secure=True).status_code, 403)
        self.assertEqual(browser.post("/connections/", self.data).status_code, 403)
        for invalid in [dict(resource="https://other.example/mcp"), dict(code_challenge_method="plain"),
                        dict(redirect_uri="https://other.example/return"), dict(scope="admin")]:
            response = self.client.get("/oauth/authorize", self.oauth | invalid, secure=True)
            self.assertEqual(response.status_code, 400)
        for invalid in [{"default": "999"}, {f"book_{self.viewer.pk}": "write"}, {"book_9999": "read"}]:
            response = self.client.post(self.url, self.data | invalid, secure=True)
            self.assertContains(response, "alert error")
        denial = self.client.post(self.url, {"action": "deny"}, secure=True)
        self.assertEqual(parse_qs(urlsplit(denial.url).query), {
            "error": ["access_denied"], "state": ["state"], "iss": [metadata["issuer"]],
        })
        self.assertFalse(McpConnection.objects.exists())

    def test_management_and_reapproval(self):
        a = self.connect()
        first = McpConnection.objects.get()
        b = self.connect()
        second = McpConnection.objects.exclude(pk=first.pk).get()
        self.assertContains(self.client.get("/connections/"), "시험 앱", count=2)
        other = User.objects.create_user("other")
        stranger = Client()
        stranger.force_login(other)
        self.assertNotContains(stranger.get("/connections/"), "시험 앱")
        self.assertEqual(stranger.post("/connections/", dict(connection=first.pk, action="revoke")).status_code, 404)
        change = self.data | {"action": "save", "connection": first.pk, "default": self.second.pk,
                              f"book_{self.member.pk}": "read"}
        self.client.post("/connections/", change)
        first.refresh_from_db()
        self.assertEqual(first.default_book_id, self.second.pk)
        self.assertFalse(first.permissions().filter(can_write=True).exists())
        self.client.post("/connections/", change | {f"book_{self.member.pk}": "write"})
        self.assertFalse(first.permissions().filter(can_write=True).exists())
        self.client.post(self.url, {"action": "deny", "replace": first.pk}, secure=True)
        self.assertEqual(self.active(a), first)
        replacement = self.connect(replace=first.pk)
        self.assertIsNone(self.active(a))
        self.assertTrue(self.active(replacement).permissions().get(membership=self.member).writable)
        self.assertEqual(self.post(grant_type="refresh_token", refresh_token=a["refresh_token"]).status_code, 400)
        self.assertEqual(self.active(b), second)
        self.client.post("/connections/", {"action": "revoke", "connection": second.pk})
        self.assertIsNone(self.active(b))
        self.assertTrue(self.active(replacement))
        revoke = Client().post("/oauth/revoke", urlencode(dict(client_id=self.app, token=replacement["access_token"])),
                               content_type="application/x-www-form-urlencoded", secure=True)
        self.assertEqual(revoke.status_code, 200)
        self.assertIsNone(self.active(replacement))

    def active(self, credentials):
        return authenticate(checksum(credentials["access_token"]), self.resource)

    def test_token_binding_and_expiry(self):
        code = self.code()
        with self.settings(ALLOWED_HOSTS=["testserver", "another.test"]):
            response = Client().post("/oauth/token", urlencode(code | {
                "client_id": self.app, "resource": "https://another.test/mcp",
            }), secure=True, HTTP_HOST="another.test", content_type="application/x-www-form-urlencoded")
            self.assertEqual(response.status_code, 400)
        credentials = self.post(**code).json()
        self.assertIsNone(authenticate(checksum(credentials["access_token"]), "https://another.test/mcp"))
        self.assertFalse(AccessToken.objects.exclude(token="").exists())
        self.assertFalse(RefreshToken.objects.exclude(token="").exists())
        self.user.is_active = False
        self.user.save()
        self.assertIsNone(self.active(credentials))
        self.user.is_active = True
        self.user.save()
        AccessToken.objects.update(expires=timezone.now() - timedelta(days=31))
        self.assertIsNone(self.active(credentials))
        self.assertEqual(self.post(grant_type="refresh_token", refresh_token=credentials["refresh_token"]).status_code, 400)

    def test_pending_grant_replacement_and_restore(self):
        old = self.code()
        first = McpConnection.objects.get()
        active = self.connect(replace=first.pk)
        self.assertEqual(self.post(**old).status_code, 400)
        self.member.user = User.objects.create_user("replacement")
        self.member.save()
        self.member.user = self.user
        self.member.save()
        self.assertFalse(self.active(active).permissions().filter(membership=self.member).exists())
        self.spend()
        pending = self.code()
        self.assertIsNotNone(self.active(active))
        self.assertTrue(Session.objects.exists())
        call_command("invalidate_restored_access")
        self.assertFalse(Session.objects.exists())
        self.assertFalse(Grant.objects.exists())
        self.assertEqual(self.post(**pending).status_code, 400)
        self.assertIsNone(self.active(active))
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(RefreshToken.objects.exists())
        self.assertFalse(AccessToken.objects.exists())
        self.assertEqual(self.book.entries.get().amount, 100)

    def context(self):
        token = self.connect()
        self.connection = self.active(token)
        return SimpleNamespace(
            request_context=SimpleNamespace(params={"arguments": {}}, request=SimpleNamespace(
                scope={"ledger_credentials": (checksum(token["access_token"]), self.resource)})),
            request_state=None, input_responses=None, protocol_version="2026-07-28",
            client_capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})),
        )

    def entry(self, **changes):
        return Entry(**(dict(kind="expense", date=str(DAY), amount=50000,
                             left=[{"key": f"a{self.food.pk}"}], right=[{"key": f"a{self.cash.pk}"}]) | changes))

    def test_payment_terms_round_trip_and_partial_update(self):
        ctx = self.context()
        call = async_to_sync(mutate)
        debit = self.book.cards.create(name="체크", kind="debit", bank=self.bank)
        right = [dict(key=f"c{self.card.pk}", amount=40000, months=2, rate="9.5", discount=1000),
                 dict(key=f"c{debit.pk}", amount=10000, discount=300)]
        pk = call(ctx, "create", "split", None, values=self.entry(right=right))["transaction_id"]
        call(ctx, "update", "memo", None, pk, 1, Changes(memo="메모 변경"))
        detail = async_to_sync(query)(ctx, None, queries.transaction_detail, transaction_id=pk)
        first, second = detail["payments"]
        self.assertEqual((first["discount"], first["months"], str(first["rate"])), ("1000", 2, "9.5000"))
        self.assertEqual(second["discount"], "300")
        self.assertEqual({t["card_id"] for t in detail["adjustments"]}, {self.card.pk, debit.pk})
        cafe = self.book.accounts.get(name="카페")
        left = [dict(key=f"a{account.pk}", amount=25000) for account in (self.food, cafe)]
        for invalid in (Changes(left=left), Changes(months=3), Changes(right=right, discount=1),
                        Changes(right=[right[0], right[1] | {"months": 2}])):
            with self.assertRaises(ToolError):
                call(ctx, "update", "invalid", None, pk, 2, invalid)
        cleared = [dict(key=p["key"], amount=p["amount"], discount=0) for p in reversed(right)]
        call(ctx, "update", "categories", None, pk, 2, Changes(left=left, right=cleared))
        entry = self.book.entries.get(pk=pk)
        self.assertFalse(entry.adjustments.filter(component=0).exists())
        self.assertEqual(len(services.charge_rows(entry, self.card.pk)), 2)

    def test_book_scope_and_retries(self):
        ctx = self.context()
        call = async_to_sync(mutate)
        lookup = async_to_sync(query)
        data = self.entry()
        with self.assertRaises(ToolError):
            call(ctx, "create", "a", self.second.pk, values=data)
        with self.assertRaises(ToolError):
            lookup(ctx, 999, queries.assets, day=None, show_hidden=False)
        created = call(ctx, "create", "a", None, values=data)
        self.connection.default_book = self.second
        self.connection.save()
        self.assertEqual(call(ctx, "create", "a", None, values=data), created)
        self.assertEqual(lookup(ctx, None, queries.assets, day=None, show_hidden=False)["net"], "0")
        self.assertEqual(lookup(ctx, self.book.pk, queries.assets, day=DAY, show_hidden=False)["net"], "-50000")
        self.assertEqual(self.book.entries.count(), 1)
        with self.assertRaises(ToolError):
            call(ctx, "create", "a", None, values=self.entry(amount=10))
        with self.assertRaises(ToolError):
            lookup(ctx, self.second.pk, queries.transaction_detail, transaction_id=created["transaction_id"])
        self.member.role = "viewer"
        self.member.save()
        with self.assertRaises(ToolError):
            call(ctx, "create", "a", None, values=data)
        self.member.role = "editor"
        self.member.save()
        with self.assertRaises(ToolError):
            call(ctx, "create", "a", None, values=data)
        self.viewer.delete()
        Membership.objects.create(book=self.second, user=self.user, role="editor")
        with self.assertRaises(ToolError):
            lookup(ctx, None, queries.assets, day=None, show_hidden=False)
        self.assertFalse(Membership.objects.filter(last_opened__isnull=False).exists())

    def test_entry_types_and_reports(self):
        ctx = self.context()
        call = async_to_sync(mutate)
        other = self.book.accounts.filter(kind="expense", parent__isnull=False).exclude(pk=self.food.pk).first()
        income = self.book.accounts.filter(kind="income", parent__isnull=False).first()
        bank, cash = f"a{self.bank.pk}", f"a{self.cash.pk}"
        entries = [
            self.entry(left=[dict(key=f"a{self.food.pk}", amount=30000), dict(key=f"a{other.pk}", amount=20000)]),
            self.entry(amount=-5000),
            self.entry(kind="income", amount=80000, left=[dict(key=bank)], right=[dict(key=f"a{income.pk}")]),
            self.entry(kind="income", amount=-2000, left=[dict(key=bank)], right=[dict(key=f"a{income.pk}")]),
            self.entry(kind="transfer", amount=100000, left=[dict(key=cash)], right=[dict(key=bank)],
                       extra=500, extra_category=f"a{other.pk}"),
        ]
        for index, data in enumerate(entries):
            call(ctx, "create", str(index), None, values=data)
        for entry in self.book.entries.all():
            self.assertEqual(entry.lines.aggregate(total=Sum("amount"))["total"], 0)
        access = self.connection.permissions().get(membership=self.member)
        totals = queries.search(access, period="all", direct=False)["totals"]
        self.assertEqual(totals, dict(income="78000", expense="45500", transfer="100000"))
        self.assertEqual(queries.assets(access, DAY, False)["net"], 32500)
        with patch("django.utils.timezone.localdate", return_value=DAY):
            report = queries.report(access, "spending", month="2026-12-01")
            self.assertEqual(report["totals"]["expense"]["amount"], 45500)
            self.assertEqual(queries.serialize(report)["month"], "2026-12")
            self.assertEqual(queries.serialize(report)["prev"], "2026-11")
            annual = queries.serialize(queries.report(access, "annual", year=2026))
            self.assertEqual(annual["months"][0]["month"], "2026-01")
            self.assertEqual(queries.report(access, "annual", year=2026)["totals"]["net"], 32500)
        self.bank.show_in_assets = False
        self.bank.save()
        self.assertEqual(queries.assets(access, DAY, False)["net"], 55000)
        foreign = self.second.accounts.filter(kind="expense").first()
        for invalid in [self.entry(amount=0), self.entry(left=[dict(key=f"a{foreign.pk}")]),
                        self.entry(months=2),
                        self.entry(left=[dict(key=f"a{self.food.pk}", amount=1)])]:
            with self.assertRaises(ToolError):
                call(ctx, "create", "invalid", None, values=invalid)
        self.assertEqual(self.book.entries.count(), len(entries))
        with patch("ledger.models.McpEntryRequest.save", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                call(ctx, "create", "failure", None, values=self.entry(right=[dict(key=f"c{self.card.pk}")], discount=100))
        self.assertFalse(self.card.statements.exists())
        self.assertEqual(self.book.entries.count(), len(entries))

    def test_adjustment_cannot_reference_another_book(self):
        ctx = self.context()
        entry = self.spend()
        foreign = Book.objects.create(name="미승인 장부")
        purchase = foreign.entries.create(kind="expense", date=DAY, author=self.user, editor=self.user)
        self.book.entries.filter(pk=entry.pk).update(purchase=purchase, component=1)
        lookup = async_to_sync(query)
        history = lookup(ctx, None, queries.search, period="all", direct=False)
        self.assertEqual(history["transactions"], [])
        with self.assertRaises(ToolError):
            lookup(ctx, None, queries.transaction_detail, transaction_id=entry.pk)
        bill = lookup(ctx, None, queries.bill, bill_id=self.card.statements.get().pk)
        self.assertEqual(bill["lines"], [])
        self.assertEqual(bill["usage"], "0")
        self.assertEqual(services.balances(self.book, DAY)["debt"], 0)
        with self.assertRaises(ValidationError):
            services.eliminate(foreign, purchase.pk, purchase.version)
        self.assertTrue(self.book.entries.filter(pk=entry.pk).exists())

    def test_confirm_and_settled(self):
        ctx = self.context()
        call = async_to_sync(mutate)
        item = call(ctx, "create", "a", None, values=self.entry(
            right=[dict(key=f"c{self.card.pk}")], discount=1000))
        pk, version = item["transaction_id"], item["version"]
        args = ctx, "delete", "d", None, pk, version
        capabilities, ctx.client_capabilities = ctx.client_capabilities, None
        with self.assertRaises(ToolError):
            call(*args)
        ctx.client_capabilities = capabilities
        ctx.request_state = call(*args).request_state
        ctx.input_responses = {"confirm": ElicitResult(action="decline")}
        self.assertTrue(call(*args)["cancelled"])
        ctx.input_responses = {"confirm": ElicitResult(action="accept", content={"approve": True})}
        self.assertTrue(call(*args)["cancelled"])
        ctx.input_responses = ctx.request_state = None
        args = ctx, "delete", "d2", None, pk, version
        ctx.request_state = call(*args).request_state
        ctx.input_responses = {"confirm": ElicitResult(action="accept", content={"approve": True})}
        with self.assertRaises(ToolError):
            call(ctx, "delete", "other", None, pk, version)
        access = self.connection.permissions().get(membership=self.member)
        access.can_write = False
        access.save()
        with self.assertRaises(ToolError):
            call(*args)
        access.can_write = True
        access.save()
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 49000, DAY)
        with self.assertRaises(ToolError):
            call(*args)
        ctx.input_responses = ctx.request_state = None
        with self.assertRaises(ToolError):
            call(ctx, "update", "edit", None, pk, version, Changes(amount=1))
        entry = self.book.entries.get(pk=pk)
        posting = entry.lines.get(account=self.food)
        bad = self.book.accounts.create(kind="expense", name="잘못된 소분류",
                                        parent=self.second.accounts.filter(kind="expense", parent=None).first())
        self.assertNotIn(f"a{bad.pk}", services.choices_for(self.book))
        with self.assertRaises(ToolError):
            call(ctx, "update", "edit", None, pk, version, Changes(
                settled_categories={str(posting.pk): f"a{bad.pk}"}))
        self.assertEqual(views.entries(self.book).filter(lines__account=self.food).count(), 2)
        other = self.book.accounts.filter(kind="expense", parent__isnull=False).exclude(pk=self.food.pk).first()
        call(ctx, "update", "edit", None, pk, version, Changes(
            memo="수정", settled_categories={str(posting.pk): f"a{other.pk}"}))
        entry.refresh_from_db()
        self.assertEqual(entry.memo, "수정")
        self.assertEqual(entry.adjustments.get().memo, "수정")
        self.assertTrue(entry.adjustments.get().lines.filter(account=other).exists())
        self.assertFalse(entry.editable)
        with self.assertRaises(ToolError):
            call(ctx, "update", "stale", None, pk, version, Changes(memo="이전"))

    def test_schedule_confirmation_and_stale_delete(self):
        ctx = self.context()
        call = async_to_sync(mutate)
        item = call(ctx, "create", "a", None, values=self.entry(
            right=[dict(key=f"c{self.card.pk}")], months=3, discount=300))
        pk = item["transaction_id"]
        waiting = call(ctx, "delete", "delete", None, pk, 1)
        edit = ctx, "update", "update", None, pk, 1, Changes(months=2)
        ctx.request_state = call(*edit).request_state
        self.assertEqual(self.book.entries.get(pk=pk).lines.filter(card=self.card).count(), 3)
        ctx.input_responses = {"confirm": ElicitResult(action="accept", content={"approve": True})}
        self.assertEqual(call(*edit)["version"], 2)
        ctx.request_state = waiting.request_state
        with self.assertRaises(ToolError):
            call(ctx, "delete", "delete", None, pk, 1)
        self.assertEqual(self.book.entries.get(pk=pk).lines.filter(card=self.card).count(), 2)

    def test_schedule_rejects_changed_installment_fee(self):
        ctx = self.context()
        call = async_to_sync(mutate)
        item = call(ctx, "create", "a", None, values=self.entry(
            right=[dict(key=f"c{self.card.pk}")], months=3, discount=300, rate="9.5"))
        pk = item["transaction_id"]
        edit = ctx, "update", "edit", None, pk, 1, Changes(months=2)
        pending = call(*edit)
        fee = self.book.entries.get(purchase_id=pk, component=3)
        root = fee.lines.get(account__kind="expense").account
        root.parent = None
        services.change_category(root, self.user)
        child = Account(book=self.book, parent=root, kind="expense", name="할부 수수료")
        with self.assertRaises(services.CategoryChange) as change:
            services.change_category(child, self.user)
        services.change_category(child, self.user, confirmation=change.exception.token)
        ctx.request_state = pending.request_state
        ctx.input_responses = {"confirm": ElicitResult(action="accept", content={"approve": True})}
        with self.assertRaises(ToolError):
            call(*edit)
        self.assertEqual(self.book.entries.get(pk=pk).version, 1)
        self.assertTrue(fee.lines.filter(account=child).exists())
        self.assertFalse(self.connection.requests.filter(request_id="edit").exists())
        self.assertNotRegex(pending.input_requests["confirm"].params.message, r"\d{4}-\d{2}-01")

    def test_income_delete_after_connection_change(self):
        ctx = self.context()
        call = async_to_sync(mutate)
        income = self.book.accounts.filter(kind="income", parent__isnull=False).first()
        item = call(ctx, "create", "a", None, values=self.entry(
            kind="income", left=[dict(key=f"a{self.bank.pk}")], right=[dict(key=f"a{income.pk}")]))
        delete = ctx, "delete", "delete", self.book.pk, item["transaction_id"], item["version"]
        pending = call(*delete)
        self.client.post("/connections/", self.data | {
            "action": "save", "connection": self.connection.pk, "default": self.second.pk,
        })
        ctx.request_state = pending.request_state
        ctx.input_responses = {"confirm": ElicitResult(action="accept", content={"approve": True})}
        with self.assertRaises(ToolError):
            call(*delete)
        self.assertTrue(self.book.entries.filter(pk=item["transaction_id"]).exists())
        ctx.request_state = ctx.input_responses = None
        pending = call(*delete)
        self.assertIn(self.bank.name, pending.input_requests["confirm"].params.message)
        ctx.request_state = pending.request_state
        ctx.input_responses = {"confirm": ElicitResult(action="accept", content={"approve": True})}
        result = call(*delete)
        self.assertTrue(result["deleted"])
        self.assertEqual(call(*delete), result)
