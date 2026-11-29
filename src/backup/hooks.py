"""Hooks: the commands of the `pre`, `post` and `final` phases of a run.

One command per line, `#` comments a line out, and an optional `[key=value,...]` block in front of a command sets its
options. A line only has options when it starts with `[` directly followed by a known option name, so shell tests like
`[ -f /x ] && ...` still work.
"""

import logging
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

from backup.commands import CommandResult, ContainerExec, truncate
from backup.config.types import parse_duration
from backup.errors import ConfigError

log = logging.getLogger("backup")

Phase = Literal["pre", "post", "final"]
PHASES: tuple[Phase, ...] = ("pre", "post", "final")
Result = Literal["success", "warning", "failure"]
RESULTS: tuple[Result, ...] = ("success", "warning", "failure")

OPTIONS = ("when", "on-error", "in", "user", "timeout", "shell")
DEFAULT_TIMEOUT = timedelta(minutes=5)
_OPTION_BLOCK = re.compile(r"\[\s*(?:" + "|".join(OPTIONS) + r")\s*=[^\]]*\]")


@dataclass(frozen=True)
class Hook:
    command: str
    line: int
    # post and final only: the results it runs for
    when: frozenset[Result] = frozenset(RESULTS)
    # pre only
    abort_on_error: bool = True
    in_container: bool = True
    user: str | None = None
    timeout: timedelta = DEFAULT_TIMEOUT
    shell: bool = True

    def argv(self) -> list[str]:
        """The command as it is run: through `sh -c`, or split shell-style for images that have no shell."""
        return ["sh", "-c", self.command] if self.shell else shlex.split(self.command)

    def matches(self, result: Result) -> bool:
        return result in self.when


def _parse_when(value: str) -> frozenset[Result]:
    if value == "always":
        return frozenset(RESULTS)
    parts = [part.strip() for part in value.split("+")]
    unknown = [part for part in parts if part not in RESULTS]
    if unknown or not parts:
        raise ValueError(f"when={value!r}: use success, warning, failure (combined with +) or always")
    return frozenset(part for part in RESULTS if part in parts)


def _parse_options(block: str, phase: Phase) -> dict[str, object]:
    options: dict[str, object] = {}
    seen: set[str] = set()
    for item in block[1:-1].split(","):
        key, sep, value = (part.strip() for part in item.partition("="))
        if not sep or not value:
            raise ValueError(f"invalid option {item.strip()!r}, expected key=value")
        if key not in OPTIONS:
            raise ValueError(f"unknown option {key!r}, expected one of {', '.join(OPTIONS)}")
        if key in seen:
            raise ValueError(f"option {key} is set twice")
        seen.add(key)
        if key == "when":
            if phase == "pre":
                raise ValueError("when only exists for post and final, a pre hook runs before there is a result")
            options["when"] = _parse_when(value)
        elif key == "on-error":
            if phase != "pre":
                raise ValueError("on-error only exists for pre hooks")
            if value not in ("abort", "continue"):
                raise ValueError(f"on-error={value!r}: use abort or continue")
            options["abort_on_error"] = value == "abort"
        elif key == "in":
            if value not in ("container", "backup"):
                raise ValueError(f"in={value!r}: use container or backup")
            options["in_container"] = value == "container"
        elif key == "user":
            options["user"] = value
        elif key == "timeout":
            options["timeout"] = parse_duration(value)
        elif key == "shell":
            if value not in ("true", "false"):
                raise ValueError(f"shell={value!r}: use true or false")
            options["shell"] = value == "true"
    return options


def parse_hooks(phase: Phase, text: str) -> list[Hook]:
    """Raises a ConfigError that names the line."""
    hooks: list[Hook] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        options: dict[str, object] = {}
        if match := _OPTION_BLOCK.match(line):
            try:
                options = _parse_options(match.group(), phase)
            except ValueError as error:
                raise ConfigError(f"line {number}: {error}") from None
            line = line[match.end() :].strip()
        if not line:
            raise ConfigError(f"line {number}: the options have no command")
        hook = Hook(command=line, line=number, **options)  # pyright: ignore[reportArgumentType]
        if not hook.shell:
            try:
                if not hook.argv():
                    raise ValueError
            except ValueError:
                raise ConfigError(f"line {number}: can't split {line!r} into a command") from None
        hooks.append(hook)
    return hooks


@dataclass(frozen=True)
class HookContext:
    job: str
    container: str | None
    container_running: bool
    # Added to the environment of every hook, see `hook_env`
    snapshot_id: str | None = None
    error: str | None = None


@dataclass
class PhaseOutcome:
    # Failures of commands that count (a pre command that aborts, any post or final command)
    failures: list[str] = field(default_factory=lambda: [])
    aborted: bool = False


def hook_env(ctx: HookContext, phase: Phase, result: Result | None) -> dict[str, str]:
    env = {"BACKUP_JOB": ctx.job, "BACKUP_PHASE": phase}
    if result is not None:
        env["BACKUP_RESULT"] = result
    if ctx.snapshot_id:
        env["BACKUP_SNAPSHOT_ID"] = ctx.snapshot_id
    if ctx.error:
        env["BACKUP_ERROR"] = ctx.error
    return env


def run_hook(
    hook: Hook,
    ctx: HookContext,
    phase: Phase,
    result: Result | None,
    *,
    in_container: ContainerExec,
    in_backup: Callable[[Sequence[str], Mapping[str, str], timedelta, str | None], CommandResult],
    base_env: Mapping[str, str],
) -> CommandResult:
    env = hook_env(ctx, phase, result)
    try:
        argv = hook.argv()
    except ValueError as error:
        return CommandResult(None, error=str(error))
    if hook.in_container:
        if ctx.container is None:
            return CommandResult(None, error="there is no container to run it in")
        if not ctx.container_running:
            return CommandResult(None, error=f"container {ctx.container} isn't running")
        return in_container(ctx.container, argv, user=hook.user, env=env, timeout=hook.timeout)
    return in_backup(argv, {**base_env, **env}, hook.timeout, hook.user)


def run_phase(
    phase: Phase,
    hooks: Sequence[Hook],
    ctx: HookContext,
    result: Result | None,
    *,
    in_container: ContainerExec,
    in_backup: Callable[[Sequence[str], Mapping[str, str], timedelta, str | None], CommandResult],
    base_env: Mapping[str, str],
) -> PhaseOutcome:
    """Run the hooks of a phase in order. In `pre`, the first failing command with on-error=abort stops the phase. In
    `post` and `final`, every command runs, whatever the others did."""
    outcome = PhaseOutcome()
    for hook in hooks:
        if phase != "pre" and result is not None and not hook.matches(result):
            log.info("[%s] %s hook skipped (when does not match %s): %s", ctx.job, phase, result, hook.command)
            continue
        log.info("[%s] %s: %s", ctx.job, phase, hook.command)
        outcome_result = run_hook(
            hook, ctx, phase, result, in_container=in_container, in_backup=in_backup, base_env=base_env
        )
        if outcome_result.output.strip():
            for output_line in truncate(outcome_result.output).strip().splitlines():
                log.info("[%s] %s | %s", ctx.job, phase, output_line)
        if outcome_result.ok:
            continue
        reason = f"{phase} command {hook.command!r} failed: {outcome_result.describe(hook.timeout)}"
        if phase == "pre" and not hook.abort_on_error:
            log.warning("[%s] %s (on-error=continue, going on)", ctx.job, reason)
            continue
        log.error("[%s] %s", ctx.job, reason)
        outcome.failures.append(reason)
        if phase == "pre":
            outcome.aborted = True
            break
    return outcome
