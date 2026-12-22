"""
Sailor middleware.

SailorAuthMiddleware — session gate. Sailor is entered only through the
Datalyzer Portal (/sso). Without a valid Sailor session:
  * API / HTMX / fetch / non-GET requests → 401 JSON (never a redirect)
  * page requests → a tiny "redirecting" page that bounces the browser
    through {PORTAL_URL}/sso/authorize and back to the same page, with a
    sessionStorage loop guard (see templates/auth/_sso_js.html).

OriginCheckMiddleware — CSRF hardening for cookie auth: every state-changing
request must carry Origin == APP_URL. Django's CsrfViewMiddleware (token
check) stays on as well.
"""

import logging

from django.conf import settings
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import render

from apps.core import portal_sso

logger = logging.getLogger(__name__)

# Exact paths that never need a Sailor session
_PUBLIC_PATHS = {
    "/sso",                 # portal hand-over (verifies the token itself)
    "/sso/error",           # loop-guard / expired-link page
    "/login/",              # old URL → portal authorize
    "/auth/redirect/",      # old URL → portal authorize
    "/auth/logout/",        # must work with an expired session too
    "/manifest.webmanifest",
    "/service-worker.js",
    "/favicon.ico",
}

# Path prefixes that never need a Sailor session
_PUBLIC_PREFIXES = (
    "/static/",
    "/admin/",          # Django admin has its own auth
    "/email-pixel/",       # Pipeline email tracking pixel
    "/campaigns/pixel/",   # Campaign email tracking pixel
    "/api/v1/leads/",      # Server-to-server leads API — authenticates itself
                           # via the X-API-Key header check in apps.leads.api;
                           # deliberately scoped, not the whole /api/v1/ tree,
                           # so future routes there aren't exposed by accident.
    "/.well-known/appspecific/",
)

# Media sub-paths safe to serve publicly (avatars, logos, etc.)
# /media/imports/ is intentionally NOT listed — raw lead data, auth-gated.
_PUBLIC_MEDIA_PREFIXES = (
    "/media/avatars/",
    "/media/logos/",
    "/media/public/",
)


def _is_public(path: str) -> bool:
    if path in _PUBLIC_PATHS:
        return True
    if any(path.startswith(prefix) for prefix in _PUBLIC_PREFIXES):
        return True
    return any(path.startswith(prefix) for prefix in _PUBLIC_MEDIA_PREFIXES)


def _wants_json(request) -> bool:
    """True for anything that isn't a top-level page navigation."""
    if request.method not in ("GET", "HEAD"):
        return True
    if request.path_info.startswith("/api/"):
        return True
    if request.headers.get("HX-Request"):
        return True
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    # Browsers send Sec-Fetch-Mode: navigate for real page loads
    mode = request.headers.get("Sec-Fetch-Mode")
    if mode and mode != "navigate":
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


def unauthenticated_response(request):
    return_to = request.get_full_path()
    if _wants_json(request):
        return JsonResponse(
            {
                "error": "unauthenticated",
                "authorizeUrl": portal_sso.authorize_url(return_to),
            },
            status=401,
        )
    # Page load: bounce through the portal from the browser, so the
    # sessionStorage loop guard runs (a plain 302 couldn't count bounces).
    response = render(
        request,
        "auth/sso_bounce.html",
        {"return_to": portal_sso.safe_return_to(return_to)},
        status=401,
    )
    response["Cache-Control"] = "no-store"
    return response


class SailorAuthMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if _is_public(request.path_info):
            return self.get_response(request)

        if portal_sso.validate_session(request) is None:
            return unauthenticated_response(request)

        return self.get_response(request)


class OriginCheckMiddleware:
    """Reject POST/PUT/PATCH/DELETE unless Origin is exactly APP_URL."""

    UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
    # Server-to-server endpoints with their own auth (no browser, no Origin)
    EXEMPT_PREFIXES = ("/api/v1/leads/",)

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in self.UNSAFE_METHODS and not request.path_info.startswith(
            self.EXEMPT_PREFIXES
        ):
            origin = request.headers.get("Origin")
            expected = settings.APP_URL
            if not expected or origin != expected:
                logger.warning(
                    "Blocked %s %s: Origin %r does not match APP_URL",
                    request.method, request.path_info, origin,
                )
                if request.headers.get("HX-Request") or request.path_info.startswith("/api/"):
                    return JsonResponse({"error": "origin not allowed"}, status=403)
                return HttpResponseForbidden("Cross-origin request blocked.")
        return self.get_response(request)
