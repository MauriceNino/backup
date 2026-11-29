from collections.abc import Mapping, Sequence
from datetime import timedelta

import pytest

from backup.commands import CommandResult
from backup.errors import ConfigError
from backup.hooks import HookContext, hook_env, parse_hooks, run_phase


class TestParse:
    def test_lines_comments_and_blanks(self) -> None:
        hooks = parse_hooks("pre", 'mc-rcon save-off\n\n# a comment\n  mc-rcon "save-all flush"  \n')

        assert [(h.command, h.line) for h in hooks] == [("mc-rcon save-off", 1), ('mc-rcon "save-all flush"', 4)]
        assert hooks[0].argv() == ["sh", "-c", "mc-rcon save-off"]

    def test_defaults(self) -> None:
        [hook] = parse_hooks("post", "x")

        assert hook.in_container
        assert hook.timeout == timedelta(minutes=5)
        assert hook.abort_on_error
        assert all(hook.matches(result) for result in ("success", "warning", "failure"))

    def test_options(self) -> None:
        [hook] = parse_hooks("final", '[in=backup, when=failure+warning, user=root, timeout=30s] curl -fsS "$URL"')

        assert not hook.in_container
        assert hook.when == {"failure", "warning"}
        assert hook.user == "root"
        assert hook.timeout == timedelta(seconds=30)
        assert hook.command == 'curl -fsS "$URL"'

    def test_pre_options(self) -> None:
        [hook] = parse_hooks("pre", "[on-error=continue] mc-rcon say hi")

        assert not hook.abort_on_error

    def test_shell_false_splits_the_line(self) -> None:
        [hook] = parse_hooks("pre", "[shell=false] /bin/tool --flag 'a b'")

        assert hook.argv() == ["/bin/tool", "--flag", "a b"]

    def test_shell_tests_are_not_options(self) -> None:
        [hook] = parse_hooks("pre", "[ -f /x ] && touch /y")

        assert hook.command == "[ -f /x ] && touch /y"
        assert hook.in_container

    @pytest.mark.parametrize(
        ("phase", "text", "message"),
        [
            ("pre", "[when=failure] x", "when only exists for post and final"),
            ("post", "[on-error=continue] x", "on-error only exists for pre"),
            ("post", "[when=sometimes] x", "use success, warning, failure"),
            ("pre", "[on-error=ignore] x", "use abort or continue"),
            ("pre", "[in=host] x", "use container or backup"),
            ("pre", "[timeout=5] x", "invalid duration"),
            ("pre", "[shell=maybe] x", "use true or false"),
            ("pre", "[in=backup,in=container] x", "set twice"),
            ("pre", "[in=backup]", "no command"),
            ("pre", "[shell=false] 'unclosed", "can't split"),
            ("pre", "ok\n[in=host] x", "line 2"),
        ],
    )
    def test_errors(self, phase: str, text: str, message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            parse_hooks(phase, text)  # pyright: ignore[reportArgumentType]

    def test_when_always(self) -> None:
        [hook] = parse_hooks("post", "[when=always] x")

        assert hook.matches("failure")

    def test_when_matching(self) -> None:
        [hook] = parse_hooks("final", "[when=success+warning] x")

        assert hook.matches("success")
        assert hook.matches("warning")
        assert not hook.matches("failure")


CTX = HookContext("shop-db", "shop-db-1", True, "abc123", "boom")


def test_hook_env() -> None:
    assert hook_env(CTX, "final", "failure") == {
        "BACKUP_JOB": "shop-db",
        "BACKUP_PHASE": "final",
        "BACKUP_RESULT": "failure",
        "BACKUP_SNAPSHOT_ID": "abc123",
        "BACKUP_ERROR": "boom",
    }
    assert hook_env(HookContext("j", None, False), "pre", None) == {"BACKUP_JOB": "j", "BACKUP_PHASE": "pre"}


class Recorder:
    def __init__(self, failing: set[str] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.envs: list[Mapping[str, str]] = []
        self.failing = failing or set()

    def result(self, where: str, argv: Sequence[str], env: Mapping[str, str]) -> CommandResult:
        command = argv[-1]
        self.calls.append((where, command))
        self.envs.append(env)
        return CommandResult(1 if command in self.failing else 0, f"out of {command}")

    def container(
        self, container: str, argv: Sequence[str], *, user: str | None, env: Mapping[str, str], timeout: timedelta
    ) -> CommandResult:
        del user, timeout
        return self.result(container, argv, env)

    def backup(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: timedelta, user: str | None
    ) -> CommandResult:
        del timeout, user
        return self.result("backup", argv, env)


def run(phase: str, text: str, recorder: Recorder, result: str | None = None, ctx: HookContext = CTX) -> list[str]:
    return run_phase(
        phase,  # pyright: ignore[reportArgumentType]
        parse_hooks(phase, text),  # pyright: ignore[reportArgumentType]
        ctx,
        result,  # pyright: ignore[reportArgumentType]
        in_container=recorder.container,
        in_backup=recorder.backup,
        base_env={"NTFY_URL": "https://ntfy"},
    ).failures


class TestRunPhase:
    def test_runs_in_order_in_the_right_place(self) -> None:
        recorder = Recorder()

        assert run("pre", "a\n[in=backup] b\nc", recorder) == []

        assert recorder.calls == [("shop-db-1", "a"), ("backup", "b"), ("shop-db-1", "c")]

    def test_backup_hooks_see_the_backup_environment_and_the_job_variables(self) -> None:
        recorder = Recorder()

        run("final", "[in=backup] notify", recorder, "failure")

        assert recorder.envs[0]["NTFY_URL"] == "https://ntfy"
        assert recorder.envs[0]["BACKUP_RESULT"] == "failure"

    def test_container_hooks_only_get_the_job_variables(self) -> None:
        recorder = Recorder()

        run("post", "x", recorder, "success")

        assert "NTFY_URL" not in recorder.envs[0]
        assert recorder.envs[0]["BACKUP_JOB"] == "shop-db"

    def test_pre_failure_aborts_the_rest(self) -> None:
        recorder = Recorder({"b"})

        failures = run("pre", "a\nb\nc", recorder)

        assert [call[1] for call in recorder.calls] == ["a", "b"]
        assert len(failures) == 1
        assert "pre command 'b' failed: exit code 1" in failures[0]

    def test_pre_on_error_continue(self) -> None:
        recorder = Recorder({"b"})

        assert run("pre", "a\n[on-error=continue] b\nc", recorder) == []
        assert [call[1] for call in recorder.calls] == ["a", "b", "c"]

    def test_post_runs_everything_even_after_a_failure(self) -> None:
        recorder = Recorder({"a"})

        failures = run("post", "a\nb", recorder, "success")

        assert [call[1] for call in recorder.calls] == ["a", "b"]
        assert len(failures) == 1

    def test_when_filters_post_and_final(self) -> None:
        recorder = Recorder()

        run("final", "[when=failure] on-failure\n[when=success] on-success\nalways", recorder, "failure")

        assert [call[1] for call in recorder.calls] == ["on-failure", "always"]

    def test_container_that_is_not_running(self) -> None:
        recorder = Recorder()
        stopped = HookContext("j", "c", False)

        failures = run("pre", "a\n[in=backup] b", recorder, ctx=stopped)

        assert recorder.calls == []
        assert "container c isn't running" in failures[0]

    def test_backup_hooks_work_without_a_container(self) -> None:
        recorder = Recorder()

        assert run("final", "[in=backup] x", recorder, "success", HookContext("j", None, False)) == []

    def test_timeout_and_spawn_errors_are_failures(self) -> None:
        def container(
            c: str, argv: Sequence[str], *, user: str | None, env: Mapping[str, str], timeout: timedelta
        ) -> CommandResult:
            del c, argv, user, env, timeout
            return CommandResult(None, timed_out=True)

        failures = run_phase(
            "post",
            parse_hooks("post", "[timeout=2s] slow"),
            CTX,
            "success",
            in_container=container,
            in_backup=Recorder().backup,
            base_env={},
        ).failures

        assert "timed out after 2s" in failures[0]
