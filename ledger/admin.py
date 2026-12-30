from django.contrib import admin
from oauth2_provider.models import AccessToken, Application, Grant, IDToken, RefreshToken

from .models import Book, Membership

# 앱 등록과 권한은 사용자 승인 및 내 MCP 연결에서만 관리한다.
admin.site.unregister([Application, Grant, AccessToken, RefreshToken, IDToken])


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
