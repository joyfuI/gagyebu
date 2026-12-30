from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand
from django.db import transaction
from oauth2_provider.models import Application


class Command(BaseCommand):
    help = "백업 복구 후 모든 MCP 앱 승인과 웹 세션을 폐기합니다."

    @transaction.atomic
    def handle(self, **options):
        Application.objects.filter(registration_source=Application.RegistrationSource.CIMD).delete()
        Session.objects.all().delete()
