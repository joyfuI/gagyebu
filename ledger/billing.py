"""카드 청구 일정, 수수료 및 납부액 계산."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import F, Max, Q, Sum

from .models import MAX_WON, CardStatement, business_day, date_limits, month_day


def shift_month(day, step):
    year, month = divmod(day.year * 12 + day.month - 1 + step, 12)
    return day.replace(year=year, month=month + 1, day=1)


def billing_month(card, day):
    cutoff = day.replace(day=1)
    late = day > month_day(cutoff, card.closing_day)
    return shift_month(cutoff, int(late) + int(card.due_day <= card.closing_day))


def statement_dates(card, month):
    cutoff = shift_month(month, -int(card.due_day <= card.closing_day))
    return dict(start=month_day(shift_month(cutoff, -1), card.closing_day) + timedelta(days=1),
                end=month_day(cutoff, card.closing_day), scheduled=month_day(month, card.due_day))


def allocate(usage, paid, payout, available):
    credit = min(available, max(0, usage - paid))
    charge = max(0, usage - credit)
    remaining = available + paid - usage - payout
    return credit, charge, max(0, remaining), max(0, charge - paid)


def bills(cards):
    # 미납액은 원래 청구월에 남기고 초과 환불만 다음 청구월에서 차감한다.
    valid = Q(lines__transaction__book=F("card__book"), lines__card=F("card"),
              lines__account=F("card__liability"))
    payments = Q(lines__transaction__kind="payment")
    payouts = Q(lines__transaction__kind="payout")
    rows = CardStatement.objects.filter(card__in=cards).select_related("card__bank", "card__liability").annotate(
        purchases=-Sum("lines__amount", filter=valid & Q(lines__amount__lt=0) & ~payouts, default=0),
        usage=-Sum("lines__amount", filter=valid & ~payments & ~payouts, default=0),
        payout=-Sum("lines__amount", filter=valid & payouts, default=0),
        last_payment=Max("lines__transaction__date", filter=valid & payments),
        paid=Sum("lines__amount", filter=valid & payments, default=0),
    ).order_by("card__position", "card_id", "month")
    credits = defaultdict(int)
    for row in rows:
        # 이미 낸 금액을 제외한 잔액에만 이월 환불을 적용한다.
        available = credits[row.card_id]
        row.credit, row.charge, row.carried, row.outstanding = allocate(
            row.usage, row.paid, row.payout, available)
        credits[row.card_id] = row.carried
    # 이후 청구에서 이미 소진한 환불은 다시 입금할 수 없다.
    for row in reversed(list(rows)):
        unused = min(credits[row.card_id], row.carried)
        row.refundable = min(unused, max(0, row.paid - row.usage - row.payout))
        credits[row.card_id] = unused - row.refundable
    yield from rows


def bill_for(book, statement_id):
    cards = CardStatement.objects.filter(pk=statement_id, card__book=book).values("card_id")
    for row in bills(cards):
        if row.pk == statement_id:
            return row
    raise CardStatement.DoesNotExist


def bill_totals(rows):
    return dict(charge=sum(r.charge for r in rows), paid=sum(r.paid for r in rows),
                outstanding=sum(r.outstanding for r in rows))


def issuer_bills(rows):
    issuers = defaultdict(list)
    for row in rows:
        issuers[row.card.issuer].append(row)
    groups = []
    for issuer, items in issuers.items():
        schedules = defaultdict(list)
        for row in items:
            schedules[row.month, row.due, row.card.bank].append(row)
        batches = []
        for (month, due, bank), statements in schedules.items():
            unpaid = [r for r in statements if r.outstanding and not r.settled_due]
            batch = dict(due=due, bank=bank, rows=statements, unpaid=unpaid,
                         amount=sum(r.outstanding for r in unpaid))
            if len(unpaid) > 1:
                batch["min_date"], batch["max_date"] = date_limits(due)
                # 합계가 같아도 카드별 납부액이나 출금계좌가 바뀌면 다시 확인한다.
                snapshot = (issuer, month, due, bank.pk, sorted(
                    (r.pk, r.card_id, r.charge, r.paid, r.outstanding) for r in unpaid))
                batch["version"] = sha256(str(snapshot).encode()).hexdigest()
            batches.append(batch)
        groups.append(dict(issuer=issuer, batches=batches, **bill_totals(items)))
    return groups


def check_installments(total, months, rate, discount):
    if not 1 <= months <= min(total, settings.MAX_INSTALLMENTS) or total > MAX_WON or not 0 <= discount <= total:
        raise ValidationError("할부 개월과 할인액을 확인하세요.")
    rate = Decimal(rate or 0)
    if not rate.is_finite() or not 0 <= rate < 1000 or rate.as_tuple().exponent < -4 or (months == 1 and rate):
        raise ValidationError("할부 개월과 연 수수료율을 확인하세요.")
    return rate


def installment_fee(remaining, rate, since, due):
    return int(remaining * (rate or Decimal(0)) * max(0, (due - since).days) / 36500)


def schedule(card, day, total, months, rate, discount, *, targets=None, previous=(), keep_fees=False):
    """회차별로 수동 청구월을 우선하고, 총액이 그대로인 원금·할인은 기존 배분을 유지한다."""
    rate = check_installments(total, months, rate, discount)
    month = billing_month(card, day)
    unit, rest = divmod(total, months)
    targets = targets or {}
    same_principal = len(previous) == months and sum(r[1] for r in previous) == total
    same_discount = len(previous) == months and sum(r[2] for r in previous) == discount
    remaining, since = total, day
    rows = []
    for i in range(months):
        target = targets.get(i, shift_month(month, i))
        due = business_day(month_day(target, card.due_day))
        principal = previous[i][1] if same_principal else unit + (rest if not i else 0)
        reduction = previous[i][2] if same_discount else (0 if i else discount)
        # 같은 달에 여러 회차가 있거나 결제일을 앞당긴 경우 이용 일수를 중복 계산하지 않는다.
        fee = installment_fee(remaining, rate, since, due)
        if keep_fees and same_principal:
            fee = previous[i][3]
        rows.append((target, principal, reduction, fee))
        remaining -= principal
        since = max(since, due)
    return rows
