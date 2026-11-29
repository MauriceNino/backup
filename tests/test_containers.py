from pathlib import Path

import pytest

from backup.containers import StopError, StoppedStore, recover, start_containers, stop_containers


class Control:
    def __init__(self, running: set[str]) -> None:
        self.running = set(running)
        self.events: list[str] = []
        self.fail_stop: set[str] = set()
        self.fail_start: set[str] = set()
        self.unhealthy: set[str] = set()

    def stop(self, name: str) -> None:
        self.events.append(f"stop {name}")
        if name in self.fail_stop:
            raise RuntimeError("denied")
        self.running.discard(name)

    def start(self, name: str) -> None:
        self.events.append(f"start {name}")
        if name in self.fail_start:
            raise RuntimeError("gone")
        self.running.add(name)

    def is_running(self, name: str) -> bool:
        return name in self.running

    def wait_healthy(self, name: str, timeout: float) -> bool:
        del timeout
        self.events.append(f"healthy? {name}")
        return name not in self.unhealthy

    def service(self, project: str, service: str) -> str | None:
        return f"{project}-{service}"


def test_stopped_in_order_started_in_reverse_waiting_for_health(tmp_path: Path) -> None:
    control, store = Control({"app", "db"}), StoppedStore(tmp_path)

    group = stop_containers(control, store, "job", ["app", "db"])
    assert store.all() == {"job": ["app", "db"]}
    report = start_containers(control, store, group)

    assert control.events == ["stop app", "stop db", "start db", "healthy? db", "start app", "healthy? app"]
    assert (report.errors, report.warnings) == ([], [])
    assert store.all() == {}


def test_only_running_containers_are_stopped_and_recorded(tmp_path: Path) -> None:
    control, store = Control({"db"}), StoppedStore(tmp_path)

    group = stop_containers(control, store, "job", ["app", "db"])

    assert group.names == ["db"]
    assert store.all() == {"job": ["db"]}
    assert stop_containers(Control(set()), store, "other", ["x"]).names == []
    assert "other" not in store.all()


def test_a_failing_stop_starts_the_ones_already_stopped_again(tmp_path: Path) -> None:
    control, store = Control({"app", "db"}), StoppedStore(tmp_path)
    control.fail_stop = {"db"}

    with pytest.raises(StopError, match="can't stop db: denied"):
        stop_containers(control, store, "job", ["app", "db"])

    assert control.events == ["stop app", "stop db", "start app", "healthy? app"]
    assert store.all() == {}


def test_start_problems_are_reported_and_do_not_stop_the_rest(tmp_path: Path) -> None:
    control, store = Control({"a", "b", "c"}), StoppedStore(tmp_path)
    group = stop_containers(control, store, "job", ["a", "b", "c"])
    control.fail_start = {"c"}
    control.unhealthy = {"b"}

    report = start_containers(control, store, group)

    assert report.errors == ["can't start c: gone"]
    assert report.warnings == ["b is not healthy 300s after it was started"]
    assert [e for e in control.events if e.startswith("start")] == ["start c", "start b", "start a"]
    assert store.all() == {}


def test_recovery_starts_what_a_crashed_run_left_stopped(tmp_path: Path) -> None:
    store = StoppedStore(tmp_path)
    store.put("shop-db", ["shop-app-1", "shop-db-1"])
    store.put("restore-vault", ["vw"])
    control = Control(set())

    recover(control, store)

    assert [e for e in control.events if e.startswith("start")] == ["start vw", "start shop-db-1", "start shop-app-1"]
    assert control.running == {"shop-app-1", "shop-db-1", "vw"}
    assert store.all() == {}


def test_unreadable_records_are_ignored(tmp_path: Path) -> None:
    store = StoppedStore(tmp_path)
    (tmp_path / "stopped").mkdir()
    (tmp_path / "stopped" / "bad.json").write_text("{nope", encoding="utf-8")
    (tmp_path / "stopped" / "odd.json").write_text('{"stopped": 5}', encoding="utf-8")

    assert store.all() == {}
    recover(Control(set()), store)


def test_an_unwritable_state_directory_does_not_stop_the_run(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    control = Control({"db"})

    group = stop_containers(control, StoppedStore(blocker), "job", ["db"])

    assert group.names == ["db"]
