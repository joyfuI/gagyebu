from calendar import Calendar, SUNDAY
from contextlib import nullcontext
from datetime import timedelta
from functools import wraps
from hashlib import sha256

import holidays
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, Prefetch, Q, Sum, prefetch_related_objects
from django.db.models.deletion import ProtectedError
from django.db.models.functions import Coalesce
from django.forms import DateField
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe, require_http_methods

from . import billing, services
from .forms import (
    AccountForm, CardForm, CategoryForm, Day, EntryForm, FilterForm, PaymentForm, ScheduleForm,
    SettledEntryForm, TemplateForm, expense_groups,
)
from .models import (
    ACCOUNT_KINDS, CATEGORIES, ENTRY_KINDS, KINDS, CardStatement, Membership, Posting, TemplateLine,
    TransactionTemplate, date_limits, lines_in_book, month_day,
)

EXPENSE_LINES = Q(lines__account__kind="expense")
INCOME_LINES = Q(kind="income", lines__account__kind__in=services.SIDES["income"][0])
TRANSFER_LINES = Q(lines__amount__gt=0) & (
    Q(kind="transfer", lines__account__kind__in=services.TRANSFERS) | Q(kind__in=("payment", "payout"))
)
SIDE_LABELS = {
    "expense": ("지출 분류", "결제수단"),
    "income": ("입금 계정", "수입 분류"),
    "transfer": ("입금 계정", "출금 계정"),
}
MANAGEMENT = {
    "accounts": ("자산 계정", AccountForm),
    "cards": ("카드 계정", CardForm),
    "categories": ("분류 관리", CategoryForm),
}


def memberships(user):
    return Membership.objects.filter(user=user).select_related("book").order_by("-last_opened", "pk")


@never_cache
@require_safe
def home(request):
    member = memberships(request.user).first()
    if member:
        return redirect("write", member.book_id)
    return render(request, "ledger/empty.html", {"title": "내 장부"})


def member_view(view):
    @wraps(view)
    @never_cache
    @require_http_methods(["GET", "HEAD", "POST"])
    def wrapped(request, book_id, *args, **kwargs):
        writing = request.method == "POST"
        with transaction.atomic() if writing else nullcontext():
            members = list(memberships(request.user))
            member = next((m for m in members if m.book_id == book_id), None)
            if not member:
                raise Http404
            if writing and member.role != "editor":
                raise PermissionDenied
            if members[0] != member and not writing:
                Membership.objects.filter(pk=member.pk).update(last_opened=timezone.now())
            request.book = member.book
            request.can_edit = member.role == "editor"
            request.members = members
            return view(request, *args, **kwargs)
    return wrapped


def page(request, template, title, section, *, limits=None, **context):
    if limits:
        context["min_date"], context["max_date"] = limits
    return render(request, f"ledger/{template}.html", {
        "book": request.book, "members": request.members, "editor": request.can_edit,
        "section": section, "title": title, **context,
    })


def entries(book):
    # 다른 장부의 원거래나 분개가 섞인 거래는 일부만 표시하거나 수정하지 않는다.
    foreign = Posting.objects.filter(transaction_id=OuterRef("pk")).exclude(
        Q(account__book=book) & (Q(card=None) | Q(card__book=book))
        & (Q(account__parent=None) | Q(account__parent__book=book))
        & (Q(statement=None) | Q(statement__card__book=book))
    )
    lines = Posting.objects.select_related("account__parent", "card", "statement").order_by("id")
    rows = book.entries.filter(Q(purchase=None) | Q(purchase__book=book),
                               Q(adjustment_card=None) | Q(adjustment_card__book=book), ~Exists(foreign))
    return rows.select_related("author", "editor").prefetch_related(
        Prefetch("lines", queryset=lines))


def month_limits(rows, field):
    # MIN/MAX를 함께 집계하면 SQLite가 모든 거래의 분개 소속을 검사한다.
    days = rows.order_by(field).values_list(field, flat=True)
    low, high = date_limits(days.first(), days.last())
    return low.replace(day=1), month_day(high, 31)


def day_context(book, day):
    low, high = date_limits()
    query = f"?source=write&date={day}" if day and low <= day <= high else f"?source=history&month={day}"
    return {"day": day, "transactions": entries(book).filter(date=day), "detail_query": query}


@member_view
@require_safe
def day_entries(request):
    if not request.can_edit:
        raise PermissionDenied
    day = read_day(request.GET.get("date"), limits=month_limits(entries(request.book), "date"))
    return render(request, "ledger/write.html#day_entries", {
        "book": request.book, "editor": request.can_edit, **day_context(request.book, day),
    })


def daily_totals(rows):
    return rows.values("date").annotate(
        expense=Sum("lines__amount", filter=EXPENSE_LINES),
        income=Sum("lines__amount", filter=INCOME_LINES),
        transfer=Sum("lines__amount", filter=TRANSFER_LINES),
    )


def month_calendar(book, day):
    today = timezone.localdate()
    month = (day or today).replace(day=1)
    following = billing.shift_month(month, 1)
    daily = daily_totals(entries(book).filter(date__gte=month, date__lt=following))
    by_date = {row["date"]: [(kind, label, row[kind]) for kind, label in ENTRY_KINDS.items()] for row in daily}
    totals = [(kind, label, sum(row[kind] or 0 for row in daily)) for kind, label in ENTRY_KINDS.items()]
    public = holidays.KR(years=month.year, categories="public", language="ko")
    days = [(d, by_date.get(d), public.get(d)) if d.month == month.month else (None, None, None)
            for d in Calendar(SUNDAY).itermonthdates(month.year, month.month)]
    return {"month": month, "prev": billing.shift_month(month, -1), "next": following,
            "today": today, "days": days, "totals": totals}


@member_view
@require_safe
def entry_calendar(request):
    if not request.can_edit:
        raise PermissionDenied
    limits = month_limits(entries(request.book), "date")
    month = read_day(request.GET.get("month"), limits=limits)
    return render(request, "ledger/calendar.html", {"calendar": month_calendar(request.book, month),
                                                   "min_date": limits[0], "max_date": limits[1]})


def entry_fields(form, options):
    ordered = sorted(options.items(), key=lambda pair: services.choice_order(pair[1]))
    choices = [services.choice_data(key, item) for key, item in ordered]
    expenses = expense_groups(ordered)
    form.fields["extra_category"].choices = [("", "분류 선택"), *expenses.items()]
    form.fields["extra_category"].initial = next(
        (key for key, name in expenses.get("금융", []) if name == "수수료"), "")
    form.category_paths = {key: str(item) for key, item in ordered if item.kind in CATEGORIES and item.parent_id}
    form.card_names = {key: item.name for key, item in ordered if key.startswith("c")}
    return {"choices": choices, "types": services.SIDES, "labels": SIDE_LABELS,
            "groups": {**ACCOUNT_KINDS, "card": "카드"}, "card_terms": form.card_values()}


def payment_parts(entry):
    groups = {}
    for line in entry.sides[1]:
        groups.setdefault(line.key, []).append(line)
    return [(parts[0], sum(abs(p.amount) for p in parts), len(parts)) for parts in groups.values()]


def entry_initial(original, editing=True):
    initial = dict(date=original.date if editing else timezone.localdate(), memo=original.memo,
                   amount=original.amount, kind=original.kind)
    payments = payment_parts(original)
    rows = [[(p.key, abs(p.amount)) for p in original.sides[0]], [(p.key, value) for p, value, _ in payments]]
    if original.extra:
        initial.update(extra=original.extra.amount, extra_category=original.extra.key)
        rows[1][0] = (rows[1][0][0], original.amount)
    terms = {}
    if any(p.installment for p, _, _ in payments):
        discounts = dict(original.adjustments.filter(
            book_id=original.book_id, component=0, lines__account__kind="expense",
            lines__account__book_id=original.book_id,
        ).values_list("adjustment_card_id", "lines__amount"))
        for p, _, months in payments:
            if p.installment:
                terms[p.key] = dict(months=months, rate=p.annual_rate, discount=-discounts.get(p.card_id, 0))
    initial["card_terms"] = terms
    return initial, rows, bool(terms)


@member_view
def write(request, pk=None, copy=False):
    if not request.can_edit:
        if pk:
            raise PermissionDenied
        return redirect("history", request.book.pk)
    original = get_object_or_404(entries(request.book), pk=pk) if pk else None
    detail_url = reverse("detail", args=[request.book.pk, pk], query=request.GET) if original else None
    if original and not original.is_user_entry:
        messages.error(request, "수정할 수 없는 거래입니다. 카드 납부와 기초잔액은 해당 관리 화면에서 변경하세요.")
        return redirect(detail_url)
    editing = pk and not copy
    if editing and not original.editable:
        form = SettledEntryForm(original, request.POST if request.method == "POST" else None)
        version = request.POST.get("version", "") if form.is_bound else original.version
        if form.is_valid():
            try:
                services.edit_settled(request.book, request.user, pk, version,
                                      form.cleaned_data["memo"], form.cleaned_data["categories"])
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, "거래를 저장했습니다.")
                return redirect(detail_url)
        discount = original.adjustments.filter(
            book=request.book, component=0, lines__account__kind="expense",
            lines__account__book=request.book,
        ).aggregate(total=Sum("lines__amount"))["total"]
        return page(request, "settled_edit", "거래 수정", "write", form=form, entry=original,
                    version=version, discount=discount, payments=payment_parts(original), cancel_url=detail_url)
    options = services.choices_for(request.book, original if editing else None)
    initial = {}
    linked = False
    preview = {}
    change = None
    rows = [[("", "")], [("", "")]]
    version = original.version if editing else ""
    if original:
        initial, rows, linked = entry_initial(original, editing)
        if request.method == "GET" and any(
            p.account.kind in CATEGORIES and p.key not in options for p in original.lines.all()
        ):
            messages.info(request, "현재 선택할 수 없는 분류가 있습니다. 거래를 저장하려면 분류를 다시 선택하세요.")
    elif request.method != "POST" and "date" in request.GET:
        initial["date"] = read_day(request.GET["date"])
    form = EntryForm(request.POST if request.method == "POST" else None, initial=initial)
    payload = entry_fields(form, options)
    if form.is_bound:
        rows = form.rows()
        version = request.POST.get("version", "")
        if form.is_valid():
            data = form.cleaned_data
            try:
                previewing = "preview" in request.POST
                result = form.record(request.book, request.user, pk if editing else None, version,
                                     preview=previewing, confirmation=request.POST.get("confirm_schedule"))
                if previewing:
                    preview = result
                else:
                    messages.success(request, "거래를 저장했습니다.")
                    if editing:
                        return redirect(detail_url)
                    return redirect(reverse("write", args=[request.book.pk], query={"date": data["date"]}))
            except services.ScheduleChange as pending:
                change = pending
            except ValidationError as error:
                form.add_error(None, error)

    day = form.cleaned_data.get("date") if form.is_bound else form["date"].value()
    groups = (change.after if change else preview).items()
    preview_groups = [(card, [(m, a, d, f, a - d + f) for m, a, d, f in rows]) for card, rows in groups]
    return page(request, "write", "거래 수정" if editing else "거래 복사" if copy else "거래 작성",
                "write", form=form, version=version, original=original, cancel_url=detail_url,
                linked=linked and editing, change=change,
                preview_groups=preview_groups, preview=[row for _, rows in preview_groups for row in rows],
                payload={**payload, "rows": rows}, calendar=month_calendar(request.book, day),
                limits=month_limits(entries(request.book), "date"),
                **day_context(request.book, day))


def read_day(value, fallback=None, *, limits=None):
    field = Day()
    field.limits = limits
    try:
        return field.clean(value or fallback)
    except ValidationError:
        raise Http404


def template_target(item, side, target):
    if not target or target.book_id != item.book_id or services.group_of(target) not in services.SIDES[item.kind][side]:
        return None
    if target.kind in CATEGORIES and target.parent_id and target.parent.book_id != item.book_id:
        return None
    return target


def template_part(target, reselect=False):
    if not target:
        return {"label": "다시 선택"}
    label = str(target)
    if reselect:
        label += " (다시 선택)"
    elif target.kind in CATEGORIES and not target.category_enabled:
        label += " (사용 중지)"
    return {"label": label, "issuer": getattr(target, "issuer", "")}


def template_kind(request):
    kind = request.GET.get("kind", "expense")
    if kind not in ENTRY_KINDS:
        raise Http404
    return kind


@member_view
def templates(request):
    if not request.can_edit:
        raise PermissionDenied
    kind = template_kind(request)
    items = list(request.book.templates.filter(kind=kind))
    for item in items:
        item.name = item.title
        item.archived = False
    groups = {"order": items}
    version = order_version(groups)
    if request.method == "POST":
        save_order(request, TransactionTemplate, groups, version)
        return redirect(management_url(request.book, "templates", kind))
    counts = dict(request.book.templates.values_list("kind").annotate(Count("pk")))
    tabs = [(key, label, counts.get(key, 0)) for key, label in ENTRY_KINDS.items()]
    lines = TemplateLine.objects.select_related("account__parent", "card")
    prefetch_related_objects(items, Prefetch("lines", queryset=lines))
    for item in items:
        sides = [[], []]
        for line in item.lines.all():
            target = template_target(item, line.side, line.card or line.account)
            sides[line.side].append(template_part(target))
        item.sides = list(zip(SIDE_LABELS[item.kind], sides))
    return page(request, "templates", "거래 템플릿", "templates", items=items,
                tabs=tabs, kind=kind, kind_label=ENTRY_KINDS[kind], side_labels=SIDE_LABELS[kind],
                lists=[{"items": items}], order_version=version)


def template_values(item, options, day=None):
    values = {name: getattr(item, name) for name in TemplateForm.base_fields
              if name != "extra_category" and name not in TemplateForm.card_fields}
    values["card_terms"] = {}
    rows = [[], []]
    if day:
        values["parts"] = [[], []]
    warnings = []
    for line in item.lines.all():
        key = f"c{line.card_id}" if line.card_id else f"a{line.account_id}"
        target = template_target(item, line.side, options.get(key))
        if not target:
            warnings.append("비어 있는 계정·카드·분류를 다시 선택하세요.")
            key = ""
        elif day and (not target.usable_on(day) or
                      (target.kind == "debit" and not target.bank.usable_on(day))):
            warnings.append(f"{target.name}의 사용 기간이 아닙니다. 다른 항목을 선택하세요.")
            key = ""
        amount = line.amount if line.amount is not None else abs(item.amount) if item.amount else ""
        rows[line.side].append((key, amount))
        if key and line.card_id and (line.discount or line.months or line.rate):
            values["card_terms"][key] = dict(months=line.months, rate=line.rate, discount=line.discount)
        if day:
            values["parts"][line.side].append(template_part(target, reselect=not key))
    if item.extra:
        key = f"a{item.extra_category_id}"
        if key not in options or options[key].kind != "expense":
            warnings.append("추가 지출 분류를 다시 선택하세요.")
            key = ""
        values["extra_category"] = key
    return values, rows, " ".join(dict.fromkeys(warnings))


@member_view
@require_safe
def template_choices(request):
    if not request.can_edit:
        raise PermissionDenied
    kind = template_kind(request)
    day = read_day(request.GET.get("date"))
    dates = services.template_dates(day)
    options = services.choices_for(request.book)
    result = {"current": [], "other": []}
    for item in request.book.templates.filter(kind=kind).prefetch_related("lines"):
        values, rows, warning = template_values(item, options, day)
        group = "current" if services.template_due(item, dates) else "other"
        result[group].append({**values, "rows": rows, "warning": warning, "caption": item.timing})
    return JsonResponse(result)


@member_view
def template_form(request, pk=None):
    if not request.can_edit:
        raise PermissionDenied
    item = get_object_or_404(request.book.templates, pk=pk) if pk else TransactionTemplate(book=request.book)
    kind = item.kind if pk else template_kind(request)
    options = services.choices_for(request.book)
    initial, rows, warning = template_values(item, options) if pk else ({"kind": kind}, [[("", "")], [("", "")]], "")
    form = TemplateForm(request.POST if request.method == "POST" else None, initial=initial)
    today = timezone.localdate()
    closed = {key for key, target in options.items() if target.status_on(today) == "종료"}
    retained = set()
    if pk and (not form.is_bound or form.data.get("kind") == item.kind):
        for name, parts in zip(("left", "right"), rows):
            saved = {key for key, _ in parts}
            if form.is_bound:
                saved.intersection_update(form.data.getlist(name))
            retained.update(closed & saved)
    for key in closed - retained:
        del options[key]
    payload = entry_fields(form, options)
    payload["retained"] = sorted(retained)
    if form.is_bound:
        rows = form.rows()
        if form.is_valid():
            try:
                if not pk or item.kind != form.cleaned_data["kind"]:
                    target = request.book.templates.filter(kind=form.cleaned_data["kind"])
                    item.position = target.aggregate(last=Max("position", default=-1))["last"] + 1
                form.persist(item, options)
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, "템플릿을 저장했습니다.")
                return redirect(management_url(request.book, "templates", item.kind))
    elif warning:
        messages.info(request, warning)
    return page(request, "write", "거래 템플릿 수정" if pk else "거래 템플릿 추가", "templates",
                form=form, template_item=item, cancel_url=management_url(request.book, "templates", kind),
                payload={**payload, "rows": rows})


@member_view
@require_POST
def template_delete(request, pk):
    item = get_object_or_404(request.book.templates, pk=pk)
    item.delete()
    messages.success(request, "템플릿을 삭제했습니다.")
    return redirect(management_url(request.book, "templates", item.kind))


def periods(params, limits):
    month = read_day(params.get("month"), timezone.localdate(), limits=limits).replace(day=1)
    return dict(month=month, prev=billing.shift_month(month, -1), next=billing.shift_month(month, 1))


@member_view
@require_safe
def history(request, choices=False):
    context = history_data(request.book, request.GET, choices)
    if choices:
        return render(request, "ledger/history.html#choices", context)
    return page(request, "history", "거래 내역", "history", **context)


def history_data(book, params, choices=False):
    params = params.copy()
    today = timezone.localdate()
    results = entries(book)
    limits = month_limits(results, "date")
    period = params.get("period")
    until = read_day(params.get("end"), limits=limits) if period == "until" else None
    dates = {}
    if period not in ("all", "until"):
        params["period"] = period = "range"
        dates = periods(params, limits)
        params.setdefault("start", dates["month"].isoformat())
        params.setdefault("end", (dates["next"] - timedelta(days=1)).isoformat())
    form = FilterForm(book, params, limits=limits,
                      initial={"start": today.replace(day=1), "end": month_day(today, 31)})
    valid = form.is_valid()
    data = form.cleaned_data
    start, end = None, until
    if until:
        results = results.filter(date__lte=until)
    elif period == "range" and data.get("start") and data.get("end") and data["start"] <= data["end"]:
        start, end = data["start"], data["end"]
        results = results.filter(date__range=(start, end))
        month = start.replace(day=1)
        dates = dict(month=month, prev=billing.shift_month(start, -1), next=billing.shift_month(end, 1))
        if start != month or end != month_day(month, 31):
            dates.update(range_start=start, range_end=end)
    form.set_period_choices(results, start, end, today)
    if choices:
        return {"form": form}

    results = results.annotate(
        total=Sum("lines__amount", filter=(
            (Q(kind="expense") & EXPENSE_LINES) | INCOME_LINES | TRANSFER_LINES |
            Q(kind="opening", lines__amount__gt=0)
        )),
        cost=Sum("lines__amount", filter=EXPENSE_LINES, default=0),
    )
    if valid:
        if data["kind"]:
            results = results.filter(kind=data["kind"])
        if data["memo"]:
            results = results.filter(memo__icontains=data["memo"])
        for field in ("account", "category"):
            value = data[field]
            if value:
                lookup = Q(account=value)
                if field == "category" and not form.direct_category:
                    lookup |= Q(account__parent=value)
                results = results.filter(pk__in=Posting.objects.filter(lookup).values("transaction_id"))
        if data["card"] or data["issuer"]:
            cards = book.cards.all()
            if data["card"]:
                cards = cards.filter(pk=data["card"].pk)
            if data["issuer"]:
                cards = cards.filter(issuer=data["issuer"])
            results = results.filter(pk__in=Posting.objects.filter(card__in=cards).values("transaction_id"))
        if data["minimum"] is not None:
            results = results.filter(total__gte=data["minimum"])
        if data["maximum"] is not None:
            results = results.filter(total__lte=data["maximum"])
    else:
        results = results.none()
    totals = results.aggregate(
        income=Sum("total", filter=Q(kind="income"), default=0),
        expense=Sum("cost", default=0),
        transfer=Sum("total", filter=Q(kind__in=("transfer", "payment", "payout")), default=0),
    )
    records = Paginator(results.order_by("-date", "-pk"), 40).get_page(params.get("page"))

    def page_numbers(size):
        pages = records.paginator.page_range
        start = max(0, min(records.number - 1 - size // 2, len(pages) - size))
        return pages[start:start + size]

    return dict(form=form, transactions=records,
                page_numbers=page_numbers(5), mobile_pages=page_numbers(3),
                period=period, until=until, today=today, limits=limits, **totals, **dates)


def bill_entry_url(entry, bill_id, installment):
    return reverse("bill", args=[entry.book_id, bill_id], fragment=f"transaction-{entry.pk}-{installment}")


def entry_back_url(request, entry):
    book_id = request.book.pk
    source = request.GET.get("source")
    fragment = f"transaction-{entry.pk}"
    if source == "write" and request.can_edit:
        day = read_day(request.GET.get("date"), entry.date)
        return reverse("write", args=[book_id], query={"date": day}, fragment=fragment)
    if source == "bill":
        bill_id = request.GET.get("bill", "")
        installment = request.GET.get("installment", "0")
        if (bill_id.isdecimal() and len(bill_id) <= 19 and installment.isdecimal()
                and CardStatement.objects.filter(card__book=request.book, pk=bill_id).exists()):
            return bill_entry_url(entry, int(bill_id), installment)
    if source == "history":
        query = {key: value for key, value in request.GET.items()
                 if key in FilterForm.base_fields or key in ("month", "page", "direct")}
    else:
        query = {"month": entry.date}
    return reverse("history", args=[book_id], query=query, fragment=fragment)


@member_view
@require_safe
def detail(request, pk):
    entry = get_object_or_404(entries(request.book), pk=pk)
    lines = sorted(entry.lines.all(), key=lambda p: (p.amount < 0, p.pk))
    return page(request, "detail", "거래 상세", "history", entry=entry, lines=lines,
                adjustments=services.adjustments(entry).select_related("adjustment_card"),
                back_url=entry_back_url(request, entry))


@member_view
@require_POST
def delete_entry(request, pk, cancel=False):
    entry = get_object_or_404(entries(request.book), pk=pk)
    if cancel:
        statements = list(CardStatement.objects.filter(lines__transaction=entry, card__book=request.book))
    try:
        services.eliminate(request.book, pk, request.POST.get("version"), cancel=cancel)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect("detail", request.book.pk, pk)
    messages.success(request, "정산을 취소했습니다." if cancel else "거래를 삭제했습니다.")
    if cancel and statements:
        if len(statements) == 1:
            return redirect("bill", request.book.pk, statements[0].pk)
        return redirect(reverse("statements", args=[request.book.pk], query={"month": statements[0].month}))
    return redirect("history", request.book.pk)


@member_view
@require_safe
def assets(request):
    limits = month_limits(entries(request.book), "date")
    day = read_day(request.GET.get("date"), timezone.localdate(), limits=limits)
    summary = services.balances(request.book, day, show_hidden=request.GET.get("show_hidden") == "1")
    liabilities = [a for group in summary["debts"] for a in group["accounts"] if a.kind == "credit"]
    prefetch_related_objects(liabilities, Prefetch("credit_card", queryset=managed(request.book, "cards"), to_attr="card"))
    return page(request, "assets", "자산 현황", "assets", day=day, limits=limits, **summary)


@member_view
def statements(request):
    limits = month_limits(CardStatement.objects.filter(card__book=request.book), "month")
    dates = periods(request.GET, limits)
    if request.method == "POST":
        try:
            day = DateField().clean(request.POST.get("date"))
            services.pay_batch(request.book, request.user, dates["month"], request.POST.get("version"), day)
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, "일괄 납부를 기록했습니다.")
        return redirect(reverse("statements", args=[request.book.pk], query={"month": dates["month"]}))
    rows = list(billing.bills(request.book.cards.all()))
    selected = [row for row in rows if row.month == dates["month"]]
    return page(request, "statements", "카드 대금", "statements", limits=limits, today=timezone.localdate(),
                issuers=billing.issuer_bills(selected),
                other=[row for row in rows if row.month != dates["month"] and row.outstanding],
                **billing.bill_totals(selected), **dates)


@member_view
def bill(request, pk):
    try:
        row = billing.bill_for(request.book, pk)
    except CardStatement.DoesNotExist:
        raise Http404
    snapshot = f"{row.usage}/{row.paid}/{row.credit}/{row.payout}/{row.refundable}"
    deposit = request.POST.get("action") == "payout" if request.method == "POST" else bool(row.refundable)
    form = PaymentForm(request.book, request.POST if request.method == "POST" else None, initial={
        "bank": row.card.bank_id, "date": row.due, "amount": row.refundable if deposit else row.outstanding,
    })
    if deposit:
        form.fields["amount"].label = "입금 금액"
        form.fields["date"].label = "입금일"
        form.fields["bank"].label = "입금 통장"
    if form.is_bound and form.is_valid():
        try:
            if request.POST.get("snapshot", snapshot) != snapshot:
                raise ValidationError("정산 내역이 변경되었습니다. 최신 청구서를 다시 확인하세요.")
            settle = services.payout if deposit else services.pay
            settle(request.book, request.user, pk, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "입금을 기록했습니다." if deposit else "납부를 기록했습니다.")
            return redirect("bill", request.book.pk, pk)
    lines = row.lines.filter(transaction__in=entries(request.book), card=row.card,
                             account=row.card.liability).select_related("transaction").annotate(
        entry_size=Count("transaction__lines")).order_by("-transaction__date", "-id")
    return page(request, "bill", row.card.name, "statements", row=row, form=form, lines=lines, snapshot=snapshot)


@member_view
def edit_schedule(request, pk, card_id):
    entry = get_object_or_404(entries(request.book), pk=pk, purchase=None)
    card = get_object_or_404(request.book.cards, pk=card_id, kind="credit")
    rows = services.charge_rows(entry, card.pk)
    if not request.can_edit or not rows or entry.settlement:
        raise PermissionDenied
    origin = None
    if request.GET.get("source") == "bill":
        bill_id = request.GET.get("bill")
        installment = request.GET.get("installment")
        origin = next((line for line, *_ in rows
                       if str(line.statement_id) == bill_id and str(line.installment) == installment), None)

    def back_url():
        if origin:
            return bill_entry_url(entry, origin.statement_id, origin.installment)
        return reverse("detail", args=[entry.book_id, entry.pk])

    forms = []
    start = billing.billing_month(card, entry.date)
    low, high = date_limits()
    if len(rows) > 1:
        last_saved = max(line.statement.month for line, *_ in rows)
        high = max(high, last_saved, billing.shift_month(start, len(rows) - 1))
    for index, (line, principal, discount, fee) in enumerate(rows):
        form = ScheduleForm(request.POST if request.method == "POST" else None, prefix=str(index),
                            limits=(low, high), default_month=billing.shift_month(start, index), initial={
            "month": line.statement.month, "amount": abs(principal), "discount": discount, "fee": fee,
        })
        form.line = line
        form.sign = -1 if principal < 0 else 1
        form.restore = request.POST.get(form.add_prefix("restore")) == "1"
        for name, field in form.fields.items():
            if line.statement.settled_due or (len(rows) == 1 and name != "month"):
                field.disabled = True
        forms.append(form)
    error = None
    if request.method == "POST" and all([form.is_valid() for form in forms]):
        try:
            revised = [tuple(f.cleaned_data[k] for k in ("month", "amount", "discount", "fee")) for f in forms]
            restore = {i for i, f in enumerate(forms) if f.restore}
            services.revise(request.book, request.user, pk, card.pk, request.POST.get("version"), revised,
                            restore=restore)
        except ValidationError as exc:
            error = exc.messages[0]
        else:
            messages.success(request, "청구 내역을 변경했습니다.")
            if origin:
                origin.refresh_from_db(fields=["statement"])
            return redirect(back_url())
    return page(request, "schedule", "청구 내역 변경", "statements", entry=entry, card=card,
                principal=sum(r[1] for r in rows), forms=forms, error=error,
                version=request.POST.get("version", entry.version), cancel_url=back_url())


def managed(book, section):
    if section == "cards":
        return book.cards.filter(
            Q(kind="credit", liability__book=book, liability__kind="credit") | Q(kind="debit", liability=None),
            bank__book=book, bank__kind="bank",
        ).select_related("bank", "liability")
    kinds = CATEGORIES if section == "categories" else ACCOUNT_KINDS
    return book.accounts.filter(kind__in=kinds)


def order_version(groups):
    if not any(sum(not item.archived for item in group) > 1 for group in groups.values()):
        return None
    # 종료일 경과나 다른 편집자의 변경으로 보이는 항목이 바뀌면 다시 정렬해야 한다.
    snapshot = {key: [(item.pk, item.archived) for item in group] for key, group in groups.items()}
    return sha256(str(snapshot).encode()).hexdigest()


def save_order(request, model, groups, version):
    try:
        ordered = posted_order(request.POST, groups, version)
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        services.save_positions(model, ordered)
        messages.success(request, "순서를 저장했습니다.")


def posted_order(data, groups, version):
    if not version or data.get("version") != version:
        raise ValidationError("순서를 저장하지 못했습니다. 최신 목록을 확인하고 다시 정렬하세요.")
    if {key for key in data if key.startswith("order")} != groups.keys():
        raise ValidationError("정렬할 목록을 다시 확인하세요.")
    ordered = []
    for key, group in groups.items():
        by_id = {str(item.pk): item for item in group if not item.archived}
        ids = data.getlist(key)
        if len(ids) != len(by_id) or set(ids) != by_id.keys():
            raise ValidationError("각 항목을 같은 목록에 한 번씩 포함해야 합니다.")
        if ids != list(by_id):
            # 숨긴 항목은 원래 자리에 두고 화면에 보인 자리끼리만 바꾼다.
            moved = (by_id[pk] for pk in ids)
            ordered.append([item if item.archived else next(moved) for item in group])
    return ordered


def management_rows(items, section, kind, archived):
    today = timezone.localdate()
    if section == "categories":
        items = items.filter(kind=kind)
        items = items.filter(parent=None).prefetch_related(
            Prefetch("children", queryset=items, to_attr="all_children")
        )
    elif archived:
        items = items.order_by("-closed", "position", "id")
    grouped = section == "accounts" and not archived
    by_kind = {key: [] for key in ACCOUNT_KINDS} if grouped else {None: []}
    groups = {}
    archived_count = 0
    for item in items:
        if section == "categories":
            item.archived = not item.category_enabled
            item.subcategories = []
            for child in item.all_children:
                child.archived = not child.category_enabled
                archived_count += child.archived
                if child.archived == archived:
                    item.subcategories.append(child)
            if item.subcategories:
                groups[f"order-{item.pk}"] = item.all_children
        else:
            item.status = item.status_on(today)
            item.archived = item.status == "종료"
        archived_count += item.archived
        by_kind[item.kind if grouped else None].append(item)

    lists = []
    for key, group in by_kind.items():
        # 소분류만 중지한 경우에도 소속 대분류 이름은 함께 보여 준다.
        visible = [
            item for item in group
            if item.archived == archived or (section == "categories" and item.subcategories)
        ]
        if not visible:
            continue
        groups[f"order-{key}" if key else "order"] = group
        block = dict(kind=key, items=visible)
        if key:
            block["name"] = ACCOUNT_KINDS[key]
            block["types"] = [KINDS[code] for code, (left, right) in services.SIDES.items()
                              if key in left or key in right]
        lists.append(block)
    return lists, archived_count, groups


@member_view
def manage(request, section):
    archived = request.GET.get("archived") == "1"
    if archived and request.method == "POST":
        raise PermissionDenied
    items = managed(request.book, section)
    kind = "income" if request.GET.get("kind") == "income" else "expense"
    if request.method != "POST":
        book_lines = lines_in_book(request.book)
        items = items.annotate(
            transaction_count=Count("lines__transaction_id", filter=book_lines, distinct=True),
        ).order_by("position", "id")
        if section == "accounts":
            items = items.annotate(initial_amount=Sum(
                "lines__amount", filter=book_lines & Q(lines__transaction__kind="opening"), default=0,
            ))
    lists, archived_count, groups = management_rows(items, section, kind, archived)
    version = order_version(groups) if request.can_edit and not archived else None
    if request.method == "POST":
        save_order(request, items.model, groups, version)
        return redirect(management_url(request.book, section, kind))
    title = MANAGEMENT[section][0]
    if archived:
        title = "사용 중지 분류" if section == "categories" else f"종료된 {title}"
    rows = [item for group in lists for item in group["items"]]
    if section == "categories":
        # 같은 거래에 여러 소분류가 있어도 대분류에서는 한 번만 센다.
        totals = dict(Posting.objects.filter(
            transaction__in=entries(request.book), account__book=request.book, account__kind=kind,
        ).values(root=Coalesce("account__parent_id", "account_id")).annotate(
            count=Count("transaction_id", distinct=True),
        ).values_list("root", "count"))
        for item in rows:
            item.transaction_count = totals.get(item.pk, 0)
    return page(request, "manage", title, section, items=rows, lists=lists, kind=kind, order_version=version,
                archived=archived, archived_count=archived_count,
                show_actions=request.can_edit and not (section == "categories" and archived),
                switch_url=management_url(request.book, section, kind, not archived))


@member_view
def manage_form(request, section, pk=None):
    if not request.can_edit:
        raise PermissionDenied
    title, form_class = MANAGEMENT[section]
    archived = bool(pk) and request.GET.get("archived") == "1"
    item = get_object_or_404(managed(request.book, section), pk=pk) if pk else None
    initial = {}
    if not pk and section == "categories":
        kind = "income" if request.GET.get("kind") == "income" else "expense"
        initial = {"kind": kind}
        parent = request.GET.get("parent")
        if parent:
            if not parent.isdecimal() or len(parent) > 19:
                raise Http404
            initial["parent"] = get_object_or_404(managed(request.book, section),
                                                   pk=parent, parent=None, kind=kind)
    form = form_class(request.book, request.POST if request.method == "POST" else None,
                      instance=item, initial=initial)
    if form.is_bound and form.is_valid():
        try:
            if not pk or "parent" in form.changed_data or (section == "accounts" and "kind" in form.changed_data):
                siblings = managed(request.book, section)
                if section == "accounts":
                    siblings = siblings.filter(kind=form.instance.kind)
                elif section == "categories":
                    siblings = siblings.filter(kind=form.instance.kind, parent_id=form.instance.parent_id)
                form.instance.position = siblings.aggregate(last=Max("position", default=-1))["last"] + 1
            form.persist(request.user)
        except services.CategoryChange as change:
            return page(request, "category_confirm", "거래 분류 이동 확인", section,
                        change=change, form=form, cancel_url=request.get_full_path())
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "저장했습니다.")
            saved = form.instance
            if archived:
                archived = (not saved.category_enabled if section == "categories"
                            else saved.status_on(timezone.localdate()) == "종료")
            return redirect(management_url(request.book, section, saved.kind, archived))
    return page(request, "form", ("분류" if section == "categories" else title) + (" 수정" if pk else " 추가"),
                section, form=form, item=item, pk=pk, archived=archived,
                cancel_url=management_url(request.book, section, form["kind"].value(), archived))


def management_url(book, section, kind, archived=False):
    query = {"kind": kind} if section in ("categories", "templates") else {}
    if archived:
        query["archived"] = "1"
    return reverse(section, args=[book.pk], query=query)


@member_view
@require_POST
def remove(request, section, pk):
    item = get_object_or_404(managed(request.book, section), pk=pk)
    try:
        if section == "categories":
            services.change_category(item, request.user, deleting=True, confirmation=request.POST.get("confirm_move"))
        else:
            with transaction.atomic():
                item.delete()
                if section == "cards" and item.liability_id:
                    item.liability.delete()
    except services.CategoryChange as change:
        return page(request, "category_confirm", "거래 분류 이동 확인", section,
                    change=change, cancel_url=reverse("categories_edit", args=[request.book.pk, pk], query=request.GET))
    except ValidationError as error:
        messages.error(request, error.messages[0])
    except ProtectedError:
        action = "‘사용 중’을 해제하세요." if section == "categories" else "종료일을 지정하세요."
        messages.error(request, f"연결된 거래나 하위 항목이 있습니다. 삭제 대신 {action}")
    else:
        messages.success(request, "삭제했습니다.")
    return redirect(management_url(request.book, section, item.kind, request.GET.get("archived") == "1"))
