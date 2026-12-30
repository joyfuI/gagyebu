import os

from django.conf import settings
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.production')

django = get_asgi_application()
if settings.DEBUG:
    django = ASGIStaticFilesHandler(django)

from ledger.mcp.server import endpoint, transport


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        await transport(scope, receive, send)
    elif scope["type"] == "http" and scope["path"] == "/mcp":
        await endpoint(scope, receive, send)
    else:
        await django(scope, receive, send)
