from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db.models import Sum

from .. import services
from ..forms import Won
from ..models import Transaction
from ..views import month_calendar
from .base import DAY, LedgerTestCase


class TransactionsTests(LedgerTestCase):
    def test_won_grouping_and_validation(self):
        price = Won(required=False)
        self.assertIsNone(price.clean(""))
        for value in (0, 999, 1000, 1234567, services.MAX_WON):
            self.assertEqual(price.clean(str(value)), value)
            self.assertEqual(price.clean(f"{value:,}"), value)
            self.assertEqual(price.widget.format_value(value), f"{value:,}")
        for invalid in ("1,00", ",100", "1,,000", "1000,000", "1,000.00", "-1,000", "1e3",
                        f"{services.MAX_WON + 1:,}"):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                price.clean(invalid)

    def test_signed_won_validation(self):
        amount = self.client.get(self.url("accounts_add")).context["form"].fields["initial_amount"]
        self.assertEqual(amount.clean(str(-services.MAX_WON)), -services.MAX_WON)
        self.assertEqual(amount.widget.format_value("-1234567"), "-1,234,567")
        for invalid in ("-", "--1", "1-2", "-1,00", "-1.5", "-1e3", f"{-services.MAX_WON - 1:,}"):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                amount.clean(invalid)

    def test_create_edit_copy_delete_filter(self):
        data = dict(kind="expense", date=DAY, memo="첫 줄\n둘째 줄", amount=100,
                    left=[f"a{self.food.pk}", f"a{self.book.accounts.get(name='카페').pk}"],
                    left_amount=[70, 30], right=[f"c{self.card.pk}", f"a{self.cash.pk}"], right_amount=[80, 20])
        self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        entry = self.book.entries.get()
        self.assertEqual(entry.lines.count(), 4)
        self.assertEqual(entry.lines.aggregate(s=Sum("amount"))["s"], 0)
        self.assertEqual(entry.date, DAY)
        self.assertNotIn("title", [f.name for f in Transaction._meta.fields])
        self.assertEqual(services.balances(self.book, DAY)["net"], -100)
        self.assertContains(self.client.get(self.url("detail", entry.pk)), "첫 줄<br>둘째 줄")
        params = dict(month=DAY, category=self.food.parent_id, card=self.card.pk,
                      account=self.cash.pk, minimum=99, maximum=101, memo="둘째")
        self.assertEqual(self.client.get(self.url("history"), params).context["expense"], 100)
        self.assertEqual(self.client.get(self.url("history"), dict(params, maximum=99)).context["expense"], 0)
        copy = self.client.get(self.url("copy", entry.pk))
        self.assertEqual(copy.context["form"]["amount"].value(), 100)
        self.assertRedirects(self.client.post(self.url("copy", entry.pk), data), self.url("write") + f"?date={DAY}")
        data.update(amount=110, left_amount=[80, 30], right_amount=[80, 30], version=1)
        edit = self.url("edit", entry.pk)
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        self.assertContains(self.client.post(edit, data), "이미 변경된 거래")
        self.assertEqual(services.balances(self.book, DAY)["net"], -210)
        self.client.post(self.url("delete_entry", entry.pk), dict(version=1))
        self.assertEqual(self.book.entries.count(), 2)
        self.client.post(self.url("delete_entry", entry.pk), dict(version=2))
        self.assertEqual(services.balances(self.book, DAY)["net"], -100)

    def test_transfer_cost_opens_for_field_errors(self):
        url = self.url("write")
        self.assertContains(self.client.get(url), '<details id="transfer-cost" hidden>')
        data = dict(kind="transfer", date=DAY, amount=10000, left=f"a{self.cash.pk}", left_amount=10000,
                    right=f"a{self.bank.pk}", right_amount=10000, extra=300, extra_category=f"a{self.food.pk}")
        for changes in ({"extra": "1,00"}, {"extra_category": f"a{self.cash.pk}"}):
            with self.subTest(changes=changes):
                response = self.client.post(url, data | changes)
                self.assertContains(response, '<details id="transfer-cost" hidden open>')
        self.assertFalse(self.book.entries.exists())

    def test_signed_income_and_transfer_costs(self):
        salary = self.book.accounts.get(name="급여")
        for n in (10000, -1000):
            data = dict(kind="income", date=DAY, amount=n, left=f"a{self.bank.pk}", left_amount=abs(n),
                        right=f"a{salary.pk}", right_amount=abs(n))
            self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        self.assertEqual(self.bank.lines.aggregate(Sum("amount"))["amount__sum"], 9000)
        self.spend(30000)
        self.spend(-12000)
        url = self.url("history")
        page = self.client.get(url, {"month": DAY})
        self.assertEqual((page.context["income"], page.context["expense"]), (9000, 18000))
        self.assertEqual(len(self.client.get(url, {"month": DAY, "maximum": -1}).context["transactions"]), 2)
        voucher = self.book.accounts.create(kind="voucher", name="선불")
        for n, cost in [(10000, 300), (100000, 800), (40000, -2800)]:
            data = dict(kind="transfer", date=DAY, amount=n, left=f"a{voucher.pk}", left_amount=n,
                        right=f"c{self.card.pk}", right_amount=n, extra=cost, extra_category=f"a{self.food.pk}")
            self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        total = self.client.get(url, {"month": DAY}).context
        self.assertEqual((total["expense"], total["transfer"]), (16300, 150000))
        calendar = self.client.get(self.url("entry_calendar"), {"month": DAY})
        self.assertContains(calendar, "지출 16,300원 수입 9,000원 이체 150,000원")
        with self.assertNumQueries(1):
            monthly = month_calendar(self.book, DAY)["totals"]
        self.assertEqual(monthly, [("expense", "지출", 16300), ("income", "수입", 9000), ("transfer", "이체", 150000)])
        self.assertEqual(next(services.bills([self.card])).usage, 166300)
        entry = self.book.entries.first()
        for name in ("copy", "edit"):
            ctx = self.client.get(self.url(name, entry.pk)).context
            self.assertEqual(ctx["payload"]["rows"][1][0][1], 40000)
            self.assertEqual(ctx["form"].initial["extra"], -2800)
        for change in [dict(extra=-40000), dict(left=f"a{self.cash.pk}"), dict(extra_category=f"a{salary.pk}")]:
            self.assertTrue(self.client.post(self.url("write"), dict(data, **change)).context["form"].errors)

    def test_negative_expense_refunds_and_can_change_sign(self):
        url = self.url("write")
        self.assertEqual(list(self.client.get(url).context["form"].fields["kind"].choices),
                         [("expense", "지출"), ("income", "수입"), ("transfer", "이체")])
        self.spend(30000)
        data = dict(kind="expense", date=DAY, amount="-12,000", left=f"a{self.food.pk}",
                    right=f"c{self.card.pk}", left_amount="12,000", right_amount="12,000")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        entry = self.book.entries.get(memo="")
        self.assertEqual((entry.kind, entry.amount), ("expense", -12000))
        self.assertEqual(entry.lines.get(account=self.food).amount, -12000)
        self.assertEqual(entry.lines.get(card=self.card).amount, 12000)
        self.assertEqual(next(services.bills([self.card])).outstanding, 18000)
        history = self.client.get(self.url("history"), dict(month=DAY, kind="expense"))
        self.assertEqual(history.context["expense"], 18000)
        self.assertNotContains(history, 'value="refund"')
        for page in (self.client.get(url, {"date": DAY}), history):
            self.assertContains(page, "<small>지출</small>-12,000원")
        self.assertContains(self.client.get(self.url("detail", entry.pk)), '<strong class="expense">-12,000원</strong>')
        edit = self.url("edit", entry.pk)
        self.assertEqual(self.client.post(edit, dict(data, amount=12000, version=1)).status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.kind, "expense")
        self.assertEqual(next(services.bills([self.card])).outstanding, 42000)
        self.assertEqual(self.client.post(edit, dict(data, version=2)).status_code, 302)
        self.assertEqual(next(services.bills([self.card])).outstanding, 18000)

    def test_split_refund_edit_and_copy_use_negative_total(self):
        left = [f"a{self.food.pk}", f"a{self.book.accounts.get(name='카페').pk}"]
        right = [f"a{self.cash.pk}", f"a{self.bank.pk}"]
        data = dict(kind="expense", date=DAY, amount="-10,000", left=left, left_amount=[6000, 4000],
                    right=right, right_amount=[8000, 2000])
        self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        entry = self.book.entries.get()
        self.assertEqual((entry.kind, entry.amount), ("expense", -10000))
        self.assertEqual(entry.lines.get(account=self.cash).amount, 8000)
        self.assertEqual(entry.lines.get(account=self.bank).amount, 2000)
        detail = self.client.get(self.url("detail", entry.pk))
        positions = [detail.text.index(f"<strong>{amount:,}원</strong>") for amount in (8000, 2000, 6000, 4000)]
        self.assertEqual(positions, sorted(positions))
        history = self.client.get(self.url("history"), dict(month=DAY, category=self.food.pk, minimum="-10,000",
                                                            maximum="-10,000", account=self.bank.pk))
        self.assertEqual(history.context["expense"], -10000)
        for action in ("edit", "copy"):
            url = self.url(action, entry.pk)
            page = self.client.get(url)
            self.assertEqual(page.context["form"]["kind"].value(), "expense")
            self.assertContains(page, 'value="-10,000"')
            self.assertEqual(page.context["payload"]["rows"],
                             [list(zip(left, data["left_amount"])), list(zip(right, data["right_amount"]))])
            self.assertEqual(self.client.post(url, dict(data, version=1)).status_code, 302)
        self.assertEqual(self.book.entries.filter(kind="expense").count(), 2)
        self.assertEqual(services.balances(self.book, DAY)["total"], 20000)

    def test_negative_expense_rejects_invalid_amounts_and_types(self):
        url = self.url("write")
        data = dict(kind="expense", date=DAY, amount="-100", left=f"a{self.food.pk}", left_amount=100,
                    right=f"a{self.cash.pk}", right_amount=100)
        for invalid in (dict(kind="transfer"), dict(amount=0), dict(amount="-0"),
                        dict(amount="-1,00"), dict(amount=-services.MAX_WON - 1)):
            response = self.client.post(url, dict(data, **invalid))
            self.assertTrue(response.context["form"].has_error("amount"))
        self.assertContains(self.client.post(url, dict(data, right_amount=-100)), "1원 이상")
        for invalid in (dict(kind="refund"), dict(left_amount=99),
                        dict(left=[data["left"], f"a{self.book.accounts.get(name='카페').pk}"], left_amount=[150, -50])):
            response = self.client.post(url, dict(data, **invalid))
            self.assertTrue(response.context["form"].errors)
            self.assertContains(response, 'value="-100"')
        self.assertFalse(self.book.entries.exists())

    def test_rollback_unbalanced_and_invalid(self):
        for value in [0, 1, -100, 100.5]:
            with self.assertRaises(ValidationError):
                services.record(self.book, self.user, "expense", DAY, "", [
                    [(f"a{self.food.pk}", 100)], [(f"c{self.card.pk}", value)]])
        self.assertFalse(self.card.statements.exists())
        self.assertFalse(self.book.entries.exists())
        with patch("ledger.services.Posting.objects.bulk_create", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.spend()
        self.assertFalse(self.book.entries.exists())
        self.assertFalse(self.card.statements.exists())

    def test_record_rejects_mixed_signs_and_negative_transfers(self):
        food, cafe = f"a{self.food.pk}", f"a{self.book.accounts.get(name='카페').pk}"
        cash, bank = f"a{self.cash.pk}", f"a{self.bank.pk}"
        salary = f"a{self.book.accounts.get(name='급여').pk}"
        for kind, left, right in [
            ("expense", [(food, 150), (cafe, -50)], [(bank, 100)]),
            ("expense", [(food, -100)], [(bank, -150), (cash, 50)]),
            ("income", [(bank, -100)], [(salary, 100)]),
            ("transfer", [(bank, -100)], [(cash, -100)]),
            ("refund", [(food, 100)], [(cash, 100)]),
        ]:
            with self.subTest(kind=kind, left=left), self.assertRaises(ValidationError):
                services.record(self.book, self.user, kind, DAY, "", [left, right])
        self.assertFalse(self.book.entries.exists())

    def test_split_validation_and_history_order(self):
        data = dict(kind="expense", left=f"a{self.food.pk}", right=f"c{self.card.pk}",
                    left_amount=100, right_amount=100, amount=100, date=DAY)
        for invalid in [dict(amount="100.15"), dict(right_amount=90), dict(kind="opening"),
                        dict(left_amount=[50, 50]), dict(right=f"a{self.card.liability_id}")]:
            self.assertEqual(self.client.post(self.url("write"), dict(data, **invalid)).status_code, 200)
        self.assertFalse(self.book.entries.exists())
        first = self.spend(10)
        last = self.spend(40)
        page = self.client.get(self.url("history"), {"month": DAY, "minimum": 1})
        self.assertEqual(list(page.context["transactions"]), [last, first])

    def test_render(self):
        entry = self.spend()
        for name in ["write", "history", "assets", "statements", "cards", "accounts",
                     "categories", "accounts_add", "categories_add", "cards_add"]:
            self.assertEqual(self.client.get(self.url(name)).status_code, 200)
        for name, pk in [("edit", entry.pk), ("cards_edit", self.card.pk),
                         ("accounts_edit", self.bank.pk), ("categories_edit", self.food.pk)]:
            self.assertEqual(self.client.get(self.url(name, pk)).status_code, 200)
