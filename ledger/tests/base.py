from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .. import services
from ..models import Book, Membership

User = get_user_model()
DAY = date(2026, 12, 12)


class LedgerFixtures:
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("tester")
        cls.book = Book.objects.create(name="생활비")
        Membership.objects.create(book=cls.book, user=cls.user, role="editor")
        cls.bank = cls.book.accounts.create(kind="bank", name="주거래 통장")
        cls.cash = cls.book.accounts.create(kind="cash", name="지갑")
        cls.food = cls.book.accounts.get(kind="expense", name="외식")
        cls.card = cls.book.cards.create(
            kind="credit", bank=cls.bank, liability=cls.book.accounts.create(name="신용", kind="credit"),
            name="신용", issuer="신한카드", closing_day=31, due_day=14,
        )

    def setUp(self):
        self.client.force_login(self.user)

    def spend(self, amount=100, day=DAY, *, card=None):
        return services.record(self.book, self.user, "expense", day, "점심", [
            [(f"a{self.food.pk}", amount)], [(f"c{(card or self.card).pk}", amount)]])


class LedgerTestCase(LedgerFixtures, TestCase):
    def url(self, name, *args):
        return reverse(name, args=[self.book.pk, *args])

    def credit_card(self, name, *, issuer="신한카드", bank=None, due=14, **dates):
        return self.book.cards.create(
            kind="credit", name=name, issuer=issuer, bank=bank or self.bank, closing_day=31, due_day=due,
            liability=self.book.accounts.create(name=name, kind="credit", **dates), **dates,
        )

    def purchase_data(self, amount=12000, discount=1000, months=1, card=None, **updates):
        data = dict(kind="expense", date=DAY, left=f"a{self.food.pk}", right=f"c{(card or self.card).pk}",
                    amount=amount, left_amount=amount, right_amount=amount, months=months, discount=discount)
        return {**data, **updates}
