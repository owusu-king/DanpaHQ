"""Independent read sections run on their own connections, and only when safe."""

import threading

import pytest
from django.db import connection, transaction

from apps.core.memo import cached, memoized
from apps.core.parallel import side_by_side


@pytest.fixture
def parallel(settings):
    from apps.core.parallel import shutdown

    settings.READ_PARALLELISM = 3
    settings.READ_PARALLELISM_POOL = 2
    yield
    shutdown()


@pytest.mark.django_db(transaction=True)
def test_sections_run_on_their_own_threads_and_see_committed_rows(parallel):
    from apps.identity.models import User

    User.objects.create_user(phone="+233201110001", first_name="Kofi", last_name="Mensah")
    caller = threading.get_ident()

    def section(name):
        def read():
            return name, threading.get_ident(), User.objects.filter(first_name="Kofi").count()

        return read

    results = side_by_side(section("a"), section("b"), section("c"))
    assert [name for name, _, _ in results] == ["a", "b", "c"]
    assert [count for _, _, count in results] == [1, 1, 1]
    # The first stays on the caller's thread; the rest are elsewhere.
    assert results[0][1] == caller
    assert all(thread != caller for _, thread, _ in results[1:])


@pytest.mark.django_db(transaction=True)
def test_sections_share_the_callers_read_memo(parallel):
    produced = []

    def answer():
        produced.append(1)
        return 42

    with memoized():
        cached("parallel.shared", answer)
        results = side_by_side(
            lambda: cached("parallel.shared", answer),
            lambda: cached("parallel.shared", answer),
        )
    assert results == [42, 42]
    assert produced == [1]


@pytest.mark.django_db(transaction=True)
def test_an_error_in_any_section_is_raised(parallel):
    def fails():
        raise ValueError("section failed")

    with pytest.raises(ValueError, match="section failed"):
        side_by_side(lambda: 1, fails)
    with pytest.raises(ValueError, match="section failed"):
        side_by_side(fails, lambda: 1)


@pytest.mark.django_db(transaction=True)
def test_inside_a_transaction_everything_runs_inline(parallel):
    from apps.identity.models import User

    caller = threading.get_ident()
    with transaction.atomic():
        User.objects.create_user(phone="+233201110002", first_name="Esi", last_name="Owusu")
        assert connection.in_atomic_block
        results = side_by_side(
            lambda: (threading.get_ident(), User.objects.filter(first_name="Esi").count()),
            lambda: (threading.get_ident(), User.objects.filter(first_name="Esi").count()),
        )
    # Another connection could not have seen the uncommitted row.
    assert results == [(caller, 1), (caller, 1)]


def test_switched_off_runs_inline(settings):
    settings.READ_PARALLELISM = 1
    caller = threading.get_ident()
    assert side_by_side(threading.get_ident, threading.get_ident) == [caller, caller]
