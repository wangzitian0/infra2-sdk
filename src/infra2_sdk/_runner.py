"""Run the checks of one stage cell in a repository: the default pipeline of an App.

``python -m infra2_sdk.delivery run <cell>`` selects the checks of the cell and its budget, and
this module runs them (#324 Slice 9). infra2 selects the checks of a cell after a deploy and
calls the same ``run_checks`` (#418).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from infra2_sdk._core import (
    PLACEHOLDER_RE,
    _extract_url_secrets,
    is_secret_env_name,
    redact_value,
)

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
STALL_SECONDS = 90.0
TIMEOUT_EXIT = 124
NOT_FOUND_EXIT = 127
_TAIL = 2000
# The pattern rules of the redaction read this many characters at the end of an output. Their
# time grows with the square of one unbroken token: 10 kB took 0.5 s, 40 kB took 8 s (#418).
_PATTERN_WINDOW = 8000
_MIN_SECRET = 4  # a shorter value (a flag, a digit) is not redacted
_REDACTED = "[REDACTED]"
# The end of an output whose last characters hold no line break, which no cut can keep whole.
_CUT = f"[cut: no line break in the last {_PATTERN_WINDOW} characters]"
# A short line before the window is read too: a key on it may name the value below.
_LINE_BEFORE = 2000
# The rest of a value next to a rule's mark is searched for values up to this length.
_FRAGMENT_LIMIT = 512
_BUDGET_SLACK = 0.05


@dataclass(frozen=True)
class Step:
    """One check of the cell: its id, its argv and its own time limit."""

    id: str
    argv: tuple[str, ...]
    timeout_seconds: int
    report_only: bool = False


@dataclass(frozen=True)
class StepResult:
    """The result of one step: a check, or the ``bootstrap`` of the cell.

    ``timeout_kind`` is ``"overall"`` or ``"stall"`` when the runner stopped the process, and
    ``""`` otherwise: a process that exits 124 by itself is not a timeout. ``ran`` is false
    for a check that the runner did not try to start, after a stop; its exit code -1 is also
    that of a process that a signal ended. A program that cannot start ran, with exit 127.
    """

    id: str
    passed: bool
    exit_code: int
    seconds: float
    detail: str = ""
    stdout_tail: str = ""
    stderr_tail: str = ""
    timeout_kind: str = ""
    ran: bool = True
    report_only: bool = False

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


#: (value, mark) of each secret value: ``[REDACTED:<NAME>]`` for a variable of ``env``.
Marks = Sequence[tuple[str, str]]


def _merge(found: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Spans merged where they overlap or touch: one mark each, ``[REDACTED]`` for two marks."""
    merged: list[tuple[int, int, str]] = []
    for start, end, mark in sorted(found):
        if merged and start <= merged[-1][1]:
            first, last, kept = merged[-1]
            merged[-1] = (first, max(last, end), kept if kept == mark else _REDACTED)
        else:
            merged.append((start, end, mark))
    return merged


def _spans(text: str, marks: Marks) -> list[tuple[int, int, str]]:
    """Where the values are in ``text``, merged where they overlap or touch: one mark each."""
    found: list[tuple[int, int, str]] = []
    for value, mark in marks:
        at = text.find(value)
        while at != -1:
            found.append((at, at + len(value), mark))
            at = text.find(value, at + 1)
    return _merge(found)


def _fragments(
    text: str, rule_marks: Sequence[tuple[int, int]], marks: Marks
) -> list[tuple[int, int, str]]:
    """The rest of a value next to a mark that a pattern rule wrote in its place.

    A rule's match can end inside a value (``password=Xy7;kP2`` stops at ``;``, a token at
    ``!``); the part of the value right after the mark, or right before it, goes too. Values
    longer than ``_FRAGMENT_LIMIT`` are skipped: the search grows with the square of a value.
    """
    found: list[tuple[int, int, str]] = []
    for start, end in rule_marks:
        for value, mark in marks:
            if len(value) > _FRAGMENT_LIMIT:
                continue
            for k in range(1, len(value) - 1):
                if text.startswith(value[k:], end):
                    found.append((end, end + len(value) - k, mark))
                    break
            for k in range(len(value) - 1, 1, -1):
                if text.endswith(value[:k], 0, start):
                    found.append((start - k, start, mark))
                    break
    return found


def _forms(marks: Marks) -> list[tuple[str, str]]:
    """Each value with its mark, and the parts of it that the pattern rules leave.

    A rule can change a part of a value (the password of a URL value) and keep the rest
    (its host and path); the rest then goes as the whole mark too. The password of a URL value
    printed alone goes as well.
    """
    forms: list[tuple[str, str]] = []
    for value, mark in marks:
        forms.append((value, mark))
        ruled = redact_value(value)
        pieces = {value[i : i + _MIN_SECRET] for i in range(len(value) - _MIN_SECRET + 1)}
        if ruled != value and any(piece in ruled for piece in pieces):
            forms.append((ruled, mark))
        forms += [(part, mark) for part in _extract_url_secrets(value) if len(part) >= _MIN_SECRET]
        # ``redact_url`` writes the query of a URL again, so a value in a query is encoded.
        query = redact_value(f"https://redaction.invalid/?q={value}").partition("?q=")[2]
        if query and query != value and len(query) >= _MIN_SECRET:
            forms.append((query, mark))
    return forms


def _hide(text: str, marks: Marks) -> str:
    """Each value, each form of it and each rest of it next to a rule's mark, as its mark;
    values that overlap or touch, one mark. A value inside a mark (a value ``REDACTED``) is
    left there."""
    rule_marks = [(m.start(), m.end()) for m in PLACEHOLDER_RE.finditer(text)]
    found = [
        span
        for span in _spans(text, _forms(marks))
        if not any(a <= span[0] and span[1] <= b for a, b in rule_marks)
    ]
    parts: list[str] = []
    last = 0
    for start, end, mark in _merge(found + _fragments(text, rule_marks, marks)):
        parts += [text[last:start], mark]
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _window_start(text: str, size: int, values: Sequence[str]) -> int | None:
    """Where the last ``size`` characters begin, at the start of a line; ``None`` when they
    hold no line break.

    The line before is kept when it is short, so that a rule sees a key on the line before its
    value (``password:`` then the value). A start inside a value moves past the line of that
    value's end, so that no value is cut in two.
    """
    if len(text) <= size:
        return 0
    # The line break that ends the output does not start a line.
    newline = text.find("\n", len(text) - size, len(text) - 1)
    if newline < 0:
        return None
    start = newline + 1
    before = text.rfind("\n", 0, newline) + 1
    if newline - before <= _LINE_BEFORE:
        start = before
    for value_start, value_end, _ in _spans(text, [(v, "") for v in values]):
        if value_start < start < value_end:
            after = text.find("\n", value_end)
            start = after + 1 if after >= 0 else len(text)
    return start


def _first(text: str, size: int, values: Sequence[str]) -> str:
    """At most ``size`` characters at the start, to the end of a line; a cut inside a value
    moves before the line where that value starts, so that no value is cut in two."""
    if len(text) <= size:
        return text
    end = text.rfind("\n", 0, size)
    spans = _spans(text, [(v, "") for v in values])
    moved = True
    while moved and end > 0:
        moved = False
        for value_start, value_end, _ in spans:
            if value_start < end < value_end:
                end, moved = text.rfind("\n", 0, value_start), True
    return text[:end] if end > 0 else ""


def _clean_end(text: str, marks: Marks) -> str:
    """The redacted end of an output, from at most ``_PATTERN_WINDOW`` characters.

    The pattern rules read the raw text of the window, so each rule sees its context; then
    each value and the parts of it that a rule left go as their marks.
    """
    start = _window_start(text, _PATTERN_WINDOW, [value for value, _ in marks])
    if start is None:
        return _CUT
    window = text[start:]
    return _hide(redact_value(window), marks) if window else ""


def _tail(text: str, marks: Marks) -> str:
    """The last ``_TAIL`` characters of the redacted end of an output."""
    return _clean_end(text, marks)[-_TAIL:]


def _described(
    describe: Callable[[str, str], str] | None,
    err: str,
    out: str,
    marks: Marks,
    fallback: str,
) -> str:
    """The redacted detail that the caller gives for a failed process, else ``fallback``.

    ``describe`` reads the redacted end of each output (``_clean_end``), so no cut or change of
    a line that it makes can show a part of a value or of what a pattern rule hides. Its answer
    is redacted again, since it may hold text that no output held.
    """
    if describe is None:
        return fallback
    try:
        answer = str(describe(_clean_end(err, marks), _clean_end(out, marks)) or "")
    except Exception as exc:  # noqa: BLE001 - the rows of the run go on
        return f"{fallback}; describe raised {type(exc).__name__}"
    head = _first(answer, _PATTERN_WINDOW, [value for value, _ in marks])
    return (_hide(_rules_around_marks(head, marks), marks) if head else "") or fallback


def _rules_around_marks(text: str, marks: Marks) -> str:
    """The pattern rules on text that already holds marks, with no rule reading into a mark:
    ``password=[REDACTED]`` would become ``password=[REDACTED]]``."""
    seen = sorted({mark for _, mark in marks} | {_REDACTED}, key=len, reverse=True)
    nonce = os.urandom(6).hex()
    for index, mark in enumerate(seen):
        text = text.replace(mark, f"MARK{nonce}N{index}X")
    text = redact_value(text)
    for index, mark in enumerate(seen):
        text = text.replace(f"MARK{nonce}N{index}X", mark)
    return text


def _bootstrap_argvs(bootstrap: Sequence[str | Sequence[str]]) -> list[tuple[str, ...]]:
    """A shell line runs in ``sh -lc``; an argv runs as it is. An entry runs once."""
    argvs: list[tuple[str, ...]] = []
    for entry in bootstrap:
        if isinstance(entry, str):
            argv = ("sh", "-lc", entry.strip()) if entry.strip() else ()
        else:
            argv = tuple(str(part) for part in entry)
        if argv:
            argvs.append(argv)
    return list(dict.fromkeys(argvs))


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
    return len(value) >= _MIN_SECRET and is_secret_env_name(name)


def run_checks(
    steps: Sequence[Step],
    *,
    bootstrap: Sequence[str | Sequence[str]],
    bootstrap_cap_seconds: float,
    budget_seconds: int,
    stop_on_fail: bool,
    env: Mapping[str, str],
    cwd: Path,
    stall_seconds: float = STALL_SECONDS,
    secrets: Sequence[str] = (),
    describe: Callable[[str, str], str] | None = None,
    on_result: Callable[[StepResult], None] | None = None,
) -> list[StepResult]:
    """Run the bootstrap entries, then each check, in order, inside the budget of the cell.

    A bootstrap entry is a shell line or an argv. The entries share ``bootstrap_cap_seconds``;
    the budget starts after them. When an entry ran, the first row is ``bootstrap`` with the
    seconds of all entries, and a failed entry ends the run with that one row. Each check gets
    ``min(its timeout, the rest of the budget)``. With ``stop_on_fail``, the first failure ends
    the run, and each check after it has a row with ``ran`` false. A step with ``report_only``
    runs after every other step, and its failure never stops the run; its row says so, and the
    caller leaves it out of the verdict. A process that prints
    nothing for ``stall_seconds`` is stopped; 0 or less turns that off.

    The value of each variable of ``env`` with a secret name (the last word is ``PASSWORD``,
    ``TOKEN``, ``KEY``, ...: ``is_secret_env_name``), and each value of ``secrets``, is
    redacted from each detail and tail, as the whole value and without the space around it:
    ``[REDACTED:<NAME>]`` for a variable, ``[REDACTED]`` for a value of
    ``secrets`` or for values that overlap. ``describe(stderr, stdout)`` gives the detail of a
    process that exits with a non-zero code, or that could not start. It gets the redacted end
    of each output (at most 8,000 characters, from the start of a line), and the runner
    redacts what it returns. Without it, or when it
    returns nothing, the detail is ``exited with code N``; when it raises, the run goes on with
    that detail and the name of the error. A process that the runner stopped does not ask
    ``describe``.

    ``on_result`` gets each row when the runner has it, in order. A caller that is interrupted
    in a check then holds the rows of the steps before it.
    """
    if isinstance(bootstrap, str) or isinstance(secrets, str):
        # One string is a sequence of its characters: it would run ``sh -lc e`` or hide nothing.
        raise TypeError("bootstrap and secrets take a sequence of entries, not one string")
    named: dict[str, str] = {}
    for name in sorted(env):
        if _is_secret(name, value := env[name].strip()):
            named.setdefault(value, f"[REDACTED:{name}]")
    for value in (item.strip() for item in secrets):
        if len(value) >= _MIN_SECRET:
            named.setdefault(value, _REDACTED)
    marks = sorted(named.items())
    groups: list[int] = []
    results: list[StepResult] = []

    def keep(row: StepResult) -> None:
        results.append(row)
        if on_result is not None:
            on_result(row)

    try:
        _run_all(
            sorted(steps, key=lambda step: step.report_only),
            _bootstrap_argvs(bootstrap),
            bootstrap_cap_seconds,
            budget_seconds,
            stop_on_fail,
            env,
            cwd,
            marks,
            groups,
            stall_seconds,
            describe,
            keep,
        )
    finally:
        for pgid in groups:  # the helpers of the bootstrap end with the run
            _kill_group(pgid)
    return results


def _run_all(
    steps: Sequence[Step],
    bootstrap: Sequence[tuple[str, ...]],
    bootstrap_cap_seconds: float,
    budget_seconds: int,
    stop_on_fail: bool,
    env: Mapping[str, str],
    cwd: Path,
    marks: Marks,
    groups: list[int],
    stall_seconds: float,
    describe: Callable[[str, str], str] | None,
    keep: Callable[[StepResult], None],
) -> None:
    boot_start = time.monotonic()
    boot_end = boot_start + bootstrap_cap_seconds
    for argv in bootstrap:
        try:
            code, out, err, kind = run_step(
                argv,
                timeout=max(boot_end - time.monotonic(), 0.001),
                env=env,
                cwd=cwd,
                stall_seconds=stall_seconds,
                keep_group=groups,
            )
        except OSError as exc:
            code, out, err, kind = NOT_FOUND_EXIT, "", str(exc), ""
        if code != 0:
            if kind == "stall":
                detail = f"bootstrap stalled with no output for {stall_seconds:g} s"
            elif kind:
                detail = f"bootstrap timed out after {bootstrap_cap_seconds:g} s (bootstrap cap)"
            else:
                detail = _described(describe, err, out, marks, f"bootstrap exited with code {code}")
            seconds = time.monotonic() - boot_start
            keep(
                StepResult(
                    "bootstrap",
                    False,
                    code,
                    seconds,
                    detail,
                    _tail(out, marks),
                    _tail(err, marks),
                    kind,
                )
            )
            return
    if bootstrap:
        keep(StepResult("bootstrap", True, 0, time.monotonic() - boot_start))
    end = time.monotonic() + budget_seconds
    for index, step in enumerate(steps):
        t0 = time.monotonic()
        rest = max(end - t0, 0.001)
        # The budget is the sum of the timeouts, so the rest for a check is its own timeout less
        # the microseconds that the run took: only a real shortfall makes the budget the limit.
        by_budget = rest < step.timeout_seconds - _BUDGET_SLACK
        limit = rest if by_budget else float(step.timeout_seconds)
        try:
            code, out, err, kind = run_step(
                step.argv, timeout=limit, env=env, cwd=cwd, stall_seconds=stall_seconds
            )
        except OSError as exc:
            code, out, err, kind = NOT_FOUND_EXIT, "", str(exc), ""
        seconds = time.monotonic() - t0
        if kind == "stall":
            detail = f"stalled with no output for {stall_seconds:g} s"
        elif kind:
            detail = (
                f"timed out after {limit:.1f} s (end of the cell budget)"
                if by_budget
                else f"timed out after {step.timeout_seconds} s (check timeout)"
            )
        elif code == 0:
            detail = ""
        else:
            detail = _described(describe, err, out, marks, f"exited with code {code}")
        keep(
            StepResult(
                step.id,
                code == 0,
                code,
                seconds,
                detail,
                _tail(out, marks),
                _tail(err, marks),
                kind,
                report_only=step.report_only,
            )
        )
        stops = stop_on_fail and not step.report_only
        if code != 0 and (stops or time.monotonic() >= end):
            why = "an earlier check failed" if stops else "the cell budget ended"
            for later in steps[index + 1 :]:
                keep(
                    StepResult(
                        later.id,
                        False,
                        -1,
                        0.0,
                        f"not run: {why}",
                        ran=False,
                        report_only=later.report_only,
                    )
                )
            break
