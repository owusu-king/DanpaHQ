"""Run the independent reads of one request side by side.

A screen read like Home is a few independent sections, each a handful of
queries. Run one after another, the request waits for every database round
trip in turn, and with the database in another region each costs tens of
milliseconds. The waits are I/O, so running the sections on their own
connections overlaps them, on one gunicorn thread or many.

**Reads only.** Each section runs on its own connection and so outside any
transaction the caller holds. That is why this runs everything inline when the
caller is inside one (`atomic`, which is also how every database test runs):
another connection could not see what that transaction has not committed.

The first section always stays on the calling thread and its warm connection.
The rest go to a small pool whose threads keep their connections the way
request threads do: `close_old_connections` before and after each task, so
`CONN_MAX_AGE` and health checks apply as they do to requests. The pool size is
the most extra database connections one process holds for this, and is set by
`READ_PARALLELISM_POOL`; `READ_PARALLELISM=1` turns it off.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from django.conf import settings
from django.db import close_old_connections, connection

_executor: ThreadPoolExecutor | None = None
_lock = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        with _lock:
            if _executor is None:
                _executor = ThreadPoolExecutor(
                    max_workers=max(int(getattr(settings, "READ_PARALLELISM_POOL", 4)), 1),
                    thread_name_prefix="read-section",
                )
    return _executor


def shutdown() -> None:
    """Close every pool thread's connection and stop the pool.

    A connection belongs to its thread, so each thread must close its own. A
    barrier sized to the pool makes every thread take exactly one close task.
    For process teardown and tests; a later read starts a fresh pool.
    """
    global _executor
    with _lock:
        executor, _executor = _executor, None
    if executor is None:
        return
    alive = len(getattr(executor, "_threads", ()))
    if alive:
        barrier = threading.Barrier(alive)

        def close_own():
            barrier.wait(timeout=10)
            connection.close()

        for future in [executor.submit(close_own) for _ in range(alive)]:
            future.result()
    executor.shutdown(wait=True)


def _in_own_connection(context: contextvars.Context, call: Callable[[], Any]) -> Any:
    close_old_connections()
    try:
        return context.run(call)
    finally:
        close_old_connections()


def side_by_side(*calls: Callable[[], Any]) -> list[Any]:
    """Run read-only callables concurrently; return their results in order.

    An exception from any of them is raised here, as it would have been inline.
    """
    enabled = int(getattr(settings, "READ_PARALLELISM", 1)) > 1
    if not enabled or len(calls) < 2 or connection.in_atomic_block:
        return [call() for call in calls]

    first, *rest = calls
    # Each task gets a copy of this request's context: who is asking, the
    # request id, and the open read memo.
    futures: list[Future] = [
        _pool().submit(_in_own_connection, contextvars.copy_context(), call) for call in rest
    ]
    try:
        head = first()
    except BaseException:
        for future in futures:
            future.cancel()
        raise
    return [head, *(future.result() for future in futures)]
