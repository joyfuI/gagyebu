from datetime import date, timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from .. import services
from ..forms import ScheduleForm
from ..models import Book, Membership
from .base import DAY, LedgerTestCase, User


class SchedulesTests(LedgerTestCase):
    def test_card_options_open_for_preview_and_field_errors(self):
        url = self.url("write")
        self.assertContains(self.client.get(url), '<details id="purchase" hidden>')
        data = self.purchase_data(discount=0)
        for changes in ({"preview": 1}, {"discount": -1}, {"months": 0}, {"months": 2, "rate": -1}):
            with self.subTest(changes=changes):
                response = self.client.post(url, data | changes)
                self.assertContains(response, '<details id="purchase" hidden open>')
        self.assertFalse(self.book.entries.exists())

    def test_each_payment_has_its_own_schedule_discounts_and_fees(self):
        other = self.credit_card("두 번째", due=20)
        debit = self.book.cards.create(name="체크", kind="debit", bank=self.bank)
        first, second, third = (f"c{c.pk}" for c in (self.card, other, debit))
        data = dict(kind="expense", date=DAY, left=f"a{self.food.pk}", amount=450000, left_amount=450000,
                    right=[first, f"a{self.cash.pk}", second, third], right_amount=[300000, 10000, 120000, 20000])
        data.update({f"months_{first}": 2, f"rate_{first}": "12", f"discount_{first}": "1,000",
                     f"months_{second}": 3, f"rate_{second}": "9.5", f"discount_{second}": 300,
                     f"discount_{third}": 500})
        url = self.url("write")
        preview = self.client.post(url, dict(data, preview=1)).context["preview_groups"]
        self.assertEqual([(c, len(rows)) for c, rows in preview], [(self.card, 2), (other, 3)])
        self.assertFalse(self.book.entries.exists())
        self.assertFalse(self.card.statements.exists())
        self.assertEqual(self.client.post(url, data).status_code, 302)
        entry = self.book.entries.get(purchase=None)

        def rows(card):
            return [(p.statement.month, a, d, f) for p, a, d, f in services.charge_rows(entry, card.pk)]

        for card, expected in preview:
            self.assertEqual(rows(card), [row[:4] for row in expected])
        self.assertEqual([r[1:3] for r in rows(self.card)], [(150000, 1000), (150000, 0)])
        self.assertEqual([r[1:3] for r in rows(other)], [(40000, 300), (40000, 0), (40000, 0)])
        self.assertEqual(entry.adjustments.filter(component=1).count(), 2)
        self.assertEqual(entry.adjustments.get(adjustment_card=debit).amount, -500)
        for action in ("edit", "copy"):
            payload = self.client.get(self.url(action, entry.pk)).context["payload"]
            self.assertEqual(payload["rows"][1], list(zip(data["right"], data["right_amount"])))
            self.assertEqual(payload["card_terms"][second]["rate"], 9.5)

        preserved = rows(other)
        revised = [(rows(self.card)[0][0], 160000, 200, 12), (rows(self.card)[1][0], 140000, 800, 0)]
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, revised)
        self.assertEqual(rows(other), preserved)
        entry.refresh_from_db()
        edit = self.url("edit", entry.pk)
        self.assertEqual(self.client.post(edit, dict(data, version=entry.version, memo="수정")).status_code, 302)
        self.assertEqual(rows(self.card), revised)
        self.assertEqual(rows(other), preserved)
        self.assertEqual(entry.adjustments.filter(component=0, memo="수정").count(), 3)
        other.due_day = 22
        other.save()
        services.reschedule(other, self.user)
        self.assertEqual(rows(self.card), revised)
        self.assertNotEqual(rows(other), preserved)
        bill = next(services.bills([self.card]))
        services.pay(self.book, self.user, bill.pk, self.bank, bill.outstanding, bill.due)
        entry.refresh_from_db()
        self.assertContains(self.client.get(edit), "카드 할인 1,800원")
        cafe = self.book.accounts.get(name="카페")
        services.edit_settled(self.book, self.user, entry.pk, entry.version, "완납", {
            entry.lines.get(account=self.food).pk: f"a{cafe.pk}"})
        self.assertEqual(entry.adjustments.filter(component=0, memo="완납", lines__account=cafe).count(), 3)

    def test_card_terms_require_matching_payments_and_single_category_for_discounts(self):
        card = f"c{self.card.pk}"
        debit = self.book.cards.create(name="체크", kind="debit", bank=self.bank)
        cafe = self.book.accounts.get(name="카페")
        data = dict(kind="expense", date=DAY, amount=10000, left=[f"a{self.food.pk}", f"a{cafe.pk}"],
                    left_amount=[5000, 5000], right=[card, f"c{debit.pk}"], right_amount=[4000, 6000])
        for change in [{f"discount_{card}": 100}, {f"discount_c{debit.pk}": 100}, {f"months_c{debit.pk}": 2},
                       {"months": 3}, {"months_c999": 2}, {f"months_{card}": 61},
                       {f"months_{card}": 2, f"rate_{card}": "-1"},
                       {f"months_{card}": 2, "amount": -10000},
                       dict(left=f"a{cafe.pk}", left_amount=10000, **{f"discount_{card}": 4001})]:
            for action in ("write", "templates_add"):
                with self.subTest(change=change, action=action):
                    response = self.client.post(self.url(action), dict(data, title="분할") | change)
                    self.assertTrue(response.context["form"].errors)
        self.assertFalse(self.book.templates.exists())
        self.assertFalse(self.book.entries.exists())
        data[f"months_{card}"] = 2
        self.assertEqual(self.client.post(self.url("templates_add"), dict(data, title="분할")).status_code, 302)
        item = self.book.templates.get()
        payload = self.client.get(self.url("templates_edit", item.pk)).context["payload"]
        self.assertEqual(payload["card_terms"], {card: dict(months=2, rate=None, discount=0)})
        self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        entry = self.book.entries.get()
        self.assertEqual([r[1] for r in services.charge_rows(entry, self.card.pk)], [2000, 2000])
        self.assertEqual(entry.lines.filter(account__kind="expense").count(), 2)

    def test_removed_card_requires_confirmation_for_split_refund_and_transfer(self):
        other = self.credit_card("두 번째")
        voucher = self.book.accounts.create(kind="voucher", name="충전")
        for kind, account, amount, split in [
            ("expense", self.food, 200, True), ("expense", self.food, -100, False),
            ("transfer", voucher, 100, False),
        ]:
            with self.subTest(kind=kind, amount=amount):
                left = [(f"a{account.pk}", amount)]
                right = [(f"c{self.card.pk}", 100 if split else amount)]
                if split:
                    right.append((f"c{other.pk}", 100))
                entry = services.record(self.book, self.user, kind, DAY, "", [left, right])
                services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version,
                                [(date(2027, 5, 1), 100, 0, 0)])
                entry.refresh_from_db()
                url = self.url("edit", entry.pk)
                data = dict(kind=kind, date=DAY, amount=amount, left=left[0][0], left_amount=abs(amount),
                            right=f"c{other.pk}", right_amount=abs(amount), version=entry.version)
                page = self.client.post(url, data)
                self.assertContains(page, "2027-05")
                self.assertContains(page, "두 번째")
                self.assertTrue(entry.lines.get(card=self.card).manual_month)
                data["confirm_schedule"] = page.context["change"].token
                self.assertContains(self.client.post(url, dict(data, right=f"a{self.cash.pk}")),
                                    'name="confirm_schedule"')
                self.assertEqual(self.client.post(url, data).status_code, 302)
                self.assertFalse(entry.lines.filter(card=self.card).exists())

    def test_reschedule_rejects_stale_form_and_preserves_manual_fees(self):
        entry = self.assert_preview_saved(None, self.purchase_data(300000, 0, months=3, rate="12"))
        rows = [(p.statement.month, a, d, f) for p, a, d, f in services.charge_rows(entry, self.card.pk)]
        rows[1] = (*rows[1][:3], 0)
        rows[2] = (*rows[2][:3], 321)
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, rows)
        entry.refresh_from_db()
        self.assert_preview_saved(entry, self.purchase_data(300000, 0, months=3, rate="12", memo="변경"))
        version = entry.version
        self.card.due_day = 28
        self.card.save()
        services.reschedule(self.card, self.user)
        entry.refresh_from_db()
        self.assertEqual(entry.version, version + 1)
        self.assertEqual([f for *_, f in services.charge_rows(entry, self.card.pk)], [4635, 0, 321])
        with self.assertRaisesMessage(ValidationError, "이미 변경"):
            services.revise(self.book, self.user, entry.pk, self.card.pk, version, rows)
        self.card.closing_day = 10
        self.card.due_day = 7
        self.card.save()
        services.reschedule(self.card, self.user)
        self.assertEqual(entry.lines.get(installment=1).statement.month, date(2027, 2, 1))
        with self.assertRaisesMessage(ValidationError, "이미 변경"):
            services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, rows)

    def test_existing_fee_category_survives_rename_and_deactivation(self):
        data = self.purchase_data(300000, 0, months=3, rate="12")
        entry = self.assert_preview_saved(None, data)
        category = self.book.accounts.get(parent__name="금융", name="수수료")
        category.name = "예전 수수료"
        category.active = False
        category.save()
        self.assert_preview_saved(entry, dict(data, memo="메모"))
        self.book.accounts.create(name="수수료", kind="expense", parent=category.parent)
        self.assert_preview_saved(entry, dict(data, memo="재수정"))
        self.assertEqual(category.lines.count(), 3)

    def test_card_edit_keeps_settled_fee_and_recalculates_only_unpaid_installments(self):
        entry = self.assert_preview_saved(None, self.purchase_data(300000, 0, months=3, rate="12"))
        first = next(services.bills([self.card]))
        payment = services.pay(self.book, self.user, first.pk, self.bank, first.outstanding, date(2027, 1, 12))
        fee = entry.adjustments.get(component=1)
        snapshot = (fee.date, fee.version, list(fee.lines.values_list("pk", "amount")))
        data = dict(name=self.card.name, issuer=self.card.issuer, started=DAY,
                    bank=self.bank.pk, due_day=28, closing_day=31)
        self.assertEqual(self.client.post(self.url("cards_edit", self.card.pk), data).status_code, 302)
        fee.refresh_from_db()
        self.assertEqual((fee.date, fee.version, list(fee.lines.values_list("pk", "amount"))), snapshot)
        self.assertEqual(fee.date, payment.date)
        rows = services.charge_rows(entry, self.card.pk)
        self.assertEqual(rows[0][0].statement.due, first.due)
        self.assertEqual(rows[1][3], 200000 * 12 * (rows[1][0].statement.due - first.due).days // 36500)

    def test_invalid_schedule_preserves_original_values_and_restore_flag(self):
        entry = self.assert_preview_saved(None, self.purchase_data(10000, 0, months=2))
        url = self.url("schedule", self.card.pk, entry.pk)
        data = {"version": entry.version, "0-restore": 1, "0-month": "2027-01", "1-month": "2027-03",
                "0-amount": 6000, "1-amount": 5000, "0-discount": 0, "1-discount": 0, "0-fee": 0, "1-fee": 0}
        page = self.client.post(url, data)
        self.assertContains(page, 'class="alert error"')
        self.assertContains(page, 'data-amount="5000"', count=2)
        self.assertContains(page, 'data-month="2027-02"')
        self.assertContains(page, '<input type="hidden" name="0-restore" value="1">', html=True)
        self.assertContains(page, 'value="6,000"')
        self.assertEqual(entry.lines.get(installment=1).amount, -5000)

    def test_detail_and_schedule_queries_do_not_grow_with_installments(self):
        counts = []
        for months in (2, 12):
            self.client.post(self.url("write"), self.purchase_data(300000, 0, months=months, rate="12"))
            entry = self.book.entries.filter(purchase=None).latest("pk")
            for url in (self.url("detail", entry.pk), self.url("schedule", self.card.pk, entry.pk)):
                with CaptureQueriesContext(connection) as queries:
                    self.assertEqual(self.client.get(url).status_code, 200)
                counts.append(len(queries))
            rows = [(p.statement.month, a, d, f) for p, a, d, f in services.charge_rows(entry, self.card.pk)]
            with CaptureQueriesContext(connection) as queries:
                services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, rows)
            counts.append(len(queries))
        self.assertEqual(counts[:3], counts[3:])

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_max_installments_can_be_previewed_saved_and_revised(self, _today):
        self.card.closing_day = 25
        self.card.save()
        data = self.purchase_data(6000000, 0, months=60, date="2029-12-31", rate="12")
        entry = self.assert_preview_saved(None, data)
        rows = services.charge_rows(entry, self.card.pk)
        self.assertEqual(len(rows), 60)
        last = rows[-1][0].statement
        self.assertEqual(last.month, date(2035, 1, 1))
        self.assertEqual(entry.adjustments.get(component=60).date, last.due)
        for name in ("history", "statements", "entry_calendar"):
            self.assertEqual(self.client.get(self.url(name), {"month": last.month}).status_code, 200)
            self.assertEqual(self.client.get(self.url(name), {"month": "2035-02-01"}).status_code, 404)
        self.assertEqual(self.client.get(self.url("assets"), {"date": last.due}).status_code, 200)
        url = self.url("schedule", self.card.pk, entry.pk)
        self.assertContains(self.client.get(url), 'max="2035-01"', count=60)
        data = {"version": entry.version, "csrfmiddlewaretoken": self.client.cookies["csrftoken"].value}
        for i, (line, amount, discount, fee) in enumerate(rows):
            data.update({f"{i}-month": services.iso_month(line.statement.month), f"{i}-amount": amount,
                         f"{i}-discount": discount, f"{i}-fee": fee, f"{i}-restore": 1})
        data["59-fee"] = 100
        data["0-month"] = "2035-02"
        self.assertTrue(self.client.post(url, data).context["forms"][0].has_error("month"))
        data["0-month"] = "2034-12"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(entry.lines.get(installment=1).statement.month, date(2034, 12, 1))
        self.assertEqual(entry.adjustments.get(component=60).amount, 100)

    def test_over_limit_installments_are_rejected(self):
        data = self.purchase_data(months=61)
        for payload in (dict(data, preview=1), data):
            response = self.client.post(self.url("write"), payload)
            self.assertEqual(response.status_code, 200)
            self.assertIn("months", response.context["form"].errors)
            self.assertIn('max="60"', str(response.context["form"]["months"]))
            self.assertFalse(response.context["preview"])
        sides = [[(data["left"], data["amount"])], [(data["right"], data["amount"])]]
        with self.assertRaisesMessage(ValidationError, "할부 개월"):
            services.record(self.book, self.user, "expense", DAY, "", sides, months=61)
        self.assertFalse(self.book.entries.exists())
        self.assertFalse(self.card.statements.exists())

    def test_extended_schedule_only_accepts_existing_or_default_month(self):
        for value, valid in [("2126-01", True), ("2126-03", True), ("2126-02", False)]:
            form = ScheduleForm(dict(month=value, amount=100, discount=0, fee=0),
                                initial={"month": date(2126, 1, 1)}, default_month=date(2126, 3, 1))
            self.assertEqual(form.is_valid(), valid)

    def test_schedule_returns_to_selected_installment_after_error_and_month_change(self):
        self.client.post(self.url("write"), self.purchase_data(months=2, discount=0))
        entry = self.book.entries.get()
        first, second = self.card.statements.all()
        bill = self.url("bill", second.pk)
        anchor = f"#transaction-{entry.pk}-2"
        schedule = self.url("schedule", self.card.pk, entry.pk)
        url = f"{schedule}?source=bill&bill={second.pk}&installment=2"
        self.assertContains(self.client.get(bill), f'href="{escape(url)}"')
        data = {"version": entry.version, "0-month": "2027-01", "1-month": "2027-01",
                "0-amount": 6000, "1-amount": 6000, "0-discount": 0, "1-discount": 0, "0-fee": 0, "1-fee": 0}
        for page in (self.client.get(url), self.client.post(url, {**data, "1-month": ""}),
                     self.client.post(url, {**data, "1-amount": 5000})):
            self.assertContains(page, f'href="{bill}{anchor}">취소</a>')
        result = self.client.post(url, data)
        self.assertFalse(self.card.statements.filter(pk=second.pk).exists())
        target = self.url("bill", first.pk)
        self.assertRedirects(result, target + anchor)
        self.assertContains(self.client.get(target), f'id="transaction-{entry.pk}-2"')

    def test_schedule_returns_to_original_bill_and_ignores_invalid_origin(self):
        entry = self.spend()
        bill = self.card.statements.get()
        schedule = self.url("schedule", self.card.pk, entry.pk)
        url = f"{schedule}?source=bill&bill={bill.pk}&installment=0"
        back = self.url("bill", bill.pk) + f"#transaction-{entry.pk}-0"
        self.assertContains(self.client.get(url), f'href="{back}">취소</a>')
        self.assertRedirects(self.client.post(url, {"version": entry.version, "0-month": "2027-01"}), back)
        other = self.spend(day=date(2027, 1, 2)).lines.get(card=self.card)
        for query in ({}, {"source": "bill", "bill": other.statement_id, "installment": 0},
                      {"source": "bill", "bill": bill.pk, "installment": "bad"}):
            page = self.client.get(schedule, query)
            self.assertContains(page, f'href="{self.url("detail", entry.pk)}">취소</a>')

    def test_installments_revise_pay_and_cancel(self):
        data = dict(kind="expense", date=DAY, amount=300000, left=f"a{self.food.pk}", left_amount=300000,
                    right=f"c{self.card.pk}", right_amount=300000, months=3, discount=6000)
        response = self.client.post(self.url("write"), dict(data, preview=1))
        self.assertEqual([r[-1] for r in response.context["preview"]], [94000, 100000, 100000])
        self.assertFalse(self.book.entries.exists())
        self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        entry = self.book.entries.get(purchase=None)
        url = self.url("schedule", self.card.pk, entry.pk)
        self.assertContains(self.client.get(url), "기본 2027-01 복원")
        values = {"version": entry.version}
        for i in range(3):
            values.update({f"{i}-{k}": v for k, v in dict(month=f"2027-0{i + 1}", amount=100000,
                           discount=2000, fee=500 if not i else 0).items()})
        self.assertEqual(self.client.post(url, values).status_code, 302)
        self.assertContains(self.client.post(url, values), "이미 변경")
        entry.refresh_from_db()
        self.assertEqual(self.client.post(self.url("edit", entry.pk),
                                         dict(data, version=entry.version, memo="정정")).status_code, 302)
        self.assertEqual([b.usage for b in services.bills([self.card])], [98500, 98000, 98000])
        self.spend(-10000)
        bill = next(services.bills([self.card]))
        fee = entry.adjustments.get(component=1)
        self.assertEqual(fee.date, bill.due)
        self.assertEqual(bill.usage, 88500)
        payment = services.pay(self.book, self.user, bill.pk, self.bank, 500, DAY)
        last = services.pay(self.book, self.user, bill.pk, self.bank, 88000, DAY + timedelta(days=1))
        self.assertContains(self.client.get(self.url("cards")), ">6건</a>")
        fee.refresh_from_db()
        self.assertEqual(fee.date, last.date)
        entry.refresh_from_db()
        self.assertFalse(entry.editable)
        services.eliminate(self.book, last.pk, last.version, cancel=True)
        fee.refresh_from_db()
        self.assertEqual(fee.date, bill.due)
        history = self.client.get(self.url("history"), {"period": "all", "card": self.card.pk})
        self.assertContains(history, "총 5건")
        self.assertIn(fee, history.context["transactions"])
        services.eliminate(self.book, payment.pk, payment.version, cancel=True)
        services.eliminate(self.book, entry.pk, entry.version)
        self.assertEqual(self.book.entries.count(), 1)
        self.assertContains(self.client.get(self.url("cards")), ">1건</a>")

    def test_linked_card_sign_and_fees(self):
        sides = [[(f"a{self.food.pk}", 30000)], [(f"c{self.card.pk}", 30000)]]
        negative = [[(key, -value) for key, value in side] for side in sides]
        for kwargs in (dict(months=3), dict(discount=1000), dict(months=3, discount=1000, rate=12)):
            with self.assertRaises(ValidationError):
                services.record(self.book, self.user, "expense", DAY, "", negative, **kwargs)
            entry = services.record(self.book, self.user, "expense", DAY, "", sides, **kwargs)
            with self.assertRaisesMessage(ValidationError, "별도 음수 지출"):
                services.record(self.book, self.user, "expense", DAY, "", negative, entry.pk, entry.version)
            data = dict(kind="expense", date=DAY, amount=-30000, left=sides[0][0][0], left_amount=30000,
                        right=sides[1][0][0], right_amount=30000, version=entry.version)
            self.assertContains(self.client.post(self.url("edit", entry.pk), data), "별도 음수 지출")
            entry.refresh_from_db()
            self.assertEqual(entry.amount, 30000)
            if "rate" in kwargs:
                self.assertEqual(entry.adjustments.get(component=1).amount, 325)
            services.eliminate(self.book, entry.pk, entry.version)

    def assert_preview_saved(self, entry, data, *, confirm=False, card=None):
        card = card or self.card
        url = self.url("edit", entry.pk) if entry else self.url("write")
        if entry:
            data = dict(data, version=entry.version)
        before = list(self.book.entries.values_list("pk", "version"))
        statements = list(card.statements.values_list("pk", "month"))
        response = self.client.post(url, dict(data, preview=1))
        preview = response.context["preview"]
        self.assertTrue(preview, response.context["form"].errors)
        self.assertEqual(bool(response.context["change"]), confirm)
        if confirm:
            self.assertContains(response, 'name="confirm_schedule"')
            data["confirm_schedule"] = response.context["change"].token
        self.assertEqual(list(self.book.entries.values_list("pk", "version")), before)
        self.assertEqual(list(card.statements.values_list("pk", "month")), statements)
        saved = self.client.post(url, data)
        self.assertEqual(saved.status_code, 302)
        if entry:
            entry.refresh_from_db()
        else:
            entry = self.book.entries.get(purchase=None)
        rows = services.charge_rows(entry, card.pk)
        self.assertEqual(preview, [(line.statement.month, a, d, f, a - d + f) for line, a, d, f in rows])
        for line, _, discount, fee in rows:
            if discount:
                child = entry.adjustments.get(component=0).lines.get(card=card, installment=line.installment)
                self.assertEqual((child.statement_id, child.manual_month), (line.statement_id, line.manual_month))
            if fee:
                child = entry.adjustments.get(component=line.installment)
                self.assertEqual(child.lines.get(card=card).statement_id, line.statement_id)
                self.assertEqual(child.date, line.statement.due)
        return entry

    def test_single_charge_keeps_manual_month_with_and_without_discount(self):
        entry = self.assert_preview_saved(None, self.purchase_data(discount=0))
        url = self.url("schedule", self.card.pk, entry.pk)
        self.assertEqual(self.client.post(url, {"0-month": "2027-02", "version": entry.version}).status_code, 302)
        entry.refresh_from_db()
        for amount, discount, day in [
            (13000, 0, DAY), (13000, 500, DAY), (14000, 500, DAY), (14000, 600, DAY),
            (14000, 600, date(2027, 1, 4)), (14000, 0, DAY), (14000, 700, DAY),
        ]:
            self.assert_preview_saved(entry, self.purchase_data(amount, discount, date=day))
            self.assertEqual(self.card.statements.get().month, date(2027, 2, 1))
            self.assertFalse(self.card.lines.filter(manual_month=False).exists())
            self.assertEqual(next(services.bills([self.card])).usage, amount - discount)
        self.assertEqual(self.client.post(url, {"0-month": "2027-01", "version": entry.version}).status_code, 302)
        self.assertFalse(self.card.lines.filter(manual_month=True).exists())

    def test_manual_month_can_be_restored_when_new_date_matches_it(self):
        entry = self.spend(12000)
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version,
                        [(date(2027, 2, 1), 12000, 0, 0)])
        entry.refresh_from_db()
        self.assert_preview_saved(entry, self.purchase_data(date=date(2027, 1, 4)))
        url = self.url("schedule", self.card.pk, entry.pk)
        for restore in ("", "1"):
            result = self.client.post(url, {"0-month": "2027-02", "version": entry.version, "0-restore": restore})
            self.assertEqual(result.status_code, 302)
            entry.refresh_from_db()
            self.assertEqual(entry.lines.get(card=self.card).manual_month, not restore)
        self.assert_preview_saved(entry, self.purchase_data())
        self.assertEqual(self.card.statements.get().month, date(2027, 1, 1))

    def test_copy_restarts_billing_and_paid_month_is_protected(self):
        entry = self.assert_preview_saved(None, self.purchase_data())
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version,
                        [(date(2027, 2, 1), 12000, 1000, 0)])
        entry.refresh_from_db()
        url = self.url("copy", entry.pk)
        preview = self.client.post(url, self.purchase_data(preview=1))
        self.assertEqual(preview.context["preview"], [(date(2027, 1, 1), 12000, 1000, 0, 11000)])
        self.assertEqual(self.client.post(url, self.purchase_data()).status_code, 302)
        bill = self.card.statements.get(month=date(2027, 1, 1))
        services.pay(self.book, self.user, bill.pk, self.bank, 11000, date(2027, 1, 14))
        self.assert_preview_saved(entry, self.purchase_data(discount=300))
        self.assertEqual(entry.lines.get(card=self.card).statement.month, date(2027, 2, 1))
        for updates in ({"preview": 1}, {}):
            self.assertContains(self.client.post(url, self.purchase_data(**updates)), "이미 완납한 청구월")
        self.assertEqual(self.card.statements.count(), 2)

    def adjusted_purchase(self):
        entry = self.assert_preview_saved(None, self.purchase_data(months=2))
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, [
            (date(2027, 3, 1), 5500, 400, 123), (date(2027, 4, 1), 6500, 600, 45)])
        entry.refresh_from_db()
        return entry

    def test_discount_memo_follows_edits_and_clearing_before_and_after_payment(self):
        entry = self.assert_preview_saved(None, self.purchase_data(memo="원래 메모"))
        discount = entry.adjustments.get(component=0)
        self.assertEqual(discount.memo, entry.memo)
        edit = self.url("edit", entry.pk)
        for paid in (False, True):
            if paid:
                statement = self.card.statements.get()
                services.pay(self.book, self.user, statement.pk, self.bank, 11000, statement.due)
                line = entry.lines.get(account=self.food)
            for memo in ("정정\n두 번째 줄", ""):
                with self.subTest(paid=paid, memo=memo):
                    data = {f"category_{line.pk}": line.key} if paid else self.purchase_data()
                    previous = discount.version
                    self.assertEqual(self.client.post(edit, dict(data, memo=memo, version=entry.version)).status_code, 302)
                    entry.refresh_from_db()
                    discount.refresh_from_db()
                    self.assertEqual((entry.memo, discount.memo), (memo, memo))
                    self.assertEqual(discount.version, previous + 1)
                    bill = next(services.bills([self.card]))
                    self.assertEqual((bill.charge, bill.outstanding), (11000, 0 if paid else 11000))

    def test_settled_installment_edit_preserves_charges_and_updates_discount(self):
        entry = self.adjusted_purchase()
        first = next(services.bills([self.card]))
        payment = services.pay(self.book, self.user, first.pk, self.bank, first.outstanding, first.due)
        discount = entry.adjustments.get(component=0)
        fee = entry.adjustments.get(component=1)
        line = entry.lines.get(account=self.food)
        target = self.book.accounts.get(name="카페")
        other = User.objects.create_user("other")
        Membership.objects.create(book=self.book, user=other, role="editor")
        self.client.force_login(other)
        detail = self.url("detail", entry.pk) + "?source=history"
        edit = self.url("edit", entry.pk) + "?source=history"
        self.assertContains(self.client.get(detail), f'href="{edit}"')
        self.assertNotContains(self.client.get(detail), ">삭제</button>")
        page = self.client.get(edit)
        self.assertContains(page, f'href="{detail}">취소</a>')
        self.assertContains(page, "2개월 할부")
        self.assertContains(page, "12,000원")
        self.assertContains(page, "카드 할인 1,000원도 같은 분류로 이동")
        self.assertNotContains(page, 'name="amount"')
        self.assertEqual(page.context["form"].category_paths[f"a{target.pk}"], "식비 › 카페")
        for child in (payment, discount, fee):
            self.assertRedirects(self.client.get(self.url("edit", child.pk)), self.url("detail", child.pk))

        def snapshot():
            return (list(self.card.lines.order_by("pk").values_list()),
                    list(self.card.statements.values_list()),
                    list(payment.lines.order_by("pk").values_list()),
                    list(entry.adjustments.filter(component__gt=0).values_list()),
                    [(r.charge, r.paid, r.outstanding, r.last_payment) for r in services.bills([self.card])],
                    services.balances(self.book, first.due)["net"])

        before = snapshot()
        versions = entry.version, discount.version
        data = {"version": entry.version, "memo": "정정\n두 번째 줄", f"category_{line.pk}": f"a{target.pk}"}
        self.assertRedirects(self.client.post(edit, data), detail)
        entry.refresh_from_db()
        discount.refresh_from_db()
        self.assertEqual(entry.memo, data["memo"])
        self.assertEqual(discount.memo, entry.memo)
        self.assertEqual((entry.author, entry.editor, discount.editor), (self.user, other, other))
        self.assertEqual((entry.version, discount.version), (versions[0] + 1, versions[1] + 1))
        self.assertEqual(entry.lines.get(pk=line.pk).account, target)
        self.assertEqual(discount.lines.get(account=target).amount, -1000)
        self.assertEqual(snapshot(), before)
        self.assertContains(self.client.post(edit, dict(data, memo="충돌")), "이미 변경된 거래")
        self.assertEqual(self.book.entries.get(pk=entry.pk).memo, data["memo"])
        self.client.post(self.url("delete_entry", entry.pk), {"version": entry.version})
        self.assertTrue(self.book.entries.filter(pk=entry.pk).exists())
        services.eliminate(self.book, payment.pk, payment.version, cancel=True)
        self.assertContains(self.client.get(edit), 'name="amount"')

    def test_settled_edit_rechecks_postings_and_rolls_back_linked_discount(self):
        entry = self.assert_preview_saved(None, self.purchase_data())
        statement = self.card.statements.get()
        services.pay(self.book, self.user, statement.pk, self.bank, 11000, statement.due)
        discount = entry.adjustments.get(component=0)
        line = entry.lines.get(account=self.food)
        target = f"a{self.book.accounts.get(name='카페').pk}"
        args = (self.book, self.user, entry.pk, entry.version, "변경")
        for categories in ({}, {entry.lines.get(card=self.card).pk: target}, {line.pk: f"a{self.cash.pk}"}):
            with self.assertRaises(ValidationError):
                services.edit_settled(*args, categories)
        with patch("ledger.services.Posting.save", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            services.edit_settled(*args, {line.pk: target})
        for transaction in (entry, discount):
            self.assertEqual(self.book.entries.get(pk=transaction.pk).version, transaction.version)
            self.assertTrue(transaction.lines.filter(account=self.food).exists())

    def test_settled_split_refund_only_allows_existing_category_slots(self):
        self.spend(30000)
        cafe = self.book.accounts.get(name="카페")
        snack = self.book.accounts.get(name="간식")
        entry = services.record(self.book, self.user, "expense", DAY, "환불", [
            [(f"a{self.food.pk}", -7000), (f"a{cafe.pk}", -5000)],
            [(f"c{self.card.pk}", -9000), (f"a{self.cash.pk}", -3000)]])
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 21000, DAY)
        edit = self.url("edit", entry.pk)
        first, second = entry.lines.filter(account__kind="expense").order_by("pk")
        key, other = f"category_{first.pk}", f"category_{second.pk}"
        data = {"version": entry.version, "memo": "부분 환불", key: f"a{snack.pk}", other: second.key}
        self.assertContains(self.client.get(edit), "-7,000원")
        self.assertContains(self.client.get(edit), "-12,000원")
        for override in ({key: second.key}, {key: ""}, {key: [first.key, second.key]},
                         {"category_0": first.key}, {"amount": -1}, {"date": DAY}, {"right": f"a{self.cash.pk}"},
                         {"kind": "income"}, {"months": 2}, {"discount": 100}, {"left_amount": 7000}):
            with self.subTest(override=override):
                page = self.client.post(edit, {**data, **override})
                self.assertTrue(page.context["form"].errors)
        self.assertEqual(self.book.entries.get(pk=entry.pk).version, entry.version)
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        self.assertEqual(list(entry.lines.order_by("pk").values_list("account_id", "amount")), [
            (snack.pk, -7000), (cafe.pk, -5000), (self.card.liability_id, 9000), (self.cash.pk, 3000)])
        self.assertEqual(next(services.bills([self.card])).outstanding, 0)

    def test_settled_edit_checks_permissions_and_category_scope(self):
        entry = self.spend()
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 100, DAY)
        url = self.url("edit", entry.pk)
        foreign = Book.objects.create(name="비공개")
        line = entry.lines.get(account=self.food)
        key = f"category_{line.pk}"
        data = {"version": entry.version, "memo": "새 메모", key: line.key}
        self.assertEqual(self.client.post(reverse("edit", args=[foreign.pk, entry.pk]), data).status_code, 404)
        self.book.members.update(role="viewer")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.book.members.update(role="editor")
        self.food.parent.active = False
        self.food.parent.save()
        for invalid in (self.cash, self.book.accounts.get(name="급여"), foreign.accounts.get(name="외식"),
                        self.book.accounts.get(name="카페"), self.book.accounts.get(name="금융")):
            response = self.client.post(url, {**data, key: f"a{invalid.pk}"})
            self.assertTrue(response.context["form"].has_error(key))
        self.assertContains(self.client.get(url), "기존 분류 유지")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.memo, "새 메모")
        self.assertEqual(entry.lines.get(pk=line.pk).account, self.food)

    def test_settled_prepaid_transfer_with_and_without_extra(self):
        prepaid = self.book.accounts.create(name="선불카드", kind="voucher")
        entries = [services.record(self.book, self.user, "transfer", DAY, "충전", [
            [(f"a{prepaid.pk}", 10000)], [(f"c{self.card.pk}", 10000)]],
            extra=extra, extra_category=f"a{self.food.pk}") for extra in (-500, 0)]
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 19500, DAY)
        target = self.book.accounts.get(name="교통", parent__name="여행")
        for entry in entries:
            data = {"version": entry.version, "memo": "선불 충전"}
            edit = self.url("edit", entry.pk)
            if entry.extra:
                self.assertContains(self.client.get(edit), "추가 지출 분류 · -500원")
                data[f"category_{entry.extra.pk}"] = f"a{target.pk}"
            else:
                self.assertNotContains(self.client.get(edit), "<select name=\"category_")
            self.assertEqual(self.client.post(edit, data).status_code, 302)
            entry.refresh_from_db()
            self.assertEqual((entry.amount, entry.memo), (10000, "선불 충전"))
        self.assertEqual(entries[0].extra.account, target)
        self.assertEqual(next(services.bills([self.card])).charge, 19500)

    def test_reset_requires_specific_confirmation_before_any_writes(self):
        entry = self.adjusted_purchase()
        edit = self.url("edit", entry.pk)
        data = self.purchase_data(16000, months=2, version=entry.version)
        pending = self.client.post(edit, data)
        self.assertContains(pending, "저장 전 청구 내역을 확인하세요")
        change = pending.context["change"]
        self.assertEqual(len(change.reasons), 2)
        self.assertEqual(change.before[self.card][0][1:], (5500, 400, 123))
        self.assertEqual(change.after[self.card][0][1:], (8000, 400, 0))
        tampered = self.purchase_data(17000, months=2, version=entry.version, confirm_schedule=change.token)
        self.assertContains(self.client.post(edit, tampered), 'name="confirm_schedule"')
        self.assertContains(self.client.post(edit, dict(data, confirm_schedule="1")), 'name="confirm_schedule"')
        with self.assertRaises(services.ScheduleChange):
            services.record(self.book, self.user, "expense", DAY, "",
                            [[(data["left"], 16000)], [(data["right"], 16000)]], entry.pk, entry.version,
                            months=2, discount=1000)
        version = entry.version
        entry.refresh_from_db()
        self.assertEqual((entry.amount, entry.version), (12000, version))
        self.assertEqual([b.usage for b in services.bills([self.card])], [5223, 5945])
        self.assert_preview_saved(entry, data, confirm=True)
        self.assertEqual([b.usage for b in services.bills([self.card])], [7600, 7400])
        self.assertEqual(entry.adjustments.count(), 1)
        self.assertContains(self.client.post(edit, dict(data, confirm_schedule=change.token)), "이미 변경된 거래")

    def test_only_affected_installment_amounts_are_recalculated(self):
        entry = self.adjusted_purchase()
        cafe = self.book.accounts.get(name="카페")
        self.assert_preview_saved(entry, self.purchase_data(months=2, memo="메모", left=f"a{cafe.pk}"))
        self.assert_preview_saved(entry, self.purchase_data(months=2, discount=800), confirm=True)
        self.assertEqual([r[1:] for r in services.charge_rows(entry, self.card.pk)], [(5500, 800, 123), (6500, 0, 45)])
        self.assert_preview_saved(entry, self.purchase_data(months=2, discount=800, rate="12"), confirm=True)
        rows = services.charge_rows(entry, self.card.pk)
        self.assertEqual([r[1:3] for r in rows], [(5500, 800), (6500, 0)])
        self.assertTrue(all(p.manual_month for p, *_ in rows))
        first, last = (p.statement.due for p, *_ in rows)
        self.assertEqual([r[3] for r in rows], [12000 * 12 * (first - DAY).days // 36500,
                                                6500 * 12 * (last - first).days // 36500])

    def test_card_and_term_changes_require_review_and_keep_remaining_months(self):
        entry = self.adjusted_purchase()
        self.assert_preview_saved(entry, self.purchase_data(months=1), confirm=True)
        self.assertEqual(self.card.statements.get().month, date(2027, 3, 1))
        other = self.credit_card("다른 카드")
        self.assert_preview_saved(entry, self.purchase_data(card=other), card=other, confirm=True)
        self.assertFalse(self.card.statements.exists())
        self.assertEqual(other.statements.get().month, date(2027, 1, 1))
        self.assertFalse(other.lines.filter(manual_month=True).exists())

    def test_automatic_months_shift_and_user_adjusted_zero_fee_is_protected(self):
        entry = self.assert_preview_saved(None, self.purchase_data(months=2, rate="12"))
        rows = services.charge_rows(entry, self.card.pk)
        self.assertTrue(rows[0][3])
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, [
            (rows[0][0].statement.month, 6000, 1000, 0), (date(2027, 4, 1), 6000, 0, rows[1][3])])
        entry.refresh_from_db()
        self.assert_preview_saved(entry, self.purchase_data(months=2, rate="12", date=date(2027, 1, 3)), confirm=True)
        self.assertEqual([(p.statement.month, p.manual_month) for p, *_ in services.charge_rows(entry, self.card.pk)],
                         [(date(2027, 2, 1), False), (date(2027, 4, 1), True)])

    def test_manual_month_and_discount_follow_the_purchase(self):
        sides = [[(f"a{self.food.pk}", 50000)], [(f"c{self.card.pk}", 50000)]]
        entry = services.record(self.book, self.user, "expense", DAY, "", sides, discount=500)
        old = entry.adjustments.get()
        month = date(2027, 2, 1)
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, [(month, 50000, 500, 0)])
        self.assertEqual(self.card.statements.get().month, month)
        self.card.closing_day = 20
        self.card.save()
        services.reschedule(self.card, self.user)
        self.assertEqual(next(services.bills([self.card])).usage, 49500)
        entry.refresh_from_db()
        saved = services.record(self.book, self.user, "expense", DAY, "메모", sides,
                                entry.pk, entry.version, discount=500)
        self.assertEqual(saved.adjustments.get().pk, old.pk)
        self.assertEqual(self.card.statements.get().month, month)
        services.revise(self.book, self.user, entry.pk, self.card.pk, saved.version,
                        [(date(2027, 1, 1), 50000, 500, 0)])
        self.assertFalse(self.card.lines.filter(manual_month=True).exists())
        self.assertEqual(self.card.statements.get().month, date(2027, 1, 1))
        self.book.members.update(role="viewer")
        url = self.url("schedule", self.card.pk, entry.pk)
        self.assertEqual(self.client.post(url, {}).status_code, 403)
