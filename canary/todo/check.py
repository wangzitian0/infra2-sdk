"""Check one running Canary Todo the same way in every environment. Standard library only.

    python check.py <base_url> [--read-only | --summary] [--no-presigned-fetch]

It reads the 17 components from `components.py`, runs `journey.py`, checks `/api/health` for
missing variables, runs every read-back, and ends with one line per component:

    PASS         found and verified
    FAIL         missing variable, failed step, or missing/wrong read-back
    CANNOT TELL  a read that could not be taken (no reader, unreadable store, or real IdP)
    NOT CHECKED  skipped by the chosen mode (--read-only, without --summary) or deployed tier

Exit 0 pass, 1 fail, 3 cannot tell. NOT CHECKED does not change the exit code.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import journey
    from components import COMPONENTS, Component
    from operations import EVERY_OPERATION, OPERATION_METRIC, REMINDER_DELIVERED
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import journey
    from components import COMPONENTS, Component
    from operations import EVERY_OPERATION, OPERATION_METRIC, REMINDER_DELIVERED

PASS, FAIL, CANNOT_TELL, NOT_CHECKED = "PASS", "FAIL", "CANNOT TELL", "NOT CHECKED"
ANY_LINE, ANY_SPAN, REMINDER_MAIL = "a line of the run", "a span of the run", "the reminder"
VERIFY_MAIL, RESET_MAIL = "verify-email", "reset-password"
REMINDER_SPAN = "canary.reminder.deliver"
REMINDER_SUFFIX = "-reminder"
BROWSER_EVENT = "canary_browser_check"
BROWSER_SPAN = "browser.page_load"
STANDIN_WAIT = (30, 1.0)
SIGNOZ_WAIT = (30, 5.0)
SIGNOZ_ROWS = 1000
TIMEOUT_SECONDS = 20.0
SCHEDULED_WAIT_SECONDS = 65.0
SCHEDULED_DEPLOYMENT_SUFFIX = "-sched-reminder-sweep"
_DEPLOYED_TIER_VALUES = frozenset({"preview", "staging", "prod", "production"})
_BRANCH_SLOT_RE = re.compile(r"\Abranch[-_](?:[a-z0-9][a-z0-9._-]*)\Z")


def _deployed_tier(environ: Mapping[str, str]) -> str:
    raw = (environ.get("ENVIRONMENT") or "").strip()
    if not raw:
        return ""
    cleaned = raw.lower()
    normalized = cleaned.replace("-", "_")
    if normalized in _DEPLOYED_TIER_VALUES or _BRANCH_SLOT_RE.match(cleaned) is not None:
        return raw
    return ""


def _tier_excluded_components(environ: Mapping[str, str]) -> frozenset[str]:
    if not _deployed_tier(environ):
        return frozenset()
    excluded = {"record and replay"}
    if not environ.get("TESTKIT_MAIL_URL", "").strip():
        excluded |= {"account mails", "notification"}
    if not (
        environ.get("TESTKIT_OAUTH_URL", "").strip() or environ.get("OAUTH_ENDPOINT", "").strip()
    ):
        excluded.add("social sign-in")
    if not environ.get("TESTKIT_OPENPANEL_URL", "").strip():
        excluded |= {"product event", "browser trace and event"}
    return frozenset(excluded)


Reader = Callable[[], set[str]]


class _Unread(Exception):
    """A read that could not be taken. The message holds no secret; ``found`` is what it saw."""

    def __init__(self, why: str, found: set[str] | None = None) -> None:
        super().__init__(why)
        self.found = found or set()


class _Wrong(Exception):
    """What was read is itself a failure; ``found`` is what it holds all the same."""

    def __init__(self, why: str, found: set[str]) -> None:
        super().__init__(why)
        self.found = found


class _Report:
    """The lines of one check, per-item verdicts, and its exit code."""

    def __init__(self) -> None:
        self.verdicts: set[str] = set()
        self.read_back_results: dict[str, tuple[str, str]] = {}

    def say(self, verdict: str, subject: str, detail: str = "") -> None:
        self.verdicts.add(verdict)
        ending = f": {' '.join(detail.split())}" if detail else ""
        print(f"{verdict} {subject}{ending}", flush=True)

    def record_read_back(self, name: str, verdict: str, detail: str = "") -> None:
        cur = self.read_back_results.get(name)
        rank = {PASS: 0, NOT_CHECKED: 0, CANNOT_TELL: 1, FAIL: 2}
        if cur is None or rank[verdict] > rank[cur[0]]:
            self.read_back_results[name] = (verdict, detail)
        elif cur[0] == verdict and detail and detail not in cur[1]:
            self.read_back_results[name] = (verdict, f"{cur[1]}; {detail}" if cur[1] else detail)

    def code(self) -> int:
        return 1 if FAIL in self.verdicts else 3 if CANNOT_TELL in self.verdicts else 0


def _fetch(url: str, headers: Mapping[str, str] | None = None, body: object = None) -> bytes:
    """One read. No redirect is followed: a key goes to the host that was named only."""
    try:
        request = urllib.request.Request(
            url,
            data=None if body is None else json.dumps(body).encode(),
            headers={"User-Agent": "canary-todo-check/1.0", **(headers or {})},
        )
        with journey._OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        error.close()
        raise _Unread(f"HTTP {error.code}") from None
    # http.client names a header value that it refuses in its message, and these hold secrets.
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise _Unread(type(error).__name__) from None


def _post_with_headers(
    url: str,
    headers: Mapping[str, str],
    body: object,
    *,
    timeout: float = TIMEOUT_SECONDS,
) -> tuple[int, dict[str, str], bytes]:
    """POST JSON without following redirects; returns (status, lower-cased headers, body)."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "canary-todo-check/1.0",
            **headers,
        },
        method="POST",
    )
    try:
        with journey._OPENER.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as error:
        try:
            return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()
        finally:
            error.close()
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise _Unread(type(error).__name__) from None


def _action_of(line: str) -> str:
    """The action of a log line `todo operation <name> outcome=ok` (`operations.py`)."""
    words = line.split()
    ours = len(words) == 4 and words[:2] == ["todo", "operation"] and words[3] == "outcome=ok"
    return words[2] if ours else ""


def _events(url: str, trace_id: str) -> Reader:
    def read() -> set[str]:
        accepted = json.loads(_fetch(f"{url}/received"))["accepted"]
        return {
            event["body"]["payload"]["name"]
            for event in accepted
            if event["body"]["type"] == "track"
            and event["body"]["payload"].get("properties", {}).get("trace_id") == trace_id
        }

    return read


def _mail(url: str, todo_id: str) -> Reader:
    """The reminder mail of the todo of this run: an older mail of the stand-in does not count."""
    subject = re.compile(rf"Reminder: todo #{todo_id or '(?!)'}(?!\d)")

    def read() -> set[str]:
        received = json.loads(_fetch(f"{url}/received"))
        sent = any(subject.search(message["subject"]) for message in received["messages"])
        found = {REMINDER_MAIL} if sent else set()
        if refused := received["refused"]:
            why = f"the stand-in refused {len(refused)}: {refused[0].get('why')}"
            raise _Wrong(why, found)
        return found

    return read


def _account_mails(url: str, trace_id: str) -> Reader:
    """The verification and password-reset mails sent to this run's account."""

    def read() -> set[str]:
        received = json.loads(_fetch(f"{url}/received"))
        found: set[str] = set()
        for message in received["messages"]:
            recipients = " ".join(str(addr) for addr in (message.get("to") or []))
            if trace_id not in recipients:
                continue
            body = str(message.get("body") or "")
            if "/verify-email?token=" in body:
                found.add(VERIFY_MAIL)
            if "/reset-password?token=" in body:
                found.add(RESET_MAIL)
        if refused := received["refused"]:
            why = f"the stand-in refused {len(refused)}: {refused[0].get('why')}"
            raise _Wrong(why, found)
        return found

    return read


def _otlp(url: str, trace_id: str, since_ns: int) -> dict[str, Reader]:
    """The records that the collector of the stand-in wrote (`testkit serve otlp`, `/records`)."""

    def scopes(kind: str, inner: str) -> list[dict]:
        written = _fetch(f"{url}/records").decode("utf-8", "replace").splitlines()
        return [
            scope
            for line in written
            if line.startswith("{")
            for resource in json.loads(line).get(kind, [])
            for scope in resource[inner]
        ]

    def logs() -> set[str]:
        found = set()
        for scope in scopes("resourceLogs", "scopeLogs"):
            for entry in scope["logRecords"]:
                if entry.get("traceId") == trace_id:
                    found |= {ANY_LINE, _action_of(entry.get("body", {}).get("stringValue", ""))}
        return found

    def metrics() -> set[str]:
        found = set()
        for scope in scopes("resourceMetrics", "scopeMetrics"):
            for metric in scope["metrics"]:
                if metric["name"] != OPERATION_METRIC:
                    continue
                for point in metric["sum"]["dataPoints"]:
                    labels = {a["key"]: a["value"].get("stringValue") for a in point["attributes"]}
                    late = int(point["timeUnixNano"]) >= since_ns
                    if late and labels.get("outcome") == "ok":
                        found.add(labels["operation"])
        return found

    def spans() -> set[str]:
        names = {
            span["name"]
            for scope in scopes("resourceSpans", "scopeSpans")
            for span in scope["spans"]
            if span.get("traceId") == trace_id
        }
        return (names & {REMINDER_SPAN}) | ({ANY_SPAN} if names else set())

    return {"logs": logs, "metrics": metrics, "spans": spans}


def _signoz(
    url: str, headers: Mapping[str, str], service: str, trace_id: str, since_ms: int
) -> dict[str, Reader]:
    """The same three reads of the query API of SigNoz (`POST /api/v5/query_range`)."""
    app = f"service.name = '{service}'"
    worker = f"service.name = '{service}{REMINDER_SUFFIX}'"
    both, of_run = f"({app} OR {worker})", f"trace_id = '{trace_id}'"

    def query(signal: str, expression: str, since: int, **spec: Any) -> dict:
        wanted = {"name": "A", "signal": signal, "filter": {"expression": expression}, **spec}
        body = {
            "start": since,
            "end": int(time.time() * 1000) + 60_000,
            "requestType": "time_series" if signal == "metrics" else "raw",
            "compositeQuery": {"queries": [{"type": "builder_query", "spec": wanted}]},
        }
        sent = {**headers, "Content-Type": "application/json"}
        answer = json.loads(_fetch(f"{url}/api/v5/query_range", sent, body))
        return answer["data"]["data"]["results"][0]

    def rows(signal: str, expression: str, limit: int = 1) -> list[dict]:
        return query(signal, expression, since_ms - 60_000, limit=limit)["rows"] or []

    def logs() -> set[str]:
        found = {ANY_LINE} if rows("logs", f"{app} AND {of_run}") else set()
        named = f"{both} AND {of_run} AND body CONTAINS 'todo operation'"
        lines = rows("logs", named, SIGNOZ_ROWS)
        found |= {_action_of(str(line["data"]["body"])) for line in lines}
        if len(lines) >= SIGNOZ_ROWS:
            raise _Unread(f"more than {SIGNOZ_ROWS} lines match", found)
        return found

    def metrics() -> set[str]:
        counter = {"metricName": OPERATION_METRIC, "timeAggregation": "increase"}
        counter["spaceAggregation"] = "sum"
        result = query(
            "metrics",
            f"{both} AND outcome = 'ok'",
            since_ms,
            stepInterval=60,
            aggregations=[counter],
            groupBy=[{"name": "operation"}],
        )
        found = set()
        for aggregation in result["aggregations"] or []:
            for series in aggregation["series"] or []:
                if any(point["timestamp"] >= since_ms for point in series["values"]):
                    found |= {
                        label["value"]
                        for label in series["labels"]
                        if label["key"]["name"] == "operation"
                    }
        return found

    def spans() -> set[str]:
        found = {ANY_SPAN} if rows("traces", f"{app} AND {of_run}") else set()
        if rows("traces", f"{worker} AND {of_run} AND name = '{REMINDER_SPAN}'"):
            found.add(REMINDER_SPAN)
        return found

    return {"logs": logs, "metrics": metrics, "spans": spans}


def _take(read: Reader) -> set[str]:
    """``read``, where an answer of another shape is a read that could not be taken."""
    try:
        return read()
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        raise _Unread(f"an answer of an unknown shape ({type(error).__name__})") from None


def _wait(
    readers: Mapping[str, Reader], wanted: Mapping[str, Sequence[str]], tries: int, pause: float
) -> tuple[dict[str, set[str]], dict[str, str], dict[str, str]]:
    """Read until all that is wanted is there, at most ``tries`` times."""
    found: dict[str, set[str]] = {signal: set() for signal in readers}
    unread: dict[str, str] = {}
    wrong: dict[str, str] = {}

    def missing() -> list[str]:
        return [s for s in readers if s not in wrong and not set(wanted[s]) <= found[s]]

    for attempt in range(tries):
        for signal in missing():
            unread.pop(signal, None)
            try:
                found[signal] |= _take(readers[signal])
            except _Unread as error:
                found[signal] |= error.found
                unread[signal] = str(error)
            except _Wrong as error:
                found[signal] |= error.found
                wrong[signal] = str(error)
        if not missing() or attempt == tries - 1:
            break
        time.sleep(pause)
    return found, unread, wrong


def _controls(
    store: Callable[[str, str], dict[str, Reader]],
    service: str,
    trace_id: str,
    signals: Sequence[str],
) -> dict[str, str]:
    """Why a signal of the query API proves nothing."""
    nobody = f"check-nobody-{secrets.token_hex(4)}"
    others = [store(service, secrets.token_hex(16)), store(nobody, trace_id)]
    why: dict[str, str] = {}
    for signal in signals:
        for readers in others[1:] if signal == "metrics" else others:
            try:
                if _take(readers[signal]) - {""}:
                    why[signal] = "the store answers for a run that does not exist"
            except _Unread as error:
                why[signal] = f"the control read: {error}"
    return why


def _headers(environ: Mapping[str, str]) -> dict[str, str]:
    """`CHECK_SIGNOZ_HEADERS`. An error names the variable and never its value: it is a secret."""
    raw = environ.get("CHECK_SIGNOZ_HEADERS", "").strip()
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = None
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise _Unread("CHECK_SIGNOZ_HEADERS is not a JSON object of strings")
    return value


def _fetch_health(base_url: str) -> dict[str, Any]:
    """Fetch `/api/health` to read component variable verdicts and telemetry service name."""
    headers = journey._gate_headers()
    raw = _fetch(f"{base_url.rstrip('/')}/api/health", headers=headers)
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise _Unread("health body is not a JSON object")
    return parsed


def _parse_iso_ts(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _check_scheduled_job(
    out: _Report, environ: Mapping[str, str], service: str, base_url: str = ""
) -> None:
    """Confirm the scheduled reminder-sweep deployment has a COMPLETED auto-scheduled run."""
    prefect_url = (
        environ.get("PREFECT_API_URL", "").strip() or environ.get("TESTKIT_PREFECT_URL", "").strip()
    ).rstrip("/")
    app_url = base_url.strip().rstrip("/")
    if not prefect_url and not app_url:
        detail = "PREFECT_API_URL is not set"
        out.say(CANNOT_TELL, "scheduled_job", detail)
        out.record_read_back("scheduled_job", CANNOT_TELL, detail)
        return

    deployment_name = f"job-scheduled/{service}{SCHEDULED_DEPLOYMENT_SUFFIX}"
    since = _parse_iso_ts(environ.get("CHECK_SCHEDULED_SINCE", ""))
    wait_raw = environ.get("CHECK_SCHEDULED_WAIT_SECONDS", "").strip()
    try:
        timeout = float(wait_raw) if wait_raw else SCHEDULED_WAIT_SECONDS
    except ValueError:
        timeout = SCHEDULED_WAIT_SECONDS

    deadline = time.monotonic() + max(0.0, timeout)
    last_error = ""
    seen_runs = 0
    while True:
        try:
            if prefect_url:
                deployment = json.loads(_fetch(f"{prefect_url}/deployments/name/{deployment_name}"))
                deployment_id = deployment.get("id")
                if not deployment_id:
                    raise _Unread("deployment missing id")
                runs = json.loads(
                    _fetch(
                        f"{prefect_url}/flow_runs/filter",
                        headers={"Content-Type": "application/json"},
                        body={
                            "deployments": {"id": {"any_": [deployment_id]}},
                            "flow_runs": {"state": {"type": {"any_": ["COMPLETED"]}}},
                            "sort": "END_TIME_DESC",
                            "limit": 50,
                        },
                    )
                )
            else:
                payload = json.loads(
                    _fetch(f"{app_url}/api/canary/scheduled", headers=journey._gate_headers())
                )
                if not isinstance(payload, Mapping) or not payload.get("ok"):
                    detail = (
                        str(payload.get("detail") or "scheduled job endpoint unavailable")
                        if isinstance(payload, Mapping)
                        else "scheduled job endpoint unavailable"
                    )
                    raise _Unread(detail)
                deployment_name = str(payload.get("deployment") or deployment_name)
                runs = payload.get("runs")
            seen_runs = len(runs) if isinstance(runs, list) else 0
            for run_item in runs if isinstance(runs, list) else ():
                if not run_item.get("auto_scheduled"):
                    continue
                if since is not None:
                    end_raw = str(run_item.get("end_time") or "")
                    end_ts = _parse_iso_ts(end_raw)
                    if end_ts is None or end_ts < since:
                        continue
                detail = f"deployment={deployment_name} run={run_item.get('id')}"
                out.say(PASS, "scheduled_job", detail)
                out.record_read_back("scheduled_job", PASS, detail)
                return
            last_error = ""
        except _Unread as error:
            last_error = str(error)
        except (ValueError, KeyError, TypeError) as error:
            last_error = f"an answer of an unknown shape ({type(error).__name__})"

        if time.monotonic() >= deadline:
            break
        time.sleep(1.0)

    if last_error:
        out.say(CANNOT_TELL, "scheduled_job", last_error)
        out.record_read_back("scheduled_job", CANNOT_TELL, last_error)
    else:
        detail = f"no completed auto_scheduled run for {deployment_name} (checked {seen_runs})"
        out.say(FAIL, "scheduled_job", detail)
        out.record_read_back("scheduled_job", FAIL, detail)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _chat_completion(
    base_url: str, api_key: str, model: str, prompt: str, *, stream: bool
) -> tuple[int, str]:
    body = {
        "model": model,
        "max_tokens": 512,
        "messages": [{"role": "user", "content": prompt}],
        "stream": stream,
    }
    status, _headers, raw = _post_with_headers(
        f"{base_url.rstrip('/')}/chat/completions",
        {"Authorization": f"Bearer {api_key}"},
        body,
    )
    return status, raw.decode("utf-8", "replace")


def _spawn_replay(
    recordings: str,
    api_key: str,
    port: int,
    upstream: str | None,
    environ: Mapping[str, str] | None = None,
) -> Any:
    import select

    cmd = [
        sys.executable,
        "-m",
        "infra2_sdk.llm",
        "replay",
        "--recordings",
        recordings,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    if upstream:
        cmd += ["--upstream", upstream]
    base_env = os.environ if environ is None else environ
    env = dict(base_env) | {"LLM_API_KEY": api_key}
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    ready, _, _ = select.select([proc.stdout], [], [], 10.0)
    banner = proc.stdout.readline() if ready else ""
    if not banner.startswith("llm "):
        err = ""
        if proc.stderr is not None and select.select([proc.stderr], [], [], 1.0)[0]:
            err = proc.stderr.read()
        _stop_proc(proc)
        raise _Unread(f"replay server did not start: {banner.strip() or err.strip()[:300]}")
    return proc


def _stop_proc(proc: Any) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()


def _check_llm_replay(out: _Report, environ: Mapping[str, str]) -> None:
    """Record 1 non-stream and 1 stream call via `infra2_sdk.llm replay`, then replay offline."""
    if tier := _deployed_tier(environ):
        why = f"record and replay does not run in a deployed tier ({tier})"
        out.say(NOT_CHECKED, "llm_replay", why)
        out.record_read_back("llm_replay", NOT_CHECKED, why)
        return
    llm_base = (
        environ.get("LLM_BASE_URL", "").strip() or environ.get("TESTKIT_LLM_URL", "").strip()
    ).rstrip("/")
    llm_key = (
        environ.get("LLM_API_KEY", "").strip() or environ.get("TESTKIT_LLM_API_KEY", "").strip()
    )
    if not llm_base or not llm_key:
        missing = [
            name for name, val in (("LLM_BASE_URL", llm_base), ("LLM_API_KEY", llm_key)) if not val
        ]
        detail = f"{', '.join(missing)} not set"
        out.say(CANNOT_TELL, "llm_replay", detail)
        out.record_read_back("llm_replay", CANNOT_TELL, detail)
        return

    model = environ.get("LLM_SMALL_MODEL", "").strip() or "glm-4.5-air"
    prompt = f"check-replay-{secrets.token_hex(6)}"
    miss_prompt = f"check-replay-miss-{secrets.token_hex(6)}"
    port = _free_port()
    replay_url = f"http://127.0.0.1:{port}"

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = _spawn_replay(tmpdir, llm_key, port, llm_base, environ=environ)
            try:
                rec_plain = _chat_completion(
                    f"{replay_url}/v1", llm_key, model, prompt, stream=False
                )
                rec_stream = _chat_completion(
                    f"{replay_url}/v1", llm_key, model, prompt, stream=True
                )
                stats = json.loads(_fetch(f"{replay_url}/stats"))
            finally:
                _stop_proc(recorder)

            if rec_plain[0] != 200 or rec_stream[0] != 200:
                detail = f"record failed: non-stream={rec_plain[0]} stream={rec_stream[0]}"
                out.say(FAIL, "llm_replay", detail)
                out.record_read_back("llm_replay", FAIL, detail)
                return
            if stats != {"served": 0, "recorded": 2, "missed": 0, "unused": []}:
                detail = f"unexpected record stats: {stats}"
                out.say(FAIL, "llm_replay", detail)
                out.record_read_back("llm_replay", FAIL, detail)
                return
            stored = [p.read_text("utf-8").lower() for p in Path(tmpdir).iterdir() if p.is_file()]
            if len(stored) != 2:
                detail = f"expected 2 recording files, found {len(stored)}"
                out.say(FAIL, "llm_replay", detail)
                out.record_read_back("llm_replay", FAIL, detail)
                return
            for forbidden in (llm_key.lower(), "authorization", "bearer"):
                if any(forbidden in text for text in stored):
                    detail = f"recording leaked {forbidden}"
                    out.say(FAIL, "llm_replay", detail)
                    out.record_read_back("llm_replay", FAIL, detail)
                    return

            replayer = _spawn_replay(tmpdir, llm_key, port, None, environ=environ)
            try:
                rep_plain = _chat_completion(
                    f"{replay_url}/v1", llm_key, model, prompt, stream=False
                )
                rep_stream = _chat_completion(
                    f"{replay_url}/v1", llm_key, model, prompt, stream=True
                )
                miss = _chat_completion(
                    f"{replay_url}/v1", llm_key, model, miss_prompt, stream=False
                )
                rep_stats = json.loads(_fetch(f"{replay_url}/stats"))
            finally:
                _stop_proc(replayer)

            if (rep_plain, rep_stream) != (rec_plain, rec_stream):
                detail = "offline replay answer differed from recording"
                out.say(FAIL, "llm_replay", detail)
                out.record_read_back("llm_replay", FAIL, detail)
                return
            if miss[0] == 200 or rep_stats != {
                "served": 2,
                "recorded": 0,
                "missed": 1,
                "unused": [],
            }:
                detail = f"unexpected replay/miss result: miss={miss[0]} stats={rep_stats}"
                out.say(FAIL, "llm_replay", detail)
                out.record_read_back("llm_replay", FAIL, detail)
                return
    except _Unread as error:
        out.say(CANNOT_TELL, "llm_replay", str(error))
        out.record_read_back("llm_replay", CANNOT_TELL, str(error))
        return
    except (OSError, ValueError, KeyError) as error:
        out.say(CANNOT_TELL, "llm_replay", type(error).__name__)
        out.record_read_back("llm_replay", CANNOT_TELL, type(error).__name__)
        return

    detail = "recorded 2 (stream+non-stream), replayed offline, 1 miss refused"
    out.say(PASS, "llm_replay", detail)
    out.record_read_back("llm_replay", PASS, detail)


def _extract_browser_config(html_text: str) -> tuple[str, str, str, str]:
    """Extract (openpanel_client_id, openpanel_api_url, otlp_traces_url, otlp_service_name)."""
    op_match = re.search(r"window\.op\('init',(\{.*?\})\);", html_text)
    op_client, op_api = "", ""
    if op_match:
        op_cfg = json.loads(op_match.group(1))
        op_client = str(op_cfg.get("clientId") or "").strip()
        op_api = str(op_cfg.get("apiUrl") or "").strip().rstrip("/")

    otlp_match = re.search(r"fetch\('([^']+/v1/traces)'", html_text)
    if not otlp_match:
        otlp_match = re.search(r'"([^"]+/v1/traces)"', html_text)
    otlp_url = otlp_match.group(1).strip() if otlp_match else ""

    svc_match = re.search(
        r'"key":\s*"service\.name",\s*"value":\s*\{"stringValue":\s*"([^"]+)"\}', html_text
    )
    otlp_service = svc_match.group(1).strip() if svc_match else "platform-todo"
    return op_client, op_api, otlp_url, otlp_service


def _check_browser(
    out: _Report,
    base_url: str,
    environ: Mapping[str, str],
    *,
    otlp_store_reader: Callable[[str, str], Reader] | None,
) -> None:
    """Read browser OTLP and OpenPanel settings from `/`, send one span and event with Origin,
    and read both back."""
    try:
        html_text = _fetch(f"{base_url.rstrip('/')}/", headers=journey._gate_headers()).decode(
            "utf-8", "replace"
        )
        client_id, op_api, otlp_url, otlp_service = _extract_browser_config(html_text)
    except (_Unread, ValueError) as error:
        detail = f"could not read page: {error}"
        out.say(CANNOT_TELL, "browser", detail)
        out.record_read_back("browser", CANNOT_TELL, detail)
        return

    missing_cfg = [
        name
        for name, val in (
            ("OPENPANEL_CLIENT_ID", client_id),
            ("OPENPANEL_API_URL", op_api),
            ("NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT", otlp_url),
        )
        if not val
    ]
    if missing_cfg:
        detail = f"page missing {', '.join(missing_cfg)}"
        out.say(FAIL, "browser", detail)
        out.record_read_back("browser", FAIL, detail)
        return

    parsed_base = urllib.parse.urlsplit(base_url)
    origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
    browser_trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    now_ns = str(int(time.time() * 1e9))

    span_payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": otlp_service}}]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "canary-check-browser"},
                        "spans": [
                            {
                                "traceId": browser_trace_id,
                                "spanId": span_id,
                                "name": BROWSER_SPAN,
                                "kind": 1,
                                "startTimeUnixNano": now_ns,
                                "endTimeUnixNano": now_ns,
                            }
                        ],
                    }
                ],
            }
        ]
    }
    event_payload = {
        "type": "track",
        "payload": {
            "name": BROWSER_EVENT,
            "properties": {"source": "frontend", "trace_id": browser_trace_id},
        },
    }

    try:
        span_status, span_headers, _ = _post_with_headers(
            otlp_url, {"Origin": origin}, span_payload
        )
        ev_status, ev_headers, _ = _post_with_headers(
            f"{op_api}/track",
            {"Origin": origin, "openpanel-client-id": client_id},
            event_payload,
        )
    except (_Unread, OSError, ValueError, http.client.HTTPException) as error:
        detail = f"browser send failed ({type(error).__name__})"
        out.say(FAIL, "browser", detail)
        out.record_read_back("browser", FAIL, detail)
        return

    if not (200 <= span_status < 300):
        detail = f"browser OTLP POST returned HTTP {span_status}"
        out.say(FAIL, "browser", detail)
        out.record_read_back("browser", FAIL, detail)
        return
    if not (200 <= ev_status < 300):
        detail = f"browser OpenPanel POST returned HTTP {ev_status}"
        out.say(FAIL, "browser", detail)
        out.record_read_back("browser", FAIL, detail)
        return
    ev_acao = ev_headers.get("access-control-allow-origin", "").strip()
    if ev_acao not in {origin, "*"}:
        detail = f"browser OpenPanel POST CORS header mismatch ({ev_acao or 'missing'})"
        out.say(FAIL, "browser", detail)
        out.record_read_back("browser", FAIL, detail)
        return
    span_acao = span_headers.get("access-control-allow-origin", "").strip()
    if span_acao not in {origin, "*"}:
        detail = f"browser OTLP POST CORS header mismatch ({span_acao or 'missing'})"
        out.say(FAIL, "browser", detail)
        out.record_read_back("browser", FAIL, detail)
        return

    op_reader_url = environ.get("TESTKIT_OPENPANEL_URL", "").strip().rstrip("/")
    if not op_reader_url or otlp_store_reader is None:
        reasons = []
        if not op_reader_url:
            reasons.append("TESTKIT_OPENPANEL_URL is not set")
        if otlp_store_reader is None:
            reasons.append("neither TESTKIT_OTLP_SIGNALS_URL nor CHECK_SIGNOZ_URL is set")
        detail = "; ".join(reasons)
        out.say(CANNOT_TELL, "browser", detail)
        out.record_read_back("browser", CANNOT_TELL, detail)
        return

    readers = {
        "events": _events(op_reader_url, browser_trace_id),
        "spans": otlp_store_reader(browser_trace_id, otlp_service),
    }
    wanted = {"events": [BROWSER_EVENT], "spans": [ANY_SPAN]}
    tries, pause = SIGNOZ_WAIT if environ.get("CHECK_SIGNOZ_URL", "").strip() else STANDIN_WAIT
    found, unread, wrong = _wait(readers, wanted, tries, pause)
    issues: list[str] = []
    worst = PASS
    for signal in ("events", "spans"):
        if signal in wrong:
            issues.append(f"{signal}: {wrong[signal]}")
            worst = FAIL
        elif not set(wanted[signal]) <= found[signal]:
            if signal in unread:
                issues.append(f"{signal}: {unread[signal]}")
                worst = FAIL if worst == FAIL else CANNOT_TELL
            else:
                issues.append(f"{signal}: not found for trace {browser_trace_id}")
                worst = FAIL
    detail = f"trace {browser_trace_id}" if not issues else "; ".join(issues)
    out.say(worst, "browser", detail)
    out.record_read_back("browser", worst, detail)


def _read_back(
    out: _Report,
    base_url: str,
    environ: Mapping[str, str],
    run: Mapping[str, Any],
    *,
    read_only: bool,
    summary: bool,
    health_service: str,
) -> None:
    """Each thing that the journey of ``run`` should have left, derived from `COMPONENTS`."""
    trace_id = str(run["trace_id"])
    since = datetime.fromisoformat(str(run["started_at"]).replace("Z", "+00:00")).timestamp()
    steps = {step["name"]: step for step in run["steps"]}
    created = re.fullmatch(r"id=(\d+)", steps.get("create", {}).get("detail", ""))
    excluded = _tier_excluded_components(environ)
    active_components = tuple(c for c in COMPONENTS if c.name not in excluded)
    active_read_backs = frozenset(rb for c in active_components for rb in c.read_backs)

    excluded_ops: set[str] = set()
    if "social sign-in" in excluded:
        excluded_ops.add("canary_oauth_signed_in")
    if "account mails" in excluded:
        excluded_ops |= {"canary_user_verified", "canary_password_reset"}
    base_operations = EVERY_OPERATION - excluded_ops

    skipped: dict[str, str] = {}
    if not summary:
        skipped["canary_report_generated"] = "the journey ran without --summary"
    if "canary_oauth_signed_in" in base_operations and (
        steps.get("oauth_login", {}).get("not_checked")
        or steps.get("oauth_login", {}).get("cannot_tell")
    ):
        skipped["canary_oauth_signed_in"] = "no sign-in at Google ran (journey oauth_login)"
    if "canary_user_verified" in base_operations and steps.get("verify_email", {}).get(
        "cannot_tell"
    ):
        skipped["canary_user_verified"] = "cannot read verify mail token (journey verify_email)"
    if "canary_password_reset" in base_operations and steps.get("reset_password", {}).get(
        "cannot_tell"
    ):
        skipped["canary_password_reset"] = "cannot read reset mail token (journey reset_password)"
    actions = [] if read_only else sorted(base_operations - set(skipped))
    reminds = REMINDER_DELIVERED in actions

    wanted: dict[str, list[str]] = {
        "events": actions,
        "logs": [] if read_only else [ANY_LINE, *actions],
        "metrics": actions,
        "spans": [ANY_SPAN, *([REMINDER_SPAN] if reminds else [])],
        "mail": [REMINDER_MAIL] if reminds else [],
        "account_mails": [] if read_only else [VERIFY_MAIL, RESET_MAIL],
    }

    def variable(name: str) -> str:
        return environ.get(name, "").strip().rstrip("/")

    readers: dict[str, Reader] = {}
    blocked: dict[str, str] = {}
    nowhere: dict[str, str] = {}
    store = None
    otlp_browser_reader: Callable[[str, str], Reader] | None = None

    if "events" in active_read_backs:
        if url := variable("TESTKIT_OPENPANEL_URL"):
            readers["events"] = _events(url, trace_id)
        else:
            nowhere["events"] = (
                "product events have no query API outside the stand-in "
                "(TESTKIT_OPENPANEL_URL is not set)"
            )
    if "mail" in active_read_backs or "account_mails" in active_read_backs:
        if url := variable("TESTKIT_MAIL_URL"):
            if "mail" in active_read_backs:
                readers["mail"] = _mail(url, created[1] if created else "")
            if "account_mails" in active_read_backs:
                readers["account_mails"] = _account_mails(url, trace_id)
        else:
            why_mail = "only the mail stand-in can be read (TESTKIT_MAIL_URL is not set)"
            if "mail" in active_read_backs:
                nowhere["mail"] = why_mail
            if "account_mails" in active_read_backs:
                nowhere["account_mails"] = why_mail

    of_store = ("CHECK_SIGNOZ_URL", "CHECK_SIGNOZ_API_KEY", "CHECK_SERVICE_NAME")
    telemetry = ("logs", "metrics", "spans")
    signoz = any(variable(name) for name in (*of_store, "CHECK_SIGNOZ_HEADERS"))
    standin = variable("TESTKIT_OTLP_SIGNALS_URL")
    try:
        if standin and signoz:
            raise _Unread("set TESTKIT_OTLP_SIGNALS_URL or the CHECK_SIGNOZ variables, not both")
        if standin:
            readers |= _otlp(standin, trace_id, int(since * 1e9))

            def otlp_browser_reader(b_trace: str, _b_service: str) -> Reader:
                return _otlp(standin, b_trace, int(since * 1e9))["spans"]
        elif signoz:
            if missing := [name for name in of_store if not variable(name)]:
                raise _Unread(f"{', '.join(missing)} not set")
            service = variable("CHECK_SERVICE_NAME")
            if not re.fullmatch(r"[A-Za-z0-9._/-]+", service):
                raise _Unread("CHECK_SERVICE_NAME is not a service name")
            sent = _headers(environ) | {"SIGNOZ-API-KEY": variable("CHECK_SIGNOZ_API_KEY")}
            since_ms = int(since * 1000)

            def store(service_name: str, trace: str) -> dict[str, Reader]:
                return _signoz(variable("CHECK_SIGNOZ_URL"), sent, service_name, trace, since_ms)

            readers |= store(service, trace_id)

            def otlp_browser_reader(b_trace: str, b_service: str) -> Reader:
                target_service = (
                    b_service if re.fullmatch(r"[A-Za-z0-9._/-]+", b_service) else service
                )
                return _signoz(
                    variable("CHECK_SIGNOZ_URL"), sent, target_service, b_trace, since_ms
                )["spans"]
        else:
            unset = "neither TESTKIT_OTLP_SIGNALS_URL nor CHECK_SIGNOZ_URL is set"
            nowhere |= dict.fromkeys(telemetry, f"nowhere to read it ({unset})")
    except _Unread as error:
        blocked |= dict.fromkeys(telemetry, str(error))

    reading = {
        signal: read
        for signal, read in readers.items()
        if signal in active_read_backs and wanted[signal]
    }
    tries, pause = SIGNOZ_WAIT if store else STANDIN_WAIT
    found, unread, wrong = _wait(reading, wanted, tries, pause)
    if store:
        seen = [s for s in telemetry if s in reading and found[s] - {""}]
        unproven = _controls(store, variable("CHECK_SERVICE_NAME"), trace_id, seen)
    else:
        unproven = {}

    for signal in ("events", "logs", "metrics", "spans", "mail", "account_mails"):
        if signal not in active_read_backs:
            continue
        if not wanted[signal]:
            out.say(NOT_CHECKED, signal, "a read-only run takes no action")
            out.record_read_back(signal, NOT_CHECKED, "a read-only run takes no action")
        elif signal in blocked:
            out.say(CANNOT_TELL, signal, blocked[signal])
            out.record_read_back(signal, CANNOT_TELL, blocked[signal])
        elif signal in nowhere:
            out.say(CANNOT_TELL, f"{signal} of trace {trace_id}", nowhere[signal])
            out.record_read_back(signal, CANNOT_TELL, nowhere[signal])
        else:
            if signal in wrong:
                out.say(FAIL, signal, wrong[signal])
                out.record_read_back(signal, FAIL, wrong[signal])
            for thing in wanted[signal]:
                subject = f"{signal} {thing}"
                if signal in unproven:
                    out.say(CANNOT_TELL, subject, unproven[signal])
                    out.record_read_back(signal, CANNOT_TELL, unproven[signal])
                elif thing in found[signal]:
                    of_run = thing in (ANY_LINE, ANY_SPAN)
                    out.say(PASS, subject, f"trace {trace_id}" if of_run else "")
                    out.record_read_back(signal, PASS)
                elif signal in unread:
                    out.say(CANNOT_TELL, subject, unread[signal])
                    out.record_read_back(signal, CANNOT_TELL, unread[signal])
                else:
                    detail = f"not found for trace {trace_id}"
                    out.say(FAIL, subject, detail)
                    out.record_read_back(signal, FAIL, detail)
            if signal in ("events", "logs", "metrics") and not read_only:
                for action, why in sorted(skipped.items()):
                    out.say(NOT_CHECKED, f"{signal} {action}", why)

    if read_only:
        for rb, why in (
            ("scheduled_job", "a read-only run takes no action"),
            ("llm_replay", "a read-only run takes no action"),
            ("browser", "a read-only run takes no action"),
        ):
            if rb in active_read_backs:
                out.say(NOT_CHECKED, rb, why)
                out.record_read_back(rb, NOT_CHECKED, why)
    else:
        service_name = (
            health_service
            or variable("OTEL_SERVICE_NAME")
            or variable("CHECK_SERVICE_NAME")
            or "platform-todo"
        )
        if "scheduled_job" in active_read_backs:
            _check_scheduled_job(out, environ, service_name, base_url=base_url)
        if "llm_replay" in active_read_backs:
            if summary:
                _check_llm_replay(out, environ)
            else:
                out.say(NOT_CHECKED, "llm_replay", "the check ran without --summary")
                out.record_read_back("llm_replay", NOT_CHECKED, "the check ran without --summary")
        if "browser" in active_read_backs:
            _check_browser(out, base_url, environ, otlp_store_reader=otlp_browser_reader)


def _component_skipped(
    comp: Component, *, read_only: bool, summary: bool, deployed_tier: str = ""
) -> str:
    if read_only and comp.mode != "always":
        return "a read-only run takes no action"
    if not summary and comp.mode == "summary":
        return "the check ran without --summary"
    if deployed_tier and comp.name == "record and replay":
        return f"record and replay does not run in a deployed tier ({deployed_tier})"
    return ""


def _summarize_components(
    out: _Report,
    run: Mapping[str, Any],
    health: Mapping[str, Any],
    *,
    read_only: bool,
    summary: bool,
    environ: Mapping[str, str] = os.environ,
) -> None:
    deployed_tier = _deployed_tier(environ)
    excluded = _tier_excluded_components(environ)
    steps = {str(step["name"]): step for step in run["steps"]}
    missing_by_comp: dict[str, list[str]] = {}
    for verdict in health.get("verdicts") or ():
        if isinstance(verdict, Mapping) and verdict.get("missing"):
            missing_by_comp[str(verdict.get("name"))] = [
                str(v) for v in (verdict.get("missing") or ())
            ]

    for comp in COMPONENTS:
        if comp.name in excluded:
            continue
        subject = f"component {comp.name}"
        if skip_why := _component_skipped(
            comp, read_only=read_only, summary=summary, deployed_tier=deployed_tier
        ):
            out.say(NOT_CHECKED, subject, skip_why)
            continue

        if missing := missing_by_comp.get(comp.name):
            out.say(FAIL, subject, f"missing {', '.join(missing)}")
            continue

        failures: list[str] = []
        uncertain: list[str] = []
        for step_name in comp.steps:
            entry = steps.get(step_name)
            if entry is None:
                failures.append(f"step {step_name} did not run")
            elif not entry.get("ok"):
                failures.append(f"{step_name}: {entry.get('detail') or 'failed'}")
            elif why := (entry.get("cannot_tell") or entry.get("not_checked")):
                uncertain.append(f"{step_name}: {why}")
        for rb in comp.read_backs:
            result = out.read_back_results.get(rb)
            if result is None:
                uncertain.append(f"{rb}: not read")
            elif result[0] == FAIL:
                failures.append(f"{rb}: {result[1] or 'failed'}")
            elif result[0] == CANNOT_TELL:
                uncertain.append(f"{rb}: {result[1] or 'cannot tell'}")

        if failures:
            out.say(FAIL, subject, "; ".join(failures))
        elif uncertain:
            out.say(CANNOT_TELL, subject, "; ".join(uncertain))
        else:
            out.say(PASS, subject)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true", help="send GETs only: health and list")
    mode.add_argument("--summary", action="store_true", help="also run the weekly report")
    parser.add_argument(
        "--no-presigned-fetch",
        action="store_true",
        help="the object store is not reachable from here: issue the signed URL, do not open it",
    )
    args = parser.parse_args(argv)

    out = _Report()
    health: dict[str, Any] = {}
    try:
        health = _fetch_health(args.base_url)
    except (_Unread, ValueError) as error:
        out.say(CANNOT_TELL, "health", str(error))

    excluded = _tier_excluded_components(os.environ)
    skip_steps = ({"verify_email", "reset_password"} if "account mails" in excluded else set()) | (
        {"oauth_login"} if "social sign-in" in excluded else set()
    )
    try:
        run_kwargs: dict[str, Any] = {
            "read_only": args.read_only,
            "summary": args.summary,
            "fetch_presigned": not args.no_presigned_fetch,
        }
        if skip_steps:
            run_kwargs["skip_steps"] = sorted(skip_steps)
        run = journey.run(args.base_url, **run_kwargs)
    except ValueError as error:  # a variable of the journey: its message holds no value
        out.say(CANNOT_TELL, "journey", str(error))
        return out.code()
    if skip_steps:
        run = {**run, "steps": [s for s in run["steps"] if s["name"] not in skip_steps]}
    for step in run["steps"]:
        subject = f"journey {step['name']}"
        if why := step.get("cannot_tell"):
            if done := step["detail"].removesuffix(f"CANNOT TELL: {why}").rstrip("; "):
                out.say(PASS, subject, done)
            out.say(CANNOT_TELL, subject, why)
        elif why := step.get("not_checked"):
            if done := step["detail"].removesuffix(f"NOT CHECKED: {why}").rstrip("; "):
                out.say(PASS, subject, done)
            out.say(NOT_CHECKED, subject, why)
        else:
            out.say(PASS if step["ok"] else FAIL, subject, step["detail"])

    _read_back(
        out,
        args.base_url,
        os.environ,
        run,
        read_only=args.read_only,
        summary=args.summary,
        health_service=str(health.get("service") or ""),
    )
    _summarize_components(
        out, run, health, read_only=args.read_only, summary=args.summary, environ=os.environ
    )
    return out.code()


if __name__ == "__main__":
    sys.exit(main())
