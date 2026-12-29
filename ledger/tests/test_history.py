from datetime import date, timedelta
from unittest.mock import patch

from django.core.paginator import Paginator
from django.db.models import Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .. import services
from ..models import Book
from ..templatetags.money import compact_won
from .base import DAY, LedgerTestCase


class HistoryTests(LedgerTestCase):
    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_month_picker_uses_displayed_month_and_book_limits(self, _today):
        entry = self.spend(day=date(2018, 3, 10))
        self.spend(day=date(2032, 5, 10))
        for name in ("write", "edit", "copy", "entry_calendar", "history", "statements"):
            url = self.url(name, entry.pk) if name in ("edit", "copy") else self.url(name)
            page = self.client.get(url, {"date": DAY, "month": DAY})
            self.assertContains(page, 'popovertarget="month-picker"', count=1)
            self.assertContains(page, 'data-current="2026-12"')
            bounds = ("2018-04", "2032-06") if name == "statements" else ("2018-03", "2032-05")
            self.assertContains(page, f'data-min="{bounds[0]}" data-max="{bounds[1]}"')
            # 달력을 교체해도 팝업과 이벤트는 거래 작성 화면에 한 개만 유지한다.
            self.assertContains(page, 'id="month-picker"', count=int(name != "entry_calendar"))

    def test_month_picker_keeps_search_filters_and_resets_custom_range_and_page(self):
        url = self.url("history")
        params = dict(month="2026-12-01", start="2026-04-27", end="2026-06-02", page=2,
                      kind="expense", memo="A&B", card=self.card.pk, minimum=100)
        page = self.client.get(url, params)
        self.assertContains(page, 'data-month-start="2026-04-01"')
        self.assertContains(page, f'data-query="?kind=expense&amp;memo=A%26B&amp;card={self.card.pk}&amp;minimum=100"')
        for period in ("all", "until"):
            self.assertNotContains(self.client.get(url, dict(params, period=period)), "month-picker")

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_month_navigation_uses_the_submitted_range_and_limits(self, _today):
        url = self.url("history")
        params = dict(month="2026-12-01", start="2026-05-01", end="2026-05-31", memo="검색")
        page = self.client.get(url, params)
        self.assertContains(page, "<span>2026-05</span>", html=True)
        self.assertContains(page, 'month=2026-06-01')
        page = self.client.get(url, dict(params, start="2026-04-27", end="2026-06-02"))
        self.assertContains(page, "2026-04-27 ~ 2026-06-02")
        self.assertContains(page, "month=2026-03-01")
        self.assertContains(page, "month=2026-07-01")
        for name in ("history", "statements"):
            self.assertNotContains(self.client.get(self.url(name), {"month": "2020-01-01"}), "month=2019")
            self.assertNotContains(self.client.get(self.url(name), {"month": "2029-12-01"}), "month=2030")
            self.assertEqual(self.client.get(self.url(name), {"month": "2030-01-01"}).status_code, 404)

    def test_entry_year_rolls_over_without_restarting(self):
        url = self.url("write")
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 31)) as today:
            for year in (2029, 2030):
                page = self.client.get(url, {"date": "2020-01-01"})
                self.assertContains(page, 'min="2020-01-01"')
                self.assertContains(page, f'max="{year}-12-31"')
                for day in ("2019-12-31", f"{year + 1}-01-01"):
                    self.assertEqual(self.client.get(url, {"date": day}).status_code, 404)
                    form = self.client.post(url, self.purchase_data(date=day)).context["form"]
                    self.assertTrue(form.has_error("date"))
                self.assertEqual(self.client.post(url, self.purchase_data(date=f"{year}-12-31")).status_code, 302)
                today.return_value = date(2027, 1, 1)

    def test_legacy_date_only_extends_its_own_book_and_existing_entry(self):
        day = date(2018, 3, 10)
        entry = self.spend(day=day)
        other = Book.objects.create(name="다른 장부")
        services.set_opening(other.accounts.create(name="현금", kind="cash"), self.user, 5000, date(2017, 1, 1))
        for name, field in (("history", "month"), ("entry_calendar", "month"), ("assets", "date"),
                            ("day_entries", "date")):
            page = self.client.get(self.url(name), {field: day})
            self.assertEqual(page.status_code, 200)
            self.assertEqual(self.client.get(self.url(name), {field: "2017-01-01"}).status_code, 404)
        history = self.client.get(self.url("history"), {"period": "until", "end": day})
        self.assertEqual(list(history.context["transactions"]), [entry])
        self.assertContains(self.client.get(self.url("statements"), {"month": "2018-04-01"}), "신용 · 2018-04")
        data = self.purchase_data(amount=100, discount=0, date=day, memo="수정", version=entry.version)
        for url in (self.url("write"), self.url("copy", entry.pk)):
            self.assertTrue(self.client.post(url, data).context["form"].has_error("date"))
        edit = self.url("edit", entry.pk)
        self.assertContains(self.client.get(edit), 'data-keep="2018-03-10"')
        self.assertTrue(self.client.post(edit, dict(data, date="2019-01-01")).context["form"].has_error("date"))
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        entry.refresh_from_db()
        self.assertEqual((entry.date, entry.memo), (day, "수정"))

    def test_iso_dates_and_month_navigation(self):
        entry = self.spend(day=date(2026, 3, 9))
        history = self.client.get(self.url("history"), {"month": "2026-03-01"})
        for page in (self.client.get(self.url("write"), {"date": entry.date}), history):
            self.assertContains(page, '<td class="when">2026-03-09</td>', html=True)
        for page in (history, self.client.get(self.url("statements"), {"month": "2026-03-01"})):
            self.assertContains(page, "<span>2026-03</span>", html=True)
            self.assertContains(page, 'aria-label="이전 달" href="?month=2026-02-01"')
            self.assertContains(page, 'aria-label="다음 달" href="?month=2026-04-01"')
        self.assertContains(history, 'value="2026-03-31"')
        detail = self.client.get(self.url("detail", entry.pk))
        self.assertContains(detail, "2026-03-09 · 지출")
        self.assertContains(detail, "2026-04 청구서")

    def test_grouped_split_amounts_and_filters(self):
        data = dict(kind="expense", date=DAY, amount="12,345", left=f"a{self.food.pk}",
                    left_amount="12,345", right=[f"a{self.cash.pk}", f"a{self.bank.pk}"],
                    right_amount=["10,000", "2,345"])
        error = self.client.post(self.url("write"), dict(data, amount="12345", right_amount=["10,000", "2,34"]))
        self.assertContains(error, 'value="12,345"')
        self.assertFalse(self.book.entries.exists())
        self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        entry = self.book.entries.get()
        self.assertEqual(entry.amount, 12345)
        self.assertEqual(entry.lines.aggregate(total=Sum("amount"))["total"], 0)
        for name in ("edit", "copy"):
            self.assertContains(self.client.get(self.url(name, entry.pk)), 'value="12,345"')
        page = self.client.get(self.url("history"), dict(month=DAY, minimum="10,000", maximum="15000"))
        self.assertEqual(page.context["expense"], 12345)
        self.assertContains(page, 'value="10,000"')
        self.assertContains(page, 'value="15,000"')
        self.assertContains(page, "12,345원")

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_history_period_tabs_use_today_and_keep_search_filters(self, _today):
        url = self.url("history")
        page = self.client.get(url)
        self.assertContains(page, "기간 지정")
        self.assertContains(page, "기준일까지")
        self.assertContains(page, "전체 기간")
        self.assertContains(page, "<summary>상세 필터</summary>", html=True)
        self.assertContains(page, f'data-today="{DAY}"')
        self.assertEqual(page.context["form"]["period"].value(), "range")
        self.assertEqual(page.context["form"]["start"].value(), "2026-12-01")
        self.assertEqual(page.context["form"]["end"].value(), "2026-12-31")

        self.spend(10, DAY - timedelta(days=90))
        self.spend(20, DAY)
        self.spend(30, DAY + timedelta(days=1))
        self.spend(100, DAY)
        filters = dict(kind="expense", memo="점심", card=self.card.pk, category=self.food.pk, maximum=50)
        for period, expense in (("range", 20), ("until", 30), ("all", 60)):
            with self.subTest(period=period):
                page = self.client.get(url, dict(filters, period=period, start=DAY, end=DAY))
                self.assertEqual(page.context["expense"], expense)
                self.assertEqual(page.context["form"]["period"].value(), period)
                self.assertContains(page, 'name="period"', count=3)
        invalid = self.client.get(url, dict(period="range", start=DAY, end="2026-12-01"))
        self.assertContains(invalid, "시작일과 종료일을 확인하세요.")

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_all_dates_history_keeps_filters_and_pagination(self, _today):
        debit = self.book.cards.create(kind="debit", name="체크", bank=self.bank, issuer="신한카드")
        first = self.spend(50, DAY - timedelta(days=90), card=debit)
        for _ in range(40):
            self.spend(card=debit)
        self.spend(card=self.card)
        url = self.url("history")
        params = dict(card=debit.pk, period="all")
        page = self.client.get(url, params)
        self.assertContains(page, "총 41건")
        self.assertContains(page, f'?card={debit.pk}&amp;period=all&amp;page=2')
        self.assertTrue(page.context["form"].fields["start"].disabled)
        self.assertTrue(page.context["form"].fields["end"].disabled)
        self.assertNotContains(page, 'name="month"')
        self.assertEqual(page.context["expense"], 4050)
        second = self.client.get(url, dict(params, page=2))
        self.assertEqual(list(second.context["transactions"]), [first])
        detail = self.url("detail", first.pk) + f"?card={debit.pk}&period=all&page=2&source=history"
        self.assertContains(second, f'href="{escape(detail)}"')
        back = self.client.get(detail).context["back_url"]
        self.assertURLEqual(back, f"{url}?card={debit.pk}&period=all&page=2#transaction-{first.pk}")
        filtered = self.client.get(url, dict(params, memo="점심", maximum=50, category=self.food.pk))
        self.assertEqual(list(filtered.context["transactions"]), [first])
        self.assertEqual(self.client.get(url).context["expense"], 4100)
        data = self.purchase_data(50, 0, date=first.date, version=first.version)
        self.assertEqual(self.client.post(self.url("edit", first.pk), data).status_code, 302)
        returned = self.client.get(back)
        self.assertEqual(returned.context["transactions"].number, 1)
        self.assertNotContains(returned, f'id="transaction-{first.pk}"')
        self.assertNotContains(returned, 'class="pages"')

    @patch("ledger.views.Paginator", lambda entries, _: Paginator(entries, 1))
    def test_history_page_numbers_and_limits(self):
        for _ in range(7):
            self.spend()
        for current, first, mobile_first in [(1, 1, 1), (4, 2, 3), (7, 3, 5)]:
            with self.subTest(current=current):
                page = self.client.get(self.url("history"), dict(period="all", kind="expense", page=current))
                self.assertEqual(list(page.context["page_numbers"]), list(range(first, first + 5)))
                self.assertEqual(list(page.context["mobile_pages"]), list(range(mobile_first, mobile_first + 3)))
                self.assertContains(page, f'<strong aria-current="page">{current}</strong>')
                self.assertContains(page, f'{current} / 7페이지')
                for number, label in [(1, "처음"), (current - 1, "이전"), (current + 1, "다음"), (7, "끝")]:
                    if number == current or not 1 <= number <= 7:
                        self.assertNotContains(page, f'>{label}</a>')
                    else:
                        self.assertContains(page, f'href="?period=all&amp;kind=expense&amp;page={number}">{label}</a>')
                self.assertContains(page, 'href="?period=all&amp;kind=expense&amp;page=3">3</a>')

    def test_history_filter_order_and_asset_account_choices(self):
        loan = self.book.accounts.create(kind="loan", name="대출금")
        url = self.url("history")
        page = self.client.get(url)
        fields = page.context["form"].fields
        order = ("category", "account", "issuer", "card", "minimum", "maximum")
        positions = [page.text.index(f'name="{name}"') for name in order]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(fields["account"].label, "자산 계정")
        self.assertEqual(dict(fields["account"].choices)["대출"], [(loan.pk, loan.name)])
        invalid = self.client.get(url, {"account": self.card.liability_id})
        self.assertTrue(invalid.context["form"].has_error("account"))

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_history_marks_closed_accounts_and_cards_as_of_today(self, today):
        bank = self.book.accounts.create(kind="bank", name="생활비 통장", closed=DAY)
        debit = self.book.cards.create(kind="debit", name="체크", bank=bank, issuer="은행", closed=DAY)
        credit = self.credit_card("보조", closed=DAY)
        entry = self.spend(card=debit)
        params = dict(start=DAY, end=DAY, account=bank.pk, card=debit.pk)
        url = self.url("history")
        self.assertNotContains(self.client.get(url, params), " (종료)")
        today.return_value = DAY + timedelta(days=1)
        page = self.client.get(url, params)
        for item in (bank, debit):
            self.assertContains(page, f'<option value="{item.pk}" selected>{item.name} (종료)</option>')
        self.assertContains(page, f'<option value="{credit.pk}">{credit.name} (종료)</option>')
        self.assertContains(page, " (종료)", count=3)
        self.assertEqual(list(page.context["transactions"]), [entry])

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_history_places_closed_items_last_within_each_group(self, _today):
        before = DAY - timedelta(days=1)
        for kind in ("bank", "cash"):
            self.book.accounts.create(kind=kind, name="이전", closed=before, position=1)
            self.book.accounts.create(kind=kind, name="당일", closed=DAY, position=2)
            self.book.accounts.create(kind=kind, name="예전", closed=before, position=0)
        self.credit_card("이전", closed=before)
        self.credit_card("당일", closed=DAY)
        self.book.cards.create(kind="debit", bank=self.bank, name="예정", issuer="은행", started=DAY + timedelta(days=1))
        for name in ("history", "history_choices"):
            form = self.client.get(self.url(name), {"period": "all"}).context["form"]
            groups = dict(form.fields["account"].choices)
            for group, first in (("현금", "지갑"), ("입출금통장", "주거래 통장")):
                self.assertEqual([label for _, label in groups[group]], [first, "당일", "예전 (종료)", "이전 (종료)"])
            self.assertEqual([label for _, label in form.fields["card"].choices],
                             ["전체 카드", "신용", "당일", "예정", "이전 (종료)"])

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_history_options_overlap_period_and_keep_selections(self, _today):
        before, after = DAY - timedelta(days=1), DAY + timedelta(days=1)
        old = self.book.accounts.create(kind="loan", name="기존 대출", closed=before)
        new = self.book.accounts.create(kind="bank", name="새 통장", started=after)
        debit = self.book.cards.create(kind="debit", bank=self.bank, name="이전 체크", issuer="은행", closed=before)
        credit = self.credit_card("다음 신용", issuer="미래카드", started=after)
        for name in ("history", "history_choices"):
            url = self.url(name)
            for params, expected in [
                (dict(start=DAY, end=DAY), []),
                (dict(start=before, end=DAY), [old, debit]),
                (dict(start=DAY, end=after), [new, credit]),
                (dict(period="until", end=DAY), [old, debit]),
                (dict(period="all"), [old, debit, new, credit]),
            ]:
                with self.subTest(name=name, params=params):
                    page = self.client.get(url, params)
                    for item in (old, new, debit, credit):
                        self.assertEqual(item.name in page.text, item in expected)
                    for item in (debit, credit):
                        self.assertEqual(f'>{item.issuer}</option>' in page.text, item in expected)
                    self.assertEqual('<optgroup label="대출">' in page.text, old in expected)
            selected = self.client.get(url, dict(start=DAY, end=DAY, account=old.pk, card=credit.pk, issuer=debit.issuer))
            self.assertContains(selected, f'<option value="{old.pk}" selected>기존 대출 (종료)</option>')
            self.assertContains(selected, f'<option value="{credit.pk}" selected>다음 신용</option>')
            self.assertContains(selected, '<option value="미래카드">미래카드</option>')
            self.assertContains(selected, '<option value="은행" selected>은행</option>')
            self.assertNotContains(selected, debit.name)
            invalid = self.client.get(url, dict(period="all", issuer="미등록 카드사"))
            self.assertTrue(invalid.context["form"].has_error("issuer"))
            self.assertNotContains(invalid, '<option value="미등록 카드사"')
            month = self.client.get(url, {"month": DAY + timedelta(days=31)})
            self.assertNotContains(month, old.name)
            self.assertNotContains(month, debit.name)
            self.assertContains(month, new.name)
            self.assertContains(month, credit.name)

    def test_history_options_include_only_in_period_postings_from_this_book(self):
        self.spend()
        self.card.closed = DAY
        self.card.save()
        paid = DAY + timedelta(days=2)
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 100, paid)
        self.bank.started = paid + timedelta(days=1)
        self.bank.save()
        other = Book.objects.create(name="다른 장부")
        foreign = other.entries.create(kind="expense", date=paid, author=self.user, editor=self.user)
        unused = self.book.accounts.create(kind="cash", name="외부 분개", closed=DAY)
        foreign.lines.create(account=unused, amount=-1)
        for name in ("history", "history_choices"):
            url = self.url(name)
            for day in (paid, paid - timedelta(days=1)):
                page = self.client.get(url, dict(start=day, end=day, memo="검색 결과 없음", kind="income"))
                self.assertEqual("주거래 통장" in page.text, day == paid)
                self.assertEqual(">신용" in page.text, day == paid)
                self.assertEqual(">신한카드</option>" in page.text, day == paid)
                self.assertNotContains(page, unused.name)

    def test_asset_history_includes_transactions_through_selected_date(self):
        debit = self.book.cards.create(kind="debit", name="체크", bank=self.bank, issuer="신한카드")
        first = self.spend(50, DAY - timedelta(days=400), card=debit)
        for _ in range(40):
            self.spend(card=debit)
        self.spend(25, DAY + timedelta(days=1), card=debit)
        credit = self.spend(card=self.card)
        self.spend(day=DAY + timedelta(days=1), card=self.card)
        assets = self.client.get(self.url("assets"), {"date": DAY})
        url = self.url("history")
        self.assertContains(assets, f'href="{url}?account={self.bank.pk}&amp;period=until&amp;end={DAY}"')
        self.assertContains(assets, f'href="{url}?card={self.card.pk}&amp;period=until&amp;end={DAY}"')
        card_page = self.client.get(url, dict(card=self.card.pk, period="until", end=DAY))
        self.assertEqual(list(card_page.context["transactions"]), [credit])
        params = dict(account=self.bank.pk, period="until", end=DAY)
        page = self.client.get(url, params)
        self.assertContains(page, f"{DAY}까지")
        self.assertContains(page, 'name="period" value="until"')
        self.assertContains(page, f'name="end" value="{DAY}"')
        self.assertTrue(page.context["form"].fields["start"].disabled)
        self.assertFalse(page.context["form"].fields["end"].disabled)
        self.assertEqual(page.context["form"].fields["end"].label, "기준일")
        self.assertNotContains(page, 'name="month"')
        self.assertContains(page, "총 41건")
        self.assertEqual(page.context["expense"], 4050)
        self.assertContains(page, f'?account={self.bank.pk}&amp;period=until&amp;end={DAY}&amp;page=2')
        self.assertEqual(list(self.client.get(url, dict(params, page=2)).context["transactions"]), [first])
        filtered = self.client.get(url, dict(params, memo="점심", maximum=50))
        self.assertEqual(list(filtered.context["transactions"]), [first])

    def test_asset_history_does_not_link_to_a_card_in_another_book(self):
        other = Book.objects.create(name="다른 장부")
        self.card.book = other
        self.card.bank = other.accounts.create(kind="bank", name="다른 통장")
        self.card.save()
        assets = self.client.get(self.url("assets"), {"date": DAY})
        self.assertContains(assets, self.card.liability.name)
        self.assertNotContains(assets, f'?card={self.card.pk}&amp;')
        self.assertNotContains(assets, f'?account={self.card.liability_id}&amp;')

    def test_until_history_requires_a_valid_end_date(self):
        for params in ({}, {"end": "2026-02-30"}, {"end": "2100-01-01"}):
            self.assertEqual(self.client.get(self.url("history"), dict(params, period="until")).status_code, 404)

    def test_calendar_compact_won(self):
        for amount, display in [(0, "0"), (9999, "9,999"), (10000, "1만"), (-14500, "-1.5만"),
                                (123456, "12.3만"), (99999999, "1억"), (services.MAX_WON, "1000조")]:
            self.assertEqual(compact_won(amount), display)

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_calendar_selection_month_limits_and_permissions(self, _today):
        url = self.url("entry_calendar")
        leap_day = date(2024, 2, 29)
        page = self.client.get(self.url("write"), {"date": leap_day})
        self.assertContains(page, 'data-date="2024-02-29"')
        self.assertContains(page, 'aria-pressed="true"', count=1)
        self.assertContains(page, 'data-month="2024-01-01"')
        self.assertContains(page, 'data-month="2024-03-01"')
        self.assertContains(page, 'data-date="', count=29)
        self.assertNotContains(self.client.get(self.url("templates_add")), 'id="entry-calendar"')
        self.assertNotContains(self.client.get(self.url("day_entries"), {"date": DAY}), 'id="entry-calendar"')
        for month in ("", "2026-02-29", "2019-12-01", "2030-01-01"):
            self.assertEqual(self.client.get(url, {"month": month}).status_code, 404)
        self.assertContains(self.client.get(url, {"month": "2020-01-01"}), 'data-month="2019-12-01" disabled')
        self.assertContains(self.client.get(url, {"month": "2029-12-01"}), 'data-month="2030-01-01" disabled')
        self.assertEqual(self.client.post(url, {"month": DAY}).status_code, 405)

    def test_calendar_net_zero_no_transactions_and_book_scope(self):
        self.spend(123456)
        self.spend(-123456)
        self.spend(-123456, DAY + timedelta(days=1))
        self.spend(1000, DAY + timedelta(days=2))
        self.spend(3000, date(2027, 1, 1))
        other = Book.objects.create(name="다른 장부")
        services.set_opening(other.accounts.create(name="현금", kind="cash"), self.user, 5000, DAY - timedelta(days=1))
        page = self.client.get(self.url("entry_calendar"), {"month": DAY})
        self.assertContains(page, "2026-12-11 (금) 거래 없음")
        self.assertContains(page, "2026-12-12 (토) 지출 0원")
        self.assertNotContains(page, "지출 0원 수입 0원")
        self.assertContains(page, "2026-12-13 (일) 지출 -123,456원")
        self.assertContains(page, "<strong>-122,<wbr>456원</strong>", html=True)
        self.assertContains(page, '<span class="compact">-12.3만</span>', html=True)
        self.assertNotContains(page, "3,000원")
        self.assertNotContains(page, "점심")

    def test_calendar_public_holidays_and_empty_month(self):
        page = self.client.get(self.url("write"), {"date": "2026-10-03"})
        self.assertContains(page, "2026-10 월 합계")
        self.assertContains(page, "<strong>0원</strong>", count=3, html=True)
        for day, name in [("03 (토)", "개천절"), ("05 (월)", "개천절 대체 휴일")]:
            self.assertContains(page, f'2026-10-{day} {name} 거래 없음')
            self.assertContains(page, f'title="{name}"')
        may = self.client.get(self.url("entry_calendar"), {"month": "2024-05-01"})
        self.assertContains(may, "2024-05-01 (수) 거래 없음")
        self.assertContains(may, "2024-05-05 (일) 어린이날")

    def test_calendar_card_discount_installments_and_payment(self):
        self.client.post(self.url("write"), self.purchase_data(months=2, rate="12"))
        bill = next(services.bills([self.card]))
        services.pay(self.book, self.user, bill.pk, self.bank, bill.outstanding, DAY + timedelta(days=1))
        page = self.client.get(self.url("entry_calendar"), {"month": DAY})
        self.assertContains(page, "2026-12-12 (토) 지출 11,000원")
        self.assertContains(page, f"이체 {bill.outstanding:,}원")
        for day, amounts, _ in page.context["calendar"]["days"]:
            if amounts:
                history = self.client.get(self.url("history"), {"start": day, "end": day})
                for kind, _, value in amounts:
                    self.assertEqual(value or 0, history.context[kind])

    def test_write_shows_all_entries_for_selected_day(self):
        url = self.url("write")
        daily = self.url("day_entries")
        self.assertEqual(self.client.get(url).context["day"], timezone.localdate())
        rows = [self.spend(n) for n in range(1, 8)]
        self.spend(day=DAY + timedelta(days=1))
        for page in (self.client.get(url, {"date": DAY}), self.client.get(daily, {"date": DAY})):
            self.assertContains(page, "2026-12-12 (토) 거래 내역 (7건)")
            self.assertEqual(list(page.context["transactions"]), rows[::-1])
            self.assertContains(page, 'aria-label="거래 복사"', count=7)
        empty = self.client.get(daily, {"date": DAY - timedelta(days=1)})
        self.assertContains(empty, "거래 내역 (0건)")
        self.assertContains(empty, "해당 날짜에 거래가 없습니다.")
        self.assertNotContains(empty, 'id="entry"')
        for path in (url, daily):
            self.assertEqual(self.client.get(path, {"date": "2100-01-01"}).status_code, 404)

    def test_only_new_entry_amount_enables_enter_to_save(self):
        entry = self.spend()
        self.assertContains(self.client.get(self.url("write")), 'data-field="amount" data-save-on-enter', count=1)
        for url in (self.url("edit", entry.pk), self.url("copy", entry.pk), self.url("templates_add")):
            self.assertNotContains(self.client.get(url), "data-save-on-enter")

    def test_only_new_entry_consumes_initial_date_query(self):
        url = self.url("write")
        page = self.client.get(url, {"date": DAY})
        self.assertEqual(page.context["form"]["date"].value(), DAY)
        self.assertContains(page, "data-clear-date-query")
        self.assertNotContains(self.client.get(url), "data-clear-date-query")
        entry = self.spend()
        for name in ("edit", "copy"):
            page = self.client.get(self.url(name, entry.pk), {"source": "write", "date": DAY})
            self.assertNotContains(page, "data-clear-date-query")

    def test_write_uses_submitted_date_on_errors_preview_and_save(self):
        url = self.url("write") + "?date=2026-12-01"
        entry = self.spend()
        data = self.purchase_data(discount=0)
        for changes in ({"amount": 0}, {"preview": 1}):
            page = self.client.post(url, dict(data, **changes))
            self.assertContains(page, "data-save-on-enter")
            self.assertNotContains(page, "data-clear-date-query")
            self.assertEqual(list(page.context["transactions"]), [entry])
        invalid = self.client.post(url, dict(data, date=""))
        self.assertTrue(invalid.context["form"].has_error("date"))
        self.assertNotContains(invalid, 'class="records"')
        saved = self.client.post(url, data, follow=True)
        self.assertRedirects(saved, self.url("write") + f"?date={DAY}")
        self.assertEqual(saved.context["form"]["date"].value(), DAY)
        self.assertContains(saved, "거래 내역 (2건)")

    def test_transaction_pages_show_full_multiline_memo(self):
        prefix = "가" * 52
        data = self.purchase_data(discount=0, memo=f"{prefix}\r\n\r\n<둘째 줄> & 끝")
        self.assertEqual(self.client.post(self.url("write"), data).status_code, 302)
        memo = f"{prefix}<br><br>&lt;둘째 줄&gt; &amp; 끝"
        expected = f'<td class="note">{memo}</td>'
        self.assertContains(self.client.get(self.url("history"), {"month": DAY}), expected)
        self.assertContains(self.client.get(self.url("write"), {"date": DAY}), expected)
        bill = self.client.get(self.url("bill", self.card.statements.get().pk))
        self.assertContains(bill, f'<div class="memo">{memo}</div>')
        entry = self.book.entries.get()
        self.assertContains(self.client.get(self.url("detail", entry.pk)), memo)
        schedule = self.url("schedule", self.card.pk, entry.pk)
        for page in (self.client.get(schedule), self.client.post(schedule, {"0-month": ""})):
            self.assertContains(page, f"{memo} · 12,000원")

    def test_bill_blank_memo_and_actions_by_role(self):
        entry = services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{self.food.pk}", 200)], [(f"c{self.card.pk}", 200)]], months=2)
        bill = self.card.statements.last()
        payment = services.pay(self.book, self.user, bill.pk, self.bank, 100, bill.due)
        url = self.url("bill", bill.pk)
        page = self.client.get(url)
        self.assertContains(page, '<div class="memo"></div>')
        self.assertContains(page, "지출 · 2회")
        self.assertContains(page, 'aria-label="거래 상세"', count=2)
        self.assertContains(page, self.url("schedule", self.card.pk, entry.pk))
        self.assertContains(page, self.url("cancel", payment.pk))
        self.book.members.update(role="viewer")
        page = self.client.get(url)
        self.assertContains(page, 'aria-label="거래 상세"', count=2)
        detail = self.url("detail", entry.pk) + f"?source=bill&bill={bill.pk}&installment=2"
        self.assertContains(page, f'href="{escape(detail)}"')
        self.assertEqual(self.client.get(detail).context["back_url"], f"{url}#transaction-{entry.pk}-2")
        self.assertNotContains(page, self.url("schedule", self.card.pk, entry.pk))
        self.assertNotContains(page, self.url("cancel", payment.pk))

    def test_blank_memo_and_transaction_links(self):
        opening = services.set_opening(self.cash, self.user, 1000, DAY)
        entry = services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{self.food.pk}", 100)], [(f"a{self.cash.pk}", 100)]])
        history = self.url("history")
        month_query = "?month=2026-12-01&amp;source=history"
        for page, query in ((self.client.get(history, {"month": DAY}), month_query),
                            (self.client.get(self.url("write"), {"date": DAY}), f"?source=write&amp;date={DAY}")):
            self.assertContains(page, '<td class="note"></td>')
            self.assertContains(page, '<small>지출</small>')
            self.assertContains(page, f'id="transaction-{entry.pk}"', count=1)
            self.assertContains(page, f'href="{self.url("detail", entry.pk)}{query}"', count=1)
            self.assertContains(page, f'href="{self.url("detail", opening.pk)}{query}"')
            self.assertContains(page, f'href="{self.url("copy", entry.pk)}"')
            self.assertNotContains(page, self.url("copy", opening.pk))
        self.book.members.update(role="viewer")
        page = self.client.get(history, {"month": DAY})
        self.assertContains(page, f'href="{self.url("detail", entry.pk)}{month_query}"')
        self.assertNotContains(page, self.url("copy", entry.pk))

    def test_history_filters_survive_detail_preview_edit_and_cancel(self):
        entry = services.record(self.book, self.user, "expense", DAY, "점심 & 커피 + 10%", [
            [(f"a{self.food.pk}", 100)], [(f"a{self.cash.pk}", 40), (f"c{self.card.pk}", 60)]])
        filters = dict(period="until", end=DAY, kind="expense", memo=entry.memo, account=self.cash.pk,
                       category=self.food.pk, issuer=self.card.issuer, card=self.card.pk, minimum=0, maximum="1,000")
        args = [self.book.pk, entry.pk]
        query = dict(filters, source="history")
        detail = reverse("detail", args=args, query=query)
        edit = reverse("edit", args=args, query=query)
        back = reverse("history", args=[self.book.pk], query=filters, fragment=f"transaction-{entry.pk}")
        self.assertContains(self.client.get(back), f'href="{escape(detail)}"')
        page = self.client.get(detail)
        self.assertContains(page, f'href="{escape(back)}">돌아가기</a>')
        self.assertContains(page, f'href="{escape(edit)}"')
        data = self.purchase_data(100, 0, memo="저녁", version=entry.version)
        for page in (self.client.get(edit), self.client.post(edit, {}), self.client.post(edit, dict(data, preview=1))):
            self.assertContains(page, f'href="{escape(detail)}">취소</a>')
        saved = self.client.post(edit, data, follow=True)
        self.assertRedirects(saved, detail)
        self.assertContains(saved, f'href="{escape(back)}">돌아가기</a>')
        self.assertContains(self.client.get(back), "표시할 거래가 없습니다.")

    def test_detail_back_to_selected_day_bill_or_transaction_month(self):
        entry = self.spend()
        detail = self.url("detail", entry.pk)
        anchor = f"#transaction-{entry.pk}"
        for query, day in (({"source": "write"}, DAY), ({"source": "write", "date": "2026-12-01"}, "2026-12-01")):
            self.assertEqual(self.client.get(detail, query).context["back_url"], self.url("write") + f"?date={day}{anchor}")
        bill = self.card.statements.get()
        url = self.url("bill", bill.pk)
        source = f"?source=bill&bill={bill.pk}&installment=0"
        page = self.client.get(url)
        self.assertContains(page, f'id="transaction-{entry.pk}-0"')
        self.assertContains(page, f'href="{detail}{escape(source)}"')
        self.assertEqual(self.client.get(detail + source).context["back_url"], url + anchor + "-0")
        fallback = f'{self.url("history")}?month={entry.date}{anchor}'
        self.assertEqual(self.client.get(detail).context["back_url"], fallback)
        self.assertEqual(self.client.get(detail, {"source": "//example.org"}).context["back_url"], fallback)
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, [(date(2027, 2, 1), 100, 0, 0)])
        self.assertEqual(self.client.get(detail + source).context["back_url"], fallback)

    def test_history_signed_amount_range(self):
        positive = self.spend(20000)
        negative = self.spend(-12000)
        small = self.spend(-500)
        url = self.url("history")
        for bounds, expected, total in [
            (dict(maximum=-1), [small, negative], -12500),
            (dict(minimum="-12,000", maximum="-1,000"), [negative], -12000),
            (dict(minimum=0), [positive], 20000),
            (dict(minimum=-500, maximum=20000), [small, positive], 19500),
            (dict(maximum=-12001), [], 0),
        ]:
            with self.subTest(bounds=bounds):
                page = self.client.get(url, dict(month=DAY, **bounds))
                self.assertEqual(list(page.context["transactions"]), expected)
                self.assertEqual(page.context["expense"], total)
        invalid = self.client.get(url, dict(month=DAY, minimum=0, maximum=-1))
        self.assertContains(invalid, "최소 금액은 최대 금액을 넘을 수 없습니다.")
