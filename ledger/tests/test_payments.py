from datetime import date, timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.urls import reverse

from .. import services
from ..models import Book, Membership, business_day
from .base import DAY, LedgerTestCase


class PaymentsTests(LedgerTestCase):
    @patch("ledger.views.timezone.localdate", return_value=date(2025, 12, 31))
    def test_payments_extend_only_through_the_adjusted_due_date(self, _today):
        for name in ("첫째", "둘째"):
            self.spend(day=date(2028, 11, 30), card=self.credit_card(name, due=31))
        url = self.url("statements") + "?month=2028-12-01"
        page = self.client.get(url)
        batch, = page.context["issuers"][0]["batches"]
        due = batch["due"]
        self.assertEqual(due, date(2029, 1, 2))
        self.assertContains(page, f'max="{due}"')
        bill = self.url("bill", batch["unpaid"][0].pk)
        self.assertContains(self.client.get(bill), f'max="{due}"')
        invalid = due + timedelta(days=1)
        self.client.post(url, dict(version=batch["version"], date=invalid))
        data = dict(bank=self.bank.pk, amount=100, date=invalid)
        self.assertTrue(self.client.post(bill, data).context["form"].has_error("date"))
        self.assertFalse(self.book.entries.filter(kind="payment").exists())
        self.assertRedirects(self.client.post(url, dict(version=batch["version"], date=due)), url)
        payment = self.book.entries.get(kind="payment", date=due)
        self.assertRedirects(self.client.post(self.url("cancel", payment.pk), {"version": 1}), url)
        self.assertRedirects(self.client.post(bill, dict(data, date=due)), bill)

    def test_bill_and_balances_exclude_foreign_transactions(self):
        self.spend(100)
        bill = self.card.statements.get()
        other = Book.objects.create(name="다른 장부")
        entry = other.entries.create(kind="expense", date=DAY, memo="다른 장부 메모",
                                     author=self.user, editor=self.user)
        entry.lines.create(account=self.card.liability, card=self.card, statement=bill, amount=-3000)
        entry.lines.create(account=self.bank, amount=3000)
        Membership.objects.create(user=self.user, book=other, role="editor")
        for name in ("detail", "edit", "copy"):
            self.assertEqual(self.client.get(reverse(name, args=[other.pk, entry.pk])).status_code, 404)
        delete_url = reverse("delete_entry", args=[other.pk, entry.pk])
        self.assertEqual(self.client.post(delete_url, {"version": entry.version}).status_code, 404)
        history = self.client.get(reverse("history", args=[other.pk]), {"period": "all"})
        self.assertNotContains(history, entry.memo)
        page = self.client.get(self.url("bill", bill.pk))
        self.assertNotContains(page, "다른 장부 메모")
        self.assertEqual(page.context["row"].usage, 100)
        summary = services.balances(self.book, DAY)
        self.assertEqual((summary["total"], summary["debt"]), (0, 100))
        with self.assertRaises(ValidationError):
            services.pay(self.book, self.user, bill.pk, self.bank, 101, DAY)

    def test_payout_limited_to_unused_credit_and_move_refund(self):
        refund = self.spend(-4000)
        self.spend(1000, date(2027, 1, 10))
        row = next(services.bills([self.card]))
        self.assertEqual(row.refundable, 3000)
        url = self.url("bill", row.pk)
        self.assertContains(self.client.get(url), "초과 환불 입금")
        data = dict(action="payout", amount=3000, date=DAY, bank=self.bank.pk)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertTrue(self.client.post(url, data).context["form"].errors)
        payout = self.book.entries.get(kind="payout")
        self.assertEqual(payout.memo, "신용 2027-01 초과 환불 입금")
        services.eliminate(self.book, payout.pk, payout.version, cancel=True)
        services.revise(self.book, self.user, refund.pk, self.card.pk, refund.version,
                        [(date(2027, 2, 1), 4000, 0, 0)])
        self.assertEqual(next(services.bills([self.card])).usage, -3000)
        self.assertEqual(refund.amount, -4000)

    def test_partial_payout_stale_form(self):
        self.spend(-4000)
        url = self.url("bill", self.card.statements.get().pk)
        data = dict(action="payout", amount=1000, date=DAY, bank=self.bank.pk,
                    snapshot=self.client.get(url).context["snapshot"])
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertContains(self.client.post(url, data), "정산 내역이 변경")
        self.assertEqual(next(services.bills([self.card])).refundable, 3000)

    def test_closed_statement_and_later_refund(self):
        self.spend(100)
        first = self.card.statements.get()
        services.pay(self.book, self.user, first.pk, self.bank, 100, DAY)
        self.spend(-40, date(2027, 1, 10))
        self.spend(55, date(2027, 2, 10))
        rows = list(services.bills([self.card]))
        self.assertEqual([r.outstanding for r in rows], [0, 0, 15])
        with patch("ledger.models.business_day", return_value=date(2027, 3, 18)):
            self.assertEqual(rows[0].due, date(2027, 1, 14))
            self.assertEqual(rows[-1].due, date(2027, 3, 18))

    def test_card_close_boundary_and_cancel_across_books(self):
        self.card.closing_day, self.card.due_day = 10, 23
        self.card.save()
        self.spend(100, date(2026, 12, 10))
        self.spend(50, date(2026, 12, 11))
        first, second = self.card.statements.all()
        self.assertEqual(first.end + timedelta(days=1), second.start)
        self.assertEqual((first.month, second.month), (date(2026, 12, 1), date(2027, 1, 1)))
        other = Book.objects.create(name="다른 장부")
        Membership.objects.create(user=self.user, book=other, role="editor")
        self.assertEqual(self.client.get(reverse("bill", args=[other.pk, first.pk])).status_code, 404)
        bank = other.accounts.create(kind="bank", name="다른 계좌")
        opening = services.set_opening(bank, self.user, 100, DAY)
        detail = reverse("detail", args=[other.pk, opening.pk])
        back = self.client.get(detail, {"source": "bill", "bill": first.pk}).context["back_url"]
        self.assertEqual(back, f'{reverse("history", args=[other.pk])}?month={DAY}#transaction-{opening.pk}')
        result = self.client.post(self.url("bill", first.pk), {"bank": bank.pk, "amount": 100, "date": DAY})
        self.assertTrue(result.context["form"].has_error("bank"))
        payment = services.pay(self.book, self.user, first.pk, self.bank, 100, DAY)
        self.assertEqual(self.client.post(reverse("cancel", args=[other.pk, payment.pk]),
                                         {"version": 1}).status_code, 404)
        self.assertTrue(self.book.entries.filter(pk=payment.pk).exists())

    def test_issuer_totals_and_batch_eligibility(self):
        bank = self.book.accounts.create(kind="bank", name="별도 통장")
        self.spend(100)
        self.spend(200, card=self.credit_card("같은 조건"))
        self.spend(300, card=self.credit_card("다른 통장", bank=bank))
        self.spend(400, card=self.credit_card("다른 날", due=19))
        self.spend(500, card=self.credit_card("다른 카드사", issuer="삼성카드"))
        self.spend(600, date(2027, 1, 2))
        paid = self.credit_card("완납")
        self.spend(700, card=paid)
        services.pay(self.book, self.user, paid.statements.get().pk, self.bank, 700, DAY)
        page = self.client.get(self.url("statements"), {"month": "2027-01-01"})
        self.assertContains(page, ">일괄 납부</button>", count=1)
        self.assertContains(page, 'data-issuer="삼성카드"')
        self.assertEqual(page.context["charge"], 2200)
        first, second = page.context["issuers"]
        self.assertEqual((first["issuer"], first["charge"], first["paid"], first["outstanding"]),
                         ("신한카드", 1700, 700, 1000))
        self.assertEqual([b["amount"] for b in first["batches"]], [300, 300, 400])
        self.assertEqual(second["outstanding"], 500)
        self.assertNotIn("version", second["batches"][0])

    def test_batch_uses_adjusted_due_and_original_month_for_custom_issuer(self):
        for day in (30, 31):
            self.spend(card=self.credit_card(f"지역 {day}", issuer="지역은행", due=day))
        self.spend(card=self.credit_card("동네", issuer="동네은행", due=31))
        page = self.client.get(self.url("statements"), {"month": "2027-01-01"})
        first, second = page.context["issuers"]
        batch, = first["batches"]
        self.assertEqual((batch["due"], batch["amount"]), (date(2027, 2, 1), 200))
        self.assertNotIn("version", second["batches"][0])
        with self.assertRaises(ValidationError):
            services.pay_batch(self.book, self.user, date(2027, 2, 1), batch["version"], batch["due"])
        payment = services.pay_batch(self.book, self.user, date(2027, 1, 1), batch["version"], batch["due"])
        self.assertEqual(payment.memo, "지역은행 2027-01 대금 일괄 납부")

    def test_batch_payment_and_cancel_keep_individual_payments(self):
        other = self.credit_card("추가")
        self.spend(12000)
        self.spend(6000, card=other)
        self.spend(-1000, card=other)
        row = self.card.statements.get()
        services.pay(self.book, self.user, row.pk, self.bank, 2000, DAY)
        url = self.url("statements") + "?month=2027-01-01"
        page = self.client.get(url)
        self.assertContains(page, "미납 2건 · 15,000원")
        self.assertContains(page, 'value="2027-01-14"')
        data = dict(version=page.context["issuers"][0]["batches"][0]["version"], date="2027-01-16")
        self.assertRedirects(self.client.post(url, data), url)
        payment = self.book.entries.get(kind="payment", date=data["date"])
        self.assertCountEqual(payment.lines.values_list("account_id", "amount"), [
            (self.card.liability_id, 10000), (other.liability_id, 5000), (self.bank.pk, -15000)])
        self.assertEqual([(r.outstanding, r.settled_due) for r in services.bills([self.card, other])],
                         [(0, date(2027, 1, 14))] * 2)
        self.assertContains(self.client.post(url, data, follow=True), "납부 대상이나 금액이 변경")
        self.assertEqual(self.book.entries.filter(kind="payment").count(), 2)
        for path in (self.url("detail", payment.pk), self.url("bill", row.pk)):
            self.assertContains(self.client.get(path), "일괄 납부 전체 취소")
        self.assertRedirects(self.client.post(self.url("cancel", payment.pk), {"version": 1}), url)
        self.assertEqual([(r.outstanding, r.settled_due) for r in services.bills([self.card, other])],
                         [(10000, None), (5000, None)])

    def test_batch_payment_rejects_stale_or_unauthorized_request_and_rolls_back(self):
        self.spend()
        other = self.credit_card("추가", started=DAY)
        self.spend(card=other)
        url = self.url("statements") + "?month=2027-01-01"
        version = self.client.get(url).context["issuers"][0]["batches"][0]["version"]
        data = dict(version=version, date=DAY)
        self.book.members.update(role="viewer")
        self.assertNotContains(self.client.get(url), "일괄 납부")
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.book.members.update(role="editor")
        with self.assertRaises(ValidationError):
            services.pay_batch(Book.objects.create(name="다른 장부"), self.user, date(2027, 1, 1), version, DAY)
        self.assertContains(self.client.post(url, dict(data, date=DAY - timedelta(days=1)), follow=True), "시작일부터")
        with patch("ledger.services.reconcile", side_effect=ValidationError("정산 실패")):
            self.assertContains(self.client.post(url, data, follow=True), "정산 실패")
        self.spend(-10)
        self.spend(10, card=other)
        for token in [version, "", "잘못된 요청"]:
            self.assertContains(self.client.post(url, dict(data, version=token), follow=True), "최신 청구 내역")
        self.assertFalse(self.book.entries.filter(kind="payment").exists())
        self.assertEqual([r.outstanding for r in services.bills([self.card, other])], [90, 110])

    def test_payment_lock_and_undo(self):
        entry = self.spend(24500)
        row = self.card.statements.get()
        url = self.url("bill", row.pk)
        paid_day = date(2027, 1, 16)
        data = dict(bank=self.bank.pk, amount=15000, date=paid_day)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.get(url).context["row"].outstanding, 9500)
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(self.client.post(url, dict(data, amount=9500)).status_code, 302)
        self.assertEqual(self.client.get(url).context["row"].outstanding, 0)
        row.refresh_from_db()
        self.assertEqual(row.settled_due, date(2027, 1, 14))
        self.assertEqual(services.balances(self.book, paid_day)["net"], -24500)
        self.assertEqual(services.balances(self.book, paid_day)["debt"], 0)
        with self.assertRaises(ValidationError):
            self.spend()
        with self.assertRaises(ValidationError):
            services.eliminate(self.book, entry.pk, 1)
        history = self.client.get(self.url("history"), dict(month=paid_day))
        self.assertEqual((history.context["expense"], history.context["transfer"]), (0, 24500))
        last = self.book.entries.filter(kind="payment").first()
        self.assertEqual(last.date, paid_day)
        self.assertEqual(self.client.post(self.url("cancel", last.pk), {"version": 1}).status_code, 302)
        self.assertTrue(self.book.entries.get(pk=entry.pk).editable)
        self.assertEqual(self.client.get(url).context["row"].outstanding, 9500)

    def test_refund_credit(self):
        self.spend(100)
        self.spend(-130)
        self.spend(10, date(2027, 1, 1))
        self.spend(60, date(2027, 2, 1))
        rows = list(services.bills([self.card]))
        self.assertEqual([(r.carried, r.outstanding) for r in rows], [(30, 0), (20, 0), (0, 40)])
        self.assertEqual(services.balances(self.book, date(2027, 2, 1))["debt"], 40)
        self.assertEqual(self.client.get(self.url("history"), {"month": DAY}).context["expense"], -30)

    def test_refund_after_partial_payment(self):
        self.spend(100)
        first = self.card.statements.get()
        services.pay(self.book, self.user, first.pk, self.bank, 60, DAY)
        self.spend(-70)
        self.spend(80, date(2027, 1, 10))
        first, second = services.bills([self.card])
        self.assertEqual((first.outstanding, first.carried, second.outstanding), (0, 30, 50))
        with self.assertRaises(ValidationError):
            services.pay(self.book, self.user, second.pk, self.bank, 51, date(2027, 2, 1))
        self.assertEqual(services.balances(self.book, date(2027, 2, 1))["net"], -110)

    def test_billing_month_and_holidays(self):
        for before, after in [
            ("2024-05-01", "2024-05-02"), ("2024-05-04", "2024-05-07"),
            ("2025-01-25", "2025-01-31"), ("2026-12-31", "2026-12-31"),
            ("2027-01-31", "2027-02-01"), ("2022-12-31", "2023-01-02"),
        ]:
            self.assertEqual(business_day(date.fromisoformat(before)), date.fromisoformat(after))
        self.card.due_day = 31
        self.card.save()
        self.spend(90)
        bill = self.card.statements.get()
        self.assertEqual((bill.month, bill.due), (date(2027, 1, 1), date(2027, 2, 1)))
        self.spend(50, date(2024, 1, 31))
        self.assertEqual(self.card.statements.first().scheduled, date(2024, 2, 29))
