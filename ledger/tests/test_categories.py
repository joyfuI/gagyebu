from datetime import timedelta

from django.core.exceptions import ValidationError

from .. import services
from ..defaults import EXPENSES, INCOMES
from ..models import Book
from .base import DAY, LedgerTestCase, User


class CategoriesTests(LedgerTestCase):
    def test_default_tree_order_and_independence(self):
        self.assertEqual(self.book.accounts.filter(kind="income").count(), 34)
        self.assertEqual(self.book.accounts.filter(kind="expense").count(), 88)
        housing = self.book.accounts.filter(kind="expense", parent__name="주거")
        self.assertEqual(list(housing.values_list("name", flat=True)), ["월세", "관리비", "공과금", "기타"])
        income = self.client.get(self.url("categories"), {"kind": "income"})
        self.assertContains(income, "상금/경품")
        self.assertNotContains(income, "선불카드 충전")
        self.assertEqual(str(self.book.accounts.get(name="주유/충전")), "교통/차량 › 주유/충전")
        self.assertContains(self.client.get(self.url("categories_add")), "지출 › 교통/차량")
        for kind, expected in [("expense", EXPENSES), ("income", INCOMES)]:
            roots = self.book.accounts.filter(kind=kind, parent=None).prefetch_related("children")
            self.assertEqual([(root.name, [c.name for c in root.children.all()]) for root in roots],
                             [(key, value.split()) for key, value in expected.items()])
        self.food.name = "외식비"
        self.food.save()
        self.book.save()
        self.assertEqual(self.book.accounts.count(), 126)
        self.assertTrue(Book.objects.create(name="새 장부").accounts.filter(name="외식").exists())
        self.assertFalse(self.book.accounts.filter(name="외식").exists())

    def test_restore_parent_preserves_individually_disabled_children(self):
        parent = self.food.parent
        self.book.accounts.filter(pk__in=[parent.pk, self.food.pk]).update(active=False)
        url = self.url("categories") + "?kind=expense"
        page = self.client.get(url)
        self.assertNotContains(page, "식비")
        self.assertNotContains(page, "배달")
        self.assertEqual(page.context["archived_count"], 1 + parent.children.count())
        archived = self.client.get(page.context["switch_url"])
        self.assertEqual(archived.context["items"], [parent])
        self.assertContains(archived, "배달")
        self.assertContains(archived, "외식")
        self.assertNotContains(archived, "생활용품")
        self.assertNotContains(archived, "소분류 추가")
        self.assertNotContains(archived, 'class="manage-links"')
        self.assertNotContains(self.client.get(self.url("categories"), {"kind": "income"}), "사용 중지 분류 보기")
        edit = self.url("categories_edit", parent.pk) + "?archived=1"
        self.assertContains(archived, f'href="{edit}">식비</a>')
        restored = self.client.post(edit, dict(name=parent.name, active="on"), follow=True)
        self.assertRedirects(restored, url)
        self.assertContains(restored, "배달")
        self.assertNotContains(restored, "외식")
        self.assertContains(restored, "사용 중지 분류 보기 (1)")
        self.assertNotIn(f"a{self.food.pk}", services.choices_for(self.book))
        edit = self.url("categories_edit", self.food.pk) + "?archived=1"
        data = dict(name=self.food.name, parent=parent.pk, active="on")
        self.assertRedirects(self.client.post(edit, data), url)
        self.assertIn(f"a{self.food.pk}", services.choices_for(self.book))

    def test_category_sort_preserves_hidden_parent_and_child_positions(self):
        roots = list(self.book.accounts.filter(kind="expense", parent=None))
        children = list(roots[0].children.all())
        self.book.accounts.filter(pk__in=[roots[1].pk, children[1].pk]).update(active=False)
        url = self.url("categories") + "?kind=expense"
        page = self.client.get(url)
        visible = page.context["items"]
        data = {f"order-{r.pk}": [c.pk for c in r.subcategories] for r in visible if r.subcategories}
        data.update(version=page.context["order_version"], order=[r.pk for r in visible])
        for ids in (data["order"], data[f"order-{roots[0].pk}"]):
            ids[0], ids[1] = ids[1], ids[0]
        self.assertRedirects(self.client.post(url, data), url)
        self.assertEqual(list(self.book.accounts.filter(kind="expense", parent=None)[:3]), roots[2::-1])
        self.assertEqual(list(roots[0].children.all()[:3]), children[2::-1])

    def test_category_order_stays_in_tab_and_parent(self):
        url = self.url("categories") + "?kind=income"
        page = self.client.get(url)
        roots = list(page.context["items"])
        data = {f"order-{root.pk}": [c.pk for c in root.subcategories]
                for root in roots if root.subcategories}
        data.update(version=page.context["order_version"], order=[r.pk for r in reversed(roots)])
        first, second = (f"order-{r.pk}" for r in roots[:2])
        data[first][0], data[second][0] = data[second][0], data[first][0]
        self.assertContains(self.client.post(url, data, follow=True), "같은 목록")
        self.assertEqual(list(self.book.accounts.filter(kind="income", parent=None)), roots)
        data[first][0], data[second][0] = data[second][0], data[first][0]
        data[first].reverse()
        self.assertRedirects(self.client.post(url, data), url)
        self.assertEqual(list(self.book.accounts.filter(kind="income", parent=None)), roots[::-1])
        self.assertEqual(list(roots[0].children.values_list("pk", flat=True)), data[first])
        self.assertEqual(self.book.accounts.filter(kind="expense", parent=None).first().name, "식비")

    def test_category_counts_match_all_time_history(self):
        parent = self.food.parent
        other = parent.children.get(name="배달")
        services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{self.food.pk}", 30), (f"a{other.pk}", 70)], [(f"a{self.bank.pk}", 100)]])
        self.spend(-10, DAY - timedelta(days=400))
        other.active = False
        other.save()
        self.book.members.update(role="viewer")
        url = self.url("categories")
        current = self.client.get(url)
        archived = self.client.get(url, {"archived": 1})
        self.assertContains(current, "(0건)")
        self.assertNotContains(current, f'?category={parent.children.get(name="간식").pk}&amp;period=all')
        self.assertNotContains(current, self.url("categories_edit", self.food.pk))
        for page, category, count in ((current, parent, 2), (current, self.food, 2),
                                      (archived, parent, 2), (archived, other, 1)):
            link = f'{self.url("history")}?category={category.pk}&amp;period=all'
            self.assertContains(page, f'href="{link}"')
            self.assertContains(page, f">({count}건)</a>")
            history = self.client.get(self.url("history"), {"category": category.pk, "period": "all"})
            self.assertEqual(history.context["transactions"].paginator.count, count)

    def test_category_groups_for_entry_transfer_and_history(self):
        parent = self.food.parent
        parent.position = 100
        parent.save()
        parent.children.filter(name="배달").update(active=False)
        self.food.position = 99
        self.food.save()
        phone = self.book.accounts.get(name="통신비")
        page = self.client.get(self.url("write"))
        choices = page.context["payload"]["choices"]
        expenses = [c for c in choices if c["group"] == "expense"]
        self.assertEqual((expenses[-1]["root"], expenses[-1]["name"]), ("식비", "외식"))
        self.assertNotIn("배달", [c["name"] for c in expenses])
        self.assertEqual(next(c["root"] for c in choices if c["name"] == "급여"), "근로소득")
        extra = dict(page.context["form"].fields["extra_category"].choices)
        self.assertEqual(list(extra)[-1], "식비")
        self.assertEqual(extra["식비"], [(c["key"], c["name"]) for c in expenses if c["root"] == "식비"])
        self.assertEqual(extra["통신비"], [(f"a{phone.pk}", "통신비")])
        history = self.client.get(self.url("history"), {"category": parent.pk})
        categories = dict(history.context["form"].fields["category"].choices)
        self.assertEqual(categories["지출 · 통신비"], [(phone.pk, "통신비")])
        self.assertEqual(categories["지출 · 식비"], [(parent.pk, "식비 전체"),
                                                 *parent.children.values_list("pk", "name")])
        self.assertEqual(categories["수입 · 근로소득"][1][1], "급여")
        self.assertContains(history, f'<option value="{parent.pk}" selected>식비 전체</option>')

    def test_category_paths_disambiguate_children_only(self):
        food = self.food.parent.children.get(name="기타")
        finance = self.book.accounts.get(parent__name="금융", name="기타")
        phone = self.book.accounts.get(name="통신비")
        entry = self.client.get(self.url("write")).context["form"].category_paths
        filters = self.client.get(self.url("history")).context["form"].category_paths
        for item, path in ((food, "식비 › 기타"), (finance, "금융 › 기타")):
            self.assertEqual(entry[f"a{item.pk}"], path)
            self.assertEqual(filters[item.pk], path)
        self.assertNotIn(f"a{phone.pk}", entry)
        self.assertNotIn(phone.pk, filters)
        self.assertNotIn(food.parent_id, filters)

    def test_category_choices_exclude_parents_even_for_existing_transactions(self):
        parent = self.book.accounts.get(name="통신비")
        key = f"a{parent.pk}"
        sides = [[(key, 100)], [(f"a{self.bank.pk}", 100)]]
        entry = services.record(self.book, self.user, "expense", DAY, "", sides)
        parent.children.create(book=self.book, kind="expense", name="휴대폰", active=False)
        for name, args in (("write", []), ("edit", [entry.pk]), ("copy", [entry.pk])):
            page = self.client.get(self.url(name, *args))
            self.assertNotIn(key, {c["key"] for c in page.context["payload"]["choices"]})
            self.assertNotIn(parent.name, dict(page.context["form"].fields["extra_category"].choices))
        for args in ((), (entry.pk, entry.version)):
            with self.assertRaises(ValidationError):
                services.record(self.book, self.user, "expense", DAY, "", sides, *args)
        with self.assertRaises(ValidationError):
            services.record(self.book, self.user, "transfer", DAY, "", [
                [(f"a{self.cash.pk}", 100)], [(f"a{self.bank.pk}", 100)]], extra=10, extra_category=key)
        self.assertTrue(parent.lines.filter(transaction=entry).exists())

    def test_first_and_last_category_move_only_after_confirmation(self):
        parent = self.book.accounts.get(name="통신비")
        entry = services.record(self.book, self.user, "expense", DAY, "전화", [
            [(f"a{parent.pk}", 100)], [(f"c{self.card.pk}", 100)]], discount=10)
        discount = entry.adjustments.get()
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 90, DAY)
        charges = list(self.card.lines.values_list("pk", "amount", "statement_id"))
        add = self.url("categories_add") + f"?kind=expense&parent={parent.pk}"
        data = dict(kind="expense", name="휴대폰", parent=parent.pk, active="on")
        preview = self.client.post(add, data)
        self.assertContains(preview, "이동하고 저장")
        self.assertContains(preview, "통신비 › 휴대폰")
        self.assertEqual(preview.context["change"].count, 2)
        self.assertFalse(parent.children.exists())
        self.assertEqual(parent.lines.count(), 2)
        confirmed = dict(data, confirm_move=preview.context["change"].token)
        self.assertContains(self.client.post(add, dict(confirmed, name="인터넷")), "다시 확인하세요")
        self.assertEqual(self.client.post(add, confirmed).status_code, 302)
        child = parent.children.get()
        self.assertFalse(parent.lines.exists())
        self.assertCountEqual(child.lines.values_list("transaction_id", "amount"), [(entry.pk, 100), (discount.pk, -10)])
        delete = self.url("categories_delete", child.pk)
        preview = self.client.post(delete)
        self.assertContains(preview, "이동하고 삭제")
        self.assertEqual(child.lines.count(), 2)
        self.assertEqual(self.client.post(delete, {"confirm_move": preview.context["change"].token}).status_code, 302)
        self.assertFalse(parent.children.exists())
        self.assertCountEqual(parent.lines.values_list("amount", flat=True), [100, -10])
        self.assertEqual(list(self.card.lines.values_list("pk", "amount", "statement_id")), charges)
        entry.refresh_from_db()
        self.assertEqual((entry.version, entry.date, entry.memo), (3, DAY, "전화"))
        self.assertIn(f"a{parent.pk}", services.choices_for(self.book))
        self.assertContains(self.client.post(self.url("categories_delete", parent.pk), follow=True), "삭제 대신")

    def test_category_move_rechecks_transactions_and_siblings(self):
        parent = self.book.accounts.get(name="임대소득")
        sides = [[(f"a{self.bank.pk}", 100)], [(f"a{parent.pk}", 100)]]
        entry = services.record(self.book, self.user, "income", DAY, "", sides)
        edit = self.url("categories_edit", self.book.accounts.get(name="급여").pk)
        data = dict(name="임대료", parent=parent.pk, active="on")
        token = self.client.post(edit, data).context["change"].token
        services.record(self.book, self.user, "income", DAY, "수정", sides, entry.pk, entry.version)
        self.assertContains(self.client.post(edit, dict(data, confirm_move=token)), "다시 확인하세요")
        self.assertFalse(parent.children.exists())
        token = self.client.post(edit, data).context["change"].token
        self.assertEqual(self.client.post(edit, dict(data, confirm_move=token)).status_code, 302)
        child = parent.children.get()
        income = self.client.get(self.url("categories"), {"kind": "income"})
        self.assertContains(income, ">(1건)</a>", count=2)
        delete = self.url("categories_delete", child.pk)
        token = self.client.post(delete).context["change"].token
        parent.children.create(book=self.book, kind="income", name="기타", active=False)
        self.assertContains(self.client.post(delete, {"confirm_move": token}, follow=True), "다시 확인하세요")
        self.assertContains(self.client.post(delete, follow=True), "삭제 대신")
        self.assertTrue(child.lines.filter(transaction=entry).exists())

    def test_existing_parent_transactions_move_to_selected_child(self):
        parent = self.book.accounts.get(name="세금")
        entry = services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{parent.pk}", 100)], [(f"c{self.card.pk}", 100)]])
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 100, DAY)
        child = parent.children.create(book=self.book, kind="expense", name="재산세")
        parent.children.create(book=self.book, kind="expense", name="자동차세")
        edit = self.url("categories_edit", parent.pk)
        self.assertContains(self.client.get(edit), "직접 기록한 거래 (1건)")
        data = dict(name=parent.name, active="on")
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        other = Book.objects.create(name="다른 장부")
        for invalid in (self.food, other.accounts.get(name="외식")):
            self.assertTrue(self.client.post(edit, dict(data, move_to=invalid.pk)).context["form"].has_error("move_to"))
        data.update(move_to=child.pk, name="납부 세금")
        preview = self.client.post(edit, data)
        self.assertContains(preview, "납부 세금 › 재산세")
        token = preview.context["change"].token
        self.assertTrue(parent.lines.filter(transaction=entry).exists())
        editor = User.objects.create_user("editor")
        member = self.book.members.create(user=editor, role="viewer")
        self.client.force_login(editor)
        self.assertEqual(self.client.post(edit, dict(data, confirm_move=token)).status_code, 403)
        member.role = "editor"
        member.save()
        self.assertContains(self.client.post(edit, dict(data, confirm_move=token)), "다시 확인하세요")
        token = self.client.post(edit, data).context["change"].token
        self.assertEqual(self.client.post(edit, dict(data, confirm_move=token)).status_code, 302)
        self.assertTrue(child.lines.filter(transaction=entry).exists())
        entry.refresh_from_db()
        self.assertEqual((entry.author, entry.editor), (self.user, editor))

    def test_category_move_keeps_existing_split_intact(self):
        parent = self.book.accounts.get(name="세금")
        child = self.book.accounts.get(name="통신비")
        entry = services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{parent.pk}", 20), (f"a{child.pk}", 80)], [(f"a{self.bank.pk}", 100)]])
        child.parent = parent
        child.save()
        page = self.client.get(self.url("categories"))
        self.assertContains(page, ">(1건)</a>", count=2)
        data = dict(name=parent.name, active="on", move_to=child.pk)
        self.assertContains(self.client.post(self.url("categories_edit", parent.pk), data), "분할 거래")
        self.assertContains(self.client.post(self.url("categories_delete", child.pk), follow=True), "분할 거래")
        self.assertCountEqual(entry.lines.values_list("amount", flat=True), [20, 80, -100])
        self.assertEqual(parent.lines.get().amount, 20)
        self.assertEqual(child.lines.get().amount, 80)

    def test_category_move_preserves_settlement_between_preview_and_save(self):
        parent = self.book.accounts.get(name="통신비")
        sides = [[(f"a{parent.pk}", 100)], [(f"c{self.card.pk}", 100)]]
        entry = services.record(self.book, self.user, "expense", DAY, "", sides)
        services.record(self.book, self.user, "expense", DAY, "", [
            [(f"a{parent.pk}", 50)], [(f"a{self.cash.pk}", 50)]])
        add = self.url("categories_add")
        data = dict(kind="expense", name="인터넷", parent=parent.pk, active="on")
        token = self.client.post(add, data).context["change"].token
        services.pay(self.book, self.user, self.card.statements.get().pk, self.bank, 100, DAY)
        before = next(services.bills([self.card]))
        self.assertIsNotNone(before.settled_due)
        self.assertEqual(self.client.post(add, dict(data, confirm_move=token)).status_code, 302)
        child = parent.children.get()
        self.assertFalse(parent.lines.exists())
        self.assertCountEqual(child.lines.values_list("amount", flat=True), [100, 50])
        after = next(services.bills([self.card]))
        self.assertEqual((after.charge, after.paid, after.outstanding), (before.charge, before.paid, before.outstanding))
        self.assertEqual((after.pk, after.settled_due, after.last_payment),
                         (before.pk, before.settled_due, before.last_payment))
        entry.refresh_from_db()
        sides[0] = [(f"a{child.pk}", 100)]
        with self.assertRaisesMessage(ValidationError, "직접 수정할 수 없는 거래"):
            services.record(self.book, self.user, "expense", DAY, "수정", sides, entry.pk, entry.version)
        with self.assertRaisesMessage(ValidationError, "삭제할 수 없습니다"):
            services.eliminate(self.book, entry.pk, entry.version)

    def test_categories(self):
        add = self.url("categories_add")
        self.assertNotContains(self.client.get(add), 'name="position"')
        data = dict(kind="income", name="직접 등록", active=True, parent=self.food.parent_id)
        self.assertContains(self.client.post(add, data), "같은 종류의 대분류")
        data["kind"] = "expense"
        self.assertEqual(self.client.post(add, data).status_code, 302)
        item = self.book.accounts.get(name=data["name"])
        self.assertEqual(self.food.parent.children.last(), item)
        edit = self.url("categories_edit", item.pk)
        self.assertNotContains(self.client.get(edit), 'name="position"')
        position = item.position
        self.assertEqual(self.client.post(edit, dict(data, name="이름 변경", active="", position=0)).status_code, 302)
        item.refresh_from_db()
        self.assertFalse(item.active)
        self.assertEqual(item.name, "이름 변경")
        self.assertEqual(item.position, position)
        self.client.post(self.url("categories_delete", item.pk))
        self.assertFalse(self.book.accounts.filter(pk=item.pk).exists())

    def test_categories_append_to_destination_on_create_and_move(self):
        roots = self.book.accounts.filter(kind="expense", parent=None)
        data = dict(kind="expense", name="새 대분류", active=True)
        self.assertEqual(self.client.post(self.url("categories_add"), data).status_code, 302)
        self.assertEqual(roots.last().name, data["name"])
        edit = self.url("categories_edit", self.food.pk)
        target = roots.get(name="생활용품")
        target.children.filter(name="전자제품").delete()
        last = target.children.last().position
        moved = dict(name=self.food.name, parent=target.pk, active=True)
        self.assertEqual(self.client.post(edit, moved).status_code, 302)
        self.food.refresh_from_db()
        self.assertEqual(target.children.last(), self.food)
        self.assertEqual(self.food.position, last + 1)
        self.assertEqual(self.client.post(edit, dict(moved, parent="")).status_code, 302)
        self.assertEqual(roots.last(), self.food)
