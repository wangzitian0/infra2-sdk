"""Check one running Canary Todo the same way in every environment. Standard library only.

    python check.py <base_url> [--read-only | --summary] [--no-presigned-fetch]

It runs the journey (`journey.py`, with its variables) and then reads back what the run left. Where
to read comes only from these variables; `python -m infra2_sdk.testkit fragment-env` prints the
first three for the stand-ins that it names:

    TESTKIT_OPENPANEL_URL     the product analytics stand-in: the events of the run
    TESTKIT_MAIL_URL          the mail stand-in: the reminder mail
    TESTKIT_OTLP_SIGNALS_URL  the reader of the OTLP stand-in: spans, log lines and metrics
    CHECK_SIGNOZ_URL          or a SigNoz-compatible query API: spans, log lines and metrics
    CHECK_SIGNOZ_API_KEY      its API key
    CHECK_SIGNOZ_HEADERS      more request headers for it, a JSON object, as an access gate wants
    CHECK_SERVICE_NAME        the service name of the App there; the reminders are `<name>-reminder`

It prints one line for each thing that it checks:

    PASS         found
    FAIL         a step of the journey failed, or what it should leave is not there
    CANNOT TELL  a read that could not be taken: this is not a pass
    NOT CHECKED  and why: there is no place to read it, or the run does not do it

Exit 0 pass, 1 fail, 3 cannot tell. NOT CHECKED does not change the exit code.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import journey
    from operations import EVERY_OPERATION, OPERATION_METRIC, REMINDER_DELIVERED
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import journey
    from operations import EVERY_OPERATION, OPERATION_METRIC, REMINDER_DELIVERED

PASS, FAIL, CANNOT_TELL, NOT_CHECKED = "PASS", "FAIL", "CANNOT TELL", "NOT CHECKED"
# What a run can leave, in the order of the report.
SIGNALS = ("events", "logs", "metrics", "spans", "mail")
ANY_LINE, ANY_SPAN, REMINDER_MAIL = "a line of the run", "a span of the run", "the reminder"
REMINDER_SPAN = "canary.reminder.deliver"
REMINDER_SUFFIX = "-reminder"
# What a run leaves arrives late: the App and the collector send in batches, and a counter is sent
# once a period. Tries and seconds between them.
STANDIN_WAIT = (30, 1.0)
SIGNOZ_WAIT = (30, 5.0)
# Lines of the actions of one run that one query reads.
SIGNOZ_ROWS = 1000
TIMEOUT_SECONDS = 20.0

Reader = Callable[[], set[str]]


class _Unread(Exception):
    """A read that could not be taken. The message holds no secret; ``found`` is what it did see."""

    def __init__(self, why: str, found: set[str] | None = None) -> None:
        super().__init__(why)
        self.found = found or set()


class _Wrong(Exception):
    """What was read is itself a failure; ``found`` is what it holds all the same."""

    def __init__(self, why: str, found: set[str]) -> None:
        super().__init__(why)
        self.found = found


class _Report:
    """The lines of one check, and its exit code."""

    def __init__(self) -> None:
        self.verdicts: set[str] = set()

    def say(self, verdict: str, subject: str, detail: str = "") -> None:
        self.verdicts.add(verdict)
        ending = f": {' '.join(detail.split())}" if detail else ""
        print(f"{verdict} {subject}{ending}", flush=True)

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
        # The trace id picks the run; a minute of margin, as the clocks may differ.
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
                # The store widens the window to whole steps: an earlier point does not count.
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
    """Read until all that is wanted is there, at most ``tries`` times: what was found, why a read
    could not be taken at the last try, and what a read showed to be wrong."""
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
    """Why a signal of the query API proves nothing: a store that ignores a filter also answers
    for a run, or a service, that does not exist."""
    nobody = f"check-nobody-{secrets.token_hex(4)}"
    others = [store(service, secrets.token_hex(16)), store(nobody, trace_id)]
    why: dict[str, str] = {}
    for signal in signals:
        # A counter has no trace: only another service is a control for it.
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


def _read_back(
    out: _Report,
    environ: Mapping[str, str],
    run: Mapping[str, Any],
    *,
    read_only: bool,
    summary: bool,
) -> None:
    """Each thing that the journey of ``run`` should have left, where ``environ`` can read it."""
    trace_id = str(run["trace_id"])
    since = datetime.fromisoformat(str(run["started_at"]).replace("Z", "+00:00")).timestamp()
    steps = {step["name"]: step for step in run["steps"]}
    created = re.fullmatch(r"id=(\d+)", steps.get("create", {}).get("detail", ""))

    skipped: dict[str, str] = {}  # actions that this run does not take, and why
    if not summary:
        skipped["canary_report_generated"] = "the journey ran without --summary"
    if steps.get("oauth_login", {}).get("not_checked"):
        skipped["canary_oauth_signed_in"] = "no sign-in at Google ran (journey oauth_login)"
    actions = [] if read_only else sorted(EVERY_OPERATION - set(skipped))
    reminds = REMINDER_DELIVERED in actions
    wanted = {
        "events": actions,
        # The App logs an action, not a GET: a read-only run has no log line of its own.
        "logs": [] if read_only else [ANY_LINE, *actions],
        "metrics": actions,
        "spans": [ANY_SPAN, *([REMINDER_SPAN] if reminds else [])],
        "mail": [REMINDER_MAIL] if reminds else [],
    }

    def variable(name: str) -> str:
        return environ.get(name, "").strip().rstrip("/")

    readers: dict[str, Reader] = {}
    blocked: dict[str, str] = {}  # a read that cannot be taken as it is configured
    nowhere: dict[str, str] = {}  # no place to read it
    store = None
    if url := variable("TESTKIT_OPENPANEL_URL"):
        readers["events"] = _events(url, trace_id)
    else:
        nowhere["events"] = (
            "product events have no query API outside the stand-in "
            "(TESTKIT_OPENPANEL_URL is not set)"
        )
    if url := variable("TESTKIT_MAIL_URL"):
        readers["mail"] = _mail(url, created[1] if created else "")
    else:
        nowhere["mail"] = "only the mail stand-in can be read (TESTKIT_MAIL_URL is not set)"

    of_store = ("CHECK_SIGNOZ_URL", "CHECK_SIGNOZ_API_KEY", "CHECK_SERVICE_NAME")
    telemetry = ("logs", "metrics", "spans")
    signoz = any(variable(name) for name in (*of_store, "CHECK_SIGNOZ_HEADERS"))
    standin = variable("TESTKIT_OTLP_SIGNALS_URL")
    try:
        if standin and signoz:
            raise _Unread("set TESTKIT_OTLP_SIGNALS_URL or the CHECK_SIGNOZ variables, not both")
        if standin:
            readers |= _otlp(standin, trace_id, int(since * 1e9))
        elif signoz:
            if missing := [name for name in of_store if not variable(name)]:
                raise _Unread(f"{', '.join(missing)} not set")
            service = variable("CHECK_SERVICE_NAME")
            if not re.fullmatch(r"[A-Za-z0-9._/-]+", service):  # it goes into a filter
                raise _Unread("CHECK_SERVICE_NAME is not a service name")
            sent = _headers(environ) | {"SIGNOZ-API-KEY": variable("CHECK_SIGNOZ_API_KEY")}
            since_ms = int(since * 1000)

            def store(service: str, trace: str) -> dict[str, Reader]:
                return _signoz(variable("CHECK_SIGNOZ_URL"), sent, service, trace, since_ms)

            readers |= store(service, trace_id)
        else:
            unset = "neither TESTKIT_OTLP_SIGNALS_URL nor CHECK_SIGNOZ_URL is set"
            why = f"nowhere to read it ({unset})"
            nowhere |= dict.fromkeys(telemetry, why)
    except _Unread as error:
        blocked |= dict.fromkeys(telemetry, str(error))

    reading = {signal: read for signal, read in readers.items() if wanted[signal]}
    tries, pause = SIGNOZ_WAIT if store else STANDIN_WAIT
    found, unread, wrong = _wait(reading, wanted, tries, pause)
    if store:
        seen = [s for s in telemetry if s in reading and found[s] - {""}]
        unproven = _controls(store, variable("CHECK_SERVICE_NAME"), trace_id, seen)
    else:
        unproven = {}

    for signal in SIGNALS:
        if not wanted[signal]:
            out.say(NOT_CHECKED, signal, "a read-only run takes no action")
        elif signal in blocked:
            out.say(CANNOT_TELL, signal, blocked[signal])
        elif signal in nowhere:
            out.say(NOT_CHECKED, f"{signal} of trace {trace_id}", nowhere[signal])
        else:
            if signal in wrong:
                out.say(FAIL, signal, wrong[signal])
            for thing in wanted[signal]:
                subject = f"{signal} {thing}"
                if signal in unproven:
                    out.say(CANNOT_TELL, subject, unproven[signal])
                elif thing in found[signal]:
                    of_run = thing in (ANY_LINE, ANY_SPAN)
                    out.say(PASS, subject, f"trace {trace_id}" if of_run else "")
                elif signal in unread:
                    out.say(CANNOT_TELL, subject, unread[signal])
                else:
                    out.say(FAIL, subject, f"not found for trace {trace_id}")
            if signal in ("events", "logs", "metrics") and not read_only:
                for action, why in sorted(skipped.items()):
                    out.say(NOT_CHECKED, f"{signal} {action}", why)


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
    try:
        run = journey.run(
            args.base_url,
            read_only=args.read_only,
            summary=args.summary,
            fetch_presigned=not args.no_presigned_fetch,
        )
    except ValueError as error:  # a variable of the journey: its message holds no value
        out.say(CANNOT_TELL, "journey", str(error))
        return out.code()
    for step in run["steps"]:
        subject = f"journey {step['name']}"
        if why := step.get("not_checked"):
            if done := step["detail"].removesuffix(f"NOT CHECKED: {why}").rstrip("; "):
                out.say(PASS, subject, done)
            out.say(NOT_CHECKED, subject, why)
        else:
            out.say(PASS if step["ok"] else FAIL, subject, step["detail"])
    _read_back(out, os.environ, run, read_only=args.read_only, summary=args.summary)
    return out.code()


if __name__ == "__main__":
    sys.exit(main())
