from datetime import date, timedelta
from unittest.mock import patch

from django.urls import reverse

from .base import DAY, Book, LedgerTestCase, Membership
from .. import billing, services
from ..models import MAX_WON, Posting

REPORTS = ("spending_report", "transaction_report", "annual_report", "asset_report", "card_report")


def key(item):
    return ("c" if item.kind in ("credit", "debit") else "a") + str(item.pk)


class ReportsTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.today = self.enterContext(patch("django.utils.timezone.localdate", return_value=DAY))
        self.salary = self.book.accounts.get(kind="income", name="급여")

    def record(self, kind, left, right, amount, day=DAY, **kwargs):
        return services.record(self.book, self.user, kind, day, "메모 <br>",
                               [[(key(left), amount)], [(key(right), amount)]], **kwargs)

    def report(self, name, **params):
        response = self.client.get(self.url(name + "_report"), params)
        self.assertEqual(response.status_code, 200)
        return response.context

    def test_split_card_discounts_and_remaining_installments(self):
        other = self.credit_card("다른 신용")
        terms = {key(self.card): dict(months=2, rate=None, discount=500),
                 key(other): dict(months=3, rate=None, discount=100)}
        entry = services.record(self.book, self.user, "expense", DAY, "여러 카드", [
            [(key(self.food), 10000)], [(key(self.card), 4000), (key(other), 6000)]], card_terms=terms)
        spending = self.report("spending")
        self.assertEqual(spending["top"], [(entry, 9400)])
        self.assertEqual(spending["payments"]["total"], 9400)
        self.assertEqual(spending["groups"]["total"], 9400)
        self.assertEqual({card: [row["charge"] for row in rounds]
                          for _, card, rounds, _ in self.report("card")["installments"]},
                         {self.card: [1500, 2000], other: [1900, 2000, 2000]})

    def test_empty_viewer_safe_methods_menu_and_book_access(self):
        other = Book.objects.create(name="다른 장부")
        for name in REPORTS:
            self.assertEqual(self.client.post(self.url(name)).status_code, 405)
        Membership.objects.filter(book=self.book).update(role="viewer")
        for name in REPORTS:
            response = self.client.get(self.url(name))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'aria-current="page"')
            body = response.content.decode()
            self.assertLess(body.index("<p>보고서"), body.index(self.url(name)))
            self.assertLess(body.index(self.url(name)), body.index("<p>관리"))
            if name in ("transaction_report", "card_report"):
                self.assertNotContains(response, "chart.umd")
            self.assertEqual(self.client.get(reverse(name, args=[other.pk])).status_code, 404)
        self.assertIsNone(self.report("annual")["averages"]["net"])
        self.assertEqual(self.report("spending")["free_days"], DAY.day)

    def test_invalid_or_foreign_filters_and_mixed_book_entries(self):
        other = Book.objects.create(name="다른 장부")
        foreign = other.accounts.get(kind="expense", name="식비")
        for name, params in (
            ("annual", {"year": "2027"}), ("annual", {"year": "bad"}),
            ("transaction", {"category": foreign.pk}), ("spending", {"category": foreign.pk}),
            ("spending", {"category": self.food.pk}),
            ("transaction", {"kind": "income", "category": self.food.parent_id}),
            ("transaction", {"side": "all"}), ("transaction", {"kind": "payment"}),
            ("asset", {"month": "invalid"}), ("spending", {"month": "2027-01-01"}),
        ):
            self.assertEqual(self.client.get(self.url(name + "_report"), params).status_code, 404)
        entry = self.spend()
        Posting.objects.filter(transaction=entry, account=self.food).update(account=foreign)
        self.assertFalse(self.report("spending")["groups"]["rows"])
        self.assertEqual(self.report("transaction")["groups"]["total"], 0)
        self.assertEqual(self.report("annual")["totals"]["expense"], 0)

    def test_foreign_parent_is_not_a_report_or_history_filter(self):
        self.spend()
        foreign = Book.objects.create(name="다른 장부").accounts.create(kind="expense", name="외부 대분류")
        self.food.parent = foreign
        self.food.save()
        for name in ("spending_report", "transaction_report", "history"):
            response = self.client.get(self.url(name))
            self.assertNotContains(response, foreign.name)
            self.assertNotContains(response, self.food.name)

    def test_same_period_prior_only_refunds_future_and_purchase_days(self):
        self.today.return_value = date(2024, 3, 31)
        self.record("expense", self.book.accounts.get(name="세금"), self.cash, 500, date(2024, 2, 29))
        self.spend(250, date(2024, 3, 10))
        self.spend(-250, date(2024, 3, 10))
        self.spend(-100, date(2024, 3, 12))
        self.spend(2000, date(2024, 4, 1))
        ctx = self.report("spending")
        self.assertEqual(ctx["prev_end"], date(2024, 2, 29))
        self.assertEqual(ctx["totals"][1], ("expense", "지출", -100, -600))
        self.assertEqual(ctx["free_days"], 30)
        self.assertEqual(ctx["daily_average"], -3)
        self.assertEqual(ctx["groups"]["base"], 0)
        prior, food = ctx["groups"]["rows"]
        self.assertEqual((prior["name"], prior["amount"], prior["change"]), ("세금", 0, -500))
        self.assertEqual((food["amount"], food["count"]), (-100, 3))
        self.assertEqual([len(p["values"]) for p in ctx["graph"]["plots"]], [31, 29])
        self.assertEqual(len(ctx["graph"]["extras"]), 29)
        self.today.return_value = date(2024, 3, 11)
        ctx = self.report("spending")
        self.assertEqual((ctx["prev_end"], ctx["groups"]["total"]), (date(2024, 2, 11), 0))
        self.assertEqual(len(ctx["groups"]["rows"]), 1)
        self.assertEqual(ctx["groups"]["rows"][0]["count"], 2)
        ctx = self.report("spending", month="2024-02-01")
        self.assertEqual((ctx["prev_end"], ctx["end"]), (date(2024, 1, 31), date(2024, 2, 29)))

    def test_split_disabled_direct_usage_and_history(self):
        snack = self.book.accounts.get(name="간식")
        debit = self.book.cards.create(kind="debit", bank=self.bank, name="체크")
        services.record(self.book, self.user, "expense", DAY, "분할",
                        [[(key(self.food), 30), (key(snack), 70)], [(key(debit), 75), (key(self.bank), 25)]])
        old = self.spend(20)
        Posting.objects.filter(transaction=old, account=self.food).update(account=self.food.parent)
        snack.active = False
        snack.save()
        ctx = self.report("transaction")
        row, = ctx["groups"]["rows"]
        self.assertEqual((row["amount"], row["count"], row["share"]), (120, 2, "100.0%"))
        ctx = self.report("transaction", category=self.food.parent_id)
        self.assertEqual([(r["name"], r["amount"]) for r in ctx["groups"]["rows"]],
                         [("간식", 70), ("외식", 30), ("대분류 직접 사용", 20)])
        ctx = self.report("spending")
        self.assertEqual([(r["name"], r["amount"]) for r in ctx["payments"]["rows"]],
                         [("체크카드", 75), ("입출금통장", 25), ("신용카드", 20)])
        self.assertEqual(ctx["top"][0][1], 100)
        food, = ctx["groups"]["rows"]
        self.assertEqual((food["amount"], food["count"]), (120, 2))
        self.assertEqual([(r["name"], r["amount"]) for r in food["children"]["rows"]],
                         [("간식", 70), ("외식", 30), ("대분류 직접 사용", 20)])
        response = self.client.get(self.url("spending_report"))
        self.assertContains(response, f"start=2026-12-01&amp;end=2026-12-12&amp;category={snack.pk}")
        self.assertContains(response, f"category={self.food.parent_id}&amp;direct={self.food.parent_id}")
        params = dict(category=self.food.parent_id, direct=self.food.parent_id, start="2026-12-01", end=DAY)
        history = self.client.get(self.url("history"), params)
        self.assertContains(history, "식비 직접 사용")
        self.assertContains(history, "식비 전체")
        self.assertContains(history, 'type="checkbox" name="direct"')
        self.assertEqual(history.context["expense"], 20)
        # 소분류 선택 시 거래 내역은 해당 분류에 배분한 70원이 아닌 전체 거래 금액을 표시한다.
        snack_history = self.client.get(self.url("history"), {**params, "category": snack.pk})
        self.assertEqual(snack_history.context["expense"], 100)
        self.assertNotContains(snack_history, "식비 직접 사용")
        self.assertEqual(self.client.get(self.url("history"), {**params, "direct": ""}).context["expense"], 120)

    def test_discounts_installments_transfer_extras_and_negative_income_match_history(self):
        self.record("expense", self.food, self.card, 3000, months=3, discount=250, rate=12)
        self.record("income", self.bank, self.salary, -200)
        self.record("transfer", self.cash, self.bank, 1000, extra=80, extra_category=key(self.food))
        self.record("transfer", self.cash, self.bank, 400, extra=-10, extra_category=key(self.food))
        self.spend(4000, DAY + timedelta(days=1))
        ctx = self.report("spending")
        self.assertEqual(ctx["top"][0][1], 2750)
        self.assertEqual(len(ctx["top"]), 1)
        self.assertEqual(ctx["totals"][-1][2], -3020)
        self.assertEqual(ctx["payments"]["total"], 2820)
        self.assertEqual(ctx["payments"]["rows"][1]["amount"], 70)
        history = self.client.get(self.url("history"), dict(start="2026-12-01", end=DAY)).context
        for side, name in (("in", "현금"), ("out", "입출금통장")):
            ctx = self.report("transaction", kind="transfer", side=side)
            for kind in ("income", "expense", "transfer"):
                self.assertEqual(ctx["charts"][kind]["total"], history[kind])
            self.assertEqual(ctx["charts"]["income"]["base"], 0)
            row, = ctx["groups"]["rows"]
            self.assertEqual((row["name"], row["amount"], row["count"]), (name, 1400, 2))
        self.today.return_value = date(2027, 1, 31)
        ctx = self.report("spending")
        self.assertGreater(ctx["payments"]["total"], 0)
        self.assertEqual((ctx["free_days"], ctx["top"]), (31, []))

    def test_annual_averages_gaps_and_nonpositive_income(self):
        services.set_opening(self.cash, self.user, 1200, date(2025, 1, 1))
        self.record("income", self.bank, self.salary, 300, date(2026, 9, 30))
        self.spend(601, date(2026, 11, 1))
        self.spend(100)
        self.spend(9999, DAY + timedelta(days=1))
        ctx = self.report("annual")
        self.assertEqual(ctx["count"], 3)
        self.assertEqual(ctx["averages"], dict(income=100, expense=200, net=-100))
        self.assertEqual(ctx["totals"], dict(income=300, expense=701, net=-401, rate="-133.7%"))
        self.assertFalse(ctx["months"][9]["recorded"])
        self.assertIsNone(ctx["months"][10]["rate"])
        self.assertEqual(ctx["months"][11]["expense"], self.report("spending")["groups"]["total"])
        self.today.return_value = date(2027, 1, 1)
        self.assertEqual(self.report("annual")["count"], 0)
        self.assertEqual(self.report("annual", year=2026)["count"], 4)

    def test_assets_month_ends_opening_closure_and_hidden_transfer(self):
        services.set_opening(self.cash, self.user, 800, date(2025, 12, 31))
        self.bank.show_in_assets = False
        self.bank.save()
        self.record("transfer", self.bank, self.cash, 800, date(2026, 5, 10))
        self.cash.closed = date(2026, 5, 10)
        self.cash.save()
        self.spend(50)
        for show in (False, True):
            ctx = self.report("asset", show_hidden=int(show))
            self.assertEqual((len(ctx["months"]), ctx["baseline"]), (12, date(2025, 12, 31)))
            for row in ctx["months"]:
                same_day = services.balances(self.book, row["day"], show_hidden=show)
                for field in ("total", "debt", "net", "change"):
                    self.assertEqual(row[field], same_day[field])
            self.assertIn(("현금", 800, 0, -800), ctx["changes"])
            self.assertEqual(ctx["months"][-1]["net"], 750 if show else -50)
        self.assertContains(self.client.get(self.url("asset_report"), {"show_hidden": 1}),
                            "date=2026-12-12&amp;show_hidden=1")

    def test_upcoming_uses_bill_due_outstanding_and_unallocated_installments(self):
        entry = self.record("expense", self.food, self.card, 10000, months=5, discount=500)
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, [
            (date(2027, m, 1), 2000, 500 if m == 1 else 0, 75 if m == 1 else 0) for m in (1, 2, 3, 4, 6)
        ])
        bill = self.card.statements.get(month=date(2027, 1, 1))
        services.pay(self.book, self.user, bill.pk, self.bank, 500, DAY)
        other = self.credit_card("다른 카드", issuer="우리카드")
        self.record("expense", self.food, other, 1000, discount=50)
        other.closed = DAY
        other.save()
        other.liability.show_in_assets = False
        other.liability.save()
        self.spend(123, date(2026, 10, 1))
        ctx = self.report("card")
        self.assertEqual((ctx["end"], ctx["amount"], ctx["late"]), (date(2027, 3, 11), 4025, 123))
        due, bank, bills, amount = ctx["upcoming"][0]
        self.assertEqual((due, bank, len(bills), amount), (bill.due, self.bank, 2, 2025))
        self.assertEqual(amount, sum(billing.bill_for(self.book, b.pk).outstanding for b in bills))
        (purchase, card, rounds, last_due), = ctx["installments"]
        self.assertEqual((purchase, card, len(rounds), last_due), (entry, self.card, 5, date(2027, 6, 14)))
        self.assertEqual(rounds[0], dict(number=1, bill=bill, principal=2000, discount=500, fee=75, charge=1575))
        self.assertEqual(self.report("transaction", kind="transfer")["groups"]["rows"][0]["name"], "카드 대금 납부")
        response = self.client.get(self.url("card_report"))
        self.assertContains(response, "일부 납부")
        self.assertContains(response, "마지막 결제 예정일 2027-06-14 (월)")
        self.assertContains(response, "5회차 · 2027-06-14 (월)")

    def test_credits_payout_and_three_month_boundary(self):
        self.spend(-1000, date(2026, 10, 20))
        prior = self.card.statements.get()
        services.payout(self.book, self.user, prior.pk, self.bank, 100, DAY)
        self.spend(1200)
        self.assertEqual(self.report("card")["amount"], 300)
        self.assertEqual(self.report("transaction", kind="transfer")["groups"]["rows"][0]["name"], "초과 환불 입금")
        self.today.return_value = date(2026, 11, 30)
        self.assertEqual(self.report("card")["end"], date(2027, 2, 28))
        self.today.return_value = date(2027, 1, 14)
        self.assertEqual(self.report("card")["amount"], 300)
        self.today.return_value = date(2027, 1, 15)
        self.assertEqual(self.report("card")["late"], 300)

    def test_highest_ten_and_plain_memo(self):
        for amount in [*range(1, 12), MAX_WON]:
            self.record("expense", self.food, self.cash, amount)
        response = self.client.get(self.url("spending_report"))
        self.assertContains(response, "메모 &lt;br&gt;")
        self.assertEqual([n for _, n in response.context["top"]], [MAX_WON, *range(11, 2, -1)])

    def test_chart_data_and_daily_fallback(self):
        self.spend(400, date(2026, 11, 3))
        self.spend(500, date(2026, 12, 2))
        response = self.client.get(self.url("spending_report"))
        self.assertContains(response, "ledger/vendor/chart.umd.min.js")
        self.assertContains(response, "ledger/reports.js")
        self.assertContains(response, 'aria-label="일별 누적 지출"')
        self.assertNotContains(response, "일별 누적 지출 표 보기")
        graph = response.context["graph"]
        self.assertEqual(graph["labels"][-1], "12일")
        self.assertEqual(graph["plots"][0]["values"][:3], ["0", "500", "500"])
        self.assertIsNone(graph["extras"][1]["증감률"])
        self.assertEqual(graph["extras"][-1], {"전월 대비": "+100원", "증감률": "25.0%"})
        self.assertNotContains(self.client.get(self.url("history")), "ledger/reports.js")
        annual = self.report("annual")["graph"]
        self.assertEqual(annual["labels"][-1], "2026-12")
        self.assertIsNone(annual["extras"][-1]["저축률"])
        assets = self.report("asset")["graph"]
        self.assertEqual(assets["labels"][-1], DAY.isoformat())
        self.assertEqual(assets["extras"][-1], {"순자산 전월 대비": "-500원"})

    def test_chart_preserves_exact_totals_and_escapes_names(self):
        name = "테스트</script><script>1</script>"
        category = self.book.accounts.create(kind="expense", name=name)
        for _ in range(11):
            self.record("expense", category, self.cash, MAX_WON)
        total = str(11 * MAX_WON)
        self.assertEqual(self.report("spending")["graph"]["plots"][0]["values"][-1], total)
        response = self.client.get(self.url("transaction_report"))
        self.assertNotContains(response, name)
        self.assertContains(response, r"\u003C/script\u003E")
        item, = response.context["groups"]["slices"]
        self.assertEqual((item["name"], item["amount"], item["count"]), (name, total, 11))

    def test_month_end_holiday_uses_adjusted_due_date(self):
        self.today.return_value = date(2029, 1, 1)
        card = self.credit_card("말일 결제", due=31)
        self.spend(3400, date(2028, 11, 15), card=card)
        ctx = self.report("card")
        (due, bank, bills, amount), = ctx["upcoming"]
        self.assertEqual((due, bank, amount), (date(2029, 1, 2), self.bank, 3400))
        self.assertEqual((bills[0].month, ctx["late"]), (date(2028, 12, 1), 0))

    def test_positive_base_and_drill_down_for_expense_and_income(self):
        self.spend(120)
        self.spend(-60)
        self.record("expense", self.book.accounts.get(name="대중교통"), self.cash, 40)
        self.record("expense", self.book.accounts.get(name="의류"), self.cash, -20)
        self.record("income", self.bank, self.salary, 100)
        self.record("income", self.bank, self.book.accounts.get(name="성과급/상여금"), 300)
        for name in ("spending", "transaction"):
            groups = self.report(name)["groups"]
            self.assertEqual((groups["total"], groups["base"]), (80, 100))
            self.assertEqual([r.get("share") for r in groups["rows"]], ["60.0%", "40.0%", None])
            if name == "transaction":
                self.assertEqual([r["amount"] for r in groups["slices"]], ["60", "40"])
            if name == "spending":
                sub = groups["rows"][0]["children"]
            else:
                sub = self.report(name, category=self.food.parent_id)["groups"]
            self.assertEqual(sub["rows"][0]["share"], "100.0%")
        income = self.report("transaction", kind="income", category=self.salary.parent_id)["groups"]
        self.assertEqual([r["share"] for r in income["rows"]], ["75.0%", "25.0%"])

    def test_payment_meters_and_selected_category_link(self):
        self.spend(60)
        self.record("expense", self.food, self.cash, 40)
        response = self.client.get(self.url("spending_report"))
        for amount in (60, 40):
            self.assertContains(response, f'data-max="100" data-value="{amount}"')
        response = self.client.get(self.url("transaction_report"), {"category": self.food.parent_id})
        self.assertContains(response, 'href="#breakdown" aria-current="true"')
        self.assertContains(response, 'href="?kind=income#breakdown"')

    def test_spending_accordion_comparison_and_legacy_link(self):
        self.spend(60)
        self.record("expense", self.book.accounts.get(name="간식"), self.cash, 40)
        self.record("expense", self.book.accounts.get(name="카페"), self.bank, -20)
        self.record("expense", self.book.accounts.get(name="배달"), self.bank, 55, date(2026, 11, 1))
        self.record("expense", self.book.accounts.get(name="세금"), self.cash, 80)
        self.record("expense", self.book.accounts.get(name="대중교통"), self.bank, 25, date(2026, 11, 2))
        url = self.url("spending_report")
        response = self.client.get(url)
        groups = response.context["groups"]
        rows = {row["name"]: row for row in groups["rows"]}
        food, tax, transit = rows["식비"], rows["세금"], rows["교통/차량"]
        self.assertEqual((groups["base"], food["amount"], food["share"], food["change"]), (160, 80, "50.0%", 25))
        self.assertEqual(food["children"]["base"], 100)
        self.assertEqual([(r["name"], r.get("share"), r["change"]) for r in food["children"]["rows"]],
                         [("외식", "60.0%", 60), ("간식", "40.0%", 40), ("배달", None, -55), ("카페", None, -20)])
        self.assertNotIn("children", tax)
        self.assertEqual(transit["children"]["base"], 0)
        self.assertContains(response, 'class="category-toggle"', count=2)
        self.assertContains(response, f'aria-controls="children-{food["pk"]}"')
        self.assertContains(response, f'aria-labelledby="group-{food["pk"]}" hidden>')
        self.assertNotContains(response, f'id="group-{tax["pk"]}"')
        self.assertNotContains(response, "전체 지출</a>")
        linked = self.client.get(url, {"category": food["pk"]})
        self.assertEqual(linked.context["groups"], groups)
        self.assertContains(linked, f'aria-labelledby="group-{food["pk"]}">')
        self.assertContains(linked, f'aria-labelledby="group-{transit["pk"]}" hidden>')

    def test_split_transfers_and_discounted_card_top_up(self):
        saving = self.book.accounts.create(kind="saving", name="적금")
        voucher = self.book.accounts.create(kind="voucher", name="상품권")
        loan = self.book.accounts.create(kind="loan", name="학자금")
        services.record(self.book, self.user, "transfer", DAY, "분할 이체",
                        [[(key(saving), 500), (key(loan), 200)], [(key(self.bank), 600), (key(self.cash), 100)]])
        self.record("transfer", voucher, self.card, 300, extra=-30, extra_category=key(self.food))
        for side, expected in (
            ("in", {"저축": 500, "대출 상환": 200, "선불금 충전": 300}),
            ("out", {"입출금통장": 600, "현금": 100, "신용카드": 300}),
        ):
            ctx = self.report("transaction", kind="transfer", side=side)
            self.assertEqual({r["name"]: r["amount"] for r in ctx["groups"]["rows"]}, expected)
            self.assertEqual(ctx["charts"]["expense"]["total"], -30)
        spending = self.report("spending")
        self.assertEqual((spending["payments"]["total"], spending["free_days"]), (-30, DAY.day))
