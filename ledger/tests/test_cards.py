from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.utils import timezone

from .. import services
from ..models import Book, Membership
from .base import DAY, LedgerTestCase, User


class CardsTests(LedgerTestCase):
    def test_iso_card_dates_and_payment_memo(self):
        self.spend(day=date(2026, 3, 9))
        row = self.card.statements.get()
        statements = self.client.get(self.url("statements"), {"month": "2026-04-01"})
        self.assertContains(statements, "신용 · 2026-04")
        bill = self.client.get(self.url("bill", row.pk))
        for page in (statements, bill):
            self.assertContains(page, "2026-04-14 (화)")
        self.assertContains(bill, "2026-04 청구서")
        self.assertContains(bill, "이용기간 2026-03-01 ~ 2026-03-31")
        self.assertContains(bill, "<p>결제일 2026-04-14 · 결제 예정일")
        self.assertContains(bill, "2026-03-09 · 지출")
        payment = services.pay(self.book, self.user, row.pk, self.bank, 100, date(2026, 5, 4))
        self.assertEqual(payment.memo, "신용 2026-04 대금 납부")

    def test_card_order_and_stale_save(self):
        url = self.url("cards")
        self.assertNotContains(self.client.get(url), 'id="order-start"')
        card = dict(kind="debit", name="체크", bank=self.bank.pk, issuer="우리카드", started=DAY)
        self.client.post(self.url("cards_add"), card)
        debit = self.book.cards.get(kind="debit")
        version = self.client.get(url).context["order_version"]
        self.assertRedirects(self.client.post(url, dict(version=version, order=[debit.pk, self.card.pk])), url)
        stale = self.client.post(url, dict(version=version, order=[self.card.pk, debit.pk]), follow=True)
        self.assertContains(stale, "최신 목록")
        self.client.post(self.url("cards_add"), dict(card, name="새 카드"))
        names = ["체크", "신용", "새 카드"]
        self.assertEqual(list(self.book.cards.values_list("name", flat=True)), names)
        choices = self.client.get(self.url("write")).context["payload"]["choices"]
        self.assertEqual([c["name"] for c in choices if c["group"] == "card"], names)

    def test_edit_keeps_original_debit_bank_and_updates_discount_memo(self):
        bank = self.book.accounts.create(kind="bank", name="이전 통장")
        debit = self.book.cards.create(kind="debit", name="체크", bank=bank)
        sides = [[(f"a{self.food.pk}", 1000)], [(f"c{debit.pk}", 1000)]]
        entry = services.record(self.book, self.user, "expense", DAY, "할인", sides, discount=100)
        debit.bank = self.bank
        debit.save()
        services.record(self.book, self.user, "expense", DAY, "메모", sides, entry.pk, entry.version, discount=100)
        self.assertEqual(entry.adjustments.get().memo, "메모")
        self.assertEqual(bank.lines.aggregate(Sum("amount"))["amount__sum"], -900)
        self.assertFalse(self.bank.lines.exists())
        self.assertFalse(self.card.statements.exists())

    def test_card_bank_restrictions(self):
        other = self.book.accounts.create(kind="bank", name="다른 통장")
        self.book.accounts.create(kind="bank", name="종료 통장", closed=DAY - timedelta(days=1))
        self.book.accounts.create(kind="saving", name="적금")
        self.spend()
        statement = self.card.statements.get()
        for url, data in [
            (self.url("cards_add"), dict(kind="debit", name="체크", issuer="우리카드", started=DAY)),
            (self.url("cards_add"), dict(kind="credit", name="신용2", issuer="우리카드", started=DAY,
                                         closing_day=31, due_day=14)),
            (self.url("bill", statement.pk), dict(amount=100, date=DAY)),
        ]:
            form = self.client.post(url, dict(data, bank=self.cash.pk)).context["form"]
            self.assertTrue(form.has_error("bank"))
            self.assertEqual(list(form.fields["bank"].queryset), [self.bank, other])
        with self.assertRaises(ValidationError):
            services.pay(self.book, self.user, statement.pk, self.cash, 100, DAY)
        services.pay(self.book, self.user, statement.pk, other, 100, DAY)
        for account in (self.bank, other):
            result = self.client.post(self.url("accounts_edit", account.pk), dict(
                kind="cash", name=account.name, started=DAY, initial_amount=0))
            self.assertTrue(result.context["form"].has_error("kind"))

    def test_card_dates_linked_bank_and_payments(self):
        after = DAY + timedelta(days=1)
        url = self.url("cards_edit", self.card.pk)
        data = dict(name=self.card.name, issuer=self.card.issuer, started=DAY,
                    bank=self.bank.pk, due_day=14, closing_day=31)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        with self.assertRaises(ValidationError):
            self.spend(day=DAY - timedelta(days=1))
        self.assertFalse(self.card.statements.exists())
        self.spend(day=after)
        statement = self.card.statements.get()
        bank_data = dict(name=self.bank.name, kind="bank", started=DAY, closed=after, initial_amount=0)
        bank_url = self.url("accounts_edit", self.bank.pk)
        self.assertContains(self.client.post(bank_url, bank_data), "연결된 카드")
        self.assertEqual(self.client.post(url, dict(data, closed=after)).status_code, 302)
        other = self.book.accounts.create(kind="bank", name="과거 통장", started=DAY, closed=after)
        bill = self.url("bill", statement.pk)
        invalid = dict(bank=other.pk, amount=100, date=after + timedelta(days=1))
        self.assertTrue(self.client.post(bill, invalid).context["form"].has_error("bank"))
        with self.assertRaises(ValidationError):
            services.pay(self.book, self.user, statement.pk, other, 100, DAY - timedelta(days=1))
        self.assertEqual(self.client.post(bill, dict(invalid, date=after)).status_code, 302)
        self.assertEqual(self.client.post(url, dict(data, closed=after)).status_code, 302)
        self.card.refresh_from_db()
        self.assertEqual(self.card.liability.closed, after)
        self.assertEqual(self.card.liability.started, DAY)
        self.assertEqual(self.client.post(bank_url, bank_data).status_code, 302)
        self.assertTrue(self.client.post(url, data).context["form"].has_error("bank"))
        with self.assertRaises(ValidationError):
            self.spend(day=date(2027, 1, 3))
        self.assertEqual(self.card.statements.count(), 1)

    def test_debit_card_period_and_existing_usage(self):
        after = DAY + timedelta(days=1)
        data = dict(kind="debit", name="체크", issuer="KB국민카드", started=DAY,
                    bank=self.bank.pk, closed=after)
        self.assertEqual(self.client.post(self.url("cards_add"), data).status_code, 302)
        card = self.book.cards.get(kind="debit")
        self.spend(card=card, day=DAY)
        self.spend(card=card, day=after)
        for day in (DAY - timedelta(days=1), after + timedelta(days=1)):
            with self.assertRaises(ValidationError):
                self.spend(card=card, day=day)
        url = self.url("cards_edit", card.pk)
        for field, day in [("started", after), ("closed", DAY)]:
            response = self.client.post(url, {**data, field: day})
            self.assertTrue(response.context["form"].has_error(field))
        self.bank.started = after
        self.bank.save()
        with self.assertRaises(ValidationError):
            self.spend(card=card, day=DAY)

    def test_unpaid_statement_allows_closure_and_later_payment(self):
        self.spend(100)
        later = date(2027, 1, 4)
        self.spend(-100, later)
        self.assertEqual(services.balances(self.book, later)["debt"], 0)
        data = dict(name=self.card.name, issuer=self.card.issuer, started=DAY, closed=later,
                    bank=self.bank.pk, due_day=14, closing_day=31)
        self.assertEqual(self.client.post(self.url("cards_edit", self.card.pk), data).status_code, 302)
        self.card.refresh_from_db()
        self.assertEqual(self.card.closed, later)
        self.assertEqual(self.card.liability.closed, later)
        services.pay(self.book, self.user, self.card.statements.earliest("month").pk,
                     self.bank, 100, later + timedelta(days=1))
        with self.assertRaises(ValidationError):
            self.spend(100, later + timedelta(days=1))

    def test_settings_sources_only_for_new_cards_in_current_book(self):
        today = timezone.localdate()
        self.credit_card("종료", closed=today - timedelta(days=1))
        self.credit_card("예정", started=today + timedelta(days=1))
        self.credit_card("다른 신용", issuer="지역은행", closed=today, due=17)
        self.book.cards.create(kind="debit", name="체크", bank=self.bank, issuer="신한카드")
        other = Book.objects.create(name="다른 장부")
        other.cards.create(kind="credit", name="비공개", issuer="다른은행", due_day=1, closing_day=31,
                           bank=other.accounts.create(kind="bank", name="비공개"),
                           liability=other.accounts.create(kind="credit", name="비공개"))
        page = self.client.get(self.url("cards_add"))
        self.assertContains(page, "설정 가져오기")
        self.assertEqual([field.label for field in page.context["form"]][-6:],
                         ["연결계좌", "결제일", "초기 미결제액", "마감일", "메모", "자산 현황에 표시"])
        self.assertEqual(page.context["form"].bank_options["sources"], [
            dict(name="신용", issuer="신한카드", bank_id=self.bank.pk, closing_day=31, due_day=14),
            dict(name="다른 신용", issuer="지역은행", bank_id=self.bank.pk, closing_day=31, due_day=17),
        ])
        self.assertNotContains(self.client.get(self.url("cards_edit", self.card.pk)), "설정 가져오기")
        self.assertNotContains(self.client.get(self.url("history")), "다른은행")

    def test_card_memos_are_optional_and_separate_from_payment_settings(self):
        for kind in ("credit", "debit"):
            with self.subTest(kind=kind):
                data = dict(kind=kind, name=kind, issuer="신한카드", started=DAY, bank=self.bank.pk,
                            memo=f"{kind} 혜택\n<할인>")
                if kind == "credit":
                    data.update(due_day=14, closing_day=31)
                self.assertEqual(self.client.post(self.url("cards_add"), data).status_code, 302)
                card = self.book.cards.get(name=kind)
                edit = self.url("cards_edit", card.pk)
                self.assertEqual(self.client.get(edit).context["form"]["memo"].value(), data["memo"])
                self.assertContains(self.client.get(self.url("cards")), f"{kind} 혜택<br>&lt;할인&gt;")
                self.assertNotContains(self.client.get(self.url("cards_add")), f"{kind} 혜택")
                self.assertEqual(self.client.post(edit, dict(data, memo="수정")).status_code, 302)
                card.refresh_from_db()
                self.assertEqual(card.memo, "수정")
                self.assertEqual(self.client.post(edit, dict(data, memo="")).status_code, 302)
                card.refresh_from_db()
                self.assertEqual(card.memo, "")
        self.assertFalse(self.book.entries.exists())

    def test_issuer_filter_matches_one_card_and_counts_whole_transaction_once(self):
        debit = self.book.cards.create(kind="debit", name="체크", bank=self.bank, issuer="신한카드")
        other = self.credit_card("기타 신용", issuer="지역은행")
        self.spend(10)
        self.spend(20, card=debit)
        self.spend(30, card=other)
        services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{self.food.pk}", 60)], [(f"c{self.card.pk}", 10), (f"c{debit.pk}", 20), (f"c{other.pk}", 30)]])
        url = self.url("history")
        params = dict(month=DAY, issuer="신한카드")
        page = self.client.get(url, params)
        self.assertContains(page, 'data-issuer="신한카드"')
        self.assertContains(page, '<option value="신한카드" selected>신한카드</option>', count=1)
        for label in ("전체 분류", "전체 자산 계정", "전체 카드사", "전체 카드"):
            self.assertContains(page, f">{label}</option>")
        self.assertEqual(page.context["expense"], 90)
        self.assertEqual(self.client.get(url, dict(params, card=debit.pk)).context["expense"], 80)
        self.assertEqual(self.client.get(url, dict(params, card=other.pk)).context["expense"], 0)
        self.assertEqual(self.client.get(url, dict(params, issuer="지역은행")).context["expense"], 90)
        self.assertTrue(self.client.get(url, dict(params, issuer="미등록")).context["form"].has_error("issuer"))

    def test_card_issuer_choices_and_custom_name(self):
        url = self.url("cards_add")
        form = self.client.get(url).context["form"]
        self.assertEqual([label for _, label in form.fields["issuer"].choices], [
            "카드사 선택", "KB국민카드", "롯데카드", "비씨카드", "삼성카드",
            "신한카드", "우리카드", "하나카드", "현대카드", "기타",
        ])
        data = dict(kind="debit", name="체크", issuer="other", bank=self.bank.pk, started=DAY)
        for issuer, custom, field in [("", "", "issuer"), ("임의", "", "issuer"),
                                      ("other", "  ", "custom_issuer"), ("other", "가" * 61, "custom_issuer")]:
            invalid = self.client.post(url, dict(data, issuer=issuer, custom_issuer=custom))
            self.assertTrue(invalid.context["form"].has_error(field))
        self.assertEqual(self.client.post(url, dict(data, custom_issuer="  지역은행  ")).status_code, 302)
        card = self.book.cards.get(name="체크")
        self.assertEqual(card.issuer, "지역은행")
        edit = self.url("cards_edit", card.pk)
        form = self.client.get(edit).context["form"]
        self.assertEqual(form["issuer"].value(), "other")
        self.assertEqual(form["custom_issuer"].value(), "지역은행")
        self.assertEqual(self.client.post(edit, dict(data, issuer="비씨카드", custom_issuer="지역은행")).status_code, 302)
        card.refresh_from_db()
        self.assertEqual(card.issuer, "비씨카드")
        self.assertEqual(self.client.get(edit).context["form"]["issuer"].value(), "비씨카드")

    def test_hidden_credit_card_can_be_paid_and_restored(self):
        add = self.url("cards_add")
        self.assertTrue(self.client.get(add).context["form"]["show_in_assets"].value())
        data = dict(kind="credit", name="업무용", issuer="신한카드", started=DAY,
                    bank=self.bank.pk, closing_day=31, due_day=14)
        self.assertContains(self.client.post(add, data, follow=True), "현황 숨김")
        card = self.book.cards.get(name=data["name"])
        edit = self.url("cards_edit", card.pk)
        self.assertFalse(self.client.get(edit).context["form"]["show_in_assets"].value())
        self.spend(500, card=card)
        self.spend(100)
        page = self.client.get(self.url("assets"), {"date": DAY})
        self.assertNotContains(page, card.name)
        self.assertContains(page, "부채 1개가 목록에서 제외되었습니다.")
        self.assertEqual((page.context["debt"], page.context["change"]), (100, -100))
        services.pay(self.book, self.user, card.statements.get().pk, self.bank, 200, DAY)
        self.assertEqual(services.balances(self.book, DAY)["net"], -300)
        self.assertEqual(self.client.post(edit, dict(data, show_in_assets="on")).status_code, 302)
        self.assertEqual(services.balances(self.book, DAY)["net"], -600)

    def test_debit_visibility_follows_bank_and_cannot_change_it(self):
        self.bank.show_in_assets = False
        self.bank.save()
        debit = self.book.cards.create(kind="debit", name="체크", issuer="우리카드", bank=self.bank)
        url = self.url("cards_edit", debit.pk)
        page = self.client.get(url)
        field = page.context["form"]["show_in_assets"]
        self.assertTrue(field.field.disabled)
        self.assertFalse(field.value())
        self.assertContains(page, "체크카드는 연결계좌의 자산 현황 표시 설정을 따릅니다.")
        data = dict(name=debit.name, issuer=debit.issuer, started=DAY, bank=self.bank.pk, show_in_assets="on")
        other = self.book.accounts.create(kind="bank", name="표시 통장")
        invalid = self.client.post(url, dict(data, name="", bank=other.pk))
        self.assertTrue(invalid.context["form"]["show_in_assets"].value())
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.bank.refresh_from_db()
        self.assertFalse(self.bank.show_in_assets)
        credit = self.client.get(self.url("cards_edit", self.card.pk)).context["form"]
        self.assertTrue(credit["show_in_assets"].value())
        self.assertEqual(services.balances(self.book, DAY)["hidden"], {"assets": 1, "debts": 0})

    def test_cannot_hide_another_books_card_liability(self):
        other = Book.objects.create(name="다른 장부")
        liability = other.accounts.create(kind="credit", name="다른 카드부채")
        self.card.liability = liability
        self.card.save()
        edit = self.url("cards_edit", self.card.pk)
        self.assertEqual(self.client.get(edit).status_code, 404)
        data = dict(name=self.card.name, issuer=self.card.issuer, started=DAY,
                    bank=self.bank.pk, closing_day=31, due_day=14)
        self.assertEqual(self.client.post(edit, data).status_code, 404)
        liability.refresh_from_db()
        self.assertTrue(liability.show_in_assets)

    def test_card_creation_and_debit(self):
        kind = self.client.get(self.url("cards_add")).context["form"]["kind"]
        self.assertEqual(list(kind.field.choices), [("credit", "신용카드"), ("debit", "체크카드")])
        self.assertEqual(kind.value(), "credit")
        data = dict(kind="debit", name="체크", issuer="하나카드", bank=self.bank.pk, started=DAY)
        self.assertEqual(self.client.post(self.url("cards_add"), data).status_code, 302)
        card = self.book.cards.get(name="체크")
        saved_kind = self.client.get(self.url("cards_edit", card.pk)).context["form"]["kind"]
        self.assertEqual(saved_kind.value(), "debit")
        self.assertTrue(saved_kind.field.disabled)
        entry = self.spend(90, card=card)
        self.assertEqual(entry.lines.get(card=card).account, self.bank)
        self.assertFalse(card.statements.exists())
        self.spend(120)
        summary = services.balances(self.book, DAY)
        self.assertEqual((summary["total"], summary["debt"]), (-90, 120))
        self.spend(-40, card=card)
        self.assertEqual(services.balances(self.book, DAY)["total"], -50)
        self.assertFalse(card.statements.exists())
        data.update(kind="credit", name="추가", initial_amount=300, closing_day=15, due_day=28, show_in_assets="on")
        self.assertEqual(self.client.post(self.url("cards_add"), data).status_code, 302)
        extra = self.book.cards.get(name="추가")
        self.assertTrue(extra.liability_id)
        self.assertEqual(services.balances(self.book, DAY)["debt"], 420)
        self.assertEqual(self.client.post(self.url("cards_edit", extra.pk),
                                         dict(data, closing_day=5)).status_code, 302)
        self.assertEqual(extra.statements.get().month, date(2027, 1, 1))

    def test_edit_opening_amount_keeps_manually_assigned_month(self):
        account = self.card.liability
        target = date(2027, 2, 1)
        entry = services.set_opening(account, self.user, 5000, DAY, self.card)
        services.revise(self.book, self.user, entry.pk, self.card.pk, entry.version, [(target, 5000, 0, 0)])
        services.set_opening(account, self.user, 5500, DAY, self.card)
        line = services.opening_line(account)
        self.assertEqual((line.amount, line.statement.month, line.manual_month), (-5500, target, True))
        with self.assertRaises(ValidationError):
            services.set_opening(account, self.user, 5500, date(2027, 3, 1), self.card)
        self.assertEqual(services.opening_line(account).transaction.date, DAY)

    def test_card_opening_follows_start_and_preserves_paid_statement(self):
        start = date(2026, 12, 31)
        january = date(2027, 1, 1)
        add = self.url("cards_add")
        self.assertNotIn("initial_day", self.client.get(add).context["form"].fields)
        data = dict(kind="credit", name="신규", issuer="신한카드", bank=self.bank.pk,
                    started=start, closing_day=31, due_day=14, initial_amount="300,000", show_in_assets="on")
        self.assertEqual(self.client.post(add, dict(data, initial_day=january)).status_code, 302)
        card = self.book.cards.get(name="신규")
        edit = self.url("cards_edit", card.pk)
        self.assertNotIn("initial_day", self.client.get(edit).context["form"].fields)
        line = services.opening_line(card.liability)
        self.assertEqual((line.transaction.date, line.amount, line.statement.month), (start, -300000, january))
        self.assertEqual(services.balances(self.book, start - timedelta(days=1))["debt"], 0)
        self.assertEqual(services.balances(self.book, start)["debt"], 300000)
        self.assertEqual(self.client.get(self.url("history"), {"month": start}).context["expense"], 0)

        self.assertEqual(self.client.post(edit, dict(data, started=january)).status_code, 302)
        statement = card.statements.get()
        self.assertEqual(statement.month, date(2027, 2, 1))
        self.assertEqual(services.opening_line(card.liability).transaction.date, january)
        self.assertEqual(services.balances(self.book, start)["debt"], 0)
        services.pay(self.book, self.user, statement.pk, self.bank, 300000, statement.due)
        self.assertContains(self.client.post(edit, data), "완납한 기초잔액은 변경할 수 없습니다.")
        card.refresh_from_db()
        self.assertEqual((card.started, card.liability.started), (january, january))
        self.assertEqual(card.statements.get().settled_due, statement.due)

    def test_debit_bank_snapshot_and_shared_edit(self):
        old = self.book.accounts.create(kind="bank", name="이전 통장")
        card = self.book.cards.create(name="체크", kind="debit", bank=old, issuer="카드사")
        entry = self.spend(70, card=card)
        card.bank = self.bank
        card.save()
        result = self.client.post(self.url("accounts_edit", old.pk), dict(
            kind="cash", name=old.name, started=DAY, initial_amount=0))
        self.assertTrue(result.context["form"].has_error("kind"))
        colleague = User.objects.create_user("partner")
        member = Membership.objects.create(book=self.book, user=colleague, role="editor")
        self.client.force_login(colleague)
        payload = dict(kind="expense", amount=70, left=f"a{self.food.pk}", right=f"c{card.pk}",
                       left_amount=70, right_amount=70, date=DAY, memo="공동 편집", version=1)
        url = self.url("edit", entry.pk)
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        entry.refresh_from_db()
        self.assertEqual((entry.author, entry.editor), (self.user, colleague))
        self.assertEqual(entry.lines.get(card=card).account, old)
        self.assertEqual(self.spend(30, card=card).lines.get(card=card).account, self.bank)
        member.role = "viewer"
        member.save()
        self.assertEqual(self.client.post(url, dict(payload, version=2)).status_code, 403)
        self.client.force_login(self.user)
        self.assertContains(self.client.post(url, payload), "이미 변경된 거래")
        self.assertContains(self.client.get(self.url("detail", entry.pk)), "공동 편집")
