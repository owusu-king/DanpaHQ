"""Deploy checks for settings that fail quietly when they are wrong."""

from __future__ import annotations

from django.conf import settings
from django.core import checks


@checks.register(checks.Tags.security, deploy=True)
def web_relay_secret(app_configs, **kwargs):
    """Browsers arrive through the web relay; it must be able to vouch for them.

    Without the shared secret the API sees every browser at the relay's
    address, and per-address limits on sign-in codes and passwords are then
    shared by everyone at once.
    """
    if settings.DEBUG or getattr(settings, "WEB_RELAY_SECRET", ""):
        return []
    return [
        checks.Warning(
            "WEB_RELAY_SECRET is not set.",
            hint=(
                "Set the same random value as WEB_RELAY_SECRET on the API and as a secret "
                "of the web app's Cloudflare Pages project (Functions)."
            ),
            id="core.W001",
        )
    ]
