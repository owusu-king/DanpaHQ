"""Who is calling, by network address, without believing what the client wrote.

Per-address limits (sign-in codes, password attempts, place lookups), session
records and audit entries all need the caller's real address. Two paths reach
the API:

1. **Directly** (mobile, server-to-server), through `TRUSTED_PROXY_HOPS`
   reverse proxies, each appending the address it received to
   `X-Forwarded-For`. The real client is the entry the outermost trusted proxy
   added: counted from the right. Everything to its left was supplied by the
   client and is ignored, whatever it says.
2. **Through the web app's same-origin relay** (`web/functions/api/v1`). The
   relay reaches the API from its own network, so the proxies see the relay,
   not the browser. The relay states the browser's address in
   `X-Danpa-Client-IP` and proves it is the relay with `X-Danpa-Relay`, a
   secret shared with this process (`WEB_RELAY_SECRET`). Without a valid proof
   that header is ignored.

The resolved address replaces `REMOTE_ADDR`, so everything downstream (DRF
throttles with `NUM_PROXIES=0`, the request context, audit records) reads one
answer.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging

from django.conf import settings

RELAY_PROOF_HEADER = "HTTP_X_DANPA_RELAY"
RELAY_CLIENT_HEADER = "HTTP_X_DANPA_CLIENT_IP"

logger = logging.getLogger(__name__)
_warned_unproven_relay = False


def _valid(address: str | None) -> str | None:
    if not address:
        return None
    candidate = address.strip()
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def relayed(meta) -> bool:
    """Whether this request proves it came through the web app's relay."""
    global _warned_unproven_relay
    secret = getattr(settings, "WEB_RELAY_SECRET", "")
    proof = meta.get(RELAY_PROOF_HEADER, "")
    if not proof:
        return False
    if secret and hmac.compare_digest(proof.encode(), secret.encode()):
        return True
    if not _warned_unproven_relay:
        # Usually the two sides were deployed with different secrets: every
        # browser then shares the relay's address until they match.
        logger.warning("relay proof rejected; check WEB_RELAY_SECRET on the API and web app")
        _warned_unproven_relay = True
    return False


def resolve(meta) -> str | None:
    """The caller's address, from `request.META`."""
    if relayed(meta):
        stated = _valid(meta.get(RELAY_CLIENT_HEADER))
        if stated:
            return stated

    hops = max(int(getattr(settings, "TRUSTED_PROXY_HOPS", 0)), 0)
    peer = _valid(meta.get("REMOTE_ADDR"))
    if hops == 0:
        return peer
    chain = [entry.strip() for entry in meta.get("HTTP_X_FORWARDED_FOR", "").split(",")]
    chain = [entry for entry in chain if entry]
    if len(chain) < hops:
        # Fewer entries than trusted proxies: the request did not come through
        # them all, so nothing in the header can be vouched for.
        return peer
    return _valid(chain[-hops]) or peer


def apply(request) -> str | None:
    """Resolve once per request and make `REMOTE_ADDR` the answer."""
    meta = request.META
    address = resolve(meta)
    meta.pop(RELAY_PROOF_HEADER, None)
    if address:
        meta["REMOTE_ADDR"] = address
    return address


def diagnostics(request) -> dict:
    """What this process saw, for confirming `TRUSTED_PROXY_HOPS` on a new host.

    The original values are kept by the middleware before `apply` rewrites them.
    """
    original = getattr(request, "_client_address_original", {})
    forwarded = original.get("forwarded_for", "")
    chain = [entry.strip() for entry in forwarded.split(",") if entry.strip()]
    return {
        "resolved": request.META.get("REMOTE_ADDR"),
        "peer": original.get("remote_addr"),
        "forwarded_for": chain,
        "trusted_proxy_hops": int(getattr(settings, "TRUSTED_PROXY_HOPS", 0)),
        "relayed": original.get("relayed", False),
    }
