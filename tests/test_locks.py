import threading

from backup.locks import LocationLocks


def started(target: object) -> tuple[threading.Thread, threading.Event]:
    done = threading.Event()

    def run() -> None:
        target()  # pyright: ignore[reportCallIssue]
        done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, done


def test_shared_users_do_not_block_each_other() -> None:
    locks = LocationLocks()

    with locks.shared(["a", "b"]) as first, locks.shared(["b", "c"]) as second:
        assert first
        assert second


def test_exclusive_waits_for_users_and_blocks_new_ones() -> None:
    locks = LocationLocks()
    order: list[str] = []

    def prune() -> None:
        with locks.exclusive("a"):
            order.append("prune")

    def late_job() -> None:
        with locks.shared(["a"]):
            order.append("late job")

    with locks.shared(["a"]):
        _, prune_done = started(prune)
        assert not prune_done.wait(0.2)
        # the waiting prune holds back jobs that come after it
        _, job_done = started(late_job)
        assert not job_done.wait(0.2)
        order.append("first job")

    assert prune_done.wait(5)
    assert job_done.wait(5)
    assert order == ["first job", "prune", "late job"]


def test_other_locations_are_not_affected() -> None:
    locks = LocationLocks()

    with locks.exclusive("a"):
        _, done = started(lambda: locks.shared(["b"]).__enter__())
        assert done.wait(1)


def test_cancel_stops_waiting() -> None:
    locks = LocationLocks()
    cancel = threading.Event()
    result: list[bool] = []

    def wait() -> None:
        with locks.shared(["a"], cancel) as held:
            result.append(held)

    with locks.exclusive("a"):
        thread, done = started(wait)
        assert not done.wait(0.2)
        cancel.set()
        assert done.wait(2)

    thread.join()
    assert result == [False]
    # and nothing is left behind
    with locks.exclusive("a") as held:
        assert held
