from django.contrib import admin
from django.contrib.auth.views import LoginView, LogoutView
from django.urls import include, path

from ledger.mcp import oauth

urlpatterns = [
    path('admin/', admin.site.urls),
    path('login/', LoginView.as_view(), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),
    path('.well-known/oauth-protected-resource/mcp', oauth.metadata, {"protected": True}),
    path('.well-known/oauth-authorization-server', oauth.metadata),
    path('oauth/authorize', oauth.authorize),
    path('oauth/token', oauth.Token.as_view()),
    path('oauth/revoke', oauth.Revoke.as_view()),
    path('connections/', oauth.connections, name="mcp_connections"),
    path('', include('ledger.urls')),
]
