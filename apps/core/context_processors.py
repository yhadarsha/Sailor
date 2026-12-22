"""
Sailor template context processors.
"""

from django.conf import settings


def sailor_auth_user(request):
    """
    Inject the logged-in user dict and portal settings into every template.

    Available in templates as:
        {{ sailor_user.display_name }}
        {{ sailor_user.email }}
        {{ sailor_user.user_id }}
        {{ portal_url }} / {{ portal_app_id }}
        {{ mail_link_status }}   # "needed" | "mismatch" | None
    """
    session = getattr(request, "session", None)
    return {
        "sailor_user": session.get("sailor_user") if session is not None else None,
        "portal_url": settings.PORTAL_URL,
        "portal_app_id": settings.PORTAL_APP_ID,
        "mail_link_status": session.get("mail_link_status") if session is not None else None,
    }
