"""The provider Home read must tell the same story as the routes it replaced.

Home used to read six routes and derive what it draws from them. The single
read returns only what is drawn, so this derives the same facts from those
routes, as the same person, and compares.
"""

from __future__ import annotations

from django.db import connection
from django.test.utils import CaptureQueriesContext

NEEDS_ACTION = {"changes_required", "rejected", "suspended", "expired"}


def _get(api, url):
    with CaptureQueriesContext(connection) as queries:
        response = api.get(url)
    assert response.status_code == 200, (url, response.status_code, response.data)
    return response, len(queries)


def assert_home_matches_routes(api, organization_id) -> dict:
    """Compare `/organizations/<id>/home/` with the six routes; return measurements."""
    scope = f"organization={organization_id}"
    routes = {
        "summary": f"/api/v1/organizations/{organization_id}/portfolio/?view=home",
        "properties": f"/api/v1/organizations/{organization_id}/properties/",
        "applications": f"/api/v1/me/received-applications/?{scope}&open=true&view=count",
        "viewings": f"/api/v1/me/viewing-requests/?{scope}&open=true&view=home",
        "leases": f"/api/v1/me/granted-leases/?{scope}",
        "enquiries": "/api/v1/me/sale-enquiries/?as=seller",
    }
    before, apart_queries, apart_bytes = {}, 0, 0
    for name, url in routes.items():
        response, count = _get(api, url)
        before[name] = response.data
        apart_queries += count
        apart_bytes += len(response.content)

    home, home_queries = _get(api, f"/api/v1/organizations/{organization_id}/home/?enquiries=1")
    assert home["Cache-Control"] == "private, no-store"
    data = home.data

    assert data["summary"] == before["summary"]

    properties = before["properties"]
    assert data["properties"]["count"] == len(properties)
    assert data["properties"]["needs_action"] == sum(
        1 for row in properties if row["verification"]["review_state"] in NEEDS_ACTION
    )
    ranked = sorted(
        properties,
        key=lambda row: (-row["unit_count"], -row["occupied_unit_count"], row["title"], row["id"]),
    )[:4]
    assert [row["id"] for row in data["properties"]["shown"]] == [row["id"] for row in ranked]
    for lean, full in zip(data["properties"]["shown"], ranked, strict=True):
        for field in ("title", "unit_count", "occupied_unit_count", "vacant_unit_count"):
            assert lean[field] == full[field], field
        assert lean["review_state"] == full["verification"]["review_state"]
        assert (lean["address"] or {}).get("locality_name") == (full["address"] or {}).get(
            "locality_name"
        )
        assert bool(lean["cover_url"]) == bool(full["cover_url"])

    assert data["open_application_count"] == before["applications"]["count"]
    assert data["viewings"] == before["viewings"]

    leases = before["leases"]
    assert data["leases"]["draft_count"] == sum(1 for row in leases if row["status"] == "draft")
    accepted = sorted(
        (row for row in leases if row["tenant_accepted_at"]),
        key=lambda row: row["tenant_accepted_at"],
        reverse=True,
    )[:5]
    assert [row["id"] for row in data["leases"]["recently_accepted"]] == [
        row["id"] for row in accepted
    ]
    for lean, full in zip(data["leases"]["recently_accepted"], accepted, strict=True):
        assert lean["tenant_name"] == full["tenant_name"]
        assert lean["unit_label"] == full["unit_label"]

    enquiries = before["enquiries"]
    assert data["enquiries"]["count"] == len(enquiries)
    assert data["enquiries"]["unread"] == sum(1 for row in enquiries if row["unread"])
    assert data["enquiries"]["latest"] == enquiries[:3]

    without = api.get(f"/api/v1/organizations/{organization_id}/home/")
    assert "enquiries" not in without.data

    return {
        "apart_queries": apart_queries,
        "home_queries": home_queries,
        "apart_bytes": apart_bytes,
        "home_bytes": len(home.content),
    }
