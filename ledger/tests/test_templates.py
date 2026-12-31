from datetime import date, timedelta
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .. import services
from ..models import Book, Membership, TransactionTemplate
from .base import DAY, LedgerTestCase, User


class TemplatesTests(LedgerTestCase):
    def test_template_list_and_picker_share_split_labels(self):
        item = self.book.templates.create(title="점심과 커피", kind="expense", amount=12000)
        cafe = self.book.accounts.get(name="카페")
        item.lines.create(side=0, account=self.food, amount=9000)
        item.lines.create(side=0, account=cafe, amount=3000)
        item.lines.create(side=1, card=self.card, amount=10000)
        item.lines.create(side=1, account=self.cash, amount=2000)
        page = self.client.get(self.url("templates"))
        self.assertContains(page, '<th scope="col">지출 분류</th>', html=True)
        self.assertContains(page, '<th scope="col">결제수단</th>', html=True)
        self.assertContains(page, '<div>식비 › 외식</div><div>식비 › 카페</div>', html=True)
        self.assertContains(page, '<div data-issuer="신한카드" title="신한카드">신용</div>', html=True)
        self.assertContains(page, "12,000원")
        choices = self.url("template_choices")
        parts = self.client.get(choices, {"date": DAY}).json()["current"][0]["parts"]
        self.assertEqual([[p["label"] for p in side] for side in parts],
                         [["식비 › 외식", "식비 › 카페"], ["신용", "지갑"]])
        self.assertEqual(parts[1][0]["issuer"], "신한카드")

        cafe.parent.active = False
        cafe.parent.save()
        self.cash.delete()
        page = self.client.get(self.url("templates"))
        self.assertContains(page, "식비 › 카페 (사용 중지)")
        self.assertContains(page, "다시 선택", count=1)
        loaded = self.client.get(choices, {"date": DAY}).json()["current"][0]
        self.assertEqual(loaded["parts"][0][1]["label"], "다시 선택")
        self.assertEqual(loaded["parts"][1][1]["label"], "다시 선택")
        self.assertEqual(loaded["rows"][1], [[f"c{self.card.pk}", 10000], ["", 2000]])

    def test_template_lists_do_not_expose_other_books_or_query_each_row(self):
        other = Book.objects.create(name="다른 장부")
        bank = other.accounts.create(kind="bank", name="비공개 계좌")
        card = other.cards.create(name="비공개 카드", issuer="비공개 카드사", kind="debit", bank=bank)
        item = self.book.templates.create(title="이전 설정", kind="transfer")
        item.lines.create(side=0, account=bank)
        item.lines.create(side=1, card=card)
        urls = [self.url("templates") + "?kind=transfer", self.url("template_choices") + f"?date={DAY}&kind=transfer"]
        counts = []
        for url in urls:
            with CaptureQueriesContext(connection) as queries:
                page = self.client.get(url)
            counts.append(len(queries))
            if url == urls[0]:
                self.assertNotContains(page, "비공개")
                self.assertContains(page, "다시 선택", count=2)
            else:
                self.assertNotIn("비공개", str(page.json()))
        for i in range(5):
            item = self.book.templates.create(title=f"이체 {i}", kind="transfer")
            item.lines.create(side=0, account=self.bank)
            item.lines.create(side=1, account=self.cash)
        for url, count in zip(urls, counts):
            with self.assertNumQueries(count):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_template_tab_counts_and_kind_changes(self):
        self.book.templates.create(title="지출", kind="expense", position=20)
        self.book.templates.create(title="수입", kind="income", position=5)
        Book.objects.create(name="다른 장부").templates.create(title="비공개", kind="income")
        url = self.url("templates")
        page = self.client.get(url)
        self.assertEqual(page.context["kind"], "expense")
        self.assertNotContains(page, 'id="order-start"')
        for text in ("지출 (1)", "수입 (1)", "이체 (0)"):
            self.assertContains(page, text)
        for name in ("templates", "templates_add", "template_choices"):
            self.assertEqual(self.client.get(self.url(name), {"kind": "payment", "date": DAY}).status_code, 404)

        income = url + "?kind=income"
        add = self.url("templates_add") + "?kind=income"
        self.assertContains(self.client.get(income), f'href="{add}"')
        page = self.client.get(add)
        self.assertEqual(page.context["form"]["kind"].value(), "income")
        self.assertContains(page, f'href="{income}"')
        salary = self.book.accounts.get(kind="income", name="급여")
        data = dict(title="월급", kind="income", left=f"a{self.bank.pk}", right=f"a{salary.pk}")
        self.assertRedirects(self.client.post(add, data), income)
        item = self.book.templates.get(title="월급")
        self.assertEqual(item.position, 6)
        self.assertContains(self.client.get(income), "수입 (2)")
        edit = self.url("templates_edit", item.pk)
        self.assertContains(self.client.get(edit), f'href="{income}"')
        data.update(kind="expense", left=f"a{self.food.pk}", right=f"a{self.cash.pk}")
        self.assertRedirects(self.client.post(edit, data), url + "?kind=expense")
        item.refresh_from_db()
        self.assertEqual(item.position, 21)
        page = self.client.get(url)
        self.assertContains(page, "지출 (2)")
        self.assertContains(page, "수입 (1)")
        self.assertRedirects(self.client.post(self.url("templates_delete", item.pk)), url + "?kind=expense")
        self.assertContains(self.client.get(url), "지출 (1)")

    def test_template_order_and_picker_groups(self):
        url = self.url("templates") + "?kind=expense"
        self.assertNotContains(self.client.get(url), 'id="order-start"')
        data = dict(kind="expense", left=f"a{self.food.pk}", right=f"a{self.cash.pk}")
        for title, day in [("커피", None), ("월세", 1), ("가스비", 12), ("교통비", 5)]:
            fields = dict(repeat="monthly", day=day, holiday="same") if day else {}
            self.assertRedirects(self.client.post(self.url("templates_add"), dict(data, title=title, **fields)), url)
        income = self.book.templates.create(title="급여", kind="income", position=1)
        page = self.client.get(url)
        self.assertContains(page, 'id="order-alphabetical"')
        self.assertContains(page, 'name="order"', count=4)
        self.assertNotContains(page, "급여")
        coffee, rent, gas, bus = page.context["items"]
        self.assertEqual([t.title for t in page.context["items"]], ["커피", "월세", "가스비", "교통비"])
        order = [bus.pk, gas.pk, rent.pk, coffee.pk]
        post = dict(version=page.context["order_version"], order=order)
        other_income = self.book.templates.create(title="이자", kind="income", position=3, repeat="monthly", day=1)
        self.assertRedirects(self.client.post(url, post), url)
        self.assertEqual([t.pk for t in self.client.get(url).context["items"]], order)
        income_page = self.client.get(self.url("templates"), {"kind": "income"})
        self.assertEqual(income_page.context["items"], [income, other_income])
        self.assertContains(income_page, "수입 템플릿")
        other = User.objects.create_user("editor")
        Membership.objects.create(user=other, book=self.book, role="editor")
        self.client.force_login(other)
        loaded = self.client.get(self.url("template_choices"), {"date": DAY}).json()
        self.assertEqual([row["title"] for row in loaded["current"]], ["가스비", "커피"])
        self.assertEqual([row["title"] for row in loaded["other"]], ["교통비", "월세"])
        loaded = self.client.get(self.url("template_choices"), {"date": DAY, "kind": "income"}).json()
        self.assertEqual([row["title"] for row in loaded["current"]], ["급여"])
        self.assertEqual([row["title"] for row in loaded["other"]], ["이자"])
        self.assertContains(self.client.post(url, post, follow=True), "최신 목록")
        self.assertRedirects(self.client.post(self.url("templates_edit", coffee.pk), dict(data, title="간식")), url)
        self.assertRedirects(self.client.post(self.url("templates_add"), dict(data, title="가계비")), url)
        self.assertEqual(list(self.book.templates.filter(kind="expense").values_list("title", flat=True)),
                         ["교통비", "가스비", "월세", "간식", "가계비"])

    def test_template_order_rejects_wrong_ids_and_stale_list(self):
        url = self.url("templates") + "?kind=expense"
        a = self.book.templates.create(title="하나", kind="expense")
        self.assertNotContains(self.client.get(url), 'id="order-form"')
        b = self.book.templates.create(title="둘", kind="expense")
        income = self.book.templates.create(title="급여", kind="income")
        foreign = Book.objects.create(name="다른 장부").templates.create(title="다른 항목", kind="expense")
        version = self.client.get(url).context["order_version"]
        for ids in ([b.pk], [b.pk, b.pk], [b.pk, foreign.pk], [b.pk, income.pk]):
            self.assertContains(self.client.post(url, dict(version=version, order=ids), follow=True), "같은 목록")
        c = self.book.templates.create(title="셋", kind="expense")
        self.assertContains(self.client.post(url, dict(version=version, order=[b.pk, a.pk]), follow=True), "최신 목록")
        self.assertEqual(list(self.book.templates.filter(kind="expense")), [a, b, c])
        version = self.client.get(url).context["order_version"]
        self.assertRedirects(self.client.post(url, dict(version=version, order=[c.pk, a.pk, b.pk])), url)
        self.assertEqual(list(self.book.templates.filter(kind="expense")), [c, a, b])

    def test_template_dates(self):
        for repeat, fields, rule, match, miss in [
            ("weekly", dict(weekday=0), "same", "2027-02-01", "2027-02-02"),
            ("weekly", dict(weekday=6), "previous", "2027-01-29", "2027-01-31"),
            ("monthly", dict(day=31), "same", "2026-04-30", "2026-04-29"),
            ("monthly", dict(day=31), "next", "2027-02-01", "2027-01-31"),
            ("monthly", dict(day=25), "next", "2025-01-31", "2025-01-25"),
            ("yearly", dict(month=12, day=31), "next", "2023-01-02", "2022-12-31"),
            ("yearly", dict(month=1, day=1), "previous", "2022-12-30", "2023-01-01"),
            ("yearly", dict(month=2, day=29), "same", "2027-02-28", "2028-02-28"),
            ("yearly", dict(month=2, day=29), "same", "2028-02-29", "2028-03-29"),
        ]:
            with self.subTest(match=match, rule=rule):
                item = TransactionTemplate(repeat=repeat, holiday=rule, **fields)
                self.assertTrue(services.template_due(item, services.template_dates(date.fromisoformat(match))))
                self.assertFalse(services.template_due(item, services.template_dates(date.fromisoformat(miss))))

    def test_template_delete_only_on_edit(self):
        item = self.book.templates.create(title="월세", kind="expense")
        edit = self.url("templates_edit", item.pk)
        delete = self.url("templates_delete", item.pk)
        listing = self.client.get(self.url("templates"))
        self.assertContains(listing, '<th scope="col" class="manage-links">관리</th>', html=True)
        self.assertContains(listing, f'href="{edit}"', count=1)
        self.assertContains(listing, f'<a href="{edit}" aria-label="월세 수정">수정</a>', html=True)
        self.assertNotContains(listing, delete)
        for name in ("templates_add", "write"):
            self.assertNotContains(self.client.get(self.url(name)), "delete-template")
        page = self.client.get(edit)
        self.assertContains(page, 'form="delete-template"', count=1)
        self.assertContains(page, f'id="delete-template" method="post" action="{delete}"')
        self.assertContains(page, 'data-confirm="이 장부에서 공유하는 ‘월세’ 템플릿을 삭제할까요?"')

    def test_template_load_and_save_independently(self):
        add = self.url("templates_add")
        choices = self.url("template_choices")
        data = dict(title="관리비", memo="변동", kind="expense", left=f"a{self.food.pk}", right=f"a{self.bank.pk}",
                    amount="", left_amount="", right_amount="", repeat="monthly", day=31, holiday="next")
        self.assertNotContains(self.client.get(add), 'name="date"')
        self.assertEqual(self.client.post(add, data).status_code, 302)
        item = self.book.templates.get()
        self.assertFalse(self.book.entries.exists())
        self.assertContains(self.client.get(self.url("templates")), "금액 미지정")
        self.assertEqual(self.client.get(choices, {"date": "invalid"}).status_code, 404)
        other = self.client.get(choices, {"date": "2027-01-31"}).json()
        self.assertEqual(other["current"], [])
        loaded = self.client.get(choices, {"date": "2027-02-01"}).json()["current"][0]
        self.assertEqual(loaded, other["other"][0])
        self.assertIsNone(loaded["amount"])
        self.assertNotIn("date", loaded)
        self.assertEqual(loaded["rows"], [[[data["left"], ""]], [[data["right"], ""]]])
        self.assertEqual(self.client.post(self.url("write"), dict(data, date=DAY)).status_code, 200)
        self.assertFalse(self.book.entries.exists())
        self.assertEqual(self.client.post(self.url("write"), dict(
            data, date=DAY, amount=4500, left_amount=4500, right_amount=4500)).status_code, 302)
        item.refresh_from_db()
        self.assertIsNone(item.amount)
        entry = self.book.entries.get()
        self.assertNotContains(self.client.get(self.url("copy", entry.pk)), "템플릿 불러오기")
        self.assertNotContains(self.client.get(self.url("edit", entry.pk)), "템플릿 불러오기")
        self.assertEqual(self.client.post(self.url("templates_edit", item.pk), dict(
            data, title="식비", repeat="weekly", weekday=0)).status_code, 302)
        self.assertContains(self.client.get(self.url("templates")), "매주 월요일")
        self.assertEqual(self.client.post(self.url("templates_delete", item.pk)).status_code, 302)
        self.assertFalse(self.book.templates.exists())
        self.assertEqual(self.book.entries.get().amount, 4500)

    def test_template_installment_limit(self):
        add = self.url("templates_add")
        data = self.purchase_data(title="할부", months=60)
        self.assertEqual(self.client.post(add, data).status_code, 302)
        item = self.book.templates.get()
        response = self.client.post(self.url("templates_edit", item.pk), dict(data, months=61))
        self.assertEqual(response.status_code, 200)
        self.assertIn("months", response.context["form"].errors)
        item.refresh_from_db()
        self.assertEqual(item.lines.get(card=self.card).months, 60)

    def test_template_validation_and_partial_load(self):
        add = self.url("templates_add")
        data = self.purchase_data(title="할부", months=3, rate="2.25")
        blank = dict(amount="", left_amount="", right_amount="")
        for changes in [blank, dict(months=0), dict(amount=0), dict(discount=13000), dict(left_amount=1),
                        dict(repeat="weekly", holiday="same"), dict(repeat="monthly", day=0, holiday="next"),
                        dict(repeat="yearly", month=4, day=31, holiday="same"),
                        dict(repeat="monthly", day=1, holiday="invalid")]:
            with self.subTest(changes):
                response = self.client.post(add, dict(data, **changes))
                self.assertTrue(response.context["form"].errors)
        self.assertFalse(self.book.templates.exists())
        self.assertEqual(self.client.post(add, data).status_code, 302)
        item = self.book.templates.get()
        self.card.closed = DAY
        self.card.save()

        def load(day):
            return self.client.get(self.url("template_choices"), {"date": day}).json()["current"][0]

        self.assertEqual(load(DAY)["rows"][1], [[data["right"], 12000]])
        self.assertEqual(load(DAY)["card_terms"][data["right"]], dict(months=3, rate="2.2500", discount=1000))
        expired = load(DAY + timedelta(days=1))
        self.assertEqual(expired["rows"][1], [["", 12000]])
        self.assertEqual(expired["parts"][1][0]["label"], "신용 (다시 선택)")
        self.assertContains(self.client.get(self.url("templates")), ">신용</div>")
        self.assertTrue(expired["warning"])
        self.assertEqual(expired["card_terms"], {})
        self.assertFalse(self.card.statements.exists())
        self.card.delete()
        self.assertEqual(load(DAY)["rows"][1], [["", 12000]])
        self.assertEqual(item.lines.count(), 2)
        self.assertFalse(self.book.entries.exists())

    @patch("ledger.views.timezone.localdate", return_value=DAY)
    def test_template_closed_choices_and_saved_split(self, today):
        add = self.url("templates_add")
        cash, card = f"a{self.cash.pk}", f"c{self.card.pk}"
        future = self.book.accounts.create(kind="cash", name="다음 지갑", started=DAY + timedelta(days=2))
        other = self.credit_card("옛 카드", closed=DAY - timedelta(days=1))
        for target in (self.cash, self.card):
            target.closed = DAY
            target.save()

        def choices(url):
            return {c["key"] for c in self.client.get(url).context["payload"]["choices"]}

        self.assertTrue({cash, card, f"a{future.pk}"} <= choices(add))
        data = dict(title="분할", kind="expense", amount=1200, left=f"a{self.food.pk}", left_amount=1200,
                    right=[cash, card], right_amount=[1000, 200])
        self.assertEqual(self.client.post(add, data).status_code, 302)
        edit = self.url("templates_edit", self.book.templates.get().pk)
        today.return_value = DAY + timedelta(days=1)
        self.assertTrue({cash, card}.isdisjoint(choices(add)))
        self.assertContains(self.client.post(add, data), "거래 유형에 맞는 계정")
        self.assertNotIn(f"c{other.pk}", choices(edit))
        self.assertContains(self.client.post(edit, dict(data, right=[cash, f"c{other.pk}"])), "거래 유형에 맞는 계정")
        self.assertEqual(self.client.post(edit, dict(data, title="이름 변경")).status_code, 302)
        self.assertEqual(self.client.get(edit).context["payload"]["rows"][1], [(cash, 1000), (card, 200)])
        changed = dict(data, right=f"a{self.bank.pk}", right_amount=1200)
        self.assertEqual(self.client.post(edit, changed).status_code, 302)
        self.assertTrue({cash, card}.isdisjoint(choices(edit)))

    def test_closed_template_account_can_only_keep_its_role(self):
        cash, bank = f"a{self.cash.pk}", f"a{self.bank.pk}"
        data = dict(title="이체", kind="transfer", left=bank, right=cash)
        self.assertEqual(self.client.post(self.url("templates_add"), data).status_code, 302)
        edit = self.url("templates_edit", self.book.templates.get().pk)
        self.cash.closed = timezone.localdate() - timedelta(days=1)
        self.cash.save()
        for changes in (dict(left=cash, right=bank), dict(kind="expense", left=f"a{self.food.pk}")):
            self.assertContains(self.client.post(edit, dict(data, **changes)), "거래 유형에 맞는 계정")
        self.assertEqual(self.client.post(edit, data).status_code, 302)

    def test_unpriced_income_and_transfer_templates(self):
        add = self.url("templates_add")
        salary = self.book.accounts.get(kind="income", name="급여")
        for kind, target, label in (("income", salary, "수입 분류"), ("transfer", self.cash, "출금 계정")):
            data = dict(title=kind, kind=kind, left=f"a{self.bank.pk}", right=f"a{target.pk}",
                        repeat="yearly", month=2, day=29, holiday="same")
            self.assertEqual(self.client.post(add, data).status_code, 302)
            loaded = self.client.get(self.url("template_choices"), {"date": "2027-02-28", "kind": kind}).json()
            self.assertEqual([(row["kind"], row["amount"]) for row in loaded["current"]], [(kind, None)])
            page = self.client.get(self.url("templates"), {"kind": kind})
            item, = page.context["items"]
            self.assertEqual([name for name, _ in item.sides], ["입금 계정", label])
            self.assertContains(page, f'<th scope="col">{label}</th>', html=True)
            if kind == "income":
                self.assertContains(page, "근로소득 › 급여")
                self.assertEqual(loaded["current"][0]["parts"][1][0]["label"], "근로소득 › 급여")
        data = dict(kind="transfer", title="카드 충전", left=f"a{self.bank.pk}", right=f"c{self.card.pk}")
        self.assertContains(self.client.post(add, data), "선불금 충전")
        voucher = self.book.accounts.create(name="선불", kind="voucher")
        self.assertEqual(self.client.post(add, dict(data, left=f"a{voucher.pk}")).status_code, 302)
        voucher.delete()
        row = self.client.get(self.url("template_choices"), {"date": DAY, "kind": "transfer"}).json()["current"][0]
        self.assertEqual(row["rows"], [[["", ""]], [[data["right"], ""]]])
        self.assertFalse(self.book.entries.exists())

    def test_split_template_and_transfer_cost(self):
        cafe = self.book.accounts.get(name="카페")
        add = self.url("templates_add")
        split = dict(title="환불", kind="expense", amount="-1,200",
                     left=[f"a{self.food.pk}", f"a{cafe.pk}"], left_amount=[1000, 200],
                     right=f"a{self.cash.pk}", right_amount=1200)
        self.assertEqual(self.client.post(add, split).status_code, 302)
        item = self.book.templates.get()
        edit = self.url("templates_edit", item.pk)
        cafe.active = False
        cafe.save()
        payload = self.client.get(edit).context["payload"]
        self.assertEqual(payload["rows"][0], [(split["left"][0], 1000), ("", 200)])
        self.assertEqual(self.client.post(edit, split).status_code, 200)
        self.assertEqual(item.lines.count(), 3)
        transfer = dict(kind="transfer", title="이체", amount=1000, extra=-50, extra_category=f"a{self.food.pk}",
                        left=f"a{self.bank.pk}", left_amount=1000, right=f"a{self.cash.pk}", right_amount=1000)
        self.assertEqual(self.client.post(edit, dict(transfer, amount="", left_amount="", right_amount="")).status_code, 200)
        self.assertEqual(self.client.post(edit, transfer).status_code, 302)
        self.food.delete()
        loaded = self.client.get(self.url("template_choices"), {"date": DAY, "kind": "transfer"}).json()["current"][0]
        self.assertEqual((loaded["extra"], loaded["extra_category"], loaded["rows"][1][0][1]), (-50, "", 1000))
        self.assertFalse(self.book.entries.exists())
