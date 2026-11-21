"""The browser's refresh cookie, and the rules for using it.

A browser cannot hold a secret in script, so its 30-day refresh token lives in
an httpOnly cookie. In production the web app calls the API through its own
origin (`web/functions/api/v1`), so the cookie belongs to the web origin
itself:

- host-only (no `Domain`), so no other subdomain receives it;
- `Path=/api/v1/auth/`, so only the session calls carry it;
- `Secure`, with the `__Secure-` name prefix in production so a browser refuses
  any copy set without it;
- `SameSite=Strict`: the calls that use it are made by the app's own pages, so
  no cross-site request ever needs it.

SameSite is the first CSRF defence, not the only one. A request that would act
on the cookie must also carry the web client header, which a cross-site page
cannot add without a CORS preflight this API refuses, and must not come from
another site by its own `Origin` or `Sec-Fetch-Site`. Browsers send `Origin` on
every cross-origin POST; a request with neither header is not a browser acting
for someone, and holds no victim's cookie.
"""

from __future__ import annotations

from django.conf import settings

#: Only the session endpoints receive the cookie.
REFRESH_COOKIE_PATH = "/api/v1/auth/"


def refresh_cookie_name() -> str:
    return settings.REFRESH_COOKIE_NAME


def is_browser(request) -> bool:
    """Browsers get a cookie; native apps get the token in the body.

    A mobile app has the Keychain and the Keystore, which are better than a
    cookie, and no XSS surface to worry about.
    """
    return request.headers.get("X-Client", "").strip().lower() == "web"


def cookie_request_allowed(request) -> bool:
    """Whether this request may act on the browser's session cookie."""
    if not is_browser(request):
        return False
    origin = request.headers.get("Origin")
    if origin and origin not in web_origins():
        return False
    return request.headers.get("Sec-Fetch-Site", "").lower() != "cross-site"


def web_origins() -> set[str]:
    return set(settings.CORS_ALLOWED_ORIGINS) | set(getattr(settings, "WEB_ORIGINS", ()))


def refresh_cookie(request) -> str | None:
    """The refresh token from the cookie, if this request may use it."""
    if not cookie_request_allowed(request):
        return None
    return request.COOKIES.get(refresh_cookie_name()) or None


def set_refresh_cookie(response, token: str) -> None:
    from .services import REFRESH_TOKEN_TTL_DAYS

    response.set_cookie(
        refresh_cookie_name(),
        token,
        max_age=REFRESH_TOKEN_TTL_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=_secure(),
        samesite="Strict",
        path=REFRESH_COOKIE_PATH,
    )


def _secure() -> bool:
    configured = getattr(settings, "REFRESH_COOKIE_SECURE", None)
    return (not settings.DEBUG) if configured is None else bool(configured)


def clear_refresh_cookie(response) -> None:
    response.delete_cookie(refresh_cookie_name(), path=REFRESH_COOKIE_PATH, samesite="Strict")
