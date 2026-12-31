"""`check.py`: the lines and the exit code, for what a run of the journey left and where it is read.

The journey is a canned report (`test_journey.py` runs the real one). The stand-ins and the query
API of SigNoz are one server here.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import check
import journey
import pytest
from operations import EVERY_OPERATION, OPERATION_METRIC, REMINDER_DELIVERED

TRACE = "ab" * 16
STARTED = "2026-10-01T12:00:00.000Z"
STARTED_MS = 1_790_856_000_000
SERVICE = "shop-todo"
KEY = "a-secret-api-key"
GATE = "a-secret-gate-token"
VARIABLES = (
    "TESTKIT_OPENPANEL_URL",
    "TESTKIT_MAIL_URL",
    "TESTKIT_OTLP_SIGNALS_URL",
    "CHECK_SIGNOZ_URL",
    "CHECK_SIGNOZ_API_KEY",
    "CHECK_SIGNOZ_HEADERS",
    "CHECK_SERVICE_NAME",
)
OAUTH = "canary_oauth_signed_in"


def step(name: str, detail: str = "", ok: bool = True, **more: str) -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail, **more}


class Run:
    """One canned run of the journey, and what the stand-ins and the store hold of it."""

    def __init__(self) -> None:
        self.steps = [step("health", "healthy"), step("create", "id=7"), step("oauth_login", "in")]
        self.actions = set(EVERY_OPERATION)  # in events, log lines and metric points
        self.logged = True
        self.spans = {"GET /api/todos": SERVICE, check.REMINDER_SPAN: f"{SERVICE}-reminder"}
        self.mail = ["Reminder: todo #7"]
        self.refused: list[dict] = []
        self.statuses: dict[str, int] = {}  # a path that answers with another status
        self.point_ms = STARTED_MS + 1000
        self.ignores_filters = False
        self.queries: list[dict] = []
        self.headers: list[dict[str, str]] = []

    def report(self, _url: str, **_options: Any) -> dict[str, Any]:
        ok = all(one["ok"] for one in self.steps)
        return {"trace_id": TRACE, "started_at": STARTED, "steps": self.steps, "ok": ok}

    def openpanel(self) -> dict:
        def event(name: str, trace_id: str) -> dict:
            payload = {"name": name, "properties": {"trace_id": trace_id}}
            return {"body": {"type": "track", "payload": payload}}

        accepted = [event(name, TRACE) for name in self.actions]
        # What another run sent does not count.
        accepted += [event(name, "cd" * 16) for name in EVERY_OPERATION]
        return {"accepted": accepted, "refused": []}

    def mailbox(self) -> dict:
        return {"messages": [{"subject": s} for s in self.mail], "refused": self.refused}

    def records(self) -> bytes:
        def line(kind: str, inner: str, scope: dict) -> str:
            return json.dumps({kind: [{inner: [scope]}]})

        logs = [
            {"traceId": TRACE, "body": {"stringValue": f"todo operation {name} outcome=ok"}}
            for name in sorted(self.actions if self.logged else ())
        ]
        points = [
            {
                "timeUnixNano": str(self.point_ms * 1_000_000),
                "attributes": [
                    {"key": "operation", "value": {"stringValue": name}},
                    {"key": "outcome", "value": {"stringValue": "ok"}},
                ],
            }
            for name in sorted(self.actions)
        ]
        metric = {"name": OPERATION_METRIC, "sum": {"dataPoints": points}}
        spans = [{"traceId": TRACE, "name": name} for name in self.spans]
        lines = [
            line("resourceLogs", "scopeLogs", {"logRecords": logs}),
            line("resourceMetrics", "scopeMetrics", {"metrics": [metric]}),
            line("resourceSpans", "scopeSpans", {"spans": spans}),
        ]
        return "\n".join([*lines, ""]).encode()

    def query(self, body: dict) -> dict:
        """The answer of `query_range` for the filters that `check.py` writes."""
        spec = body["compositeQuery"]["queries"][0]["spec"]
        expression = spec["filter"]["expression"]
        self.queries.append({"signal": spec["signal"], "filter": expression} | body)
        services = set(re.findall(r"service\.name = '([^']*)'", expression))
        trace = re.search(r"trace_id = '([^']*)'", expression)
        held = self.ignores_filters or (
            bool(services & {SERVICE, f"{SERVICE}-reminder"})
            and (trace is None or trace[1] == TRACE)
        )
        if spec["signal"] == "metrics":
            series = [
                {
                    "labels": [{"key": {"name": "operation"}, "value": name}],
                    "values": [{"timestamp": self.point_ms, "value": 1}],
                }
                for name in sorted(self.actions if held else ())
            ]
            return {"aggregations": [{"series": series}]}
        if spec["signal"] == "logs":
            names = sorted(self.actions if held and self.logged else ())
            rows = [{"data": {"body": f"todo operation {n} outcome=ok"}} for n in names]
            if held and "CONTAINS" not in expression:
                rows = [{"data": {"body": "request"}}] if self.logged else []
        else:
            wanted = re.search(r"name = '(canary[^']*)'", expression)
            rows = [
                {"data": {"name": name}}
                for name, service in self.spans.items()
                if held
                and (self.ignores_filters or service in services)
                and (wanted is None or wanted[1] == name)
            ]
        return {"rows": rows[: spec["limit"]] or None}


@contextlib.contextmanager
def served(run: Run) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def answer(self, body: Callable[[], object]) -> None:
            status = run.statuses.get(self.path, 200)
            data = b"{}"
            if status == 200:
                value = body()
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            pages = {
                "/openpanel/received": run.openpanel,
                "/mail/received": run.mailbox,
                "/otlp/records": run.records,
            }
            self.answer(pages.get(self.path, lambda: b"not json"))

        def do_POST(self) -> None:  # noqa: N802
            sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            run.headers.append({k.lower(): v for k, v in self.headers.items()})
            self.answer(lambda: {"data": {"data": {"results": [run.query(sent)]}}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def run(monkeypatch) -> Run:
    made = Run()
    monkeypatch.setattr(journey, "run", made.report)
    monkeypatch.setattr(check, "STANDIN_WAIT", (2, 0.0))
    monkeypatch.setattr(check, "SIGNOZ_WAIT", (2, 0.0))
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return made


@pytest.fixture
def standins(run, monkeypatch) -> Iterator[str]:
    with served(run) as url:
        monkeypatch.setenv("TESTKIT_OPENPANEL_URL", f"{url}/openpanel")
        monkeypatch.setenv("TESTKIT_MAIL_URL", f"{url}/mail")
        monkeypatch.setenv("TESTKIT_OTLP_SIGNALS_URL", f"{url}/otlp")
        yield url


@pytest.fixture
def signoz(run, monkeypatch) -> Iterator[str]:
    with served(run) as url:
        monkeypatch.setenv("CHECK_SIGNOZ_URL", url)
        monkeypatch.setenv("CHECK_SIGNOZ_API_KEY", KEY)
        monkeypatch.setenv("CHECK_SIGNOZ_HEADERS", json.dumps({"X-Gate": GATE}))
        monkeypatch.setenv("CHECK_SERVICE_NAME", SERVICE)
        yield url


def checked(capsys, *flags: str) -> tuple[int, list[str]]:
    code = check.main(["http://app.invalid", *(flags or ("--summary",))])
    out = capsys.readouterr().out
    assert KEY not in out and GATE not in out
    return code, out.splitlines()


def of(lines: list[str], verdict: str) -> list[str]:
    return [line.removeprefix(f"{verdict} ") for line in lines if line.startswith(f"{verdict} ")]


def test_a_run_that_left_everything_passes(standins, capsys) -> None:
    code, lines = checked(capsys)

    assert code == 0 and len(of(lines, "PASS")) == len(lines), lines
    for signal in ("events", "logs", "metrics"):
        for action in EVERY_OPERATION:
            assert f"PASS {signal} {action}" in lines
    assert f"PASS logs a line of the run: trace {TRACE}" in lines
    assert f"PASS spans a span of the run: trace {TRACE}" in lines
    assert f"PASS spans {check.REMINDER_SPAN}" in lines
    assert "PASS mail the reminder" in lines
    assert "PASS journey create: id=7" in lines


@pytest.mark.parametrize(
    ("damage", "failed"),
    [
        (
            lambda run: run.actions.discard("canary_todo_created"),
            [
                f"{s} canary_todo_created: not found for trace {TRACE}"
                for s in ("events", "logs", "metrics")
            ],
        ),
        (
            lambda run: run.spans.pop(check.REMINDER_SPAN),
            [f"spans {check.REMINDER_SPAN}: not found for trace {TRACE}"],
        ),
        # The mail of an earlier run stays in the stand-in: only the todo of this one counts.
        (
            lambda run: setattr(run, "mail", ["Reminder: todo #6", "Reminder: todo #71"]),
            [f"mail the reminder: not found for trace {TRACE}"],
        ),
        (
            lambda run: run.refused.append({"why": "no recipient"}),
            ["mail: the stand-in refused 1: no recipient"],
        ),
        (
            lambda run: run.steps.append(step("list", "HTTP 500", ok=False)),
            ["journey list: HTTP 500"],
        ),
    ],
)
def test_what_is_not_there_fails(run, standins, capsys, damage, failed) -> None:
    damage(run)

    code, lines = checked(capsys)

    assert code == 1 and of(lines, "FAIL") == failed, lines


def test_a_counter_point_from_before_the_run_does_not_count(run, standins, capsys) -> None:
    run.point_ms = STARTED_MS - 1

    code, lines = checked(capsys)

    assert code == 1 and len(of(lines, "FAIL")) == len(EVERY_OPERATION), lines
    assert all(line.startswith("metrics ") for line in of(lines, "FAIL"))


@pytest.mark.parametrize(
    ("path", "status", "signals"),
    [
        ("/openpanel/received", 500, ["events"]),
        ("/mail/received", 404, ["mail"]),
        ("/otlp/records", 503, ["logs", "metrics", "spans"]),
    ],
)
def test_a_read_that_cannot_be_taken_is_not_a_pass(
    run, standins, capsys, path, status, signals
) -> None:
    run.statuses[path] = status

    code, lines = checked(capsys)

    unread = of(lines, "CANNOT TELL")
    assert code == 3 and not of(lines, "FAIL"), lines
    assert {line.split()[0] for line in unread} == set(signals)
    assert all(line.endswith(f": HTTP {status}") for line in unread), lines
    assert not [line for line in of(lines, "PASS") if line.split()[0] in signals]


def test_an_answer_of_another_shape_cannot_tell(run, standins, capsys, monkeypatch) -> None:
    monkeypatch.setenv("TESTKIT_MAIL_URL", f"{standins}/openpanel")

    code, lines = checked(capsys)

    assert code == 3, lines
    assert of(lines, "CANNOT TELL") == [
        "mail the reminder: an answer of an unknown shape (KeyError)"
    ]


def test_a_failure_counts_more_than_a_read_that_was_not_taken(run, standins, capsys) -> None:
    run.statuses["/openpanel/received"] = 500
    run.mail = []

    code, lines = checked(capsys)

    assert code == 1 and of(lines, "CANNOT TELL") and of(lines, "FAIL"), lines


def test_without_a_place_to_read_nothing_is_silent(run, capsys) -> None:
    code, lines = checked(capsys)

    assert code == 0, lines
    unchecked = of(lines, "NOT CHECKED")
    assert [line.split()[0] for line in unchecked] == [
        "events",
        "logs",
        "metrics",
        "spans",
        "mail",
    ]
    assert "product events have no query API outside the stand-in" in unchecked[0]
    assert all(TRACE in line for line in unchecked)


def test_a_part_that_the_journey_could_not_check_is_printed(run, standins, capsys) -> None:
    run.steps[-1] = step(
        "oauth_login",
        "the App returns an authorize URL; NOT CHECKED: no way past the page",
        not_checked="no way past the page",
    )
    run.actions.discard(OAUTH)

    code, lines = checked(capsys)

    assert code == 0, lines
    assert "PASS journey oauth_login: the App returns an authorize URL" in lines
    assert "NOT CHECKED journey oauth_login: no way past the page" in lines
    for signal in ("events", "logs", "metrics"):
        assert f"NOT CHECKED {signal} {OAUTH}: no sign-in at Google ran (journey oauth_login)" in (
            lines
        )


def test_without_the_weekly_report_its_action_is_not_checked(run, standins, capsys) -> None:
    run.actions.discard("canary_report_generated")

    code, lines = checked(capsys, "--no-presigned-fetch")

    assert code == 0, lines
    unchecked = of(lines, "NOT CHECKED")
    assert len(unchecked) == 3, lines
    assert all("canary_report_generated: the journey ran without --summary" in u for u in unchecked)


def test_a_read_only_run_reads_only_what_it_leaves(run, standins, capsys) -> None:
    run.steps = [step("health", "healthy"), step("list", "1 todo(s)")]
    run.actions = set()
    run.mail = []
    run.spans = {"GET /api/todos": SERVICE}

    code, lines = checked(capsys, "--read-only")

    assert code == 0, lines
    assert of(lines, "NOT CHECKED") == [
        f"{signal}: a read-only run takes no action"
        for signal in ("events", "logs", "metrics", "mail")
    ]
    assert f"PASS spans a span of the run: trace {TRACE}" in lines


def test_a_read_only_run_with_no_span_fails(run, standins, capsys) -> None:
    run.steps = [step("health", "healthy")]
    run.spans = {}

    code, lines = checked(capsys, "--read-only")

    assert code == 1, lines
    assert of(lines, "FAIL") == [f"spans a span of the run: not found for trace {TRACE}"]


def test_the_query_api_gives_logs_metrics_and_spans(run, signoz, capsys) -> None:
    code, lines = checked(capsys)

    assert code == 0, lines
    for signal in ("logs", "metrics"):
        for action in EVERY_OPERATION:
            assert f"PASS {signal} {action}" in lines
    assert f"PASS spans {check.REMINDER_SPAN}" in lines
    assert [line.split()[0] for line in of(lines, "NOT CHECKED")] == ["events", "mail"]
    assert all(sent["signoz-api-key"] == KEY for sent in run.headers)
    assert all(sent["x-gate"] == GATE for sent in run.headers)
    filters = [query["filter"] for query in run.queries]
    assert any(f"trace_id = '{TRACE}'" in f and f"name = '{check.REMINDER_SPAN}'" in f
               for f in filters), filters  # fmt: skip
    metrics = [query for query in run.queries if query["signal"] == "metrics"]
    assert metrics[0]["start"] == STARTED_MS and metrics[0]["requestType"] == "time_series"


@pytest.mark.parametrize(
    ("damage", "failed"),
    [
        (
            lambda run: run.actions.discard(REMINDER_DELIVERED),
            [f"{s} {REMINDER_DELIVERED}: not found for trace {TRACE}" for s in ("logs", "metrics")],
        ),
        # The reminder service did not send its span: the span of the App is not enough.
        (
            lambda run: run.spans.update({check.REMINDER_SPAN: SERVICE}),
            [f"spans {check.REMINDER_SPAN}: not found for trace {TRACE}"],
        ),
    ],
)
def test_what_the_query_api_does_not_hold_fails(run, signoz, capsys, damage, failed) -> None:
    damage(run)

    code, lines = checked(capsys)

    assert code == 1 and of(lines, "FAIL") == failed, lines


def test_a_store_that_ignores_the_filters_proves_nothing(run, signoz, capsys) -> None:
    run.ignores_filters = True

    code, lines = checked(capsys)

    unread = of(lines, "CANNOT TELL")
    assert code == 3, lines
    assert {line.split()[0] for line in unread} == {"logs", "metrics", "spans"}
    assert all("answers for a run that does not exist" in line for line in unread)
    assert not [line for line in of(lines, "PASS") if not line.startswith("journey ")]


def test_more_lines_than_one_query_reads_cannot_tell_what_is_missing(
    run, signoz, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(check, "SIGNOZ_ROWS", 2)

    code, lines = checked(capsys)

    unread = of(lines, "CANNOT TELL")
    assert code == 3 and not of(lines, "FAIL"), lines
    assert len(unread) == len(EVERY_OPERATION) - 2
    assert all(line.endswith(": more than 2 lines match") for line in unread), lines


@pytest.mark.parametrize("status", [401, 302])
def test_a_refused_query_cannot_tell_and_follows_no_redirect(run, signoz, capsys, status) -> None:
    run.statuses["/api/v5/query_range"] = status

    code, lines = checked(capsys)

    assert code == 3 and not of(lines, "FAIL"), lines
    unread = of(lines, "CANNOT TELL")
    assert unread and all(line.endswith(f": HTTP {status}") for line in unread), lines


@pytest.mark.parametrize(
    ("name", "value", "why"),
    [
        ("CHECK_SIGNOZ_API_KEY", "", "CHECK_SIGNOZ_API_KEY not set"),
        ("CHECK_SERVICE_NAME", "", "CHECK_SERVICE_NAME not set"),
        ("CHECK_SERVICE_NAME", "a' OR 'b", "CHECK_SERVICE_NAME is not a service name"),
        ("CHECK_SIGNOZ_HEADERS", GATE, "CHECK_SIGNOZ_HEADERS is not a JSON object of strings"),
        ("CHECK_SIGNOZ_HEADERS", f'["{GATE}"]', "CHECK_SIGNOZ_HEADERS is not a JSON object"),
        ("CHECK_SIGNOZ_HEADERS", json.dumps({"X-Gate": f"{GATE}\n"}), "ValueError"),
        (
            "TESTKIT_OTLP_SIGNALS_URL",
            "http://127.0.0.1:9",
            "set TESTKIT_OTLP_SIGNALS_URL or the CHECK_SIGNOZ",
        ),
    ],
)
def test_a_query_api_that_is_not_fully_configured_cannot_tell(
    run, signoz, capsys, monkeypatch, name, value, why
) -> None:
    monkeypatch.setenv(name, value)

    code, lines = checked(capsys)

    unread = of(lines, "CANNOT TELL")
    assert code == 3 and not of(lines, "FAIL"), lines
    assert unread and all(why in line for line in unread), lines
    signals = {line.split()[0].rstrip(":") for line in unread}
    assert signals == {"logs", "metrics", "spans"}, lines


def test_a_variable_of_the_journey_that_is_wrong_cannot_tell(monkeypatch, capsys) -> None:
    monkeypatch.setenv("JOURNEY_ADDRESS", "one-address@example.com")

    code = check.main(["http://127.0.0.1:9", "--read-only"])

    out = capsys.readouterr().out
    assert code == 3, out
    assert out.startswith("CANNOT TELL journey: JOURNEY_ADDRESS"), out
    assert "one-address" not in out
