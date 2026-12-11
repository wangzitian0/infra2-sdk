"""Run the checks of one stage cell in a repository: the default pipeline of an App.

``python -m infra2_sdk.delivery run <cell>`` selects the checks of the cell and its budget, and
this module runs them (#324 Slice 9). The SDK had a runner until 4.14.4 (``run-cell``, removed
with no caller); infra2 keeps its own copy for the stages after a deploy. The Canary Todo calls
this one.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from infra2_sdk._core import redact_value

# The process gets only these ambient variables, plus the variables that the manifest names.
PASSTHROUGH_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TERM",
        "TMPDIR",
        "USER",
        "VIRTUAL_ENV",
        "UV_CACHE_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
    }
)
# A word of a variable name that marks a secret: DB_PASSWORD, LLM_API_KEY, not LLM_MAX_TOKENS.
_SECRET_WORDS = frozenset(
    {"KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "PWD", "CREDENTIAL", "CREDENTIALS"}
)
STALL_SECONDS = 90.0
TIMEOUT_EXIT = 124
NOT_FOUND_EXIT = 127
_TAIL = 2000
_MIN_SECRET = 4  # a shorter value (a flag, a digit) is not redacted
_BUDGET_SLACK = 0.05


@dataclass(frozen=True)
class Step:
    """One check of the cell: its id, its argv and its own time limit."""

    id: str
    argv: tuple[str, ...]
    timeout_seconds: int


@dataclass(frozen=True)
class StepResult:
    id: str
    passed: bool
    exit_code: int
    seconds: float
    detail: str = ""
    stdout_tail: str = ""
    stderr_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "seconds": round(self.seconds, 3)}


def hook_env(
    ambient: Mapping[str, str],
    *,
    required: Sequence[str],
    optional: Sequence[str],
    extra: Mapping[str, str],
) -> dict[str, str]:
    """The environment of each check. A missing required variable raises ``ValueError``."""
    if missing := [name for name in required if not ambient.get(name, "").strip()]:
        raise ValueError(f"missing required hook env: {', '.join(missing)}")
    env = {k: v for k, v in ambient.items() if k in PASSTHROUGH_ENV and v}
    venv_bin = str(Path(os.path.abspath(sys.executable)).parent)
    if existing_path := env.get("PATH", ""):
        parts = [p for p in existing_path.split(os.pathsep) if p and p != venv_bin]
        env["PATH"] = os.pathsep.join([venv_bin, *parts])
    else:
        env["PATH"] = venv_bin
    env["PYTHONPATH"] = "."
    env.update({name: ambient[name] for name in required})
    env.update({name: ambient[name] for name in optional if ambient.get(name, "").strip()})
    env.update(extra)
    return env


def _tail(text: str, secrets: Sequence[str]) -> str:
    """Redact the whole text, then keep its end: a secret is never cut in two."""
    return redact_value(text, extra_secrets=secrets)[-_TAIL:] if text else ""


def run_step(
    argv: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str],
    cwd: Path,
    stall_seconds: float = STALL_SECONDS,
    keep_group: list[int] | None = None,
) -> tuple[int, str, str, str]:
    """Run ``argv``; return ``(exit_code, stdout, stderr, timeout_kind)``.

    ``timeout_kind`` is ``""``, ``"overall"`` or ``"stall"`` (no output for ``stall_seconds``).
    A timeout kills the process group of the check, so no child keeps running. After a normal
    exit the group goes too, unless ``keep_group`` collects its id for a later kill (a
    bootstrap may start a helper that the checks use).
    """
    start = time.monotonic()
    proc = subprocess.Popen(
        list(argv),
        env=dict(env),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    chunks: dict[str, list[bytes]] = {"out": [], "err": []}
    last = [start]
    lock = threading.Lock()

    def drain(stream: Any, key: str) -> None:
        read = getattr(stream, "read1", stream.read)
        try:
            while chunk := read(4096):
                chunks[key].append(chunk)
                with lock:
                    last[0] = time.monotonic()
        except OSError:
            pass
        finally:
            stream.close()

    readers = [
        threading.Thread(target=drain, args=(proc.stdout, "out"), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, "err"), daemon=True),
    ]
    for reader in readers:
        reader.start()
    kind = ""
    try:
        while True:
            now = time.monotonic()
            if now - start >= timeout:
                kind = "overall"
                break
            with lock:
                idle = now - last[0]
            if stall_seconds > 0 and idle >= stall_seconds:
                kind = "stall"
                break
            try:
                proc.wait(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        # The whole group goes, also after a normal exit: a check leaves no process behind.
        if keep_group is not None and not kind and proc.poll() is not None:
            # Keep the id only while the group has a process: an empty id can go to another.
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, 0)
                keep_group.append(proc.pid)
        else:
            _kill_group(proc.pid)
            if proc.poll() is None:
                proc.kill()
        proc.wait()
    for reader in readers:
        reader.join(timeout=2.0)
    code = TIMEOUT_EXIT if kind else int(proc.returncode or 0)
    return (
        code,
        b"".join(chunks["out"]).decode("utf-8", "replace"),
        b"".join(chunks["err"]).decode("utf-8", "replace"),
        kind,
    )


def _kill_group(pgid: int) -> None:
    with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGKILL)


def _is_secret(name: str, value: str) -> bool:
    return len(value) >= _MIN_SECRET and bool(_SECRET_WORDS & set(name.upper().split("_")))


def run_checks(
    steps: Sequence[Step],
    *,
    bootstrap: Sequence[str],
    bootstrap_cap_seconds: float,
    budget_seconds: int,
    stop_on_fail: bool,
    env: Mapping[str, str],
    cwd: Path,
) -> list[StepResult]:
    """Run the bootstrap commands, then each check, in order, inside the budget of the cell.

    The bootstrap commands share ``bootstrap_cap_seconds``; the budget starts after them. Each
    check gets ``min(its timeout, the rest of the budget)``. With ``stop_on_fail``, the first
    failure ends the run.
    """
    secrets = [v for k, v in env.items() if _is_secret(k, v)]
    groups: list[int] = []
    try:
        return _run_all(
            steps,
            bootstrap,
            bootstrap_cap_seconds,
            budget_seconds,
            stop_on_fail,
            env,
            cwd,
            secrets,
            groups,
        )
    finally:
        for pgid in groups:  # the helpers of the bootstrap end with the run
            _kill_group(pgid)


def _run_all(
    steps: Sequence[Step],
    bootstrap: Sequence[str],
    bootstrap_cap_seconds: float,
    budget_seconds: int,
    stop_on_fail: bool,
    env: Mapping[str, str],
    cwd: Path,
    secrets: Sequence[str],
    groups: list[int],
) -> list[StepResult]:
    results: list[StepResult] = []
    boot_end = time.monotonic() + bootstrap_cap_seconds
    for command in dict.fromkeys(c.strip() for c in bootstrap if c.strip()):
        t0 = time.monotonic()
        try:
            code, out, err, kind = run_step(
                ["sh", "-lc", command],
                timeout=max(boot_end - t0, 0.001),
                env=env,
                cwd=cwd,
                keep_group=groups,
            )
        except OSError as exc:
            code, out, err, kind = NOT_FOUND_EXIT, "", str(exc), ""
        if code != 0:
            detail = (
                f"bootstrap timed out ({kind}, cap {bootstrap_cap_seconds:g} s)"
                if kind
                else f"bootstrap exited with code {code}"
            )
            seconds = time.monotonic() - t0
            tails = (_tail(out, secrets), _tail(err, secrets))
            return [*results, StepResult("bootstrap", False, code, seconds, detail, *tails)]
    end = time.monotonic() + budget_seconds
    for step in steps:
        t0 = time.monotonic()
        rest = max(end - t0, 0.001)
        # The budget is the sum of the timeouts, so the rest for a check is its own timeout less
        # the microseconds that the run took: only a real shortfall makes the budget the limit.
        by_budget = rest < step.timeout_seconds - _BUDGET_SLACK
        limit = rest if by_budget else float(step.timeout_seconds)
        try:
            code, out, err, kind = run_step(step.argv, timeout=limit, env=env, cwd=cwd)
        except OSError as exc:
            code, out, err, kind = NOT_FOUND_EXIT, "", str(exc), ""
        seconds = time.monotonic() - t0
        if kind == "stall":
            detail = f"stalled with no output for {STALL_SECONDS:g} s"
        elif kind:
            detail = (
                f"timed out after {limit:.1f} s (end of the cell budget)"
                if by_budget
                else f"timed out after {step.timeout_seconds} s (check timeout)"
            )
        else:
            detail = "" if code == 0 else f"exited with code {code}"
        results.append(
            StepResult(
                step.id,
                code == 0,
                code,
                seconds,
                detail,
                _tail(out, secrets),
                _tail(err, secrets),
            )
        )
        if code != 0 and (stop_on_fail or time.monotonic() >= end):
            why = "an earlier check failed" if stop_on_fail else "the cell budget ended"
            results += [
                StepResult(rest.id, False, -1, 0.0, f"not run: {why}")
                for rest in steps[steps.index(step) + 1 :]
            ]
            break
    return results
