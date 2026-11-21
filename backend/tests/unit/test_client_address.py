"""The caller's address comes from trusted proxies or the proven relay, never the client."""

import pytest
from django.test import RequestFactory

from apps.core import client_address

SECRET = "relay-secret-for-tests"


def meta(**headers):
    base = {"REMOTE_ADDR": "10.0.0.5"}
    base.update(headers)
    return base


def test_without_proxies_the_peer_is_the_client(settings):
    settings.TRUSTED_PROXY_HOPS = 0
    assert client_address.resolve(meta(HTTP_X_FORWARDED_FOR="1.2.3.4")) == "10.0.0.5"


def test_the_entry_the_trusted_proxy_added_wins_over_what_the_client_wrote(settings):
    settings.TRUSTED_PROXY_HOPS = 1
    spoofed = meta(HTTP_X_FORWARDED_FOR="1.2.3.4, 203.0.113.9")
    assert client_address.resolve(spoofed) == "203.0.113.9"
    settings.TRUSTED_PROXY_HOPS = 2
    chained = meta(HTTP_X_FORWARDED_FOR="1.2.3.4, 203.0.113.9, 172.16.0.1")
    assert client_address.resolve(chained) == "203.0.113.9"


def test_a_short_or_malformed_chain_falls_back_to_the_peer(settings):
    settings.TRUSTED_PROXY_HOPS = 2
    assert client_address.resolve(meta(HTTP_X_FORWARDED_FOR="203.0.113.9")) == "10.0.0.5"
    settings.TRUSTED_PROXY_HOPS = 1
    assert client_address.resolve(meta(HTTP_X_FORWARDED_FOR="not-an-ip")) == "10.0.0.5"
    assert client_address.resolve(meta()) == "10.0.0.5"


def test_the_relay_is_believed_only_with_its_secret(settings):
    settings.TRUSTED_PROXY_HOPS = 1
    settings.WEB_RELAY_SECRET = SECRET
    relayed = meta(
        HTTP_X_FORWARDED_FOR="104.16.0.1",
        HTTP_X_DANPA_RELAY=SECRET,
        HTTP_X_DANPA_CLIENT_IP="203.0.113.9",
    )
    assert client_address.resolve(relayed) == "203.0.113.9"
    forged = {**relayed, "HTTP_X_DANPA_RELAY": "guess"}
    assert client_address.resolve(forged) == "104.16.0.1"
    settings.WEB_RELAY_SECRET = ""
    assert client_address.resolve(relayed) == "104.16.0.1"


def test_middleware_rewrites_remote_addr_and_drops_the_proof(settings):
    from apps.core.middleware import _client_ip

    settings.TRUSTED_PROXY_HOPS = 1
    settings.WEB_RELAY_SECRET = SECRET
    request = RequestFactory().get(
        "/",
        REMOTE_ADDR="10.0.0.5",
        HTTP_X_FORWARDED_FOR="104.16.0.1",
        HTTP_X_DANPA_RELAY=SECRET,
        HTTP_X_DANPA_CLIENT_IP="203.0.113.9",
    )
    assert _client_ip(request) == "203.0.113.9"
    assert request.META["REMOTE_ADDR"] == "203.0.113.9"
    assert "HTTP_X_DANPA_RELAY" not in request.META


def test_throttles_cannot_be_dodged_by_rewriting_x_forwarded_for(settings):
    """DRF used to key on the whole header, so each new value was a new bucket."""
    from rest_framework.request import Request
    from rest_framework.throttling import AnonRateThrottle

    from apps.core.middleware import _client_ip

    settings.TRUSTED_PROXY_HOPS = 1
    idents = set()
    for spoof in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        raw = RequestFactory().post(
            "/", REMOTE_ADDR="10.0.0.5", HTTP_X_FORWARDED_FOR=f"{spoof}, 203.0.113.9"
        )
        _client_ip(raw)
        idents.add(AnonRateThrottle().get_ident(Request(raw)))
    assert idents == {"203.0.113.9"}


@pytest.mark.django_db
def test_the_diagnostic_route_exists_only_when_switched_on(settings, client):
    settings.TRUSTED_PROXY_HOPS = 1
    assert client.get("/api/v1/healthz/client-address/").status_code == 404
    settings.CLIENT_ADDRESS_DIAGNOSTICS = True
    response = client.get(
        "/api/v1/healthz/client-address/",
        REMOTE_ADDR="10.0.0.5",
        HTTP_X_FORWARDED_FOR="1.2.3.4, 203.0.113.9",
    )
    assert response.status_code == 200
    assert response.json() == {
        "resolved": "203.0.113.9",
        "peer": "10.0.0.5",
        "forwarded_for": ["1.2.3.4", "203.0.113.9"],
        "trusted_proxy_hops": 1,
        "relayed": False,
    }


def test_the_deploy_check_demands_the_relay_secret(settings):
    from apps.core.checks import web_relay_secret

    settings.DEBUG = False
    settings.WEB_RELAY_SECRET = ""
    assert [warning.id for warning in web_relay_secret(None)] == ["core.W001"]
    settings.WEB_RELAY_SECRET = SECRET
    assert web_relay_secret(None) == []
