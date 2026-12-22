from django.contrib import admin

from .models import Book, Membership


class MembershipInline(admin.TabularInline):
    model = Membership
    extra = 1
    autocomplete_fields = ["user"]


@admin.register(Book)
class BookAdmin(admin.ModelAdmin):
    inlines = [MembershipInline]
    search_fields = ["name"]

    def has_delete_permission(self, request, obj=None):
        return False
