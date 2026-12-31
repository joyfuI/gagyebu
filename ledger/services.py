from collections import defaultdict
from datetime import timedelta

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Prefetch, Q, Sum
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from .billing import (
    bill_for, billing_month, bills, check_installments, installment_fee, issuer_bills, schedule, shift_month, statement_dates,
)
from .models import (
    ASSETS, CATEGORIES, DEBTS, LIABILITIES, MAX_WON, Card, CardStatement, Posting, Transaction, kr,
    lines_in_book, month_day,
)


def save_positions(model, groups):
    changed = []
    for group in groups:
        # 삭제로 생긴 빈 순번은 그대로 두고 동순위가 있는 기존 목록만 순번을 다시 매긴다.
        positions = sorted(item.position for item in group)
        if len(set(positions)) != len(group):
            positions = range(len(group))
        for position, item in zip(positions, group):
            if item.position != position:
                item.position = position
                changed.append(item)
    model.objects.bulk_update(changed, ["position"])


def iso_month(day):
    return day.strftime("%Y-%m")


def template_dates(day):
    # 선택일로 이동할 수 있는 원래 반복일은 바로 이어진 휴일과 선택일뿐이다.
    dates = {"same": [day], "previous": [], "next": []}
    if kr.is_working_day(day):
        for rule, step in (("previous", 1), ("next", -1)):
            candidate = day
            while True:
                dates[rule].append(candidate)
                candidate += timedelta(days=step)
                if kr.is_working_day(candidate):
                    break
    return dates


def template_due(item, dates):
    if not item.repeat:
        return True
    candidates = dates[item.holiday]
    if item.repeat == "weekly":
        return any(day.weekday() == item.weekday for day in candidates)
    return any((item.repeat == "monthly" or day.month == item.month) and month_day(day, item.day) == day
               for day in candidates)


def statement_for(card, day, month=None):
    month = month or billing_month(card, day)
    if month.day != 1:
        raise ValidationError("청구월을 확인하세요.")
    statement, _ = card.statements.get_or_create(month=month, defaults=statement_dates(card, month))
    if statement.settled_due:
        raise ValidationError("이미 완납한 청구월입니다. 먼저 카드 대금 납부를 취소하세요.")
    return statement


def reconcile(card_ids):
    fee_dates = defaultdict(set)
    fees = Posting.objects.filter(card_id__in=card_ids, transaction__component__gt=0,
                                  transaction__book=F("card__book"), statement__card=F("card"))
    for statement_id, day in fees.values_list("statement_id", "transaction__date"):
        fee_dates[statement_id].add(day)
    for row in bills(card_ids):
        if (row.paid > row.purchases or (row.settled_due and row.outstanding)
                or row.payout > max(0, row.paid - row.usage)):
            raise ValidationError("납부한 금액과 맞지 않습니다. 해당 월의 납부를 먼저 취소하세요.")
        if row.paid and not row.outstanding and not row.settled_due:
            row.settled_due = row.due
            row.save(update_fields=["settled_due"])
        if row.pk in fee_dates:
            target = row.last_payment if row.settled_due else row.due
            if fee_dates[row.pk] != {target}:
                Transaction.objects.filter(book_id=row.card.book_id, lines__statement=row, component__gt=0).exclude(
                    date=target).update(date=target, version=F("version") + 1)
    CardStatement.objects.filter(card_id__in=card_ids, lines=None).delete()


def _save_lines(entry, lines, user, *, defer=False):
    if not lines or sum(p.amount for p in lines) or any(not p.amount for p in lines):
        raise ValidationError("양쪽에 금액을 입력하고 합계를 맞춰 주세요.")
    if sum(p.amount for p in lines if p.amount > 0) > MAX_WON:
        raise ValidationError("거래 금액이 너무 큽니다.")
    for p in lines:
        if (p.account.book_id != entry.book_id or
                (p.card and p.card.book_id != entry.book_id) or
                (p.statement and p.statement.card_id != p.card_id)):
            raise ValidationError("이 장부에 속한 계정과 카드만 사용할 수 있습니다.")
        for item in (p.account, p.card):
            if (item and p.card and p.card.kind == "credit" and (entry.settlement or entry.component)
                    and item.closed and entry.date > item.closed):
                continue
            if item and not item.usable_on(entry.date):
                raise ValidationError(f"{item.name}의 시작일부터 종료일까지 거래할 수 있습니다.")
    affected = {p.card_id for p in lines if p.statement}
    if entry.pk:
        affected.update(entry.lines.exclude(statement=None).values_list("card_id", flat=True))
        entry.lines.all().delete()
        entry.version += 1
    else:
        entry.author = user
    entry.editor = user
    entry.save()
    for p in lines:
        p.transaction = entry
    Posting.objects.bulk_create(lines)
    if affected and not defer:
        reconcile(affected)
    return entry


def check_version(entry, version):
    if str(entry.version) != str(version):
        raise ValidationError("이미 변경된 거래입니다. 새로고침 후 다시 확인하세요.")


def entry_accounts(book):
    return book.accounts.exclude(kind__in=["credit", "equity"]).filter(
        Q(parent=None) | Q(parent__book=book)).select_related("parent")


def choices_for(book, original=None):
    accounts = {a.pk: a for a in entry_accounts(book)}
    parents = {a.parent_id for a in accounts.values() if a.parent_id}
    cards = book.cards.select_related("liability", "bank")
    options = {}
    for account in accounts.values():
        if account.kind not in CATEGORIES or (account.category_enabled and account.pk not in parents):
            options[f"a{account.pk}"] = account
    for card in cards:
        options[f"c{card.pk}"] = card
    if original:
        for line in original.lines.all():
            if line.account_id in parents or (not line.card_id and line.account_id not in accounts):
                continue
            if line.card_id and line.card.kind == "debit":
                # 체크카드 연결계좌가 바뀐 뒤에도 기존 거래의 출금 계정은 유지한다.
                line.card.bank = line.account
            options[line.key] = line.card or accounts[line.account_id]
    return options


class CategoryChange(ValidationError):
    def __init__(self, source, target, count, token):
        super().__init__("거래 분류 이동을 확인하세요.")
        self.source = source
        self.target = target
        self.count = count
        self.token = token


@transaction.atomic
def change_category(item, user, *, destination=None, deleting=False, confirmation=None):
    source = target = None
    if deleting:
        if item.parent_id and not item.parent.children.exclude(pk=item.pk).exists():
            source, target = item, item.parent
    elif destination:
        source, target = item, destination
    elif item.parent_id and not item.parent.children.exists():
        source, target = item.parent, item

    token = None
    if source:
        parent, child = (target, source) if deleting else (source, target)
        if (parent.book_id != child.book_id or parent.kind != child.kind or parent.kind not in CATEGORIES
                or parent.parent_id or child.parent_id != parent.pk):
            raise ValidationError("같은 장부와 종류에 속한 대분류와 소분류를 선택하세요.")
        entries = item.book.entries.filter(lines__account=source)
        versions = list(entries.order_by("pk").values_list("pk", "version").distinct())
        if versions:
            if target.pk and entries.filter(lines__account=target).exists():
                raise ValidationError("두 분류를 함께 쓴 분할 거래가 있습니다. 해당 거래의 분류를 먼저 정리하세요.")
            before = None
            if item.pk and not deleting:
                before = item.book.accounts.values("parent_id", "name", "active").get(pk=item.pk)
            child.parent = parent
            change = (item.book_id, user.pk, deleting, item.kind, before, parent.pk, parent.name,
                      parent.active, child.pk, child.name, child.active, versions)
            token = signing.Signer(salt="ledger.category").signature(repr(change))
            if confirmation is None:
                raise CategoryChange(before["name"] if destination else source, target, len(versions), token)
    if confirmation is not None and (not token or not constant_time_compare(token, confirmation)):
        raise ValidationError("분류나 거래가 변경되었습니다. 이동할 내용을 다시 확인하세요.")

    if not deleting:
        item.save()
    if token:
        entries.update(version=F("version") + 1, editor=user, updated_at=timezone.now())
        source.lines.filter(transaction__book=item.book).update(account=target)
    if deleting:
        item.delete()


def group_of(item):
    return "card" if isinstance(item, Card) else item.kind


def choice_order(item):
    if item.kind in CATEGORIES and item.parent_id:
        return item.kind, item.parent.position, item.parent_id, item.position, item.pk
    return group_of(item), item.position, item.pk


def choice_data(key, item):
    choice = {"key": key, "name": item.name, "group": group_of(item)}
    if isinstance(item, Card):
        choice["credit"] = item.kind == "credit"
    if item.kind in CATEGORIES:
        choice["root"] = (item.parent or item).name
    else:
        choice.update(started=item.started, closed=item.closed)
        if isinstance(item, Card) and item.kind == "debit":
            choice.update(bank_started=item.bank.started, bank_closed=item.bank.closed)
    return choice


SPENDING = ("card", "cash", "bank", "voucher", "investment")
TRANSFERS = (*ASSETS, *DEBTS)
SIDES = {
    "expense": (("expense",), SPENDING),
    "income": (("cash", "bank", "saving", "voucher", "investment"), ("income",)),
    "transfer": (TRANSFERS, (*TRANSFERS, "card")),
}


class ScheduleChange(ValidationError):
    def __init__(self, reasons, before, after, token):
        super().__init__("청구 일정 변경을 확인하세요.")
        self.reasons = reasons
        self.before = before
        self.after = after
        self.token = token


def _check_schedule(entry, user, before, after, day, terms, sides, confirmation):
    reasons = []
    for card, old_rows in before.items():
        new_rows = after.get(card)
        if not new_rows:
            reasons.append(f"{card.name}의 청구 일정이 삭제됩니다.")
            continue
        if len(old_rows) != len(new_rows):
            reasons.append(f"{card.name} 할부 개월 변경으로 회차별 금액을 다시 계산합니다. 남은 회차의 수동 청구월은 유지됩니다.")
            continue
        if len(old_rows) == 1 or old_rows == new_rows:
            continue
        lines = [p for p in entry.lines.all() if p.card_id == card.pk]
        original = schedule(card, entry.date, sum(r[1] for r in old_rows), len(old_rows),
                            lines[0].annual_rate, sum(r[2] for r in old_rows))
        manual = {p.installment for p in lines if p.manual_fee}
        for index, label in enumerate(("원금", "할인액", "수수료"), 1):
            if any(old[index] != new[index] and (old[index] != auto[index] or (index == 3 and i in manual))
                   for i, (old, auto, new) in enumerate(zip(old_rows, original, new_rows), 1)):
                reasons.append(f"{card.name} 회차별로 정정한 {label} 내역이 변경됩니다.")
    if reasons:
        # 확인한 장부·사용자·거래 버전 및 변경 내역에만 동의를 적용한다.
        change = (entry.book_id, user.pk, entry.pk, entry.version, day, sides, terms, before, after)
        token = signing.Signer(salt="ledger.schedule").signature(repr(change))
        if not constant_time_compare(token, confirmation or ""):
            raise ScheduleChange(reasons, before, after, token)


def adjustments(entry):
    lines = Posting.objects.filter(account__book=entry.book_id).select_related("account")
    return entry.adjustments.filter(book_id=entry.book_id, adjustment_card__book_id=entry.book_id).prefetch_related(
        Prefetch("lines", queryset=lines))


def charge_rows(entry, card_id, *, children=None):
    charges = sorted((p for p in entry.lines.all() if p.card_id == card_id and p.statement_id),
                     key=lambda p: p.installment)
    discounts, fees = {}, {}
    if charges and charges[0].installment:
        if children is None:
            children = adjustments(entry).filter(adjustment_card_id=card_id)
        for child in children:
            if child.adjustment_card_id != card_id:
                continue
            if child.component:
                fees[child.component] = child.amount
            else:
                discounts = {p.installment: p.amount for p in child.lines.all() if p.card_id == card_id}
    return [(p, -p.amount, discounts.get(p.installment, 0), fees.get(p.installment, 0)) for p in charges]


def _fee(entry, card, line, amount, user, existing=None):
    if not amount:
        if existing:
            existing.delete()
        return
    fee = existing or Transaction(book=entry.book, purchase=entry, adjustment_card=card,
                                  component=line.installment,
                                  kind="expense", memo="할부 수수료")
    if existing:
        category = next((p.account for p in existing.lines.all() if p.account.kind == "expense"), None)
        if not category:
            raise ValidationError("기존 할부 수수료의 지출 분류를 확인하세요.")
    else:
        category = entry_accounts(entry.book).filter(
            kind="expense", parent__name="금융", name="수수료").first()
        if not category or not category.category_enabled:
            raise ValidationError("사용 중인 금융 › 수수료 분류가 필요합니다.")
    fee.date = line.statement.due
    _save_lines(fee, [Posting(account=category, amount=amount),
                      Posting(account=card.liability, card=card, statement=line.statement, amount=-amount)],
                user, defer=True)


def _charges(entry, card, category, rows, user):
    existing = {t.component: t for t in adjustments(entry).filter(adjustment_card=card)}
    discounts = []
    for p, (_, _, discount, fee) in zip(entry.lines.filter(card=card).select_related(
            "statement").order_by("installment"), rows, strict=True):
        _fee(entry, card, p, fee, user, existing.pop(p.installment, None))
        if discount:
            discounts.append(Posting(account=p.account, card=card, statement=p.statement,
                                     amount=discount, installment=p.installment, manual_month=p.manual_month))
    if discounts:
        child = existing.pop(0, None) or Transaction(
            book=entry.book, kind="expense", purchase=entry, adjustment_card=card, component=0,
        )
        child.date = entry.date
        child.memo = entry.memo
        _save_lines(child, [Posting(account=category, amount=-sum(p.amount for p in discounts)),
                            *discounts], user, defer=True)
    for obsolete in existing.values():
        obsolete.delete()


def entry_lines(book, kind, sides, options, extra, extra_category, terms, *, unpriced=False):
    if type(extra) is not int or abs(extra) > MAX_WON:
        raise ValidationError("추가 금액을 확인하세요.")
    if unpriced and (any(len(side) != 1 for side in sides) or extra or terms):
        raise ValidationError("분할, 할부, 할인 또는 추가 금액이 있는 거래는 금액을 입력하세요.")
    lines, used = [], set()
    for side, sign, allowed in zip(sides, (1, -1), SIDES[kind]):
        for key, amount in side:
            item = options.get(key)
            if not item or group_of(item) not in allowed:
                raise ValidationError("거래 유형에 맞는 계정과 분류를 선택하세요.")
            if key in used:
                raise ValidationError("같은 계정을 중복 선택할 수 없습니다.")
            card = item if isinstance(item, Card) else None
            if card and (card.bank.kind != "bank" or card.bank.book_id != book.pk):
                raise ValidationError("이 장부에 입출금통장을 연결하세요.")
            account = (card.liability or card.bank) if card else item
            used.add(key)
            if unpriced:
                lines.append(Posting(account=account, card=card))
                continue
            if type(amount) is not int or not 0 < abs(amount) <= MAX_WON:
                raise ValidationError("0원이 아닌 원 단위 정수를 입력하세요.")
            if kind == "transfer" and amount < 0:
                raise ValidationError("이체 원금은 1원 이상 입력하세요.")
            if lines and (amount < 0) != (lines[0].amount < 0):
                raise ValidationError("한 거래의 분할 금액은 부호가 같아야 합니다.")
            lines.append(Posting(account=account, card=card, amount=amount * sign))
    if not unpriced and sum(p.amount for p in lines):
        raise ValidationError("분할한 금액의 합계를 확인하세요.")
    if kind == "transfer" and any(p.card_id for p in lines):
        if len(lines) != 2 or lines[0].account.kind != "voucher":
            raise ValidationError("카드는 선불금 충전에만 사용할 수 있습니다.")
    if unpriced:
        return lines
    if extra:
        category = options.get(extra_category)
        if (kind != "transfer" or len(lines) != 2 or not category or category.kind != "expense"
                or lines[0].amount + extra <= 0):
            raise ValidationError("단일 이체의 지출 분류와 실제 출금액을 확인하세요.")
        lines[1].amount -= extra
        lines.append(Posting(account=category, amount=extra))
    payments = {p.key: p for p in lines if p.card_id}
    for key, values in terms.items():
        payment = payments.get(key)
        if kind != "expense" or not payment or payment.amount >= 0:
            raise ValidationError("할인·할부는 양수 카드 결제에만 적용할 수 있습니다.")
        months, rate, discount = values["months"], values["rate"], values["discount"]
        if type(months) is not int or type(discount) is not int:
            raise ValidationError("할부 개월과 할인액을 확인하세요.")
        if discount and len(sides[0]) != 1:
            raise ValidationError("카드 할인은 지출 분류가 하나일 때만 적용할 수 있습니다.")
        if discount > -payment.amount:
            raise ValidationError(f"{payment.card.name} 할인액은 해당 카드 결제액을 초과할 수 없습니다.")
        if payment.card.kind != "credit" and (months != 1 or rate):
            raise ValidationError("체크카드는 일시불 할인만 가능합니다.")
        try:
            check_installments(-payment.amount, months, rate, discount)
        except ValidationError as error:
            raise ValidationError(f"{payment.card.name} · {error.messages[0]}") from error
    return lines


@transaction.atomic
def record(book, user, kind, date, memo, sides, pk=None, version=None, *,
           extra=0, extra_category=None, months=1, rate=None, discount=0, card_terms=None,
           preview=False, confirmation=None):
    if kind not in SIDES or len(sides) != 2 or not all(sides):
        raise ValidationError("거래 유형과 양쪽 계정을 확인하세요.")
    previous, affected = {}, set()
    linked = False
    before, old_rates = {}, {}
    if pk:
        entry = book.entries.prefetch_related("lines__card", "lines__account", "lines__statement").get(pk=pk)
        check_version(entry, version)
        if not entry.editable:
            raise ValidationError("직접 수정할 수 없는 거래입니다.")
        for p in entry.lines.all():
            if p.statement_id:
                affected.add(p.card_id)
                if p.manual_month:
                    previous.setdefault(p.card_id, {})[max(0, p.installment - 1)] = p.statement.month
        children = list(adjustments(entry))
        linked = bool(children) or any(p.installment for p in entry.lines.all())
        if linked and (kind != "expense" or type(sides[0][0][1]) is not int or sides[0][0][1] < 0):
            raise ValidationError("할부·할인 결제는 환불일에 별도 음수 지출을 작성하세요.")
        for p in entry.lines.all():
            if p.statement_id and p.card not in before:
                old_rates[p.card] = p.annual_rate
                before[p.card] = [(line.statement.month, a, d, f)
                                  for line, a, d, f in charge_rows(entry, p.card_id, children=children)]
    else:
        entry = Transaction(book=book)
    options = choices_for(book, entry if pk else None)
    terms = card_terms or {}
    if type(months) is not int or type(discount) is not int:
        raise ValidationError("할부 개월과 할인액을 확인하세요.")
    if months != 1 or discount or rate:
        if terms or len(sides[1]) != 1:
            raise ValidationError("결제수단별로 할인·할부 조건을 지정하세요.")
        terms = {sides[1][0][0]: dict(months=months, rate=rate, discount=discount)}
    lines = entry_lines(book, kind, sides, options, extra, extra_category, terms)
    purchase = kind == "expense" and lines[0].amount > 0
    after, charges = {}, {}
    manual_fees = set()
    rate_changed = False
    for p in lines:
        card = p.card
        if not card:
            continue
        if not purchase:
            if card.liability_id:
                month = previous.get(card.pk, {}).get(0) or billing_month(card, date)
                after[card] = [(month, -p.amount, 0, 0)]
            continue
        values = terms.get(p.key, {})
        months, rate, discount = values.get("months", 1), values.get("rate"), values.get("discount", 0)
        if card.kind == "debit":
            if discount:
                p.installment = 1
                charges[card] = [(None, -p.amount, discount, 0)]
            continue
        prior = before.get(card, ())
        same_rate = (rate or 0) == (old_rates.get(card) or 0)
        rate_changed = rate_changed or not same_rate
        keep_fees = date == entry.date and same_rate
        if keep_fees and len(prior) == months and sum(r[1] for r in prior) == -p.amount:
            manual_fees.update((card.pk, line.installment) for line in entry.lines.all()
                               if line.card_id == card.pk and line.manual_fee)
        rows = schedule(card, date, -p.amount, months, rate, discount, targets=previous.get(card.pk),
                        previous=prior, keep_fees=keep_fees)
        after[card] = rows
        if months > 1 or discount:
            charges[card] = rows
        if any(m.day != 1 or (card.started and m < card.started.replace(day=1)) for m, *_ in rows):
            raise ValidationError("카드 시작월 이후의 청구월을 입력하세요.")
        if card.statements.filter(month__in={r[0] for r in rows}, settled_due__isnull=False).exists():
            raise ValidationError("이미 완납한 청구월입니다. 먼저 카드 대금 납부를 취소하세요.")

    if preview and not (purchase and after):
        raise ValidationError("양수 신용카드 결제를 선택하세요.")
    if linked and before and (before != after or entry.date != date or rate_changed):
        if entry.lines.filter(statement__lines__transaction__kind__in=("payment", "payout")).exists():
            raise ValidationError("일부 납부 내역을 먼저 취소하세요.")
    if before:
        _check_schedule(entry, user, before, after, date, terms, sides, None if preview else confirmation)
    if preview:
        return after

    entry.kind, entry.date, entry.memo = kind, date, memo
    postings = []
    for p in lines:
        card = p.card
        if card not in after:
            postings.append(p)
            continue
        affected.add(card.pk)
        rows = after[card]
        for i, (target, principal, _, _) in enumerate(rows):
            postings.append(Posting(card=card, account=card.liability, amount=-principal,
                                    installment=i + 1 if card in charges else 0,
                                    annual_rate=terms[p.key]["rate"] if len(rows) > 1 else None,
                                    manual_month=i in previous.get(card.pk, {}),
                                    manual_fee=(card.pk, i + 1) in manual_fees,
                                    statement=statement_for(card, date, target)))
    _save_lines(entry, postings, user, defer=True)
    entry._prefetched_objects_cache = {}
    if linked:
        entry.adjustments.filter(book=book).exclude(adjustment_card__in=list(charges)).delete()
    for card, rows in charges.items():
        _charges(entry, card, lines[0].account, rows, user)
    if affected:
        reconcile(affected)
    return entry


@transaction.atomic
def edit_settled(book, user, pk, version, memo, categories):
    entry = book.entries.prefetch_related("lines__account", "lines__statement").get(pk=pk)
    check_version(entry, version)
    if not entry.is_user_entry or entry.editable:
        raise ValidationError("완납한 카드 거래인지 다시 확인하세요.")
    expenses = {p.pk: p for p in entry.lines.all() if p.account.kind == "expense"}
    if categories.keys() != expenses.keys():
        raise ValidationError("기존 지출 항목의 분류만 변경할 수 있습니다.")
    if len(set(categories.values())) != len(expenses):
        raise ValidationError("같은 지출 분류를 중복 선택할 수 없습니다.")

    # 완납된 분개와 청구 일정을 다시 만들지 않고 분류만 교체한다.
    changed = [p for p in expenses.values() if categories[p.pk] != p.key]
    if changed:
        options = choices_for(book)
        discounts = entry.adjustments.filter(book=book, component=0)
        for line in changed:
            target = options.get(categories[line.pk])
            if not target or target.kind != "expense":
                raise ValidationError("이 장부에서 사용 중인 지출 분류를 선택하세요.")
            for discount in discounts:
                if len(expenses) != 1 or discount.lines.filter(account=line.account).update(account=target) != 1:
                    raise ValidationError("원결제와 연결된 할인 분류를 확인하세요.")
            line.account = target
            line.save(update_fields=["account"])
    if changed or entry.memo != memo:
        book.entries.filter(Q(pk=entry.pk) | Q(purchase=entry, component=0)).update(
            memo=memo, editor=user, version=F("version") + 1, updated_at=timezone.now(),
        )


@transaction.atomic
def eliminate(book, pk, user_version, *, cancel=False):
    entry = book.entries.get(pk=pk)
    check_version(entry, user_version)
    if entry.adjustments.exclude(book=book).exists():
        raise ValidationError("연결 거래의 장부를 확인하세요.")
    if cancel:
        if not entry.settlement:
            raise ValidationError("납부 내역이 아닙니다.")
        if entry.kind == "payment":
            CardStatement.objects.filter(lines__transaction=entry).update(settled_due=None)
    elif not entry.editable:
        raise ValidationError("기초잔액, 납부 및 완납한 거래는 여기서 삭제할 수 없습니다.")
    cards = list(entry.lines.exclude(statement=None).values_list("card_id", flat=True))
    entry.delete()
    if cards:
        reconcile(cards)


@transaction.atomic
def pay(book, user, statement_id, bank, amount, date):
    row = bill_for(book, statement_id)
    memo = f"{row.card.name} {iso_month(row.month)} 대금 납부"
    return _save_payment(book, user, bank, date, [(row, amount)], memo)


@transaction.atomic
def pay_batch(book, user, month, version, date):
    rows = (r for r in bills(book.cards.filter(kind="credit")) if r.month == month)
    for group in issuer_bills(rows):
        for batch in group["batches"]:
            if version and batch.get("version") == version:
                if not batch["min_date"] <= date <= batch["max_date"]:
                    raise ValidationError(f"납부일은 {batch['min_date']} ~ {batch['max_date']} 범위로 입력하세요.")
                amounts = [(r, r.outstanding) for r in batch["unpaid"]]
                memo = f"{group['issuer']} {iso_month(month)} 대금 일괄 납부"
                return _save_payment(book, user, batch["bank"], date, amounts, memo)
    raise ValidationError("납부 대상이나 금액이 변경되었습니다. 최신 청구 내역을 확인하세요.")


def _save_payment(book, user, bank, date, amounts, memo):
    if bank.book_id != book.id or bank.kind != "bank" or not bank.usable_on(date):
        raise ValidationError("납부일에 사용할 수 있는 입출금통장을 선택하세요.")
    lines = []
    for row, amount in amounts:
        if row.settled_due:
            raise ValidationError("이미 납부를 마쳤습니다.")
        if type(amount) is not int or not 0 < amount <= min(MAX_WON, row.outstanding):
            raise ValidationError("납부 금액은 1원 이상, 미납액 이하로 입력하세요.")
        lines.append(Posting(account=row.card.liability, card=row.card, statement=row, amount=amount))
    lines.append(Posting(account=bank, amount=-sum(line.amount for line in lines)))
    entry = Transaction(book=book, kind="payment", date=date, memo=memo)
    return _save_lines(entry, lines, user)


@transaction.atomic
def payout(book, user, statement_id, bank, amount, date):
    row = bill_for(book, statement_id)
    if bank.kind != "bank" or type(amount) is not int or not 0 < amount <= row.refundable:
        raise ValidationError("입금 통장과 돌려받을 수 있는 금액을 확인하세요.")
    memo = f"{row.card.name} {iso_month(row.month)} 초과 환불 입금"
    entry = Transaction(book=book, kind="payout", date=date, memo=memo)
    return _save_lines(entry, [
        Posting(account=row.card.liability, card=row.card, statement=row, amount=-amount),
        Posting(account=bank, amount=amount),
    ], user)


@transaction.atomic
def revise(book, user, pk, card_id, version, rows, *, restore=()):
    lines = Posting.objects.filter(card_id=card_id, card__book=book, account=F("card__liability"),
                                   statement__card_id=card_id).select_related("card", "statement")
    entry = book.entries.prefetch_related(Prefetch("lines", queryset=lines)).get(pk=pk)
    check_version(entry, version)
    old = charge_rows(entry, card_id)
    if (not old or entry.purchase_id or entry.settlement or len(rows) != len(old)
            or any(type(v) is not int or not 0 <= v <= MAX_WON for r in rows for v in r[1:])):
        raise ValidationError("청구 대상과 회차별 금액을 확인하세요.")
    card = old[0][0].card
    if (card.book_id != book.pk or sum(r[1] for r in rows) != sum(abs(r[1]) for r in old)
            or sum(r[2] for r in rows) != sum(r[2] for r in old)):
        raise ValidationError("회차별 원금과 할인 합계를 맞춰 주세요.")
    children = entry.adjustments.filter(book=book, adjustment_card=card)
    discount_entry = children.filter(component=0).first()
    start = billing_month(card, entry.date)
    for index, ((line, principal, discount, fee), (target, amount, reduction, cost)) in enumerate(zip(old, rows)):
        source = line.statement
        # 거래일이 바뀌어 수동 지정월과 기본월이 겹쳐도 명시적으로 복원하기 전에는 고정을 유지한다.
        manual = target != shift_month(start, index)
        if target == source.month and line.manual_month and index not in restore:
            manual = True
        if (source.month, abs(principal), discount, fee, line.manual_month) == (target, amount, reduction, cost, manual):
            continue
        if source.settled_due or source.lines.filter(transaction__kind__in=("payment", "payout")).exists():
            raise ValidationError("정산한 회차를 변경하려면 먼저 납부나 입금을 취소하세요.")
        if target.day != 1 or (card.started and target < card.started.replace(day=1)):
            raise ValidationError("카드 시작월 이후의 청구월을 입력하세요.")
        if not line.installment and (amount != abs(principal) or cost or reduction):
            raise ValidationError("일시불 거래는 청구월만 변경할 수 있습니다.")
        if not amount or (cost and len(old) == 1):
            raise ValidationError("회차 원금과 할부 수수료를 확인하세요.")
        statement = statement_for(card, entry.date, target)
        if statement.lines.filter(transaction__kind__in=("payment", "payout")).exists():
            raise ValidationError("이미 정산 중인 청구월입니다.")
        line.statement = statement
        line.manual_month = manual
        line.manual_fee = line.manual_fee or cost != fee
        line.amount = -amount if principal >= 0 else amount
        line.save(update_fields=["amount", "manual_month", "manual_fee", "statement"])
        if discount_entry:
            if reduction:
                discount_entry.lines.update_or_create(card=card, installment=line.installment, defaults={
                    "amount": reduction, "account": card.liability, "statement": statement,
                    "manual_month": line.manual_month,
                })
            else:
                discount_entry.lines.filter(card=card, installment=line.installment).delete()
        if cost or fee:
            _fee(entry, card, line, cost, user, children.filter(component=line.installment).first())
    entry.version += 1
    entry.editor = user
    entry.save()
    reconcile([card.pk])


@transaction.atomic
def reschedule(card, user):
    pending = card.statements.filter(settled_due=None)
    if pending.filter(lines__transaction__book=card.book, lines__transaction__kind__in=("payment", "payout")).exists():
        raise ValidationError("일부 납부한 달을 정산하거나 납부를 취소한 후 변경하세요.")
    for statement in pending:
        for attr, value in statement_dates(card, statement.month).items():
            setattr(statement, attr, value)
        statement.save()
    lines = card.lines.filter(transaction__book=card.book, account=card.liability, statement__in=pending).exclude(
        transaction__component__gt=0).select_related("transaction", "statement")
    changed = set()
    installments = {}
    for line in list(lines):
        entry = line.transaction
        changed.add(entry.pk)
        if not line.manual_month:
            target = shift_month(billing_month(card, entry.date), max(0, line.installment - 1))
            if line.statement.month != target:
                line.statement = statement_for(card, entry.date, target)
                line.save(update_fields=["statement"])
        if line.installment and not entry.purchase_id:
            installments[entry.pk] = entry

    for entry in installments.values():
        # 완납 회차의 실제 예정일과 원금도 다음 회차의 이용 일수와 남은 원금에 반영한다.
        principal = list(entry.lines.filter(card=card, account=card.liability, statement__card=card)
                         .order_by("installment").select_related("statement"))
        fees = {t.component: t for t in adjustments(entry).filter(adjustment_card=card) if t.component}
        remaining = -sum(p.amount for p in principal)
        since = entry.date
        for line in principal:
            due = line.statement.due
            if not line.statement.settled_due:
                existing = fees.get(line.installment)
                amount = installment_fee(remaining, line.annual_rate, since, due)
                if line.manual_fee:
                    amount = existing.amount if existing else 0
                _fee(entry, card, line, amount, user, existing)
            remaining += line.amount
            since = max(since, due)
    card.book.entries.filter(pk__in=changed).update(version=F("version") + 1, editor=user, updated_at=timezone.now())
    reconcile([card.pk])


def opening_line(account):
    return account.lines.select_related("transaction", "statement").filter(
        transaction__kind="opening", transaction__book_id=account.book_id,
    ).first() if account and account.pk else None


@transaction.atomic
def set_opening(account, user, amount, day, card=None):
    before = opening_line(account)
    signed = -amount if card else amount
    if before and before.amount == signed and before.transaction.date == day:
        return
    if before and before.statement_id and before.statement.settled_due:
        raise ValidationError("완납한 기초잔액은 변경할 수 없습니다.")
    if not signed:
        if before:
            before.transaction.delete()
            if card:
                reconcile([card.pk])
        return
    entry = before.transaction if before else Transaction(book=account.book, kind="opening")
    entry.date = day
    entry.memo = "기초잔액"
    equity = account.book.accounts.get(kind="equity")
    target = before.statement.month if card and before and before.manual_month else None
    if target and target < day.replace(day=1):
        raise ValidationError("초기 미결제액의 수동 청구월이 시작월보다 이릅니다. 먼저 청구월을 변경하세요.")
    return _save_lines(entry, [
        Posting(account=account, amount=signed, card=card, manual_month=bool(target),
                statement=statement_for(card, day, target) if card else None),
        Posting(account=equity, amount=-signed),
    ], user)


def balances(book, day, *, show_hidden=False):
    previous = day.replace(day=1)
    valid = lines_in_book(book)
    accounts = book.accounts.filter(
        Q(started=None) | Q(started__lte=day), kind__in=[*ASSETS, *LIABILITIES]
    ).annotate(
        current=Sum("lines__amount", filter=valid & Q(lines__transaction__date__lte=day), default=0),
        prior=Sum("lines__amount", filter=valid & Q(lines__transaction__date__lt=previous), default=0),
    ).order_by("position", "id")
    by_kind = defaultdict(list)
    hidden = {"assets": 0, "debts": 0}
    for account in accounts:
        if account.liability:
            account.current *= -1
            account.prior *= -1
        account.change = account.current - account.prior
        account.status = account.status_on(day)
        if account.status == "종료" and account.current == 0 and account.change == 0:
            continue
        if not account.show_in_assets:
            hidden["debts" if account.liability else "assets"] += 1
            if not show_hidden:
                continue
        by_kind[account.kind].append(account)

    def groups(kinds):
        return [
            dict(name=name, accounts=items, current=sum(a.current for a in items),
                 change=sum(a.change for a in items))
            for kind, name in kinds.items() if (items := by_kind.get(kind))
        ]

    assets, debts = groups(ASSETS), groups(LIABILITIES)
    total = sum(g["current"] for g in assets)
    debt = sum(g["current"] for g in debts)
    change = sum(g["change"] for g in assets) - sum(g["change"] for g in debts)
    return dict(assets=assets, debts=debts, total=total, debt=debt, net=total - debt,
                change=change, hidden=hidden, show_hidden=show_hidden)
