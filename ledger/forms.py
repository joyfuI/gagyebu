import re
from calendar import monthrange

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Sum
from django.utils import timezone

from .defaults import CARD_ISSUERS
from .models import (
    ACCOUNT_KINDS, ASSETS, CATEGORIES, DEBTS, HOLIDAYS, KINDS, MAX_WON, REPEATS, WEEKDAYS, Account, Card, TemplateLine,
    date_limits,
)
from .services import (
    SIDES, change_category, choice_data, choice_order, choices_for, entry_lines, opening_line,
    record, reschedule, set_opening,
)


class Day(forms.DateField):
    widget = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
    limits = None
    exceptions = ()

    def set_limits(self, limits, *keep):
        self.limits = limits
        low, high = limits
        self.exceptions = [day for day in keep if day and not low <= day <= high]
        display = self.widget.format_value
        attrs = self.widget.attrs
        bounds = (*limits, *self.exceptions)
        attrs.update(min=display(min(bounds)), max=display(max(bounds)))
        if self.exceptions:
            # HTML의 min/max 사이에 있는 날짜도 기존 값과 기본 범위를 구분한다.
            attrs["data-range-start"] = display(low)
            attrs["data-range-end"] = display(high)
            attrs["data-keep"] = " ".join(map(display, self.exceptions))

    def validate(self, value):
        super().validate(value)
        low, high = self.limits or date_limits()
        if value and not low <= value <= high and value not in self.exceptions:
            display = self.widget.format_value
            raise ValidationError(f"{display(low)} ~ {display(high)} 범위로 입력하세요.")


class WonInput(forms.TextInput):
    def format_value(self, value):
        # 수정 화면의 초기값과 검증 오류로 다시 표시하는 입력값을 모두 처리한다.
        if isinstance(value, int):
            return f"{value:,}"
        if isinstance(value, str):
            value = value.strip()
            if len(value) <= len(str(-MAX_WON)) and re.fullmatch(r"-?[0-9]+", value):
                return f"{int(value):,}"
        return super().format_value(value)


class Won(forms.IntegerField):
    default_error_messages = {"max_value": f"금액은 {MAX_WON:,}원 이하여야 합니다."}

    def __init__(self, *, min_value=0, **kwargs):
        # 모바일 숫자 키보드에는 음수 기호가 없을 수 있다.
        widget = WonInput(attrs={"inputmode": "text" if min_value < 0 else "numeric",
                                 "data-won": "", "data-min": min_value, "data-max": MAX_WON,
                                 "placeholder": "0" if min_value > 0 else ""})
        super().__init__(min_value=min_value, max_value=MAX_WON, widget=widget, **kwargs)
        self.error_messages["min_value"] = f"금액은 {min_value:,}원 이상이어야 합니다."

    def to_python(self, value):
        if isinstance(value, str):
            value = value.strip()
            digits = value.removeprefix("-")
            if value and not re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+", digits):
                raise ValidationError("원 단위 정수를 입력하고 쉼표는 세 자리마다 넣어 주세요.")
            if self.min_value >= 0 and value.startswith("-"):
                raise ValidationError(self.error_messages["min_value"], code="min_value")
            value = value.replace(",", "")
        return super().to_python(value)


def expense_groups(ordered):
    groups = {}
    for key, account in ordered:
        if account.kind == "expense":
            groups.setdefault((account.parent or account).name, []).append((key, account.name))
    return groups


class MemoForm(forms.Form):
    memo = forms.CharField(label="메모", required=False, max_length=3000,
                           widget=forms.Textarea(attrs={"rows": 2, "placeholder": "거래 내용을 적어 두세요 (선택)"}))


class SettledEntryForm(MemoForm):
    def __init__(self, entry, data=None):
        super().__init__(data, initial={"memo": entry.memo})
        self.categories = {}
        self.category_paths = {}
        lines = [p for p in entry.lines.all() if p.account.kind == "expense"]
        if not lines:
            return
        options = choices_for(entry.book)
        groups = expense_groups(sorted(options.items(), key=lambda pair: choice_order(pair[1])))
        self.category_paths = {key: str(a) for key, a in options.items() if a.kind == "expense" and a.parent_id}
        for line in lines:
            name = f"category_{line.pk}"
            choices = [("", "분류 선택"), *groups.items()]
            if line.key not in options:
                choices.insert(1, (line.key, f"{line.account} (기존 분류 유지)"))
            label = "추가 지출 분류" if entry.kind == "transfer" else "지출 분류"
            if len(lines) > 1 or entry.kind == "transfer":
                label += f" · {line.amount:,}원"
            self.fields[name] = forms.ChoiceField(label=label, choices=choices, initial=line.key)
            self.categories[line.pk] = self[name]

    def clean(self):
        data = super().clean()
        allowed = {*self.fields, "version", "csrfmiddlewaretoken"}
        if set(self.data) - allowed or any(len(self.data.getlist(key)) != 1 for key in self.fields):
            raise ValidationError("완납한 거래는 기존 지출 분류와 메모만 수정할 수 있습니다.")
        if not self.errors:
            data["categories"] = {pk: data[field.name] for pk, field in self.categories.items()}
        return data


class EntryForm(MemoForm):
    card_fields = ("months", "rate", "discount")
    kind = forms.ChoiceField(label="거래 유형", choices=[(k, KINDS[k]) for k in SIDES],
                             widget=forms.RadioSelect, initial="expense")
    date = Day(label="거래일", initial=timezone.localdate)
    amount = Won(label="금액", min_value=-MAX_WON)
    extra = Won(label="수수료·이자(+) 또는 할인(−)", min_value=-MAX_WON, required=False)
    extra_category = forms.ChoiceField(label="추가 지출 분류", required=False)
    discount = Won(label="카드 할인액", required=False)
    months = forms.IntegerField(label="할부 개월", min_value=1, max_value=settings.MAX_INSTALLMENTS, required=False,
                                widget=forms.NumberInput(attrs={"placeholder": "1 (일시불)"}))
    rate = forms.DecimalField(label="연 수수료율 (%)", max_digits=7, decimal_places=4, min_value=0,
                              required=False, widget=forms.NumberInput(attrs={"placeholder": "0 (무이자)"}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "date" in self.fields:
            self.fields["date"].set_limits(date_limits(), self.initial.get("date"))

    def card_values(self):
        if not self.is_bound:
            return self.initial.get("card_terms", {})
        values = {}
        for field in self.data:
            name, sep, key = field.partition("_")
            if sep and name in self.card_fields:
                values.setdefault(key, {})[name] = self.data[field]
        right = self.data.getlist("right")
        if len(right) == 1 and not values:
            values[right[0]] = {name: self.data.get(name) for name in self.card_fields}
        return values

    def clean_card_terms(self):
        right = self.data.getlist("right")
        values = self.card_values()
        if any(len(self.data.getlist(name)) > 1 for name in self.card_fields):
            raise ValidationError("할인·할부 조건이 중복되었습니다.")
        if any(self.data.get(name) for name in self.card_fields):
            if len(right) != 1 or any(f"{name}_{right[0]}" in self.data for name in self.card_fields):
                raise ValidationError("결제수단별로 할인·할부 조건을 지정하세요.")
        terms = {}
        for key, raw in values.items():
            if key not in right or any(len(self.data.getlist(f"{name}_{key}")) > 1 for name in raw):
                raise ValidationError("카드 조건과 결제수단을 확인하세요.")
            if not any(raw.values()):
                continue
            if not key.startswith("c"):
                raise ValidationError("카드 결제에만 할인·할부 조건을 지정하세요.")
            try:
                data = {name: self.fields[name].clean(raw.get(name)) for name in self.card_fields}
            except ValidationError as error:
                self.card_error = True
                card = getattr(self, "card_names", {}).get(key, "카드")
                raise ValidationError(f"{card} · {error.messages[0]}") from error
            months, rate, discount = data["months"] or 1, data["rate"], data["discount"] or 0
            if months > 1 or rate or discount:
                terms[key] = dict(months=months, rate=rate, discount=discount)
        return terms

    def rows(self):
        return [list(zip(self.data.getlist(side), self.data.getlist(side + "_amount")))
                for side in ("left", "right")]

    def record(self, book, user, pk, version, **kwargs):
        data = self.cleaned_data
        return record(
            book, user, data["kind"], data["date"], data["memo"], data["sides"], pk, version,
            extra=data["extra"] or 0, extra_category=data["extra_category"],
            card_terms=data["card_terms"], **kwargs,
        )

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        cleaned["card_terms"] = self.clean_card_terms()
        if cleaned["amount"] is None:
            keys = [self.data.getlist(side) for side in ("left", "right")]
            if any(len(side) != 1 for side in keys) or any(
                value for side in ("left_amount", "right_amount") for value in self.data.getlist(side)
            ):
                raise ValidationError("분할 거래는 금액을 입력하세요.")
            cleaned["sides"] = [[(side[0], None)] for side in keys]
            return cleaned
        if cleaned["amount"] == 0:
            self.add_error("amount", "0원은 기록할 수 없습니다.")
            return cleaned
        if cleaned["amount"] < 0 and cleaned["kind"] == "transfer":
            self.add_error("amount", "이체 원금은 1원 이상 입력하세요.")
            return cleaned
        sign = -1 if cleaned["amount"] < 0 else 1
        sides = []
        price = Won(min_value=1)
        for side, rows in zip(("left", "right"), self.rows()):
            if not rows or len(rows) != len(self.data.getlist(side)) or len(rows) != len(self.data.getlist(side + "_amount")):
                raise ValidationError("계정별 금액을 입력하세요.")
            parts = [(key, sign * price.clean(amount)) for key, amount in rows]
            if sum(value for _, value in parts) != cleaned["amount"]:
                raise ValidationError("분할한 금액의 합계를 거래 금액에 맞춰 주세요.")
            sides.append(parts)
        cleaned["sides"] = sides
        return cleaned


class TemplateForm(EntryForm):
    date = None
    title = forms.CharField(label="템플릿 이름", max_length=100)
    amount = Won(label="금액", min_value=-MAX_WON, required=False)
    repeat = forms.ChoiceField(label="반복", choices=REPEATS, required=False)
    weekday = forms.TypedChoiceField(label="요일", choices=[("", "요일 선택"), *enumerate(WEEKDAYS)],
                                     coerce=int, empty_value=None, required=False)
    month = forms.IntegerField(label="월", min_value=1, max_value=12, required=False)
    day = forms.IntegerField(label="일", min_value=1, max_value=31, required=False)
    holiday = forms.ChoiceField(label="휴일 처리", choices=HOLIDAYS, initial="same", required=False)

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        repeat = data["repeat"]
        for name, needed in (("weekday", repeat == "weekly"), ("month", repeat == "yearly"),
                             ("day", repeat in ("monthly", "yearly")), ("holiday", bool(repeat))):
            if not needed:
                data[name] = "same" if name == "holiday" else None
            elif data[name] in ("", None):
                self.add_error(name, "필수 항목입니다.")
        if repeat == "yearly" and data.get("month") and data.get("day"):
            if data["day"] > monthrange(2000, data["month"])[1]:
                self.add_error("day", "해당 월에 없는 날짜입니다.")
        return data

    def persist(self, item, options):
        data = self.cleaned_data
        entry_lines(item.book, data["kind"], data["sides"], options, data["extra"] or 0,
                    data["extra_category"], data["card_terms"], unpriced=data["amount"] is None)
        for name in self.fields:
            if name != "extra_category" and name not in self.card_fields:
                setattr(item, name, data[name])
        item.extra_category = options.get(data["extra_category"]) if item.extra else None
        item.save()
        item.lines.all().delete()
        lines = []
        for index, side in enumerate(data["sides"]):
            for key, value in side:
                target = options[key]
                line = TemplateLine(template=item, side=index, amount=abs(value) if len(side) > 1 else None,
                                    **data["card_terms"].get(key, {}))
                if isinstance(target, Card):
                    line.card = target
                else:
                    line.account = target
                lines.append(line)
        TemplateLine.objects.bulk_create(lines)


def card_reference_day(today, started, closed):
    # 연결 통장의 변경을 허용하되, 과거 카드와 시작 예정 카드는 사용 기간 안에서 확인한다.
    day = max(today, started or today)
    return min(day, closed) if closed else day


def set_bank_choices(form, book, *, linking=False):
    def day(field):
        try:
            return form.fields[field].clean(form[field].value())
        except ValidationError:
            return None  # 날짜 오류는 해당 필드에서 표시한다.

    today = timezone.localdate()
    if linking:
        started, closed = day("started"), day("closed")
        reference = card_reference_day(today, started, closed)
    else:
        reference = day("date") or today
    banks = book.accounts.filter(kind="bank")
    # 날짜를 바꿔도 새로고침 없이 통장 목록을 갱신한다.
    form.bank_options = {"today": today, "banks": [choice_data(b.pk, b) for b in banks]}
    if linking:
        form.bank_options["visible_banks"] = [str(b.pk) for b in banks if b.show_in_assets]
    valid = [b.pk for b in banks if b.usable_on(reference) and (
        not linking or not b.closed or (closed and closed <= b.closed)
    )]
    form.fields["bank"].queryset = banks.filter(pk__in=valid)


class ScheduleForm(forms.Form):
    month = Day(label="청구월", input_formats=["%Y-%m"], widget=forms.DateInput(
        format="%Y-%m", attrs={"type": "month"}))
    amount = Won(label="원금", min_value=1)
    discount = Won(label="할인")
    fee = Won(label="수수료")

    def __init__(self, *args, default_month, limits=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.default = default_month
        self.fields["month"].set_limits(limits or date_limits(), self.initial["month"], default_month)


class PaymentForm(forms.Form):
    bank = forms.ModelChoiceField(label="출금 계정", queryset=Account.objects.none())
    date = Day(label="실제 납부일")
    amount = Won(label="납부 금액", min_value=1)

    def __init__(self, book, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["date"].set_limits(date_limits(self.initial.get("date")))
        set_bank_choices(self, book)


class FilterForm(forms.Form):
    period = forms.ChoiceField(label="조회 기간", widget=forms.RadioSelect, choices=[
        ("range", "기간 지정"), ("until", "기준일까지"), ("all", "전체 기간"),
    ])
    start = Day(label="시작일")
    end = Day(label="종료일")
    kind = forms.ChoiceField(label="유형", choices=[("", "전체 유형"), *KINDS.items()], required=False)
    category = forms.ModelChoiceField(label="분류", queryset=Account.objects.none(), required=False, empty_label="전체 분류")
    account = forms.ModelChoiceField(label="자산 계정", queryset=Account.objects.none(), required=False, empty_label="전체 자산 계정")
    issuer = forms.ChoiceField(label="카드사", required=False)
    card = forms.ModelChoiceField(label="카드", queryset=Card.objects.none(), required=False, empty_label="전체 카드")
    minimum = Won(label="최소 금액", required=False, min_value=-MAX_WON)
    maximum = Won(label="최대 금액", required=False, min_value=-MAX_WON)
    memo = forms.CharField(label="메모 검색", required=False, max_length=200)

    def __init__(self, book, *args, limits, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("start", "end"):
            self.fields[name].set_limits(limits)
        period = self.data.get("period")
        self.fields["start"].disabled = period != "range"
        self.fields["end"].disabled = period == "all"
        if period == "until":
            self.fields["end"].label = "기준일"

        self.fields["account"].queryset = book.accounts.filter(kind__in=ACCOUNT_KINDS)
        self.fields["card"].queryset = book.cards.all()

        category = self.fields["category"]
        category.queryset = book.accounts.filter(
            Q(parent=None) | Q(parent__book=book), kind__in=CATEGORIES,
        ).select_related("parent")
        parents = {item.parent_id for item in category.queryset if item.parent_id}
        self.direct_category = None
        self.category_paths = {item.pk: str(item) for item in category.queryset if item.parent_id}
        groups = {}
        for item in sorted(category.queryset, key=choice_order):
            heading = f"{CATEGORIES[item.kind]} · {(item.parent or item).name}"
            label = f"{item.name} 전체" if item.pk in parents else item.name
            if item.pk in parents and self.data.get("direct") == self.data.get("category") == str(item.pk):
                self.direct_category = item
            groups.setdefault(heading, []).append((item.pk, label))
        category.choices = [("", category.empty_label), *groups.items()]

        issuers = book.cards.order_by("issuer").values_list("issuer", flat=True).distinct()
        self.fields["issuer"].choices = [("", "전체 카드사"), *((name, name) for name in issuers)]

    def set_period_choices(self, entries, start, end, today):
        if end:
            overlap = Q(started=None) | Q(started__lte=end)
            if start:
                overlap &= Q(closed=None) | Q(closed__gte=start)
            for name in ("account", "card"):
                field = self.fields[name]
                # 종료 후 카드 납부 등 사용 기간 밖에 기록된 거래도 검색할 수 있어야 한다.
                used = entries.filter(**{f"lines__{name}": OuterRef("pk")})
                visible = overlap | Exists(used)
                if selected := self.cleaned_data.get(name):
                    visible |= Q(pk=selected.pk)
                field.queryset = field.queryset.filter(visible)

        def closed(item):
            return item.status_on(today) == "종료"

        def option(item):
            return item.pk, f"{item.name} (종료)" if closed(item) else item.name

        account = self.fields["account"]
        by_kind = {kind: [] for kind in ACCOUNT_KINDS}
        for item in sorted(account.queryset, key=closed):
            by_kind[item.kind].append(option(item))
        account.choices = [("", account.empty_label), *((ACCOUNT_KINDS[k], rows) for k, rows in by_kind.items() if rows)]

        card = self.fields["card"]
        cards = sorted(card.queryset, key=closed)
        card.choices = [("", card.empty_label), *(option(item) for item in cards)]
        issuer = self.fields["issuer"]
        visible_issuers = {item.issuer for item in cards}
        visible_issuers.update(("", self.cleaned_data.get("issuer")))
        issuer.choices = [choice for choice in issuer.choices if choice[0] in visible_issuers]

    def clean(self):
        data = super().clean()
        if not self.errors and data["period"] == "range" and data["start"] > data["end"]:
            raise ValidationError("시작일과 종료일을 확인하세요.")
        if data.get("minimum") is not None and data.get("maximum") is not None and data["minimum"] > data["maximum"]:
            raise ValidationError("최소 금액은 최대 금액을 넘을 수 없습니다.")
        return data


class BookForm(forms.ModelForm):
    def __init__(self, book, *args, **kwargs):
        super().__init__(*args, label_suffix="", **kwargs)
        self.instance.book = book
        # 종류는 빈 선택지가 없어 Django가 select의 required 속성을 생략한다.
        self.fields["kind"].widget.attrs["aria-required"] = "true"

    def clean(self):
        data = super().clean()
        if "name" in data:
            others = type(self.instance).objects.filter(book=self.instance.book, name=data["name"])
            if isinstance(self.instance, Account):
                others = others.filter(kind=data.get("kind"), parent=data.get("parent"))
            if others.exclude(pk=self.instance.pk).exists():
                self.add_error("name", "이미 사용 중인 이름입니다.")
        return data


class PeriodForm(BookForm):
    started = Day(label="시작일", initial=timezone.localdate)
    closed = Day(label="종료일", required=False, help_text="마지막으로 거래할 수 있는 날입니다. 비우면 다시 사용할 수 있습니다.")
    show_in_assets = Account._meta.get_field("show_in_assets").formfield(
        help_text="체크를 해제하면 자산 현황 목록에서 제외됩니다. 거래 기록에는 영향을 주지 않습니다.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        limits = date_limits()
        for name in ("started", "closed"):
            self.fields[name].set_limits(limits, self.initial.get(name))

    def clean(self):
        data = super().clean()
        started, closed = data.get("started"), data.get("closed")
        if started and closed and closed < started:
            self.add_error("closed", "종료일은 시작일보다 빠를 수 없습니다.")
            return data
        if self.instance.pk:
            lines = self.instance.lines.exclude(transaction__kind="opening")
            if started and lines.filter(transaction__date__lt=started).exists():
                self.add_error("started", "시작일은 첫 거래일보다 늦을 수 없습니다.")
            if isinstance(self.instance, Card) and self.instance.kind == "credit":
                lines = lines.exclude(transaction__kind__in=("payment", "payout")).exclude(transaction__component__gt=0)
            if closed and lines.filter(transaction__date__gt=closed).exists():
                self.add_error("closed", "마지막 거래일보다 이른 날짜로 종료할 수 없습니다.")
        return data

    def check_closing_balance(self, account):
        if not self.cleaned_data.get("closed"):
            return
        # 같은 요청에서 기초잔액을 정정한 경우 새 금액을 반영한다.
        balance = self.cleaned_data.get("initial_amount") or 0
        if account and account.pk:
            balance += account.lines.exclude(transaction__kind="opening").aggregate(
                total=Sum("amount", default=0))["total"]
        if balance:
            self.add_error("closed", "잔액이 0원이어야 종료할 수 있습니다.")


class AccountForm(PeriodForm):
    initial_amount = Won(label="초기 잔액", min_value=-MAX_WON, initial=0,
                         help_text="빌린 금액은 음수로 입력하세요.")

    class Meta:
        model = Account
        fields = ["kind", "name", "started", "closed", "initial_amount", "memo", "show_in_assets"]
        widgets = {"memo": forms.Textarea(attrs={"rows": 2})}
        help_texts = {
            "kind": "저축은 수입과 이체에, 대여금(빌려준 돈)과 대출(빌린 돈)은 이체에만 사용할 수 있습니다.",
        }

    def __init__(self, book, *args, **kwargs):
        super().__init__(book, *args, **kwargs)
        self.fields["kind"].choices = ACCOUNT_KINDS
        if self.instance.pk:
            self.fields["kind"].choices = DEBTS if self.instance.liability else ASSETS
            line = opening_line(self.instance)
            self.initial["initial_amount"] = line.amount if line else 0

    def clean_kind(self):
        kind = self.cleaned_data["kind"]
        account = self.instance
        if not account.pk or kind == account.kind:
            return kind
        if account.kind == "bank" and (account.linked_cards.exists() or account.lines.filter(
                Q(card__isnull=False) | Q(transaction__kind__in=("payment", "payout"))).exists()):
            raise ValidationError("카드 연결이나 카드 거래 내역이 있는 통장은 종류를 변경할 수 없습니다.")
        if account.kind == "voucher" and account.lines.filter(
                transaction__kind="transfer", transaction__lines__card__isnull=False).exists():
            raise ValidationError("카드 충전 내역이 있는 선불금은 종류를 변경할 수 없습니다.")
        incompatible = [key for key, (left, right) in SIDES.items() if kind not in left and kind not in right]
        if account.lines.filter(transaction__kind__in=incompatible).exists():
            raise ValidationError("기존 거래에 사용할 수 없는 종류입니다.")
        return kind

    def clean(self):
        data = super().clean()
        self.check_closing_balance(self.instance)
        if self.instance.pk and self.instance.kind == "bank":
            cards = self.instance.linked_cards.only("started", "closed")
            if data.get("closed") and any(not card.closed or card.closed > data["closed"] for card in cards):
                self.add_error("closed", "연결된 카드를 먼저 종료하거나 연결계좌를 변경하세요.")
            today = timezone.localdate()
            if data.get("started") and any(
                data["started"] > card_reference_day(today, card.started, card.closed) for card in cards
            ):
                self.add_error("started", "연결된 카드의 사용 기간을 확인하세요.")
        return data

    @transaction.atomic
    def persist(self, user):
        account = self.save()
        set_opening(account, user, self.cleaned_data["initial_amount"], account.started)


class CategoryForm(BookForm):
    class Meta:
        model = Account
        fields = ["kind", "parent", "name", "active"]

    def __init__(self, book, *args, **kwargs):
        super().__init__(book, *args, **kwargs)
        self.fields["kind"].choices = CATEGORIES
        self.fields["parent"].queryset = book.accounts.filter(kind__in=CATEGORIES, parent=None).exclude(
            pk=self.instance.pk
        )
        self.fields["parent"].empty_label = "없음 (대분류)"
        self.fields["parent"].label_from_instance = lambda a: f"{a.get_kind_display()} › {a.name}"
        if self.instance.pk:
            self.fields["kind"].disabled = True
            self.direct_count = self.instance.lines.filter(
                transaction__book=book,
            ).values("transaction_id").distinct().count()
            if self.instance.parent_id and not self.instance.parent.active:
                self.fields["active"].help_text = "대분류를 다시 사용하면 이 설정이 적용됩니다."
            if self.instance.children.exists():
                self.fields["parent"].disabled = True
                if self.direct_count:
                    self.fields["move_to"] = forms.ModelChoiceField(
                        label=f"대분류에 직접 기록한 거래 ({self.direct_count:,}건)를 옮길 소분류",
                        queryset=self.instance.children.filter(book=book, kind=self.instance.kind),
                        required=False, empty_label="이동하지 않음",
                        help_text="소분류를 선택하고 저장하면 이동할 내용을 먼저 확인합니다.",
                    )

    def clean_parent(self):
        parent = self.cleaned_data["parent"]
        if parent and parent.kind != self.cleaned_data.get("kind"):
            raise ValidationError("같은 종류의 대분류를 선택하세요.")
        return parent

    def persist(self, user):
        change_category(self.instance, user, destination=self.cleaned_data.get("move_to"),
                        confirmation=self.data.get("confirm_move"))


class CardForm(PeriodForm):
    issuer = forms.ChoiceField(label="카드사", choices=[
        ("", "카드사 선택"), *((name, name) for name in CARD_ISSUERS), ("other", "기타"),
    ])
    custom_issuer = Card._meta.get_field("issuer").formfield(label="카드사명 직접 입력", required=False)
    initial_amount = Won(label="초기 미결제액", min_value=0, initial=0, required=False,
                         help_text="시작일에 카드부채로 기록하고, 시작일이 속한 이용기간의 청구서에 포함합니다.")

    class Meta:
        model = Card
        fields = ["kind", "name", "issuer", "custom_issuer", "started", "closed", "bank",
                  "due_day", "initial_amount", "closing_day", "memo", "show_in_assets"]
        widgets = {"memo": forms.Textarea(attrs={"rows": 2})}
        help_texts = {
            "bank": "카드를 연결하려면 자산 계정에서 입출금통장을 먼저 추가하세요.",
            "closing_day": "지난 마감일 다음 날부터 이번 마감일까지 청구합니다. 말일은 31로 입력하세요.",
            "due_day": "마감일 이후 첫 결제일이 휴일이면 다음 영업일을 결제 예정일로 표시합니다.",
            "memo": "장부 참여자에게 보입니다. 카드번호, 비밀번호, 보안코드는 입력하지 마세요.",
        }

    def __init__(self, book, *args, **kwargs):
        super().__init__(book, *args, **kwargs)
        self.fields["kind"].choices = Card._meta.get_field("kind").choices
        self.initial.setdefault("kind", "credit")
        set_bank_choices(self, book, linking=True)
        if self.instance.pk:
            self.fields["kind"].disabled = True
            self.initial["show_in_assets"] = self.instance.show_in_assets
            if self.instance.issuer not in CARD_ISSUERS:
                self.initial.update(issuer="other", custom_issuer=self.instance.issuer)
            line = opening_line(self.instance.liability)
            if line:
                self.initial["initial_amount"] = abs(line.amount)
                self.fields["initial_amount"].widget.attrs["required"] = bool(line.amount)
        else:
            today = self.bank_options["today"]
            sources = book.cards.filter(
                Q(started=None) | Q(started__lte=today), Q(closed=None) | Q(closed__gte=today),
                kind="credit", bank__book=book, bank__kind="bank",
            )
            self.bank_options["sources"] = list(sources.values("name", "issuer", "bank_id", "closing_day", "due_day"))
        visibility = self.fields["show_in_assets"]
        self.bank_options["credit_hint"] = visibility.help_text
        self.bank_options["debit_hint"] = "체크카드는 연결계좌의 자산 현황 표시 설정을 따릅니다."
        if self["kind"].value() == "debit":
            visibility.disabled = True
            visibility.help_text = self.bank_options["debit_hint"]
            self.initial["show_in_assets"] = str(self["bank"].value()) in self.bank_options["visible_banks"]

    def clean(self):
        data = super().clean()
        if data.get("issuer") == "other" and "custom_issuer" in data:
            if data["custom_issuer"]:
                data["issuer"] = data["custom_issuer"]
            else:
                self.add_error("custom_issuer", "카드사명을 입력하세요.")
        if data.get("kind") == "credit":
            for field in ("closing_day", "due_day"):
                if not data.get(field):
                    self.add_error(field, "1~31 사이의 날짜를 입력하세요.")
            if self.initial.get("initial_amount") and data.get("initial_amount") is None:
                self.add_error("initial_amount", "초기 미결제액을 없애려면 0을 입력하세요.")
        else:
            data.update(closing_day=None, due_day=None)
        return data

    @transaction.atomic
    def persist(self, user):
        card = self.save(commit=False)
        if card.kind == "debit":
            card.save()
            return
        liability = card.liability or Account(book=card.book, kind="credit")
        liability.name = card.name
        liability.started, liability.closed = card.started, card.closed
        liability.show_in_assets = self.cleaned_data["show_in_assets"]
        liability.save()
        card.liability = liability
        card.save()
        if {"closing_day", "due_day"} & set(self.changed_data):
            reschedule(card, user)
        set_opening(liability, user, self.cleaned_data["initial_amount"] or 0, card.started, card)

