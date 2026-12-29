from django.urls import include, path

from . import reports, views

book_urls = [
    path("", views.write, name="write"),
    path("transactions/", views.history, name="history"),
    path("transactions/choices/", views.history, {"choices": True}, name="history_choices"),
    path("transactions/day/", views.day_entries, name="day_entries"),
    path("transactions/calendar/", views.entry_calendar, name="entry_calendar"),
    path("transactions/<int:pk>/", views.detail, name="detail"),
    path("transactions/<int:pk>/edit/", views.write, name="edit"),
    path("transactions/<int:pk>/copy/", views.write, {"copy": True}, name="copy"),
    path("transactions/<int:pk>/delete/", views.delete_entry, name="delete_entry"),
    path("transactions/<int:pk>/cancel/", views.delete_entry, {"cancel": True}, name="cancel"),
    path("bills/", views.statements, name="statements"),
    path("bills/<int:pk>/", views.bill, name="bill"),
    path("bills/<int:card_id>/schedule/<int:pk>/", views.edit_schedule, name="schedule"),
    path("assets/", views.assets, name="assets"),
    path("reports/spending/", reports.spending, name="spending_report"),
    path("reports/transactions/", reports.transactions, name="transaction_report"),
    path("reports/annual/", reports.annual, name="annual_report"),
    path("reports/assets/", reports.assets, name="asset_report"),
    path("reports/cards/", reports.cards, name="card_report"),
    path("templates/", views.templates, name="templates"),
    path("templates/add/", views.template_form, name="templates_add"),
    path("templates/<int:pk>/edit/", views.template_form, name="templates_edit"),
    path("templates/<int:pk>/delete/", views.template_delete, name="templates_delete"),
    path("templates/choices/", views.template_choices, name="template_choices"),
]
for section in views.MANAGEMENT:
    book_urls += [
        path(f"{section}/", views.manage, {"section": section}, name=section),
        path(f"{section}/add/", views.manage_form, {"section": section}, name=f"{section}_add"),
        path(f"{section}/<int:pk>/", views.manage_form, {"section": section}, name=f"{section}_edit"),
        path(f"{section}/<int:pk>/delete/", views.remove, {"section": section}, name=f"{section}_delete"),
    ]

urlpatterns = [
    path("", views.home, name="home"),
    path("books/<int:book_id>/", include(book_urls)),
]
