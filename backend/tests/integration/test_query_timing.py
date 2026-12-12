"""Server-Timing reports the database share of a request, parallel read sections included."""

import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.core import query_timing
from apps.core.parallel import side_by_side

TIMING = re.compile(r'^app;dur=([\d.]+), db;dur=([\d.]+);desc="(\d+) queries"$')


@pytest.fixture
def parallel(settings):
    from apps.core.parallel import shutdown

    settings.READ_PARALLELISM = 3
    settings.READ_PARALLELISM_POOL = 2
    yield
    shutdown()


@pytest.mark.django_db
def test_server_timing_counts_the_requests_queries(client):
    with CaptureQueriesContext(connection) as captured:
        response = client.get("/api/v1/amenities/")
    match = TIMING.match(response["Server-Timing"])
    assert match, response["Server-Timing"]
    app_ms, db_ms, count = float(match[1]), float(match[2]), int(match[3])
    assert count == len(captured) > 0
    assert 0 < db_ms <= app_ms


@pytest.mark.django_db
def test_a_request_without_queries_reports_none(client):
    response = client.get("/api/v1/healthz/")
    match = TIMING.match(response["Server-Timing"])
    assert match, response["Server-Timing"]
    assert match[2] == "0.0" and match[3] == "0"


@pytest.mark.django_db
def test_queries_outside_a_request_are_not_counted():
    with query_timing.timing() as timer:
        pass
    from apps.identity.models import User

    User.objects.count()
    assert timer.count == 0


@pytest.mark.django_db(transaction=True)
def test_parallel_sections_report_into_the_same_request(parallel):
    from apps.identity.models import User

    def read():
        return User.objects.count()

    with query_timing.timing() as timer:
        side_by_side(read, read, read)
    # One read per section, two of them on pool threads' own connections. Those
    # connections may also run a health check or session setup first: real
    # round trips this request caused, so they count too.
    assert timer.count >= 3
    assert timer.seconds > 0
