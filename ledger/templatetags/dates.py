from django import template
from django.utils.formats import date_format

from ledger.services import iso_month

register = template.Library()
register.filter(iso_month)


@register.filter
def iso_date(day):
    return day.isoformat() if day else ""


@register.filter
def date_with_weekday(day):
    return f"{iso_date(day)} ({date_format(day, 'D')})" if day else ""
