import json
from typing import Annotated, Literal, NamedTuple

from django.core.exceptions import ValidationError
from django.http import QueryDict
from django.utils.crypto import salted_hmac
from mcp_types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from .. import services, views
from ..forms import EntryForm, SettledEntryForm
from ..models import MAX_WON
from .queries import check_form, postings

Id = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Day = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
Kind = Literal["expense", "income", "transfer"]
RequestId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,100}$")]
Key = Annotated[str, Field(pattern=r"^[ac][1-9][0-9]{0,18}$")]
Won = Annotated[int, Field(strict=True, ge=-MAX_WON, le=MAX_WON)]


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Key
    amount: Annotated[int, Field(strict=True, gt=0, le=MAX_WON)] | None = None


Side = Annotated[list[Part], Field(min_length=1)]


Rate = Annotated[str, Field(pattern=r"^[0-9]{1,3}(\.[0-9]{1,4})?$")]


class Payment(Part):
    months: StrictInt | None = None
    rate: Rate | None = None
    discount: Won | None = None

    @model_validator(mode="after")
    def card_values(self):
        for name in self.model_fields_set.intersection(EntryForm.card_fields):
            if not self.key.startswith("c") or getattr(self, name) is None:
                raise ValueError("카드 결제수단에 할인·할부 값을 지정하세요.")
        return self


Payments = Annotated[list[Payment], Field(min_length=1)]


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Kind | None = None
    date: Day | None = None
    amount: Won | None = None
    left: Side | None = None
    right: Payments | None = None
    memo: str | None = None
    months: StrictInt | None = None
    rate: Rate | None = None
    discount: Won | None = None
    extra: Won | None = None
    extra_category: Key | None = None
    settled_categories: dict[str, Key] | None = None

    @model_validator(mode="after")
    def explicit_values(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("입력할 값을 지정하세요. 메모는 빈 문자열, 할인·추가 금액은 0으로 지울 수 있습니다.")
        return self


class Entry(Changes):
    kind: Kind
    date: Day
    amount: Won
    left: Side
    right: Payments


def fingerprint(data):
    return salted_hmac("ledger.mcp", json.dumps(data, sort_keys=True, default=str), algorithm="sha256").hexdigest()


class Mutation(NamedTuple):
    action: Literal["create", "update", "delete"]
    pk: int | None
    version: int | None
    changes: dict


def confirm(ctx, state, message):
    capabilities = ctx.client_capabilities
    elicit = capabilities and capabilities.elicitation
    if (ctx.protocol_version != "2026-07-28" or not elicit or elicit.form is None):
        raise ValidationError("앱이 MCP 양식 확인을 지원하지 않아 변경하지 않았습니다.")
    # SDK는 requestState를 도구와 요청 인자에 묶어 암호화하고 10분 뒤 만료시킨다.
    if ctx.request_state is None and ctx.input_responses is None:
        return InputRequiredResult(request_state=state, input_requests={
            "confirm": ElicitRequest(params=ElicitRequestFormParams(
                message=message, requested_schema={
                    "type": "object", "properties": {"approve": {"type": "boolean", "title": "변경 승인"}},
                    "required": ["approve"],
                },
            )),
        })
    if ctx.request_state != state:
        raise ValidationError("확인 대상이 달라졌습니다. 최신 거래를 조회하세요.")
    answer = (ctx.input_responses or {}).get("confirm")
    return isinstance(answer, ElicitResult) and answer.action == "accept" and (
        answer.content or {}).get("approve") is True


def settled(book, user, entry, changes):
    if changes.keys() - {"memo", "settled_categories"}:
        raise ValidationError("완납 거래는 메모와 기존 지출 분류만 수정할 수 있습니다.")
    categories = {str(p.pk): p.key for p in entry.lines.all() if p.account.kind == "expense"}
    replacements = changes.get("settled_categories", {})
    if replacements.keys() - categories.keys():
        raise ValidationError("기존 지출 분개의 ID를 지정하세요.")
    data = QueryDict(mutable=True)
    data["memo"] = changes.get("memo", entry.memo)
    for pk, key in (categories | replacements).items():
        data[f"category_{pk}"] = key
    cleaned = check_form(SettledEntryForm(entry, data))
    services.edit_settled(book, user, entry.pk, entry.version, cleaned["memo"], cleaned["categories"])
    entry.refresh_from_db()
    return entry


def entry_form(book, original, changes):
    if "settled_categories" in changes:
        raise ValidationError("settled_categories는 완납 거래에서만 사용하세요.")
    initial, rows, _ = views.entry_initial(original) if original else ({}, [[], []], False)
    data = QueryDict(mutable=True)
    terms = initial.pop("card_terms", {})
    legacy = {name: changes[name] for name in EntryForm.card_fields if name in changes}
    for field, value in (initial | changes).items():
        if field not in ("left", "right") and field not in legacy and value is not None:
            data[field] = str(value)
    if not changes.get("extra", initial.get("extra")):
        if "extra_category" in changes:
            raise ValidationError("추가 지출 분류와 함께 추가 금액을 지정하세요.")
        data.pop("extra_category", None)
    total = abs(int(data["amount"]))
    for name, previous in zip(("left", "right"), rows):
        parts = changes.get(name)
        if parts:
            values = [(part["key"], part.get("amount") or (total if len(parts) == 1 else None))
                      for part in parts]
        else:
            values = [(key, total if len(previous) == 1 else amount) for key, amount in previous]
        for key, value in values:
            if value is None:
                raise ValidationError(f"{name} 분할 금액을 모두 입력하세요.")
            data.appendlist(name, key)
            data.appendlist(name + "_amount", str(value))
    right = changes.get("right") or [{"key": key} for key in data.getlist("right")]
    if legacy and (len(right) != 1 or any(name in right[0] for name in EntryForm.card_fields)):
        raise ValidationError("할인·할부 조건은 right의 카드별로 지정하세요.")
    for part in right:
        key = part["key"]
        updates = legacy or {name: part[name] for name in EntryForm.card_fields if name in part}
        values = terms.get(key, {}) | updates
        if updates.get("months") == 1 and "rate" not in updates:
            values.pop("rate", None)
        for name, value in values.items():
            if value is not None:
                data[f"{name}_{key}"] = str(value)
    form = EntryForm(data, initial=initial)
    options = services.choices_for(book, original)
    views.entry_fields(form, options)
    check_form(form)
    return form


def schedule_text(groups):
    return "\n".join(f"{card.name} {services.iso_month(month)} 원금 {amount:,}원 할인 {discount:,}원 수수료 {fee:,}원"
                     for card, rows in groups.items() for month, amount, discount, fee in rows) or "없음"


def apply_change(ctx, connection, book, request_id, mutation):
    action, pk, version, changes = mutation
    original = views.entries(book).get(pk=pk) if pk else None
    children = []
    if original:
        services.check_version(original, version)
        if not original.is_user_entry:
            raise ValidationError("직접 작성한 원거래만 변경할 수 있습니다.")
        children = list(views.entries(book).filter(purchase=original).order_by("pk"))
        if len(children) != original.adjustments.count():
            raise ValidationError("연결 거래의 장부를 확인하세요.")

    def confirmation(message, schedule=None):
        permissions = list(connection.permissions().order_by("pk").values_list(
            "pk", "membership_id", "membership__book_id", "membership__role", "can_write"))
        entries = [(t.pk, t.version, postings(t)) for t in [original, *children]]
        state = fingerprint([connection.user_id, connection.pk, connection.default_book_id, permissions,
                             book.pk, request_id, mutation, entries, schedule])
        return confirm(ctx, state, message)

    if action == "delete":
        if not original.editable:
            raise ValidationError("완납된 거래는 삭제할 수 없습니다.")
        accounts = original.sides[0 if original.kind == "income" else 1]
        methods = ", ".join(dict.fromkeys(p.label for p in accounts))
        fees = [t for t in children if t.component]
        discounts = [t for t in children if t.component == 0]
        message = (f"{book.name} #{book.pk}에서 {original.date} {methods} {original.get_kind_display()} "
                   f"{original.amount:,}원 거래 #{pk}를 삭제할까요?\n"
                   f"연결 할인 {len(discounts)}건 {-sum(t.amount for t in discounts):,}원과 "
                   f"수수료 {len(fees)}건 {sum(t.amount for t in fees):,}원도 함께 삭제합니다.")
        answer = confirmation(message)
        if answer is not True:
            return answer
        services.eliminate(book, pk, version)
        return dict(transaction_id=pk, version=version, deleted=True)
    if original and not original.editable:
        if ctx.request_state or ctx.input_responses:
            raise ValidationError("청구 상태가 변경되었습니다.")
        entry = settled(book, connection.user, original, changes)
    else:
        form = entry_form(book, original, changes)
        try:
            entry = form.record(book, connection.user, pk, version)
        except services.ScheduleChange as change:
            message = (f"{book.name} 거래 #{pk}의 청구 일정을 변경할까요?\n" + "\n".join(change.reasons)
                       + "\n변경 전\n" + schedule_text(change.before) + "\n변경 후\n" + schedule_text(change.after))
            answer = confirmation(message, change.token)
            if answer is not True:
                return answer
            entry = form.record(book, connection.user, pk, version, confirmation=change.token)
        else:
            if ctx.request_state or ctx.input_responses:
                raise ValidationError("확인 대상이 달라졌습니다. 다시 조회하세요.")
    return dict(transaction_id=entry.pk, version=entry.version,
                adjustment_ids=list(entry.adjustments.filter(book=book).values_list("pk", flat=True)))
