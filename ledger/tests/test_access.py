from datetime import timedelta

from axes.models import AccessAttempt
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .. import services
from ..models import Book, Membership
from .base import DAY, User


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AccessTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("owner", password="testonly")
        self.book = Book.objects.create(name="한 사람")
        self.other = Book.objects.create(name="다른 사람")
        self.member = Membership.objects.create(book=self.book, user=self.user, role="editor")

    def test_login_required_and_csrf(self):
        self.assertRedirects(self.client.get("/"), "/login/?next=/")
        self.assertEqual(self.client.get("/signup/").status_code, 404)
        secured = Client(enforce_csrf_checks=True)
        secured.force_login(self.user)
        self.assertEqual(secured.post(reverse("write", args=[self.book.pk])).status_code, 403)
        self.assertEqual(secured.get("/logout/").status_code, 405)

    def test_admin_and_login_share_rate_limit(self):
        for i in range(5):
            response = self.client.post("/login/" if i % 2 else "/admin/login/",
                                        {"username": "owner", "password": "wrong"})
        self.assertEqual(response.status_code, 429)
        credentials = {"username": "owner", "password": "testonly"}
        self.assertEqual(self.client.post("/login/", credentials).status_code, 429)
        self.assertEqual(self.client.post("/admin/login/", credentials).status_code, 429)
        self.assertEqual(self.client.post("/login/", credentials, REMOTE_ADDR="127.0.0.2").status_code, 302)
        self.client.logout()
        AccessAttempt.objects.update(attempt_time=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self.client.post("/login/", credentials).status_code, 302)

    def test_membership_and_last_book(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/admin/ledger/book/add/"), "참여자")
        self.assertEqual(self.client.get(reverse("write", args=[self.other.pk])).status_code, 404)
        daily = reverse("day_entries", args=[self.other.pk])
        calendar = reverse("entry_calendar", args=[self.other.pk])
        self.assertEqual(self.client.get(daily, {"date": DAY}).status_code, 404)
        self.assertEqual(self.client.get(calendar, {"month": DAY}).status_code, 404)
        member = Membership.objects.create(book=self.other, user=self.user, role="viewer")
        self.assertEqual(self.client.get(daily, {"date": DAY}).status_code, 403)
        self.assertEqual(self.client.get(calendar, {"month": DAY}).status_code, 403)
        path = reverse("history", args=[self.other.pk])
        self.assertContains(self.client.get(path), "조회 전용")
        choices = reverse("history_choices", args=[self.other.pk])
        self.assertContains(self.client.get(choices), 'name="account"')
        self.assertEqual(self.client.get("/")["Location"], reverse("write", args=[self.other.pk]))
        for name in ["write", "accounts_add", "categories_add", "cards_add"]:
            self.assertEqual(self.client.post(reverse(name, args=[self.other.pk])).status_code, 403)
        member.delete()
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get(choices).status_code, 404)
        self.member.delete()
        page = self.client.get("/")
        self.assertContains(page, "참여 중인 장부가 없습니다")
        for name in ("admin:index", "admin:ledger_book_add"):
            self.assertContains(page, f'href="{reverse(name)}" target="_blank" rel="noopener"')

    def test_admin_creates_shared_book(self):
        self.client.force_login(self.user)
        guest = User.objects.create_user("guest")
        result = self.client.post("/admin/ledger/book/add/", {
            "name": "공동 생활비", "members-TOTAL_FORMS": 2, "members-INITIAL_FORMS": 0,
            "members-0-user": self.user.pk, "members-0-role": "editor",
            "members-1-user": guest.pk, "members-1-role": "viewer", "_save": "저장",
        })
        self.assertEqual(result.status_code, 302)
        book = Book.objects.get(name="공동 생활비")
        self.assertEqual(book.members.count(), 2)
        self.assertEqual(book.accounts.exclude(kind="equity").count(), 122)
        self.client.force_login(guest)
        self.assertContains(self.client.get("/", follow=True), "<h1>거래 내역</h1>")
        self.assertEqual(self.client.get("/admin/ledger/book/add/").status_code, 302)

    def test_empty_account_counts(self):
        self.client.force_login(self.user)
        for section in ("accounts", "cards"):
            page = self.client.get(reverse(section, args=[self.book.pk]))
            self.assertContains(page, "계정 <strong>0</strong>개")
            self.assertNotContains(page, "종료 계정 보기")

    def test_cross_book_ids(self):
        self.client.force_login(self.user)
        bank = self.other.accounts.create(kind="bank", name="비공개 계좌")
        card = self.other.cards.create(kind="debit", name="비공개 카드", bank=bank, issuer="신한카드")
        category = self.other.accounts.get(kind="expense", name="외식")
        for field, item in (("account", bank), ("category", category), ("card", card)):
            history = self.client.get(reverse("history", args=[self.book.pk]), {"period": "all", field: item.pk})
            self.assertTrue(history.context["form"].has_error(field))
            self.assertEqual(history.context["transactions"].paginator.count, 0)
        self.assertNotContains(self.client.get(reverse("write", args=[self.book.pk])), "비공개 계좌")
        self.assertEqual(self.client.get(reverse("accounts_edit", args=[self.book.pk, bank.pk])).status_code, 404)
        result = self.client.post(reverse("cards_add", args=[self.book.pk]),
                                  dict(kind="debit", name="체크", bank=bank.pk, issuer="신한카드", started=DAY))
        self.assertTrue(result.context["form"].has_error("bank"))
        with self.assertRaises(ValidationError):
            services.record(self.book, self.user, "expense", DAY, "", [
                [(f"a{self.book.accounts.get(name='외식').pk}", 1)], [(f"a{bank.pk}", 1)]])
        self.assertFalse(self.book.entries.exists())

    def test_template_access(self):
        self.client.force_login(self.user)
        item = self.book.templates.create(title="공유", kind="expense")
        guest = User.objects.create_user("reader")
        membership = Membership.objects.create(user=guest, book=self.book, role="viewer")
        self.client.force_login(guest)
        for name in ["templates", "templates_add", "templates_edit", "templates_delete", "template_choices"]:
            args = [self.book.pk, item.pk] if name.endswith(("_edit", "_delete")) else [self.book.pk]
            url = reverse(name, args=args)
            if name != "templates_delete":
                self.assertEqual(self.client.get(url, {"date": DAY}).status_code, 403)
            if name != "template_choices":
                self.assertEqual(self.client.post(url).status_code, 403)
        membership.role = "editor"
        membership.save()
        self.assertContains(self.client.get(reverse("templates", args=[self.book.pk])), "공유")
        Membership.objects.create(user=guest, book=self.other, role="editor")
        for name in ("templates_edit", "templates_delete"):
            self.assertEqual(self.client.post(reverse(name, args=[self.other.pk, item.pk])).status_code, 404)
        bank = self.other.accounts.create(name="다른 통장", kind="bank")
        data = dict(kind="expense", title="다른 장부", left=f"a{self.book.accounts.get(name='외식').pk}",
                    right=f"a{bank.pk}")
        self.assertContains(self.client.post(reverse("templates_add", args=[self.book.pk]), data),
                            "거래 유형에 맞는 계정과 분류")
        self.assertEqual(self.book.templates.count(), 1)
