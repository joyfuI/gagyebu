"""장부별 조회 전용 보고서. 금액은 원 단위로 집계하고 평균과 비율만 반올림한다."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from itertools import accumulate, zip_longest

from django.db.models import Prefetch, Q
from django.http import Http404
from django.utils import timezone
from django.views.decorators.http import require_safe

from . import billing, services
from .models import ASSETS, CATEGORIES, ENTRY_KINDS, LIABILITIES, month_day
from .templatetags.money import signed_won
from .views import EXPENSE_LINES, daily_totals, entries, member_view, month_limits, page, periods

COLORS = ("#2459ce", "#078473", "#d58a19", "#8056bd", "#cf5163", "#2582aa", "#64748b", "#9c612d")
SUMMARY = {"income": "수입", "expense": "지출", "net": "순수입"}


def average(amount, count):
    return int((Decimal(amount) / count).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if count else None


def percent(amount, base):
    if base > 0:
        value = (Decimal(amount) * 100 / base).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return f"{value:z}%"


def trend(labels, series, extras):
    # 합계가 JS의 안전한 정수 범위를 넘어도 툴팁에 원 단위까지 표시한다.
    plots = [dict(label=label, style=style, values=list(map(str, numbers))) for label, style, numbers in series]
    return dict(labels=labels, plots=plots, extras=extras)


def month_context(params, rows):
    today = timezone.localdate()
    limits = month_limits(rows, "date")[0], today
    dates = periods(params, limits)
    end = min(today, month_day(dates["month"], 31))
    return dict(**dates, today=today, limits=limits, end=end)


def category_filter(book, params, kind):
    roots = book.accounts.filter(
        kind=kind, parent=None, children__book=book, children__kind=kind,
    ).distinct() if kind in CATEGORIES else ()
    parents = {str(account.pk): account for account in roots}
    value = params.get("category")
    if value is not None and value not in parents:
        raise Http404
    return parents.get(value), set(parents.values())


def add_amount(groups, key, entry, amount, start):
    if key not in groups:
        groups[key] = dict(name=getattr(key, "name", key), amount=0, previous=0, ids=set())
    row = groups[key]
    if entry.date >= start:
        row["amount"] += amount
        row["ids"].add(entry.pk)
    else:
        row["previous"] += amount


def breakdown(groups):
    rows = sorted(groups.values(), key=lambda r: (-r["amount"], r["name"]))
    base = sum(max(r["amount"], 0) for r in rows)
    for row in rows:
        amount = row["amount"]
        row.update(change=amount - row.pop("previous"), count=len(row.pop("ids")))
        if amount > 0:
            row["share"] = percent(amount, base)
    return dict(rows=rows, total=sum(r["amount"] for r in rows), base=base)


def category_groups(rows, kind, start, parents, *, parent=None, nested=False):
    groups = {}
    children = defaultdict(dict)
    for entry in rows:
        for line in entry.lines.all():
            account = line.account
            if account.kind != kind:
                continue
            root = account.parent or account
            if parent and root != parent:
                continue
            amount = line.amount if kind == "expense" else -line.amount
            add_amount(groups, account if parent else root, entry, amount, start)
            if nested and root in parents:
                add_amount(children[root], account, entry, amount, start)

    def categories(items, parent):
        for account, row in items.items():
            row["pk"] = account.pk
            if account == parent:
                row.update(name="대분류 직접 사용", direct=True)
            elif not parent and account in parents:
                if nested:
                    row["children"] = categories(children[account], account)
                else:
                    row["drill"] = True
        return breakdown(items)

    return categories(groups, parent)


def methods(rows):
    for entry in rows:
        if entry.kind == "expense":
            for line in entry.sides[1]:
                yield line.card or line.account, entry, -line.amount
        elif extra := entry.extra:
            line = entry.sides[1][0]
            yield line.card or line.account, entry, extra.amount


def transfers(rows, side):
    for entry in rows:
        if entry.settlement:
            yield "카드 대금 납부" if entry.kind == "payment" else "초과 환불 입금", entry, entry.amount
        elif entry.kind == "transfer":
            left, right = entry.sides
            if side == "in":
                for line in left:
                    label = {"loan": "대출 상환", "voucher": "선불금 충전"}.get(
                        line.account.kind, line.account.get_kind_display())
                    yield label, entry, line.amount
            else:
                # 추가 금액은 단일 이체에서만 허용하며 원금과 구분한다.
                extra = entry.extra
                for line in right:
                    label = (line.card or line.account).get_kind_display()
                    yield label, entry, -line.amount - (extra.amount if extra else 0)


def method_groups(rows, start):
    groups = {}
    details = defaultdict(dict)
    for method, entry, amount in methods(rows):
        kind = method.get_kind_display()
        add_amount(groups, kind, entry, amount, start)
        add_amount(details[kind], method, entry, amount, start)
    for kind, row in groups.items():
        row["details"] = breakdown(details[kind])["rows"]
    return breakdown(groups)


def month_summary(daily, end):
    days = [daily.get(end.replace(day=i), {}) for i in range(1, end.day + 1)]
    income = sum(day.get("income") or 0 for day in days)
    cumulative = list(accumulate(day.get("expense") or 0 for day in days))
    expense = cumulative[-1]
    return dict(income=income, expense=expense, net=income - expense, cumulative=cumulative)


@member_view
@require_safe
def spending(request):
    return page(request, "reports/spending", "월간 소비 리포트", "spending_report",
                **spending_data(request.book, request.GET))


def spending_data(book, params):
    rows = entries(book)
    context = month_context(params, rows)
    start, end, prev = context["month"], context["end"], context["prev"]
    prev_end = month_day(prev, end.day if end == context["today"] else 31)
    parent, parents = category_filter(book, params, "expense")
    rows = rows.filter(Q(date__range=(start, end)) | Q(date__range=(prev, prev_end)))
    daily = {r["date"]: r for r in daily_totals(rows)}
    current, previous = month_summary(daily, end), month_summary(daily, prev_end)
    totals = [(kind, label, current[kind], current[kind] - previous[kind])
              for kind, label in SUMMARY.items()]
    selected, prior = current["cumulative"], previous["cumulative"]
    days = range(1, max(end.day, prev_end.day) + 1)
    graph = trend([f"{i}일" for i in days], [
        (services.iso_month(start), "net", selected), (services.iso_month(prev), "prior", prior),
    ], [{"전월 대비": signed_won(a - b), "증감률": percent(a - b, b)} for a, b in zip(selected, prior)])
    expenses = list(rows.filter(kind__in=("expense", "transfer")))
    discounts = defaultdict(int)
    for t in expenses:
        if t.component == 0:
            discounts[t.purchase_id] += t.amount
    purchases = [(t, amount + discounts[t.pk]) for t in expenses
                 if t.date >= start and t.kind == "expense" and not t.purchase_id and (amount := t.amount) > 0]
    purchases.sort(key=lambda pair: -pair[1])
    return dict(**context,
                prev_end=prev_end, totals=totals, expanded=parent, kind="expense",
                groups=category_groups(expenses, "expense", start, parents, nested=True),
                payments=method_groups(expenses, start),
                graph=graph, cumulative=zip_longest(days, selected, prior),
                daily_average=average(current["expense"], end.day),
                free_days=end.day - len({t.date for t, _ in purchases}), top=purchases[:10])


@member_view
@require_safe
def transactions(request):
    return page(request, "reports/transactions", "월간 거래 리포트", "transaction_report",
                **transactions_data(request.book, request.GET))


def transactions_data(book, params):
    rows = entries(book)
    context = month_context(params, rows)
    start = context["month"]
    kind = params.get("kind", "expense")
    side = params.get("side", "in")
    if kind not in ENTRY_KINDS or side not in ("in", "out"):
        raise Http404
    parent, parents = category_filter(book, params, kind)
    rows = list(rows.filter(date__range=(start, context["end"])).exclude(kind="opening"))
    charts = {}
    for key, label in ENTRY_KINDS.items():
        if key in CATEGORIES:
            groups = category_groups(rows, key, start, parents, parent=parent if key == kind else None)
        else:
            totals = {}
            for name, entry, amount in transfers(rows, side):
                add_amount(totals, name, entry, amount, start)
            groups = breakdown(totals)
        slices = []
        for i, row in enumerate(groups["rows"]):
            if row["amount"] <= 0:
                break
            row["color"] = COLORS[i] if i < len(COLORS) else f"hsl({i * 137 % 360} 55% 45%)"
            slices.append(dict(name=row["name"], amount=str(row["amount"]), share=row["share"],
                               count=row["count"], color=row["color"]))
        charts[key] = dict(label=label, slices=slices, **groups)
    return dict(**context,
                kind=kind, side=side, parent=parent, charts=charts, groups=charts[kind],
                has_slices=any(chart["slices"] for chart in charts.values()))


@member_view
@require_safe
def annual(request):
    return page(request, "reports/annual", "연간 수입·지출 리포트", "annual_report",
                **annual_data(request.book, request.GET))


def annual_data(book, params):
    today = timezone.localdate()
    rows = entries(book)
    low = month_limits(rows, "date")[0]
    years = range(today.year, low.year - 1, -1)
    value = params.get("year", str(today.year))
    if value not in {str(y) for y in years}:
        raise Http404
    year = int(value)
    start, end = date(year, 1, 1), min(today, date(year, 12, 31))
    first = rows.filter(Q(kind="income") | EXPENSE_LINES).order_by("date").values_list("date", flat=True).first()
    months = [dict(month=date(year, m, 1), income=0, expense=0, recorded=False) for m in range(1, 13)]
    for day in daily_totals(rows.filter(date__range=(start, end))):
        row = months[day["date"].month - 1]
        for key in CATEGORIES:
            if day[key] is not None:
                row["recorded"] = True
                row[key] += day[key]
    for row in months:
        row["net"] = row["income"] - row["expense"]
        row["rate"] = percent(row["net"], row["income"])
    completed = [r for r in months if first and first.replace(day=1) <= r["month"] < today.replace(day=1)]
    totals = {}
    averages = {}
    for key in SUMMARY:
        totals[key] = sum(r[key] for r in months)
        averages[key] = average(sum(r[key] for r in completed), len(completed))
    totals["rate"] = percent(totals["net"], totals["income"])
    elapsed = months[:end.month]
    graph = trend([services.iso_month(r["month"]) for r in months], [
        (label, key, [r[key] for r in elapsed]) for key, label in SUMMARY.items()
    ], [{"저축률": r["rate"]} for r in elapsed])
    return dict(years=years, year=year, start=start, end=end, months=months, current=today.replace(day=1),
                totals=totals, averages=averages, count=len(completed), graph=graph, min_date=low)


@member_view
@require_safe
def assets(request):
    return page(request, "reports/assets", "자산 변동 리포트", "asset_report",
                **assets_data(request.book, request.GET))


def assets_data(book, params):
    context = month_context(params, entries(book))
    show_hidden = params.get("show_hidden") == "1"
    snapshots = []
    for offset in range(-12, 1):
        day = min(context["end"], month_day(billing.shift_month(context["month"], offset), 31))
        balances = services.balances(book, day, show_hidden=show_hidden)
        snapshots.append(dict(day=day, **balances))
    baseline, *months = snapshots
    changes = []
    for field, kinds in (("assets", ASSETS), ("debts", LIABILITIES)):
        before = {r["name"]: r["current"] for r in baseline[field]}
        after = {r["name"]: r["current"] for r in months[-1][field]}
        for name in kinds.values():
            if name in before or name in after:
                old, new = before.get(name, 0), after.get(name, 0)
                changes.append((name, old, new, new - old))
    graph = trend([r["day"].isoformat() for r in months], [
        (label, key, [r[key] for r in months])
        for label, key in (("총자산", "total"), ("총부채", "debt"), ("순자산", "net"))
    ], [{"순자산 전월 대비": signed_won(r["change"])} for r in months])
    return dict(**context,
                baseline=baseline["day"], months=months, changes=changes, graph=graph, show_hidden=show_hidden)


def payment_groups(bills):
    groups = defaultdict(list)
    for bill in sorted(bills, key=lambda b: (b.due, b.card.bank_id)):
        groups[bill.due, bill.card.bank].append(bill)
    return [(day, bank, rows, sum(r.outstanding for r in rows)) for (day, bank), rows in groups.items()]


def installments(book, unpaid):
    purchases = entries(book).filter(
        kind="expense", purchase=None, lines__statement_id__in=unpaid, lines__installment__gt=0,
    ).distinct().prefetch_related(Prefetch("adjustments", queryset=entries(book), to_attr="charges"))
    for entry in purchases:
        # 일시불 할인도 1회차다. 완납 회차를 포함한 원거래에서 2회차 이상을 확인한다.
        cards = dict.fromkeys(p.card for p in entry.lines.all() if p.installment > 1 and p.statement_id
                              and p.card_id == p.statement.card_id and p.account_id == p.card.liability_id)
        for card in cards:
            rounds = []
            for line, principal, discount, fee in services.charge_rows(entry, card.pk, children=entry.charges):
                bill = unpaid.get(line.statement_id)
                if bill and bill.card_id == card.pk and line.account_id == card.liability_id:
                    rounds.append(dict(number=line.installment, bill=bill, principal=principal, discount=discount,
                                       fee=fee, charge=principal - discount + fee))
            if rounds:
                yield entry, card, rounds, max(row["bill"].due for row in rounds)


@member_view
@require_safe
def cards(request):
    return page(request, "reports/cards", "카드 결제 예정 리포트", "card_report", **cards_data(request.book))


def cards_data(book):
    today = timezone.localdate()
    end = month_day(billing.shift_month(today, 3), today.day)
    if end.day == today.day:
        end -= timedelta(days=1)
    cards = book.cards.filter(kind="credit", bank__book=book, liability__book=book)
    unpaid = {b.pk: b for b in billing.bills(cards) if b.outstanding}
    upcoming = [b for b in unpaid.values() if today <= b.due <= end]
    overdue = [b for b in unpaid.values() if b.due < today]
    return dict(today=today, end=end,
                upcoming=payment_groups(upcoming), overdue=payment_groups(overdue),
                amount=sum(b.outstanding for b in upcoming), late=sum(b.outstanding for b in overdue),
                installments=list(installments(book, unpaid)))
