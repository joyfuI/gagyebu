from calendar import monthrange
from datetime import date, timedelta

import holidays
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone

from .defaults import EXPENSES, INCOMES

MAX_WON = 999_999_999_999_999


class Book(models.Model):
    name = models.CharField("장부명", max_length=80)
    users = models.ManyToManyField(settings.AUTH_USER_MODEL, through="Membership", related_name="books")

    class Meta:
        verbose_name = verbose_name_plural = "장부"

    def __str__(self):
        return self.name

    @transaction.atomic
    def save(self, *args, **kwargs):
        new = self._state.adding
        super().save(*args, **kwargs)
        if new:
            self.accounts.create(kind="equity", name="기초자본")
            for kind, groups in (("expense", EXPENSES), ("income", INCOMES)):
                roots = Account.objects.bulk_create([
                    Account(book=self, kind=kind, name=name, position=i)
                    for i, name in enumerate(groups)
                ])
                Account.objects.bulk_create([
                    Account(book=self, kind=kind, parent=root, name=name, position=i)
                    for root in roots
                    for i, name in enumerate(groups[root.name].split())
                ])


class Membership(models.Model):
    book = models.ForeignKey(Book, models.CASCADE, related_name="members", verbose_name="장부")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE, verbose_name="사용자")
    role = models.CharField("권한", max_length=10, choices=[("editor", "편집자"), ("viewer", "조회자")])
    last_opened = models.DateTimeField(editable=False, null=True)

    class Meta:
        verbose_name = verbose_name_plural = "참여자"
        unique_together = ("book", "user")

    def __str__(self):
        return str(self.user)

    @transaction.atomic
    def save(self, *args, **kwargs):
        if not self._state.adding:
            # 관리자에서 같은 참여 행의 사용자를 교체해도 과거 승인을 넘기지 않는다.
            if not Membership.objects.filter(pk=self.pk, user_id=self.user_id, book_id=self.book_id).exists():
                self.mcpbookaccess_set.all().delete()
            elif self.role != "editor":
                self.mcpbookaccess_set.update(can_write=False)
        super().save(*args, **kwargs)


class McpConnection(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE)
    application = models.ForeignKey("oauth2_provider.Application", models.CASCADE)
    resource = models.URLField()
    default_book = models.ForeignKey(Book, models.SET_NULL, null=True)
    created = models.DateTimeField(auto_now_add=True)
    # 한 번 승인할 때마다 새 연결을 만들고 코드 교환 후에는 토큰 묶음으로 찾는다.
    grant = models.OneToOneField("oauth2_provider.Grant", models.SET_NULL, null=True)
    family = models.UUIDField(unique=True, null=True)

    def permissions(self):
        return self.access.filter(membership__user_id=self.user_id).select_related("membership__book")


class McpBookAccess(models.Model):
    connection = models.ForeignKey(McpConnection, models.CASCADE, related_name="access")
    membership = models.ForeignKey(Membership, models.CASCADE)
    can_write = models.BooleanField(default=False)

    class Meta:
        unique_together = ("connection", "membership")

    @property
    def writable(self):
        return self.can_write and self.membership.role == "editor"


class McpEntryRequest(models.Model):
    connection = models.ForeignKey(McpConnection, models.CASCADE, related_name="requests")
    request_id = models.CharField(max_length=100)
    book = models.ForeignKey(Book, models.CASCADE)
    fingerprint = models.CharField(max_length=64)
    result = models.JSONField()

    class Meta:
        unique_together = ("connection", "request_id")


ASSETS = {
    "cash": "현금", "bank": "입출금통장", "saving": "저축",
    "voucher": "선불금", "receivable": "대여금", "investment": "투자",
}
DEBTS = {"loan": "대출"}
ACCOUNT_KINDS = {**ASSETS, **DEBTS}
LIABILITIES = {**DEBTS, "credit": "카드부채"}
CATEGORIES = {"expense": "지출", "income": "수입"}


class AccountPeriod(models.Model):
    started = models.DateField("시작일", null=True, blank=True)
    closed = models.DateField("종료일", null=True, blank=True)

    class Meta:
        abstract = True

    def usable_on(self, day):
        return (not self.started or self.started <= day) and (not self.closed or day <= self.closed)

    def status_on(self, day):
        if self.started and day < self.started:
            return "시작 예정"
        if self.closed and day > self.closed:
            return "종료"
        return "사용 중"


class Account(AccountPeriod):
    book = models.ForeignKey(Book, models.PROTECT, related_name="accounts")
    kind = models.CharField("종류", max_length=12, choices={
        **ASSETS, **LIABILITIES, **CATEGORIES, "equity": "자본"
    })
    name = models.CharField("이름", max_length=60)
    parent = models.ForeignKey("self", models.PROTECT, null=True, blank=True,
                               related_name="children", verbose_name="대분류")
    position = models.PositiveIntegerField("정렬 순서", default=0)
    memo = models.TextField("메모", blank=True)
    show_in_assets = models.BooleanField("자산 현황에 표시", default=True)
    # 수입·지출 분류에만 사용한다.
    active = models.BooleanField("사용 중", default=True)

    class Meta:
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(fields=["book", "kind", "name"],
                                    condition=models.Q(parent=None), name="root_name"),
            models.UniqueConstraint(fields=["parent", "name"], name="child_name"),
        ]

    @property
    def liability(self):
        return self.kind in LIABILITIES

    @property
    def category_enabled(self):
        return self.active and (not self.parent_id or self.parent.active)

    def __str__(self):
        return f"{self.parent.name} › {self.name}" if self.parent_id else self.name


DAY = [MinValueValidator(1), MaxValueValidator(31)]


class Card(AccountPeriod):
    book = models.ForeignKey(Book, models.PROTECT, related_name="cards")
    kind = models.CharField("종류", max_length=6, choices=[("credit", "신용카드"), ("debit", "체크카드")])
    name = models.CharField("카드명", max_length=60)
    position = models.PositiveIntegerField("정렬 순서", default=0)
    issuer = models.CharField("카드사", max_length=60)
    bank = models.ForeignKey(Account, models.PROTECT, related_name="linked_cards", verbose_name="연결계좌")
    liability = models.OneToOneField(Account, models.PROTECT, null=True, related_name="credit_card")
    closing_day = models.PositiveSmallIntegerField("마감일", validators=DAY, null=True, blank=True)
    due_day = models.PositiveSmallIntegerField("결제일", validators=DAY, null=True, blank=True)
    memo = models.TextField("메모", blank=True)

    class Meta:
        ordering = ["position", "id"]
        unique_together = ("book", "name")

    @property
    def show_in_assets(self):
        return (self.liability or self.bank).show_in_assets

    def __str__(self):
        return self.name


def date_limits(*extra):
    days = [date(2020, 1, 1), date(timezone.localdate().year + 3, 12, 31)]
    days.extend(day for day in extra if day)
    return min(days), max(days)


def month_day(month, day):
    return month.replace(day=min(day, monthrange(month.year, month.month)[1]))


kr = holidays.KR(categories=("public", "bank"))


def business_day(day):
    while not kr.is_working_day(day):
        day += timedelta(days=1)
    return day


class CardStatement(models.Model):
    card = models.ForeignKey(Card, models.CASCADE, related_name="statements")
    month = models.DateField()
    start = models.DateField()
    end = models.DateField()
    scheduled = models.DateField()
    # 완납 당시의 예정일만 고정한다. 미납분은 최신 휴일 규칙으로 표시한다.
    settled_due = models.DateField(null=True)

    class Meta:
        unique_together = ("card", "month")
        ordering = ["month"]

    @property
    def due(self):
        return self.settled_due or business_day(self.scheduled)


ENTRY_KINDS = {"expense": "지출", "income": "수입", "transfer": "이체"}
KINDS = {**ENTRY_KINDS, "payment": "카드 납부", "payout": "초과 환불 입금", "opening": "기초잔액"}


class Transaction(models.Model):
    book = models.ForeignKey(Book, models.PROTECT, related_name="entries")
    date = models.DateField("거래일", default=timezone.localdate)
    kind = models.CharField("거래 유형", max_length=10, choices=KINDS)
    memo = models.TextField("메모", blank=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name="+")
    editor = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    version = models.PositiveIntegerField(default=1)
    adjustment_card = models.ForeignKey(Card, models.PROTECT, null=True, related_name="+")
    purchase = models.ForeignKey("self", models.CASCADE, null=True, related_name="adjustments")
    # 원거래에 딸린 할인은 0, 수수료는 해당 회차 번호다.
    component = models.PositiveSmallIntegerField(null=True)

    @property
    def settlement(self):
        return self.kind in ("payment", "payout")

    @property
    def extra(self):
        if self.kind == "transfer":
            return next((p for p in self.lines.all() if p.account.kind == "expense"), None)

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [models.Index(fields=["book", "date"])]
        constraints = [models.UniqueConstraint(fields=["purchase", "adjustment_card", "component"],
                                               name="purchase_card_component")]

    @property
    def amount(self):
        return sum(p.amount for p in self.sides[0])

    @property
    def is_user_entry(self):
        return not self.purchase_id and self.kind in ENTRY_KINDS

    @property
    def editable(self):
        return self.is_user_entry and not any(
            p.statement_id and p.statement.settled_due for p in self.lines.all()
        )

    @property
    def sides(self):
        left, right = [], []
        for p in self.lines.all():
            if self.kind == "transfer" and p.account.kind == "expense":
                continue
            if self.kind == "expense":
                on_left = p.account.kind == "expense"
            elif self.kind == "income":
                on_left = p.account.kind != "income"
            else:
                on_left = p.amount > 0
            (left if on_left else right).append(p)
        return left, right


def lines_in_book(book):
    return models.Q(lines__transaction__book=book) & (
        models.Q(lines__transaction__purchase=None) | models.Q(lines__transaction__purchase__book=book)
    )


class Posting(models.Model):
    transaction = models.ForeignKey(Transaction, models.CASCADE, related_name="lines")
    account = models.ForeignKey(Account, models.PROTECT, related_name="lines")
    amount = models.BigIntegerField()
    card = models.ForeignKey(Card, models.PROTECT, null=True, related_name="lines")
    statement = models.ForeignKey(CardStatement, models.PROTECT, null=True, related_name="lines")
    installment = models.PositiveSmallIntegerField(default=0)
    manual_month = models.BooleanField(default=False)
    manual_fee = models.BooleanField(default=False)
    annual_rate = models.DecimalField(max_digits=7, decimal_places=4, null=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=~models.Q(amount=0), name="nonzero_amount")]

    @property
    def key(self):
        return f"c{self.card_id}" if self.card_id else f"a{self.account_id}"

    @property
    def label(self):
        return str(self.card or self.account)


WEEKDAYS = "월화수목금토일"
REPEATS = {"": "반복 없음", "weekly": "매주", "monthly": "매월", "yearly": "매년"}
HOLIDAYS = {"same": "당일", "previous": "전 영업일", "next": "다음 영업일"}


class TransactionTemplate(models.Model):
    book = models.ForeignKey(Book, models.CASCADE, related_name="templates")
    title = models.CharField(max_length=100)
    position = models.PositiveIntegerField("정렬 순서", default=0)
    kind = models.CharField(max_length=10, choices=ENTRY_KINDS)
    amount = models.BigIntegerField(null=True)
    memo = models.TextField(blank=True)
    extra = models.BigIntegerField(null=True)
    extra_category = models.ForeignKey(Account, models.SET_NULL, null=True, related_name="+")
    repeat = models.CharField(max_length=7, blank=True, choices=REPEATS)
    weekday = models.PositiveSmallIntegerField(null=True)
    month = models.PositiveSmallIntegerField(null=True)
    day = models.PositiveSmallIntegerField(null=True)
    holiday = models.CharField(max_length=8, choices=HOLIDAYS, default="same")

    class Meta:
        ordering = ["position", "id"]

    @property
    def timing(self):
        if not self.repeat:
            return REPEATS[""]
        if self.repeat == "weekly":
            when = f"{WEEKDAYS[self.weekday]}요일"
        elif self.repeat == "monthly":
            when = f"{self.day}일"
        else:
            when = f"{self.month}월 {self.day}일"
        return f"{REPEATS[self.repeat]} {when} · 휴일 {HOLIDAYS[self.holiday]}"


class TemplateLine(models.Model):
    template = models.ForeignKey(TransactionTemplate, models.CASCADE, related_name="lines")
    side = models.PositiveSmallIntegerField()
    account = models.ForeignKey(Account, models.SET_NULL, null=True, related_name="+")
    card = models.ForeignKey(Card, models.SET_NULL, null=True, related_name="+")
    amount = models.PositiveBigIntegerField(null=True)
    discount = models.BigIntegerField(null=True)
    months = models.PositiveSmallIntegerField(null=True)
    rate = models.DecimalField(max_digits=7, decimal_places=4, null=True)

    class Meta:
        ordering = ["id"]
