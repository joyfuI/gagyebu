from datetime import date

from django.core.exceptions import ValidationError
from django.http import Http404
from django.utils import timezone

from .. import billing, reports, services, views
from ..models import CATEGORIES, Card, CardStatement


def check_form(form):
    if not form.is_valid():
        raise ValidationError([f"{name} {msg}" for name, errors in form.errors.items() for msg in errors])
    return form.cleaned_data


def fields(item, *names):
    return {name: getattr(item, name) for name in names}


def money(item, *names):
    return {name: str(getattr(item, name)) for name in names}


def options(access, kind, day):
    book = access.membership.book
    date = views.read_day(day, timezone.localdate())
    cards = views.managed(book, "cards")
    if kind:
        allowed = {c.pk for c in cards if c.usable_on(date) and (c.liability or c.bank).usable_on(date)}
        items = sorted(services.choices_for(book).items(), key=lambda pair: services.choice_order(pair[1]))
        valid = [(key, item) for key, item in items
                 if (item.pk in allowed if isinstance(item, Card) else item.usable_on(date))]
        def side(groups):
            return [dict(key=key, name=str(item), kind=item.kind)
                    for group in groups for key, item in valid if services.group_of(item) == group]
        left, right = services.SIDES[kind]
        return dict(date=date, kind=kind, left=side(left), right=side(right),
                    extra_categories=side(["expense"]) if kind == "transfer" else [])
    accounts = services.entry_accounts(book)
    return dict(
        date=date,
        accounts=[dict(id=a.pk, key=f"a{a.pk}", name=str(a), **fields(a, "kind", "parent_id"), **(
            dict(enabled=a.category_enabled) if a.kind in CATEGORIES
            else dict(status=a.status_on(date), **fields(a, "started", "closed", "show_in_assets", "memo"))
        )) for a in accounts],
        cards=[dict(id=c.pk, key=f"c{c.pk}", status=c.status_on(date),
                    **fields(c, "name", "issuer", "kind", "bank_id", "started", "closed", "memo",
                             "closing_day", "due_day", "show_in_assets")) for c in cards],
    )


def summary(entry):
    return dict(**fields(entry, "id", "version", "kind", "date", "memo", "component", "purchase_id"),
                amount=str(entry.amount), left=[p.label for p in entry.sides[0]],
                right=list(dict.fromkeys(p.label for p in entry.sides[1])))


def search(access, **filters):
    if filters.pop("direct"):
        if not filters.get("category"):
            raise ValidationError("direct를 사용하려면 category를 지정하세요.")
        filters["direct"] = filters["category"]
    if filters["period"] == "until" and not filters.get("end"):
        filters["end"] = timezone.localdate()
    context = views.history_data(access.membership.book, {k: str(v) for k, v in filters.items() if v is not None})
    form = context["form"]
    data = check_form(form)
    if filters.get("direct") and not form.direct_category:
        raise ValidationError("direct는 소분류가 있는 대분류에서만 사용할 수 있습니다.")
    rows = context["transactions"]
    return dict(period=data["period"], start=data["start"] if data["period"] == "range" else None,
                end=data["end"] if data["period"] != "all" else None,
                totals={key: str(context[key]) for key in ("income", "expense", "transfer")},
                count=rows.paginator.count, page=rows.number, pages=rows.paginator.num_pages,
                transactions=[summary(t) for t in rows])


def postings(entry):
    return [dict(**fields(p, "id", "key", "label", "account_id", "card_id", "installment", "statement_id",
                          "manual_month", "manual_fee", "annual_rate"), amount=str(p.amount),
                 month=p.statement.month if p.statement_id else None) for p in entry.lines.all()]


def transaction_detail(access, transaction_id):
    book = access.membership.book
    entry = views.entries(book).get(pk=transaction_id)
    editable = access.writable and entry.is_user_entry
    children = views.entries(book).filter(purchase=entry).order_by("component")
    payments = []
    if entry.kind == "expense" and entry.is_user_entry:
        initial, rows, _ = views.entry_initial(entry)
        for key, amount in rows[1]:
            terms = initial["card_terms"].get(key, {})
            payment = dict(key=key, amount=str(amount), **terms)
            if payment.get("rate") is not None:
                payment["rate"] = str(payment["rate"])
            payments.append(payment)
    return dict(**summary(entry), postings=postings(entry), payments=payments,
                annual_rate=payments[0].get("rate") if len(payments) == 1 else None,
                update=("full" if entry.editable else "memo_and_expense_categories") if editable else None,
                deletable=access.writable and entry.editable,
                adjustments=[dict(**summary(t), card_id=t.adjustment_card_id, postings=postings(t)) for t in children])


def assets(access, day, show_hidden):
    book = access.membership.book
    day = views.read_day(day, timezone.localdate(), limits=views.month_limits(views.entries(book), "date"))
    data = services.balances(book, day, show_hidden=show_hidden)
    cards = {c.liability_id: c.pk for c in views.managed(book, "cards") if c.liability_id}
    for name in ("assets", "debts"):
        for group in data[name]:
            group["accounts"] = [
                dict(**fields(a, "id", "name", "kind", "status", "show_in_assets"), card_id=cards.get(a.pk),
                     **money(a, "current", "prior", "change")) for a in group["accounts"]
            ]
    return dict(date=day, **data)


def statement(row):
    return dict(**fields(row, "id", "month", "start", "end", "due", "scheduled", "card_id", "settled_due"),
                card=row.card.name, issuer=row.card.issuer, bank=row.card.bank.name, bank_id=row.card.bank_id,
                **money(row, "usage", "purchases", "credit", "charge", "paid", "outstanding", "carried",
                        "payout", "refundable"))


def bills(access, month):
    book = access.membership.book
    cards = views.managed(book, "cards")
    limits = views.month_limits(CardStatement.objects.filter(card__in=cards), "month")
    month = views.periods({"month": month}, limits)["month"]
    rows = list(billing.bills(cards))
    selected = [r for r in rows if r.month == month]
    groups = billing.issuer_bills(selected)
    for group in groups:
        group["batches"] = [
            dict(due=b["due"], bank=b["bank"].name, bank_id=b["bank"].pk,
                 bills=[statement(r) for r in b["rows"]], amount=b["amount"]) for b in group["batches"]
        ]
    return dict(month=month, issuers=groups, **billing.bill_totals(selected),
                other_unpaid=[statement(r) for r in rows if r.month != month and r.outstanding])


def bill(access, bill_id):
    book = access.membership.book
    row = billing.bill_for(book, bill_id)
    if not views.managed(book, "cards").filter(pk=row.card_id).exists():
        raise Http404
    lines = row.lines.filter(transaction__in=views.entries(book), card=row.card, account=row.card.liability
                             ).select_related("transaction").order_by("-transaction__date", "-id")
    return dict(**statement(row), lines=[
        dict(transaction_id=p.transaction_id, installment=p.installment, amount=str(-p.amount),
             **fields(p.transaction, "date", "kind", "memo", "component", "purchase_id")) for p in lines
    ])


def report(access, report, **filters):
    book = access.membership.book
    params = {k: str(v) for k, v in filters.items() if v is not None}
    allowed = {
        "annual": {"year"}, "spending": {"month", "category"}, "assets": {"month", "show_hidden"},
        "transactions": {"month", "category", "kind", "side"}, "cards": set(),
    }
    if invalid := params.keys() - allowed[report]:
        raise ValidationError(f"이 보고서에서 사용할 수 없는 조건입니다. {', '.join(sorted(invalid))}")
    if report == "annual":
        data = reports.annual_data(book, params)
        keys = ["year", "start", "end", "months", "totals", "averages", "count"]
    elif report == "spending":
        data = reports.spending_data(book, params)
        data["top"] = [dict(id=t.pk, date=t.date, amount=amount) for t, amount in data["top"]]
        data["cumulative"] = [dict(day=i, current=n, previous=p) for i, n, p in data["cumulative"]]
        keys = ["month", "end", "prev", "prev_end", "groups", "payments", "top", "daily_average",
                "free_days", "cumulative", "totals"]
        data["totals"] = {k: dict(amount=n, change=delta) for k, _, n, delta in data["totals"]}
    elif report == "transactions":
        data = reports.transactions_data(book, params)
        data["groups"] = {kind: {k: chart[k] for k in ("rows", "total", "base")}
                          for kind, chart in data["charts"].items()}
        keys = ["month", "end", "kind", "side", "groups"]
    elif report == "assets":
        data = reports.assets_data(book, params)
        data["months"] = [{k: m[k] for k in ("day", "total", "debt", "net", "change")} for m in data["months"]]
        data["changes"] = [dict(name=name, prior=prior, current=now, change=delta)
                           for name, prior, now, delta in data["changes"]]
        keys = ["baseline", "months", "changes", "show_hidden"]
    else:
        data = reports.cards_data(book)
        for name in ("upcoming", "overdue"):
            data[name] = [dict(due=due, bank=bank.name, bank_id=bank.pk, amount=amount,
                               bills=[statement(r) for r in rows]) for due, bank, rows, amount in data[name]]
        data["installments"] = [
            dict(transaction_id=t.pk, card_id=card.pk, last_due=due,
                 rounds=[row | {"bill": statement(row["bill"])} for row in rounds])
            for t, card, rounds, due in data["installments"]
        ]
        keys = ["today", "end", "upcoming", "overdue", "amount", "late", "installments"]
    return {"report": report, **{k: data[k] for k in keys}}


def serialize(data, key=None):
    if key in {"month", "prev"} and isinstance(data, date):
        return services.iso_month(data)
    # 집계 결과는 자바스크립트의 안전 정수 범위를 넘을 수 있다.
    if isinstance(data, list):
        return [serialize(row) for row in data]
    if isinstance(data, dict):
        amounts = {"income", "expense", "net", "total", "amount", "prior", "current", "previous", "change",
                   "daily_average", "base", "debt", "charge", "paid", "outstanding", "late", "principal",
                   "discount", "fee", "transfer"}
        return {k: str(v) if k in amounts and type(v) is int else serialize(v, k) for k, v in data.items()}
    return data
