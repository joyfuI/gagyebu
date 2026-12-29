from decimal import Decimal, ROUND_HALF_UP

from django import template

register = template.Library()


@register.filter
def won(value):
    return f"{value:,}원"


@register.filter
def signed_won(value):
    return ("+" if value > 0 else "") + won(value)


@register.filter
def won_groups(value):
    return won(value).split(",")


@register.filter
def compact_won(value):
    if abs(value) < 10_000:
        return f"{value:,}"
    amount = Decimal(value)
    for unit in "만억조경":
        amount /= 10_000
        precision = Decimal("0.1") if abs(amount) < 100 else Decimal(1)
        rounded = amount.quantize(precision, rounding=ROUND_HALF_UP)
        if abs(rounded) < 10_000:
            break
    return str(rounded).removesuffix(".0") + unit


@register.filter
def magnitude(value):
    return abs(value)
