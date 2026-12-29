from datetime import date, timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.utils import timezone

from .. import services
from ..models import Book
from .base import DAY, LedgerTestCase


class AccountsTests(LedgerTestCase):
    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_account_and_card_dates_only_keep_their_own_exceptions(self, _today):
        for section, item, extra in (
            ("accounts", self.cash, dict(initial_amount=0)),
            ("cards", self.card, dict(issuer=self.card.issuer, bank=self.bank.pk, closing_day=31, due_day=14)),
        ):
            item.started, item.closed = date(2018, 3, 1), date(2032, 5, 31)
            item.save()
            data = dict(name=item.name, kind=item.kind, started=item.started, closed=item.closed, memo="유지", **extra)
            add = self.client.post(self.url(section + "_add"), data).context["form"]
            url = self.url(section + "_edit", item.pk)
            bad = self.client.post(url, dict(data, started="2019-01-01", closed="2031-01-01")).context["form"]
            for field in ("started", "closed"):
                self.assertTrue(add.has_error(field))
                self.assertTrue(bad.has_error(field))
            self.assertEqual(self.client.post(url, data).status_code, 302)
            item.refresh_from_db()
            self.assertEqual((item.started, item.closed, item.memo), (data["started"], data["closed"], "유지"))

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_iso_account_and_card_periods(self, _today):
        for item, section in ((self.cash, "accounts"), (self.card, "cards")):
            item.started = date(2026, 1, 2)
            item.closed = date(2026, 3, 5)
            item.save()
            page = self.client.get(self.url(section), {"archived": 1})
            self.assertContains(page, "2026-01-02")
            self.assertContains(page, "2026-03-05")
        assets = self.client.get(self.url("assets"), {"date": "2026-03-05"})
        self.assertContains(assets, "종료일 2026-03-05")

    def test_signed_opening_amounts(self):
        for kind in ("bank", "loan"):
            with self.subTest(kind=kind):
                data = dict(kind=kind, name="초기 잔액 확인", started=DAY, initial_amount="-1,234,567",
                            show_in_assets="on")
                self.assertEqual(self.client.post(self.url("accounts_add"), data).status_code, 302)
                account = self.book.accounts.get(kind=kind, name=data["name"])
                url = self.url("accounts_edit", account.pk)
                self.assertContains(self.client.get(url), 'value="-1,234,567"')
                self.assertContains(self.client.get(self.url("accounts")), ">-1,234,567원<")
                line = services.opening_line(account)
                self.assertEqual(line.amount, -1234567)
                self.assertEqual(line.transaction.lines.get(account__kind="equity").amount, 1234567)
                self.assertEqual(services.balances(self.book, DAY)["net"], -1234567)
                self.assertEqual(self.client.post(url, dict(data, initial_amount="1,000")).status_code, 302)
                self.assertEqual(services.opening_line(account).amount, 1000)
                self.assertEqual(services.balances(self.book, DAY)["net"], 1000)
                self.assertEqual(self.client.post(url, dict(data, initial_amount="0")).status_code, 302)
                self.assertIsNone(services.opening_line(account))

    def test_grouped_account_and_card_amounts(self):
        account = dict(kind="bank", name="저축용 통장", started=DAY, initial_amount="1,234,567")
        self.assertEqual(self.client.post(self.url("accounts_add"), account).status_code, 302)
        bank = self.book.accounts.get(name=account["name"])
        self.assertEqual(services.opening_line(bank).amount, 1234567)
        edit = self.client.get(self.url("accounts_edit", bank.pk))
        self.assertContains(edit, 'value="1,234,567"')
        card = dict(kind="credit", name="추가", bank=bank.pk, issuer="삼성카드", started=DAY,
                    closing_day=31, due_day=14, initial_amount="120,000")
        invalid = self.client.post(self.url("cards_add"), dict(card, initial_amount="-120,000"))
        self.assertTrue(invalid.context["form"].has_error("initial_amount"))
        self.assertEqual(self.client.post(self.url("cards_add"), card).status_code, 302)
        credit = self.book.cards.get(name=card["name"])
        self.assertEqual(services.opening_line(credit.liability).amount, -120000)
        self.assertContains(self.client.get(self.url("cards_edit", credit.pk)), 'value="120,000"')
        bill = self.url("bill", credit.statements.get().pk)
        self.assertContains(self.client.get(bill), 'value="120,000"')
        self.assertEqual(self.client.post(bill, dict(bank=bank.pk, date=DAY, amount="20,000")).status_code, 302)
        self.assertContains(self.client.get(bill), 'value="100,000"')

    def test_account_table_shows_initial_amounts_after_transfers(self):
        loan = self.book.accounts.create(kind="loan", name="주택 대출")
        services.set_opening(self.bank, self.user, 1234567, DAY)
        services.set_opening(loan, self.user, -5000000, DAY)
        services.record(self.book, self.user, "transfer", DAY, "", [
            [(f"a{self.bank.pk}", 1000)], [(f"a{loan.pk}", 1000)]])
        response = self.client.get(self.url("accounts"))
        self.assertContains(response, "초기 잔액")
        self.assertContains(response, "1,234,567원")
        self.assertContains(response, ">-5,000,000원<")
        self.assertContains(response, ">0원<")
        self.assertNotContains(response, "1,235,567원")
        self.assertNotContains(response, "5,001,000원")

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_management_transaction_counts(self, today):
        bank = self.book.accounts.create(kind="bank", name="체크 통장", closed=DAY)
        debit = self.book.cards.create(kind="debit", name="체크", bank=bank, issuer="신한카드", closed=DAY)
        services.set_opening(bank, self.user, 100, DAY - timedelta(days=90))
        entry = services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{self.food.pk}", 100)], [(f"a{bank.pk}", 40), (f"c{debit.pk}", 60)]])
        accounts = self.client.get(self.url("accounts"))
        self.assertContains(accounts, "거래 건수")
        self.assertContains(accounts, "100원")
        self.assertContains(accounts, ">2건</a>")
        self.assertContains(accounts, ">0건</td>", count=2)
        self.assertNotContains(accounts, f'?account={self.cash.pk}&amp;period=all')
        cards = self.client.get(self.url("cards"))
        self.assertContains(cards, "거래 건수")
        self.assertEqual([(c.pk, c.transaction_count) for c in cards.context["items"]],
                         [(self.card.pk, 0), (debit.pk, 1)])
        self.book.members.update(role="viewer")
        today.return_value = DAY + timedelta(days=1)
        for section, page, field, item, count in (
            ("accounts", accounts, "account", bank, 2), ("cards", cards, "card", debit, 1),
        ):
            link = f'{self.url("history")}?{field}={item.pk}&amp;period=all'
            self.assertContains(page, f'href="{link}"')
            archived = self.client.get(self.url(section), {"archived": 1})
            self.assertContains(archived, f'href="{link}"')
            self.assertContains(archived, f">{count}건</a>")
            history = self.client.get(self.url("history"), {field: item.pk, "period": "all"})
            self.assertContains(history, "전체 기간")
            self.assertContains(history, f"총 {count}건")
            self.assertEqual(history.context["transactions"].paginator.count, count)
            self.assertNotContains(history, "거래 복사")
        services.eliminate(self.book, entry.pk, entry.version)
        self.assertContains(self.client.get(self.url("cards"), {"archived": 1}), ">0건</td>")

    def test_management_tables_and_viewer_links(self):
        self.book.cards.create(kind="debit", name="체크", bank=self.bank, issuer="은행")
        self.food.active = False
        self.food.save()
        cards = self.client.get(self.url("cards"))
        for text in ("연결계좌", "주거래 통장", "31일", "14일", "체크카드", "—"):
            self.assertContains(cards, text)
        categories = self.client.get(self.url("categories"))
        self.assertNotContains(categories, "외식")
        self.assertNotContains(categories, "거래 건수")
        self.assertNotContains(categories, "계정 <strong>")
        self.assertContains(categories, "사용 중지 분류 보기 (1)")
        self.assertContains(categories, f'href="{self.url("categories_edit", self.food.parent_id)}">식비</a>')
        self.assertContains(categories, 'aria-label="식비 소분류 추가"')
        self.assertNotContains(categories, ">수정</a>")
        archived = self.client.get(self.url("categories"), {"archived": 1})
        self.assertContains(archived, "식비")
        self.assertContains(archived, "외식")
        self.assertNotContains(archived, 'class="manage-links"')
        self.assertContains(archived, self.url("categories_edit", self.food.pk) + "?archived=1")
        self.assertNotContains(archived, self.url("categories_edit", self.food.parent_id))
        self.book.members.update(role="viewer")
        archived = self.client.get(self.url("categories"), {"archived": 1})
        self.assertContains(archived, "외식")
        self.assertNotContains(archived, self.url("categories_edit", self.food.pk))
        for section, item in (("accounts", self.bank), ("cards", self.card), ("categories", self.food)):
            page = self.client.get(self.url(section))
            self.assertContains(page, '<th scope="row">')
            self.assertNotContains(page, 'class="manage-links"')
            self.assertNotContains(page, 'id="order-form"')
            self.assertNotContains(page, self.url(section + "_add"))
            self.assertNotContains(page, self.url(section + "_edit", item.pk))

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_management_period_boundary_and_archived_links(self, today):
        future = DAY + timedelta(days=1)
        self.book.accounts.create(name="다음 저축", kind="saving", started=future)
        self.book.cards.create(name="다음 카드", kind="debit", bank=self.bank, issuer="은행", started=future)
        for section, item, count in (("accounts", self.cash, 3), ("cards", self.card, 2)):
            today.return_value = DAY
            url = self.url(section)
            item.started = DAY
            item.closed = DAY
            item.save()
            page = self.client.get(url)
            self.assertIn(item, page.context["items"])
            self.assertContains(page, f"계정 <strong>{count}</strong>개")
            self.assertContains(page, "시작 예정")
            self.assertNotContains(page, "사용 중")
            self.assertNotContains(page, ">상태<")
            self.assertNotContains(page, "종료 계정 보기")
            today.return_value = future
            page = self.client.get(url)
            self.assertNotIn(item, page.context["items"])
            self.assertContains(page, f"계정 <strong>{count - 1}</strong>개")
            self.assertNotContains(page, "시작 예정")
            self.assertContains(page, "종료 계정 보기 (1)")
            archive_url = url + "?archived=1"
            self.assertEqual(page.context["switch_url"], archive_url)
            archived = self.client.get(archive_url)
            self.assertEqual(archived.context["items"], [item])
            self.assertContains(archived, "종료 계정 <strong>1</strong>개")
            self.assertContains(archived, "목록으로 돌아가기")
            self.assertNotContains(archived, 'id="order-form"')
            self.assertNotContains(archived, self.url(section + "_add"))
            self.assertEqual(self.client.post(archive_url, {}).status_code, 403)
            edit = self.url(section + "_edit", item.pk) + "?archived=1"
            self.assertContains(archived, edit)
            self.assertEqual(self.client.get(edit).context["cancel_url"], archive_url)
            self.book.members.update(role="viewer")
            self.assertNotContains(self.client.get(archive_url), edit)
            self.assertEqual(self.client.get(edit).status_code, 403)
            self.book.members.update(role="editor")

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_archived_accounts_and_cards_order_by_closing_date(self, _today):
        recent = DAY - timedelta(days=1)
        for section, items, fields in (
            ("accounts", self.book.accounts, dict(kind="cash")),
            ("cards", self.book.cards, dict(kind="debit", bank=self.bank, issuer="신한카드")),
        ):
            with self.subTest(section=section):
                older = items.create(name="이전", position=1, closed=DAY - timedelta(days=2), **fields)
                second = items.create(name="두 번째", position=3, closed=recent, **fields)
                first = items.create(name="첫 번째", position=2, closed=recent, **fields)
                url = self.url(section)
                archived = self.client.get(url, {"archived": 1})
                self.assertEqual(archived.context["items"], [first, second, older])
                self.assertContains(archived, '<th scope="col">종류</th>')
                self.assertNotContains(archived, 'scope="rowgroup"')
                items.filter(pk__in=[older.pk, first.pk, second.pk]).update(closed=None)
                restored = self.client.get(url).context["items"]
                self.assertEqual([a for a in restored if a.kind == older.kind][-3:], [older, first, second])

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_sort_and_reopen_hidden_account(self, _today):
        first = self.book.accounts.create(kind="cash", name="현금", position=1)
        other = self.book.accounts.create(kind="cash", name="비상금", position=7)
        self.book.accounts.create(kind="loan", name="끝난 대출", closed=DAY - timedelta(days=1))
        url = self.url("accounts")
        old_version = self.client.get(url).context["order_version"]
        self.cash.position = 4
        self.cash.started = self.cash.closed = DAY - timedelta(days=1)
        self.cash.save()
        page = self.client.get(url)
        self.assertNotContains(page, "지갑")
        self.assertNotContains(page, "대출")
        self.assertContains(page, "현금 (2)")
        version = page.context["order_version"]
        data = {"version": version, "order-cash": [other.pk, first.pk], "order-bank": [self.bank.pk]}
        stale = self.client.post(url, dict(data, version=old_version), follow=True)
        self.assertContains(stale, "최신 목록")
        invalid = self.client.post(url, {**data, "order-cash": [other.pk, self.cash.pk]}, follow=True)
        self.assertContains(invalid, "같은 목록")
        self.assertRedirects(self.client.post(url, data), url)
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.position, 4)
        edit = self.url("accounts_edit", self.cash.pk) + "?archived=1"
        data = dict(name=self.cash.name, kind="cash", started=self.cash.started, initial_amount=0)
        self.assertRedirects(self.client.post(edit, dict(data, closed=self.cash.closed)), url + "?archived=1")
        restored = self.client.post(edit, data, follow=True)
        self.assertRedirects(restored, url)
        self.assertEqual(restored.context["items"], [other, self.cash, first, self.bank])
        self.assertContains(restored, "종료 계정 보기 (1)")

    def test_account_order_and_new_account_at_end(self):
        url = self.url("accounts")
        self.assertNotContains(self.client.get(url), 'id="order-start"')
        second = self.book.accounts.create(kind="bank", name="생활비 통장")
        cash = self.book.accounts.create(kind="cash", name="비상금", position=9)
        page = self.client.get(url)
        self.assertEqual(page.context["items"], [self.cash, cash, self.bank, second])
        self.assertContains(page, 'name="order-cash"', count=2)
        self.assertContains(page, 'name="order-bank"', count=2)
        data = {"version": page.context["order_version"], "order-cash": [cash.pk, self.cash.pk],
                "order-bank": [second.pk, self.bank.pk]}
        mixed = {**data, "order-cash": [cash.pk, second.pk], "order-bank": [self.cash.pk, self.bank.pk]}
        self.assertContains(self.client.post(url, mixed, follow=True), "같은 목록")
        response = self.client.post(url, data, follow=True)
        self.assertEqual(response.context["items"], [cash, self.cash, second, self.bank])
        self.assertEqual([a.position for a in response.context["items"]], [0, 9, 0, 1])
        self.assertEqual(self.client.post(self.url("accounts_add"), dict(
            kind="bank", name="새 통장", started=DAY, initial_amount=0, show_in_assets="on")).status_code, 302)
        self.assertEqual(self.book.accounts.get(name="새 통장").position, 2)
        banks = ["생활비 통장", "주거래 통장", "새 통장"]
        choices = self.client.get(self.url("write")).context["payload"]["choices"]
        self.assertEqual([c["name"] for c in choices if c["group"] == "bank"], banks)
        filters = self.client.get(self.url("history")).context["form"]
        accounts = dict(filters.fields["account"].choices)
        self.assertEqual(list(accounts), ["", "현금", "입출금통장", "카드"])
        self.assertEqual(accounts["카드"], [(self.card.liability_id, "신용")])
        self.assertEqual([name for _, name in accounts["입출금통장"]], banks)
        group = next(g for g in services.balances(self.book, DAY)["assets"] if g["name"] == "입출금통장")
        self.assertEqual([a.name for a in group["accounts"]], banks)

    def test_order_rejects_wrong_book_scope_and_role(self):
        url = self.url("accounts")
        second = self.book.accounts.create(kind="bank", name="생활비 통장")
        private = Book.objects.create(name="다른 장부").accounts.create(kind="bank", name="비공개")
        version = self.client.get(url).context["order_version"]
        data = {"version": version, "order-cash": [self.cash.pk], "order-bank": [second.pk, self.bank.pk]}
        self.assertContains(self.client.post(url, dict(data, order=[second.pk]), follow=True), "정렬할 목록")
        for ids in ([self.bank.pk], [self.bank.pk, self.bank.pk], [self.bank.pk, private.pk],
                    [self.bank.pk, self.food.pk], [self.bank.pk, self.card.liability_id], ["bad", self.bank.pk]):
            with self.subTest(ids=ids):
                self.assertContains(self.client.post(url, {**data, "order-bank": ids}, follow=True), "같은 목록")
        self.assertFalse(self.book.accounts.filter(kind__in=["cash", "bank"]).exclude(position=0).exists())
        self.book.members.update(role="viewer")
        self.assertNotContains(self.client.get(url), 'id="order-start"')
        self.assertEqual(self.client.post(url, data).status_code, 403)

    def test_asset_debt_income_transfer(self):
        data = dict(kind="loan", name="대출", started="2026-11-01", initial_amount="-500", show_in_assets="on")
        self.assertEqual(self.client.post(self.url("accounts_add"), data).status_code, 302)
        debt = self.book.accounts.get(name="대출")
        self.assertEqual(services.balances(self.book, DAY)["net"], -500)
        income = self.book.accounts.get(name="급여")
        for kind, left, right, amount in [
            ("income", self.bank, income, 2000), ("transfer", self.bank, debt, 500),
            ("transfer", debt, self.bank, 200), ("transfer", self.cash, self.bank, 50),
        ]:
            services.record(self.book, self.user, kind, DAY, "",
                            [[(f"a{left.pk}", amount)], [(f"a{right.pk}", amount)]])
        summary = services.balances(self.book, DAY)
        self.assertEqual((summary["total"], summary["debt"], summary["net"], summary["change"]),
                         (2300, 800, 1500, 2000))
        history = self.client.get(self.url("history"), dict(month=DAY, minimum=0))
        self.assertEqual((history.context["income"], history.context["transfer"]), (2000, 750))
        self.assertEqual(self.client.post(self.url("accounts_edit", debt.pk),
                                        dict(data, initial_amount=-300)).status_code, 302)
        self.assertEqual(services.balances(self.book, DAY)["debt"], 600)
        self.client.post(self.url("accounts_delete", debt.pk))
        self.assertTrue(self.book.accounts.filter(pk=debt.pk).exists())

    def test_account_kinds_and_entry_rules(self):
        kinds = {"cash": "현금", "bank": "입출금통장", "saving": "저축", "voucher": "선불금",
                 "receivable": "대여금", "investment": "투자", "loan": "대출"}
        form = self.client.get(self.url("accounts_add")).context["form"]
        self.assertEqual(list(form.fields["kind"].choices), list(kinds.items()))
        income = self.book.accounts.get(name="급여")
        for key, label in kinds.items():
            data = dict(kind=key, name=label, started=DAY, initial_amount=0)
            self.assertEqual(self.client.post(self.url("accounts_add"), data).status_code, 302)
            account = self.book.accounts.get(kind=key, name=label)
            for kind, left, right, amount in [
                ("expense", self.food, account, 10), ("expense", self.food, account, -10),
                ("income", account, income, 10), ("transfer", self.bank, account, 10),
                ("transfer", account, self.bank, 10),
            ]:
                with self.subTest(account=key, kind=kind, amount=amount):
                    sides = [[(f"a{left.pk}", amount)], [(f"a{right.pk}", amount)]]
                    allowed = (kind == "transfer" or key in ("cash", "bank", "voucher", "investment")
                               or (key == "saving" and kind == "income"))
                    if allowed:
                        services.record(self.book, self.user, kind, DAY, "", sides)
                    else:
                        with self.assertRaises(ValidationError):
                            services.record(self.book, self.user, kind, DAY, "", sides)
        for name in ("write", "templates_add"):
            types = self.client.get(self.url(name)).context["payload"]["types"]
            self.assertEqual(types["transfer"], (tuple(kinds), (*kinds, "card")))
            self.assertEqual(types["expense"][1], ("card", "cash", "bank", "voucher", "investment"))
            self.assertEqual(types["income"][0], ("cash", "bank", "saving", "voucher", "investment"))
            self.assertNotIn("refund", types)
        page = self.client.get(self.url("accounts"))
        self.assertNotContains(page, '<th scope="col">종류</th>')
        self.assertContains(page, 'scope="rowgroup"', count=7)
        self.assertEqual([a.kind for a in page.context["items"]],
                         ["cash", "cash", "bank", "bank", "saving", "voucher", "receivable", "investment", "loan"])
        self.assertContains(page, "<small>지출 · 수입 · 이체</small>", count=4)
        self.assertContains(page, "<small>수입 · 이체</small>", count=1)
        self.assertContains(page, "<small>이체</small>", count=2)

    def test_change_kind_preserves_postings_and_rejects_conflicts(self):
        url = self.url("accounts_edit", self.cash.pk)
        self.book.accounts.create(kind="voucher", name="상품권", position=5)
        data = dict(name=self.cash.name, started=DAY, initial_amount=200, show_in_assets="on")
        entry = services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{self.food.pk}", 50)], [(f"a{self.cash.pk}", 50)]])
        line = entry.lines.get(account=self.cash)
        self.assertEqual(self.client.post(url, dict(data, kind="voucher")).status_code, 302)
        self.assertEqual(services.balances(self.book, DAY)["net"], 150)
        self.assertEqual(entry.lines.get(account=self.cash), line)
        for kind in ("saving", "receivable", "loan", "credit"):
            response = self.client.post(url, dict(data, kind=kind, initial_amount=0))
            self.assertTrue(response.context["form"].has_error("kind"))
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.kind, "voucher")
        self.assertEqual(self.cash.position, 6)
        self.assertEqual(services.balances(self.book, DAY)["net"], 150)
        loan = self.book.accounts.create(kind="loan", name="대출")
        result = self.client.post(self.url("accounts_edit", loan.pk), dict(data, kind="cash"))
        self.assertTrue(result.context["form"].has_error("kind"))

    def test_subtotals_and_receivable(self):
        receivable = self.book.accounts.create(kind="receivable", name="빌려준 돈")
        extra = self.book.accounts.create(kind="bank", name="여유 통장")
        loan = self.book.accounts.create(kind="loan", name="대출")
        for account, balance in [(self.bank, 800), (extra, 200), (loan, -300)]:
            services.set_opening(account, self.user, balance, date(2026, 11, 30))
        services.record(self.book, self.user, "transfer", DAY, "", [
            [(f"a{receivable.pk}", 100)], [(f"a{self.bank.pk}", 100)]])
        self.spend(50)
        self.spend(10, DAY + timedelta(days=1))
        page = self.client.get(self.url("assets"), {"date": DAY})
        self.assertContains(page, "입출금통장 소계", count=1)
        self.assertContains(page, "대여금 소계")
        self.assertNotContains(page, "투자 소계")
        groups = page.context["assets"] + page.context["debts"]
        self.assertEqual([(g["name"], g["current"], g["change"]) for g in groups], [
            ("현금", 0, 0), ("입출금통장", 900, -100), ("대여금", 100, 100),
            ("대출", 300, 0), ("카드부채", 50, 50)])
        self.assertEqual((page.context["net"], page.context["change"]), (650, -50))

    def test_asset_visibility_changes_both_months_without_changing_postings(self):
        started = date(2026, 11, 30)
        url = self.url("accounts_edit", self.bank.pk)
        data = dict(kind="bank", name=self.bank.name, started=started, initial_amount=800)
        services.set_opening(self.bank, self.user, 800, started)
        other = self.book.accounts.create(kind="bank", name="여유 통장")
        services.set_opening(other, self.user, 200, started)
        self.assertTrue(self.client.get(self.url("accounts_add")).context["form"]["show_in_assets"].value())
        self.assertContains(self.client.post(url, data, follow=True), "현황 숨김")
        self.assertFalse(self.client.get(url).context["form"]["show_in_assets"].value())
        services.record(self.book, self.user, "transfer", DAY, "", [
            [(f"a{other.pk}", 100)], [(f"a{self.bank.pk}", 100)]])
        self.assertEqual(services.balances(self.book, started)["total"], 200)
        page = self.client.get(self.url("assets"), {"date": DAY})
        self.assertContains(page, "자산 1개가 목록에서 제외되었습니다.")
        self.assertNotContains(page, self.bank.name)
        group = next(g for g in page.context["assets"] if g["name"] == "입출금통장")
        self.assertEqual((group["current"], group["change"]), (300, 100))
        self.assertEqual((page.context["net"], page.context["change"]), (300, 100))
        self.assertContains(page, f'href="?date={DAY}&amp;show_hidden=1">숨긴 계정 보기</a>')
        shown = self.client.get(self.url("assets"), {"date": DAY, "show_hidden": 1})
        self.assertContains(shown, self.bank.name)
        self.assertContains(shown, f'href="?date={DAY}">숨긴 계정 숨기기</a>')
        self.assertNotContains(shown, "목록에서 제외되었습니다")
        group = next(g for g in shown.context["assets"] if g["name"] == "입출금통장")
        self.assertEqual((group["current"], group["change"]), (1000, 0))
        self.assertEqual((shown.context["total"], shown.context["net"], shown.context["change"]), (1000, 1000, 0))
        self.assertEqual(services.balances(self.book, DAY)["total"], 300)
        self.assertEqual(self.client.post(url, dict(data, show_in_assets="on")).status_code, 302)
        summary = services.balances(self.book, DAY)
        self.assertEqual((summary["total"], summary["change"]), (1000, 0))
        self.assertNotContains(self.client.get(self.url("assets"), {"date": DAY}), "숨긴 계정 보기")
        self.assertEqual(self.bank.lines.count(), 2)

    @patch("ledger.views.timezone.localdate", return_value=DAY + timedelta(days=1))
    def test_viewer_can_include_hidden_accounts_except_inactive_closed_accounts(self, _today):
        self.book.accounts.filter(pk=self.cash.pk).update(closed=DAY)
        self.card.liability.closed = self.card.closed = DAY
        self.card.liability.save()
        self.card.save()
        self.book.accounts.filter(kind__in=["bank", "cash", "credit"]).update(show_in_assets=False)
        loan = self.book.accounts.create(kind="loan", name="대출", show_in_assets=False)
        services.set_opening(loan, self.user, -500, DAY)
        self.book.accounts.create(kind="bank", name="예정", started=DAY + timedelta(days=2), show_in_assets=False)
        Book.objects.create(name="다른 장부").accounts.create(kind="bank", name="통장", show_in_assets=False)
        self.spend(150)
        self.book.members.update(role="viewer")
        day = DAY + timedelta(days=1)
        page = self.client.get(self.url("assets"), {"date": day})
        self.assertContains(page, "자산 1개 · 부채 2개가 목록에서 제외되었습니다.")
        self.assertContains(page, "표시할 자산 계정이 없습니다.")
        self.assertContains(page, "표시할 부채 계정이 없습니다.")
        self.assertEqual((page.context["debt"], page.context["net"], page.context["change"]), (0, 0, 0))
        shown = self.client.get(self.url("assets"), {"date": day, "show_hidden": 1})
        self.assertNotContains(shown, self.cash.name)
        self.assertContains(shown, self.bank.name)
        self.assertContains(shown, self.card.name)
        self.assertContains(shown, f"종료 {DAY} · 잔액 확인")
        self.assertContains(shown, 'name="show_hidden" value="1"')
        self.assertEqual(shown.context["hidden"], {"assets": 1, "debts": 2})
        self.assertEqual((shown.context["debt"], shown.context["net"], shown.context["change"]), (650, -650, -650))
        self.assertContains(self.client.get(self.url("accounts"), {"archived": 1}), "현황 숨김")
        for section, item in (("accounts", self.cash), ("cards", self.card)):
            url = self.url(section + "_edit", item.pk)
            self.assertEqual(self.client.post(url, {"show_in_assets": "on"}).status_code, 403)

    def test_management_labels_and_required_inputs(self):
        for name in ("accounts_add", "cards_add", "categories_add"):
            with self.subTest(name=name):
                page = self.client.get(self.url(name))
                self.assertContains(page, '<label for="id_kind">종류</label>', html=True)
                self.assertIn('aria-required="true"', str(page.context["form"]["kind"]))
                self.assertNotContains(page, ":</label>")
        card = self.client.get(self.url("cards_edit", self.card.pk)).context["form"]
        self.assertIn("disabled", str(card["kind"]))
        self.assertIn(" required", str(card["started"]))
        self.assertNotIn(" required", str(card["closed"]))
        self.assertNotIn(" required", str(card["initial_amount"]))
        services.set_opening(self.card.liability, self.user, 5000, DAY, self.card)
        edit = self.client.get(self.url("cards_edit", self.card.pk))
        self.assertIn(" required", str(edit.context["form"]["initial_amount"]))

    def test_entry_and_template_field_labels(self):
        entry = self.client.get(self.url("write"))
        template = self.client.get(self.url("templates_add"))
        for page in (entry, template):
            self.assertContains(page, '<div class="tab-label" id="kind-label">거래 유형</div>', html=True)
            self.assertContains(page, '<label for="id_amount">금액</label>', html=True)
        self.assertContains(template, '<span class="field-label">템플릿 이름</span>', html=True)
        self.assertIn(" required", str(template.context["form"]["title"]))
        self.assertNotIn(" required", str(template.context["form"]["amount"]))
        self.assertIn(" required", str(entry.context["form"]["amount"]))

    def test_start_end_dates_and_reopening(self):
        for name in ("accounts_add", "cards_add"):
            fields = self.client.get(self.url(name)).context["form"].fields
            self.assertEqual(fields["started"].label, "시작일")
            self.assertEqual(fields["closed"].label, "종료일")
            self.assertTrue(fields["started"].required)
            self.assertFalse(fields["closed"].required)
            self.assertNotIn("maturity", fields)
            self.assertNotIn("active", fields)
        self.assertIn("active", self.client.get(self.url("categories_add")).context["form"].fields)
        before, after = DAY - timedelta(days=1), DAY + timedelta(days=1)
        data = dict(kind="saving", name="예금", started=DAY, initial_amount=0)
        result = self.client.post(self.url("accounts_add"), dict(data, closed=before))
        self.assertTrue(result.context["form"].has_error("closed"))
        self.assertEqual(self.client.post(self.url("accounts_add"), data).status_code, 302)
        account = self.book.accounts.get(name="예금")
        self.assertEqual([account.status_on(d) for d in (before, DAY, after)], ["시작 예정", "사용 중", "사용 중"])
        self.assertTrue(account.usable_on(after))
        url = self.url("accounts_edit", account.pk)
        self.assertEqual(self.client.post(url, dict(data, closed=DAY)).status_code, 302)
        account.refresh_from_db()
        self.assertEqual(account.status_on(DAY), "사용 중")
        self.assertEqual(account.status_on(after), "종료")
        self.assertTrue(account.usable_on(DAY))
        self.assertFalse(account.usable_on(before))
        self.assertFalse(account.usable_on(after))
        self.assertFalse(self.book.entries.exists())
        self.assertEqual(self.client.post(url, dict(data, closed="")).status_code, 302)
        account.refresh_from_db()
        self.assertIsNone(account.closed)
        self.assertTrue(account.usable_on(after))
        services.record(self.book, self.user, "transfer", after, "", [
            [(f"a{account.pk}", 10)], [(f"a{self.bank.pk}", 10)]])

    def test_closing_checks_balance_dates_and_past_totals(self):
        started = date(2026, 11, 1)
        data = dict(kind="saving", name="정기예금", started=started, initial_amount=500, show_in_assets="on")
        result = self.client.post(self.url("accounts_add"), dict(data, closed=DAY))
        self.assertTrue(result.context["form"].has_error("closed"))
        self.assertFalse(self.book.entries.exists())
        self.client.post(self.url("accounts_add"), data)
        account = self.book.accounts.get(name=data["name"])
        url = self.url("accounts_edit", account.pk)
        self.assertTrue(self.client.post(url, dict(data, closed=DAY)).context["form"].has_error("closed"))
        services.record(self.book, self.user, "transfer", DAY, "", [
            [(f"a{self.bank.pk}", 500)], [(f"a{account.pk}", 500)]])
        for invalid in [dict(closed=DAY - timedelta(days=1)), dict(initial_amount=100, closed=DAY)]:
            self.assertTrue(self.client.post(url, dict(data, **invalid)).context["form"].has_error("closed"))
        self.assertEqual(self.client.post(url, dict(data, closed=DAY)).status_code, 302)
        page = self.url("assets")
        self.assertNotContains(self.client.get(page, {"date": started - timedelta(days=1)}), data["name"])
        for day in (started, DAY):
            self.assertContains(self.client.get(page, {"date": day}), data["name"])
        after = DAY + timedelta(days=1)
        visible = self.client.get(page, {"date": after})
        self.assertContains(visible, data["name"])
        self.assertContains(visible, f"종료 {DAY}")
        self.assertNotContains(visible, "잔액 확인")
        self.assertNotContains(visible, "종료 계정 보기")
        saving = next(g for g in visible.context["assets"] if g["name"] == "저축")
        self.assertEqual((saving["current"], saving["change"]), (0, -500))
        self.assertEqual((visible.context["net"], visible.context["change"]), (500, 0))
        next_month = self.client.get(page, {"date": "2027-01-01"})
        self.assertNotContains(next_month, data["name"])
        self.assertNotContains(next_month, "저축 소계")
        self.assertEqual((next_month.context["net"], next_month.context["change"]), (500, 0))

        account.show_in_assets = False
        account.save(update_fields=["show_in_assets"])
        self.assertEqual(services.balances(self.book, after)["change"], 500)
        shown = self.client.get(page, {"date": after, "show_hidden": 1})
        self.assertContains(shown, data["name"])
        self.assertEqual(shown.context["change"], 0)
        self.assertNotContains(self.client.get(page, {"date": "2027-01-01"}), "숨긴 계정 보기")

    def test_backdated_entries_and_nonzero_closed_balance(self):
        self.cash.started = DAY - timedelta(days=1)
        self.cash.closed = DAY
        self.cash.save()
        data = dict(kind="expense", amount=10, date=DAY, left=f"a{self.food.pk}", left_amount=10,
                    right=f"a{self.cash.pk}", right_amount=10)
        self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        entry = self.book.entries.get()
        url = self.url("edit", entry.pk)
        self.assertEqual(self.client.post(url, dict(data, version=1, date=self.cash.started)).status_code, 302)
        for invalid in (self.cash.started - timedelta(days=1), DAY + timedelta(days=1)):
            for target in (url, self.url("write"), self.url("copy", entry.pk)):
                response = self.client.post(target, dict(data, date=invalid, version=2))
                self.assertContains(response, "시작일부터 종료일까지")
        self.assertEqual(self.book.entries.count(), 1)
        entry.refresh_from_db()
        self.assertEqual(entry.date, self.cash.started)
        page = self.client.get(self.url("assets"), {"date": DAY + timedelta(days=1)})
        self.assertContains(page, "잔액 확인")
        self.assertEqual(page.context["total"], -10)
        later = self.client.get(self.url("assets"), {"date": "2027-01-01"})
        self.assertContains(later, "잔액 확인")
        self.assertEqual((later.context["total"], later.context["change"]), (-10, 0))

    def test_closing_loan_and_linked_bank(self):
        loan = self.book.accounts.create(kind="loan", name="대출", started=DAY)
        services.set_opening(loan, self.user, -100, DAY)
        url = self.url("accounts_edit", loan.pk)
        data = dict(kind="loan", name=loan.name, started=DAY, initial_amount=-100, closed=DAY)
        self.assertContains(self.client.post(url, data), "잔액이 0원이어야")
        services.record(self.book, self.user, "transfer", DAY, "", [
            [(f"a{loan.pk}", 100)], [(f"a{self.cash.pk}", 100)]])
        self.assertEqual(self.client.post(url, data).status_code, 302)
        result = self.client.post(self.url("accounts_edit", self.bank.pk), dict(
            name=self.bank.name, kind="bank", started=timezone.localdate() + timedelta(days=1), initial_amount=0))
        self.assertTrue(result.context["form"].has_error("started"))
