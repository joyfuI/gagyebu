import os

from django.core.exceptions import ImproperlyConfigured

from .settings import *

DEBUG = False
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
if len(SECRET_KEY) < 50 or SECRET_KEY.startswith("django-insecure-") or len(set(SECRET_KEY)) < 5:
    raise ImproperlyConfigured("운영용 비밀키를 새로 생성하세요.")

if hosts := os.environ.get("DJANGO_ALLOWED_HOSTS", "").strip():
    ALLOWED_HOSTS = [h.strip() for h in hosts.split(",") if h.strip()]
    if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
        raise ImproperlyConfigured("DJANGO_ALLOWED_HOSTS에 호스트명을 지정하거나 값을 비워 두세요.")
else:
    ALLOWED_HOSTS = ["*"]

MIDDLEWARE = MIDDLEWARE.copy()
MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

if os.environ.get("DJANGO_DB_PATH"):
    DATABASES = {
        "default": {**DATABASES["default"], "NAME": Path(os.environ["DJANGO_DB_PATH"])},
    }

SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 3600
SECURE_HSTS_INCLUDE_SUBDOMAINS = os.environ.get("DJANGO_HSTS_INCLUDE_SUBDOMAINS") == "1"
SECURE_HSTS_PRELOAD = os.environ.get("DJANGO_HSTS_PRELOAD") == "1"
if SECURE_HSTS_PRELOAD:
    if not SECURE_HSTS_INCLUDE_SUBDOMAINS:
        raise ImproperlyConfigured("HSTS 사전 등록에는 모든 하위 도메인의 HTTPS 지원이 필요합니다.")
    SECURE_HSTS_SECONDS = 31536000
if os.environ.get("DJANGO_TRUST_PROXY_SSL") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
del MAILERS
