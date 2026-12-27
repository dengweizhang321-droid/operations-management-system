from django.conf import settings
from django.http import JsonResponse
from django.urls import path

from . import views
from system_backups.views import backups


def _access_events_dispatch(request):
    if request.method == "GET":
        return views.access_events_read(request)
    if request.method == "POST":
        return views.access_events_write(request)
    response = JsonResponse({"error": "Method not allowed"}, status=405)
    response["Allow"] = "GET, POST"
    return response


reader_patterns = [
    path("backups", backups, name="system-backup-read"),
    path("principal/resolve", views.principal_resolve, name="access-principal-resolve"),
    path("principal/authorize-background", views.background_authorize, name="access-background-authorize"),
    path("roles", views.roles, name="access-roles"),
    path("users", views.users, name="access-users"),
    path("audits", views.audits, name="access-audits"),
    path("session/resolve", views.session_resolve, name="access-session-resolve"),
    path("access-events", views.access_events_read, name="access-events-read"),
]
writer_patterns = [
    path("backups", backups, name="system-backup-write"),
    path("users", views.users, name="access-users-write"),
    path("login/start", views.login_start, name="access-login-start"),
    path("login/complete", views.login_complete, name="access-login-complete"),
    path("session/revoke", views.session_revoke, name="access-session-revoke"),
    path("users/sessions/revoke", views.user_sessions_revoke, name="access-user-sessions-revoke"),
    path("access-events", views.access_events_write, name="access-events-write"),
]

urlpatterns = []
if settings.DJANGO_PROCESS_ROLE == "access_control_reader":
    urlpatterns.extend(reader_patterns)
elif settings.DJANGO_PROCESS_ROLE == "access_control_writer":
    urlpatterns.extend(writer_patterns)
elif settings.DJANGO_PROCESS_ROLE == "development":
    urlpatterns.extend([
        *(p for p in reader_patterns if p.name != "access-events-read"),
        *(p for p in writer_patterns if p.name != "access-events-write"),
        path("access-events", _access_events_dispatch, name="access-events-dispatch"),
    ])
