"""How much of a request was spent waiting on the database, and over how many queries.

`Server-Timing: app` says how long a request took, not where the time went. On
staging that left the question open: a slow endpoint could be Python, query
round trips to the pooler, or PostgreSQL planning, and they call for different
fixes. This adds the database share.

A wrapper is installed on every database connection as it opens, and counts
only while a request has started a timer. The timer lives in a context
variable, so `apps.core.parallel.side_by_side` - which copies the request's
context into its pool threads, each on its own connection - adds those threads'
queries to the same request. Those overlap in time, so `db` can exceed the
wall-clock wait it caused; it is the database work the request asked for.

The time is measured around the driver call: network round trip, planning and
execution, and fetching the rows. It is not the ORM's SQL compilation or model
construction, which are what remains of `app`.
"""

from __future__ import annotations

import contextvars
import threading
import time
from contextlib import contextmanager


class QueryTimer:
    __slots__ = ("_lock", "count", "seconds")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.count = 0
        self.seconds = 0.0

    def add(self, seconds: float) -> None:
        # Pool threads of one request report into the same timer.
        with self._lock:
            self.count += 1
            self.seconds += seconds

    @property
    def milliseconds(self) -> float:
        return round(self.seconds * 1000, 2)


_current: contextvars.ContextVar[QueryTimer | None] = contextvars.ContextVar(
    "query_timer", default=None
)


def _timed(execute, sql, params, many, context):
    timer = _current.get()
    if timer is None:
        return execute(sql, params, many, context)
    started = time.perf_counter()
    try:
        return execute(sql, params, many, context)
    finally:
        timer.add(time.perf_counter() - started)


def install(sender=None, connection=None, **kwargs) -> None:
    """`connection_created` receiver: time this connection's queries from now on.

    `execute_wrappers` belongs to the per-thread connection object, which
    outlives a reconnect, so the check keeps it to one wrapper.
    """
    if connection is not None and _timed not in connection.execute_wrappers:
        connection.execute_wrappers.append(_timed)


@contextmanager
def timing():
    """Count the database work done inside this block, this request's pool threads included."""
    timer = QueryTimer()
    token = _current.set(timer)
    try:
        yield timer
    finally:
        _current.reset(token)
