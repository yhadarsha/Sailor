"""
Sailor sign-in — Datalyzer Portal SSO, plus Microsoft mailbox link.

The portal is the only way in:
  GET  /sso?token=<JWT>[&returnTo=<path>]
                         → verify portal token, map user, start Sailor session,
                           302 to returnTo (removes the token from the URL)
  GET  /sso/error        → "Sign-in link expired or invalid" (loop guard)
  GET  /login/, /auth/redirect/
                         → old URLs: 302 to the portal authorize URL
  POST /auth/logout/     → end Sailor session, go to the portal
                           (does not sign out of Microsoft or the portal)

Microsoft (MSAL) is no longer a way in. It is used only AFTER a verified
portal sign-in, to obtain the user's delegated Graph token (Mail.Send) for
lead and campaign emails:
  GET  /auth/mail/connect/  → Microsoft authorize with login_hint = portal
                              email; prompt=none (silent) unless the user
                              clicked "Connect Outlook"
  GET  /auth/callback/      → exchange code, reject if the Microsoft oid
                              differs from the portal oid, store token cache
"""

import secrets
import logging
from urllib.parse import urlencode

import msal
import requests
from django.conf import settings
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.core import portal_sso
from apps.users.models import User, UserMailToken
from apps.core.crypto import encrypt_str

logger = logging.getLogger(__name__)

# Session keys for the mailbox link
MAIL_LINK_STATUS_KEY = "mail_link_status"   # "needed" | "mismatch" | absent
MAIL_LINK_RETURN_KEY = "mail_link_return"
OAUTH_STATE_KEY = "oauth_state"


def _sync_graph_phone_fields(user: User | None, access_token: str | None) -> None:
    if not user or not access_token:
        return

    headers = {"Authorization": f"Bearer {access_token}"}
    updates = []

    try:
        resp = requests.get(
            "https://graph.microsoft.com/v1.0/me"
            "?$select=mobilePhone,businessPhones",
            headers=headers,
            timeout=10,
        )
        if resp.ok:
            data = resp.json()
            mobile_phone = (data.get("mobilePhone") or "").strip()
            business_phones = data.get("businessPhones") or []
            business_phone = (business_phones[0] if business_phones else "").strip()
            if mobile_phone and user.mobile_phone != mobile_phone:
                user.mobile_phone = mobile_phone
                updates.append("mobile_phone")
            if business_phone and user.business_phone != business_phone:
                user.business_phone = business_phone
                updates.append("business_phone")
        else:
            logger.info("Graph /me phone sync skipped: %s %s", resp.status_code, resp.text[:200])
    except requests.RequestException as exc:
        logger.info("Graph /me phone sync failed: %s", exc)

    try:
        resp = requests.get(
            "https://graph.microsoft.com/v1.0/me/authentication/phoneMethods",
            headers=headers,
            timeout=10,
        )
        if resp.ok:
            methods = resp.json().get("value", [])
            phone = ""
            for method in methods:
                if method.get("phoneType") == "mobile":
                    phone = method.get("phoneNumber") or ""
                    break
            if not phone and methods:
                phone = methods[0].get("phoneNumber") or ""
            phone = phone.strip()
            if phone and user.auth_phone != phone:
                user.auth_phone = phone
                updates.append("auth_phone")
        else:
            logger.info(
                "Graph auth phone sync skipped: %s %s",
                resp.status_code,
                resp.text[:200],
            )
    except requests.RequestException as exc:
        logger.info("Graph auth phone sync failed: %s", exc)

    user.last_synced_at = timezone.now()
    updates.append("last_synced_at")
    user.save(update_fields=list(dict.fromkeys(updates + ["updated_at"])))

# ── Helpers ───────────────────────────────────────────────────────────────────

def _msal_app(token_cache: msal.SerializableTokenCache | None = None) -> msal.ConfidentialClientApplication:
    """Return a fresh MSAL confidential-client app, optionally with a token cache."""
    return msal.ConfidentialClientApplication(
        client_id=settings.AZURE_AD_CLIENT_ID,
        client_credential=settings.AZURE_AD_CLIENT_SECRET,
        authority=settings.AZURE_AD_AUTHORITY,
        token_cache=token_cache,
    )



def _session_user(request) -> User | None:
    user_id = (request.session.get("sailor_user") or {}).get("user_id")
    if not user_id:
        return None
    return User.objects.filter(pk=user_id).first()


def get_access_token(request) -> str | None:
    """
    Return a valid Graph access token for the logged-in user, refreshing
    silently if needed. Tries the session's MSAL cache first, then the
    persistent UserMailToken store. Returns None (and flags the "Connect
    Outlook" banner) when neither works.
    """
    cache_data = request.session.get("msal_token_cache")
    if cache_data:
        cache = msal.SerializableTokenCache()
        cache.deserialize(cache_data)

        app = _msal_app(token_cache=cache)
        accounts = app.get_accounts()
        result = None
        if accounts:
            result = app.acquire_token_silent(
                scopes=settings.AZURE_AD_SCOPES,
                account=accounts[0],
            )

        # Persist refreshed cache back into session, and also into UserMailToken
        # so the persistent copy used by the campaign-send worker stays current.
        if cache.has_state_changed:
            request.session["msal_token_cache"] = cache.serialize()
            request.session.modified = True
            _persist_mail_token(_session_user(request), cache)

        if result and "access_token" in result:
            return result["access_token"]

    # Fall back to the persistent store (the normal case after a portal sign-in
    # when the mailbox was linked in an earlier session).
    user = _session_user(request)
    if user is not None:
        from apps.campaigns.tasks import _get_token_from_persistent_store
        try:
            token = _get_token_from_persistent_store(user)
        except Exception as exc:
            logger.warning("Persistent mail token refresh failed for %s: %s", user.email, exc)
            token = None
        if token:
            return token

    request.session[MAIL_LINK_STATUS_KEY] = "needed"
    return None

def _persist_mail_token(user: "User | None", cache: msal.SerializableTokenCache) -> None:
    """
    Save the MSAL token cache into UserMailToken (encrypted), independent of
    the web session, so the campaign-send Celery worker can refresh a Graph
    access token even when the user isn't currently logged in (e.g. on leave).

    Best-effort: a failure here must never block login.
    """
    if not user:
        return
    try:
        serialized = cache.serialize()
        UserMailToken.objects.update_or_create(
            user=user,
            defaults={"encrypted_cache": encrypt_str(serialized)},
        )
    except Exception as exc:
        logger.warning("Failed to persist mail token for %s: %s", user.email, exc)




def _has_mail_token(user: User) -> bool:
    return UserMailToken.objects.filter(user=user).exclude(encrypted_cache="").exists()


def _mail_link_enabled() -> bool:
    return bool(settings.AZURE_AD_CLIENT_ID and settings.AZURE_AD_CLIENT_SECRET)


def _no_referrer(response):
    """The /sso URL carries the token: never leak it, never cache it."""
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "no-store"
    return response


def _sso_error(request, return_to: str, status: int = 401):
    return _no_referrer(render(
        request,
        "auth/sso_error.html",
        {
            "try_again_url": portal_sso.authorize_url(return_to),
            "portal_url": settings.PORTAL_URL,
        },
        status=status,
    ))


# ── Views ─────────────────────────────────────────────────────────────────────

@never_cache
@require_GET
def sso(request):
    """
    Portal hand-over. Verifies the token on the server, starts Sailor's own
    session and redirects to returnTo. On failure shows the error page and
    never auto-redirects back to the portal (that's what prevents loops).
    """
    return_to = portal_sso.safe_return_to(request.GET.get("returnTo"))

    try:
        claims = portal_sso.verify_portal_token(request.GET.get("token", ""))
    except portal_sso.PortalTokenError as exc:
        logger.warning("Portal SSO token rejected: %s", exc.reason)
        return _sso_error(request, return_to)

    try:
        user = portal_sso.resolve_user(claims)
    except portal_sso.NoAccess as exc:
        logger.warning("Portal SSO: no Sailor access: %s", exc.reason)
        request.session.flush()
        return _no_referrer(render(
            request,
            "auth/sso_no_access.html",
            {"portal_url": settings.PORTAL_URL, "email": claims.get("email", "")},
            status=403,
        ))

    portal_sso.start_session(request, user, claims)
    logger.info("Portal SSO sign-in: %s", user.email)

    # First session without a stored Graph token: link the mailbox silently.
    if _mail_link_enabled() and not _has_mail_token(user):
        return _no_referrer(redirect(_mail_connect_url(return_to)))

    return _no_referrer(redirect(return_to))


@never_cache
@require_GET
def sso_error(request):
    """Shown by the browser-side loop guard (too many portal bounces)."""
    return _sso_error(request, portal_sso.safe_return_to(request.GET.get("returnTo")), status=200)


@require_GET
def login_redirect(request):
    """Old /login/ and /auth/redirect/ URLs: the portal is the only way in."""
    if portal_sso.validate_session(request) is not None:
        return redirect(settings.LOGIN_REDIRECT_URL)
    return redirect(portal_sso.authorize_url("/"))


def _mail_connect_url(return_to: str, interactive: bool = False) -> str:
    params = {"returnTo": return_to}
    if interactive:
        params["interactive"] = "1"
    return f"/auth/mail/connect/?{urlencode(params)}"


@require_GET
def mail_connect(request):
    """
    Start the Microsoft mailbox link for the signed-in user (session is
    required by the middleware). Silent (prompt=none) by default; the
    "Connect Outlook" button passes interactive=1.
    """
    return_to = portal_sso.safe_return_to(request.GET.get("returnTo"))
    if not _mail_link_enabled():
        return redirect(return_to)

    sailor = request.session.get("sailor_user") or {}
    state = secrets.token_urlsafe(24)
    request.session[OAUTH_STATE_KEY] = state
    request.session[MAIL_LINK_RETURN_KEY] = return_to

    extra = {"login_hint": sailor.get("email", "")}
    if request.GET.get("interactive") != "1":
        extra["prompt"] = "none"

    auth_url = _msal_app().get_authorization_request_url(
        scopes=settings.AZURE_AD_SCOPES,
        state=state,
        redirect_uri=settings.AZURE_AD_REDIRECT_URI,
        **extra,
    )
    return redirect(auth_url)


@require_GET
def auth_callback(request):
    """
    Microsoft redirect after the mailbox link. Never creates a session
    (the middleware already required one). Stores the token cache only if
    the Microsoft account is the same person the portal signed in.
    """
    sailor = request.session.get("sailor_user") or {}
    return_to = portal_sso.safe_return_to(request.session.pop(MAIL_LINK_RETURN_KEY, "/"))

    returned_state = request.GET.get("state", "")
    saved_state = request.session.pop(OAUTH_STATE_KEY, None)
    if not saved_state or not secrets.compare_digest(returned_state, saved_state):
        logger.warning("Mailbox link: OAuth state mismatch.")
        request.session[MAIL_LINK_STATUS_KEY] = "needed"
        return redirect(return_to)

    error = request.GET.get("error")
    if error:
        # login_required / interaction_required / consent_required are normal
        # for the silent attempt: show the "Connect Outlook" banner instead.
        logger.info("Mailbox link not completed: %s", error)
        request.session[MAIL_LINK_STATUS_KEY] = "needed"
        return redirect(return_to)

    code = request.GET.get("code", "")
    cache = msal.SerializableTokenCache()
    result = _msal_app(token_cache=cache).acquire_token_by_authorization_code(
        code=code,
        scopes=settings.AZURE_AD_SCOPES,
        redirect_uri=settings.AZURE_AD_REDIRECT_URI,
    ) if code else {"error": "missing_code"}

    if "error" in result:
        logger.error("Mailbox link token exchange error: %s — %s",
                     result.get("error"), result.get("error_description"))
        request.session[MAIL_LINK_STATUS_KEY] = "needed"
        return redirect(return_to)

    ms_oid = str((result.get("id_token_claims") or {}).get("oid", "")).lower()
    if not ms_oid or ms_oid != str(sailor.get("oid", "")).lower():
        logger.warning(
            "Mailbox link rejected for %s: Microsoft account oid differs from portal oid",
            sailor.get("email"),
        )
        request.session[MAIL_LINK_STATUS_KEY] = "mismatch"
        return redirect(return_to)

    user = _session_user(request)
    request.session["msal_token_cache"] = cache.serialize()
    request.session.pop(MAIL_LINK_STATUS_KEY, None)
    # Persist a copy independent of the session — see UserMailToken docstring.
    _persist_mail_token(user, cache)
    _sync_graph_phone_fields(user, result.get("access_token"))
    logger.info("Mailbox linked for %s", sailor.get("email"))
    return redirect(return_to)


@require_POST
def logout(request):
    """
    End the Sailor session (server-side + cookie) and go to the portal.
    Does NOT sign out of Microsoft or the portal: while the portal session is
    active, opening Sailor again signs the user back in silently. The stored
    mail token is kept so scheduled campaign sends keep working.
    """
    request.session.flush()  # SessionMiddleware then deletes the cookie
    return redirect(settings.PORTAL_URL or "/")
