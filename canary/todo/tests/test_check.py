"""`check.py`: the 17 component lines and exit code for every environment."""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import check
import journey
import pytest
from components import COMPONENTS
from operations import EVERY_OPERATION, OPERATION_METRIC, REMINDER_DELIVERED

_ORIG_CHECK_LLM_REPLAY = check._check_llm_replay

TRACE = "ab" * 16
STARTED = "2026-10-01T12:00:00.000Z"
STARTED_MS = 1_790_856_000_000
SERVICE = "shop-todo"
KEY = "a-secret-api-key"
GATE = "a-secret-gate-token"
VARIABLES = (
    "ENVIRONMENT",
    "TESTKIT_OPENPANEL_URL",
    "TESTKIT_MAIL_URL",
    "TESTKIT_OTLP_SIGNALS_URL",
    "CHECK_SIGNOZ_URL",
    "CHECK_SIGNOZ_API_KEY",
    "CHECK_SIGNOZ_HEADERS",
    "CHECK_SERVICE_NAME",
    "PREFECT_API_URL",
    "TESTKIT_PREFECT_URL",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "TESTKIT_LLM_URL",
    "TESTKIT_LLM_API_KEY",
    "OTEL_SERVICE_NAME",
)
OAUTH = "canary_oauth_signed_in"


def step(name: str, detail: str = "", ok: bool = True, **more: str) -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail, **more}


def _all_steps() -> list[dict[str, Any]]:
    seen: list[str] = []
    for comp in COMPONENTS:
        for name in comp.steps:
            if name not in seen:
                seen.append(name)
    return [step(name, "id=7" if name == "create" else "ok") for name in seen]


class Run:
    """One canned run of the journey, and what the App, stand-ins, and SigNoz hold."""

    def __init__(self) -> None:
        self.steps = _all_steps()
        self.actions = set(EVERY_OPERATION)
        self.logged = True
        self.spans = {"GET /api/todos": SERVICE, check.REMINDER_SPAN: f"{SERVICE}-reminder"}
        self.mail = [
            {"to": ["user@example.com"], "subject": "Reminder: todo #7", "body": "due"},
            {
                "to": [f"journey-{TRACE}@example.com"],
                "subject": "Verify your email address",
                "body": "http://127.0.0.1:8000/verify-email?token=vtok",
            },
            {
                "to": [f"journey-{TRACE}@example.com"],
                "subject": "Reset your password",
                "body": "http://127.0.0.1:8000/reset-password?token=rtok",
            },
        ]
        self.refused: list[dict] = []
        self.statuses: dict[str, int] = {}
        self.point_ms = STARTED_MS + 1000
        self.ignores_filters = False
        self.queries: list[dict] = []
        self.headers: list[dict[str, str]] = []
        self.missing_vars: dict[str, list[str]] = {}
        self.browser_events: list[dict[str, Any]] = []
        self.browser_spans: list[dict[str, Any]] = []
        self.scheduled_runs: list[dict[str, Any]] = [
            {
                "id": "sched-1",
                "auto_scheduled": True,
                "state": {"type": "COMPLETED"},
                "end_time": "2026-10-01T12:00:05Z",
            }
        ]
        self.public_scheduled_enabled = False
        self.base_url = "http://app.invalid"

    def report(self, _url: str, **_options: Any) -> dict[str, Any]:
        ok = all(one["ok"] for one in self.steps)
        return {"trace_id": TRACE, "started_at": STARTED, "steps": self.steps, "ok": ok}

    def health(self) -> dict[str, Any]:
        verdicts = []
        for comp in COMPONENTS:
            missing = self.missing_vars.get(comp.name, [])
            verdicts.append(
                {
                    "name": comp.name,
                    "ok": True if not missing else None,
                    "critical": False,
                    "configured": not missing,
                    "missing": missing,
                }
            )
        return {"status": "healthy", "service": SERVICE, "verdicts": verdicts}

    def page(self) -> bytes:
        op_cfg = json.dumps({"clientId": "cid-1", "apiUrl": f"{self.base_url}/openpanel"})
        traces_url = json.dumps(f"{self.base_url}/otlp/v1/traces")
        attrs = json.dumps([{"key": "service.name", "value": {"stringValue": SERVICE}}])
        return (
            f"<script>window.op('init',{op_cfg});</script>"
            f"<script>var a={attrs};fetch({traces_url},{{}});</script>"
        ).encode()

    def openpanel(self) -> dict:
        def event(name: str, trace_id: str) -> dict:
            payload = {"name": name, "properties": {"trace_id": trace_id}}
            return {"body": {"type": "track", "payload": payload}}

        accepted = [event(name, TRACE) for name in self.actions]
        accepted += [event(name, "cd" * 16) for name in EVERY_OPERATION]
        accepted += [{"body": body} for body in self.browser_events]
        return {"accepted": accepted, "refused": []}

    def mailbox(self) -> dict:
        return {"messages": list(self.mail), "refused": self.refused}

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
        spans += list(self.browser_spans)
        lines = [
            line("resourceLogs", "scopeLogs", {"logRecords": logs}),
            line("resourceMetrics", "scopeMetrics", {"metrics": [metric]}),
            line("resourceSpans", "scopeSpans", {"spans": spans}),
        ]
        return "\n".join([*lines, ""]).encode()

    def query(self, body: dict) -> dict:
        spec = body["compositeQuery"]["queries"][0]["spec"]
        expression = spec["filter"]["expression"]
        self.queries.append({"signal": spec["signal"], "filter": expression} | body)
        services = set(re.findall(r"service\.name = '([^']*)'", expression))
        trace = re.search(r"trace_id = '([^']*)'", expression)
        browser_hit = bool(trace) and any(
            span.get("traceId") == trace[1] for span in self.browser_spans
        )
        held = self.ignores_filters or (
            bool(services & {SERVICE, f"{SERVICE}-reminder"})
            and (trace is None or trace[1] == TRACE or browser_hit)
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
            if browser_hit:
                rows.append({"data": {"name": check.BROWSER_SPAN}})
        return {"rows": rows[: spec["limit"]] or None}


@contextlib.contextmanager
def served(run: Run) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def answer(
            self,
            body: Callable[[], object],
            *,
            content_type: str = "application/json",
            cors: bool = False,
        ) -> None:
            status = run.statuses.get(self.path, 200)
            data = b"{}"
            if status == 200:
                value = body()
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/elsewhere")
            if cors and (origin := self.headers.get("Origin")):
                self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/prefect/deployments/name/"):
                self.answer(lambda: {"id": "dep-1"})
                return
            if self.path == "/":
                self.answer(run.page, content_type="text/html")
                return
            if self.path == "/api/canary/scheduled":
                if not run.public_scheduled_enabled:
                    self.answer(
                        lambda: {"ok": False, "detail": "PREFECT_API_URL is not set"},
                    )
                    return
                self.answer(
                    lambda: {
                        "ok": True,
                        "deployment": f"job-scheduled/{SERVICE}-sched-reminder-sweep",
                        "runs": run.scheduled_runs,
                    }
                )
                return
            pages = {
                "/api/health": run.health,
                "/openpanel/received": run.openpanel,
                "/mail/received": run.mailbox,
                "/otlp/records": run.records,
            }
            self.answer(pages.get(self.path, lambda: b"not json"))

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            sent = json.loads(raw)
            if self.path == "/openpanel/track":
                run.browser_events.append(sent)
                self.answer(lambda: {}, cors=True)
                return
            if self.path == "/otlp/v1/traces":
                for rs in sent.get("resourceSpans") or ():
                    for ss in rs.get("scopeSpans") or ():
                        run.browser_spans.extend(ss.get("spans") or ())
                self.answer(lambda: {}, cors=True)
                return
            if self.path == "/prefect/flow_runs/filter":
                self.answer(lambda: run.scheduled_runs)
                return
            if self.path == "/llm/v1/chat/completions":
                if sent.get("stream"):
                    sse = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
                    self.answer(lambda: sse, content_type="text/event-stream")
                else:
                    self.answer(
                        lambda: {
                            "id": "cmpl-1",
                            "object": "chat.completion",
                            "choices": [
                                {"index": 0, "message": {"role": "assistant", "content": "ok"}}
                            ],
                        }
                    )
                return
            run.headers.append({k.lower(): v for k, v in self.headers.items()})
            self.answer(lambda: {"data": {"data": {"results": [run.query(sent)]}}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    run.base_url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield run.base_url
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def run(monkeypatch) -> Run:
    made = Run()
    monkeypatch.setattr(journey, "run", made.report)
    monkeypatch.setattr(check, "STANDIN_WAIT", (2, 0.0))
    monkeypatch.setattr(check, "SIGNOZ_WAIT", (2, 0.0))
    monkeypatch.setattr(check, "SCHEDULED_WAIT_SECONDS", 0.1)
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return made


def _stub_replay_ok(out: check._Report, _environ: Any) -> None:
    out.say(check.PASS, "llm_replay", "stubbed")
    out.record_read_back("llm_replay", check.PASS, "stubbed")


@pytest.fixture
def standins(run, monkeypatch) -> Iterator[str]:
    monkeypatch.setattr(check, "_check_llm_replay", _stub_replay_ok)
    with served(run) as url:
        monkeypatch.setenv("TESTKIT_OPENPANEL_URL", f"{url}/openpanel")
        monkeypatch.setenv("TESTKIT_MAIL_URL", f"{url}/mail")
        monkeypatch.setenv("TESTKIT_OTLP_SIGNALS_URL", f"{url}/otlp")
        monkeypatch.setenv("PREFECT_API_URL", f"{url}/prefect")
        monkeypatch.setenv("LLM_BASE_URL", f"{url}/llm/v1")
        monkeypatch.setenv("LLM_API_KEY", "test-llm-key")
        yield url


@pytest.fixture
def signoz(run, monkeypatch) -> Iterator[str]:
    monkeypatch.setattr(check, "_check_llm_replay", _stub_replay_ok)
    with served(run) as url:
        monkeypatch.setenv("CHECK_SIGNOZ_URL", url)
        monkeypatch.setenv("CHECK_SIGNOZ_API_KEY", KEY)
        monkeypatch.setenv("CHECK_SIGNOZ_HEADERS", json.dumps({"X-Gate": GATE}))
        monkeypatch.setenv("CHECK_SERVICE_NAME", SERVICE)
        yield url


def checked(run: Run, capsys, *flags: str) -> tuple[int, list[str]]:
    code = check.main([run.base_url, *(flags or ("--summary",))])
    out = capsys.readouterr().out
    assert KEY not in out and GATE not in out
    return code, out.splitlines()


def of(lines: list[str], verdict: str) -> list[str]:
    return [line.removeprefix(f"{verdict} ") for line in lines if line.startswith(f"{verdict} ")]


def test_a_run_that_left_everything_passes(run, standins, capsys) -> None:
    code, lines = checked(run, capsys)

    assert code == 0 and len(of(lines, "PASS")) == len(lines), lines
    assert [line for line in lines if " component " in line] == [
        f"PASS component {c.name}" for c in COMPONENTS
    ]
    for signal in ("events", "logs", "metrics"):
        for action in EVERY_OPERATION:
            assert f"PASS {signal} {action}" in lines
    assert f"PASS logs a line of the run: trace {TRACE}" in lines
    assert f"PASS spans a span of the run: trace {TRACE}" in lines
    assert f"PASS spans {check.REMINDER_SPAN}" in lines
    assert "PASS mail the reminder" in lines
    assert "PASS account_mails verify-email" in lines
    assert "PASS account_mails reset-password" in lines
    assert "PASS journey create: id=7" in lines


def test_real_llm_replay_subprocess_passes_and_refuses_miss(run, monkeypatch, capsys) -> None:
    with served(run) as url:
        out = check._Report()
        check._check_llm_replay(
            out,
            {
                "LLM_BASE_URL": f"{url}/llm/v1",
                "LLM_API_KEY": "secret-replay-key",
                "LLM_SMALL_MODEL": "glm-4.5-air",
            },
        )
    assert out.read_back_results["llm_replay"][0] == check.PASS, out.read_back_results
    text = capsys.readouterr().out
    assert "secret-replay-key" not in text
    assert "PASS llm_replay:" in text


@pytest.mark.parametrize("tier", ["preview", "staging", "production", "prod", "branch-feat-1"])
def test_deployed_tier_skips_record_and_replay_without_spawning_process(
    run, standins, monkeypatch, capsys, tier
) -> None:
    monkeypatch.setattr(check, "_check_llm_replay", _ORIG_CHECK_LLM_REPLAY)

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("must not spawn replay process in deployed tier")

    monkeypatch.setattr(check, "_spawn_replay", _forbid)
    monkeypatch.setattr(check.subprocess, "Popen", _forbid)
    monkeypatch.setenv("ENVIRONMENT", tier)
    monkeypatch.setenv("TESTKIT_OAUTH_URL", f"{standins}/oauth")

    code, lines = checked(run, capsys)

    assert code == 0, lines
    assert of(lines, "NOT CHECKED") == [], lines
    assert not any("llm_replay" in line for line in lines), lines
    assert not any("component record and replay" in line for line in lines), lines
    assert [line for line in lines if " component " in line] == [
        f"PASS component {c.name}" for c in COMPONENTS if c.name != "record and replay"
    ]


def test_staging_public_link_without_standins_checks_eleven_components_and_passes(
    run, signoz, monkeypatch, capsys
) -> None:
    run.public_scheduled_enabled = True
    run.actions -= {
        "canary_oauth_signed_in",
        "canary_verify_token_requested",
        "canary_user_verified",
        "canary_password_reset_requested",
        "canary_password_reset",
    }
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.delenv("TESTKIT_OAUTH_URL", raising=False)
    monkeypatch.delenv("OAUTH_ENDPOINT", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("TESTKIT_MAIL_URL", raising=False)
    monkeypatch.delenv("TESTKIT_OPENPANEL_URL", raising=False)

    code, lines = checked(run, capsys, "--summary", "--no-presigned-fetch")

    assert code == 0, lines
    assert of(lines, "NOT CHECKED") == [], lines
    assert of(lines, "CANNOT TELL") == [], lines
    assert [line for line in lines if " component " in line] == [
        f"PASS component {name}"
        for name in (
            "configuration",
            "PostgreSQL",
            "Redis",
            "S3",
            "accounts",
            "model call",
            "job on demand",
            "scheduled job",
            "log",
            "trace",
            "metric",
        )
    ]


def test_google_oauth_client_id_keeps_social_signin_enabled_in_deployed_tier() -> None:
    excluded = check._tier_excluded_components(
        {
            "ENVIRONMENT": "staging",
            "GOOGLE_OAUTH_CLIENT_ID": "real-client-id.apps.googleusercontent.com",
        }
    )
    assert "social sign-in" not in excluded


def test_spawn_replay_does_not_override_deployed_tier_refusal(tmp_path) -> None:
    with pytest.raises(check._Unread, match="deployed tier"):
        check._spawn_replay(
            str(tmp_path),
            "secret-replay-key",
            check._free_port(),
            None,
            environ={**os.environ, "ENVIRONMENT": "preview"},
        )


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
        (
            lambda run: setattr(
                run,
                "mail",
                [
                    {"to": ["u@e"], "subject": "Reminder: todo #6", "body": ""},
                    {"to": ["u@e"], "subject": "Reminder: todo #71", "body": ""},
                    *run.mail[1:],
                ],
            ),
            [f"mail the reminder: not found for trace {TRACE}"],
        ),
        (
            lambda run: run.refused.append({"why": "no recipient"}),
            [
                "mail: the stand-in refused 1: no recipient",
                "account_mails: the stand-in refused 1: no recipient",
            ],
        ),
        (
            lambda run: run.steps.append(step("list", "HTTP 500", ok=False)),
            ["journey list: HTTP 500"],
        ),
    ],
)
def test_what_is_not_there_fails(run, standins, capsys, damage, failed) -> None:
    damage(run)

    code, lines = checked(run, capsys)

    non_comp_fails = [line for line in of(lines, "FAIL") if not line.startswith("component ")]
    assert code == 1 and non_comp_fails == failed, lines


def test_missing_variable_in_health_fails_and_names_it(run, standins, capsys) -> None:
    run.missing_vars = {"account mails": ["AUTH_TOKEN_SECRET"]}

    code, lines = checked(run, capsys)

    assert code == 1, lines
    assert "FAIL component account mails: missing AUTH_TOKEN_SECRET" in lines


def test_a_counter_point_from_before_the_run_does_not_count(run, standins, capsys) -> None:
    run.point_ms = STARTED_MS - 1

    code, lines = checked(run, capsys)

    metric_fails = [line for line in of(lines, "FAIL") if line.startswith("metrics ")]
    assert code == 1 and len(metric_fails) == len(EVERY_OPERATION), lines


@pytest.mark.parametrize(
    ("path", "status", "signals"),
    [
        ("/openpanel/received", 500, ["events", "browser"]),
        ("/mail/received", 404, ["mail", "account_mails"]),
        ("/otlp/records", 503, ["logs", "metrics", "spans", "browser"]),
    ],
)
def test_a_read_that_cannot_be_taken_is_not_a_pass(
    run, standins, capsys, path, status, signals
) -> None:
    run.statuses[path] = status

    code, lines = checked(run, capsys)

    unread = [line for line in of(lines, "CANNOT TELL") if not line.startswith("component ")]
    assert code == 3 and not of(lines, "FAIL"), lines
    assert {line.split()[0].rstrip(":") for line in unread} == set(signals)
    assert all(f"HTTP {status}" in line for line in unread), lines


def test_an_answer_of_another_shape_cannot_tell(run, standins, capsys, monkeypatch) -> None:
    monkeypatch.setenv("TESTKIT_MAIL_URL", f"{standins}/openpanel")

    code, lines = checked(run, capsys)

    assert code == 3, lines
    assert "mail the reminder: an answer of an unknown shape (KeyError)" in of(lines, "CANNOT TELL")


def test_a_failure_counts_more_than_a_read_that_was_not_taken(run, standins, capsys) -> None:
    run.statuses["/openpanel/received"] = 500
    run.mail = run.mail[1:]

    code, lines = checked(run, capsys)

    assert code == 1 and of(lines, "CANNOT TELL") and of(lines, "FAIL"), lines


def test_without_any_reader_exit_3_and_no_reader_component_passes(run, capsys) -> None:
    with served(run):
        code, lines = checked(run, capsys)

    assert code == 3, lines
    reader_components = {c.name for c in COMPONENTS if c.read_backs}
    passed_components = {
        line.removeprefix("component ")
        for line in of(lines, "PASS")
        if line.startswith("component ")
    }
    assert not (reader_components & passed_components), (reader_components, passed_components)


def test_oauth_cannot_tell_is_reported_on_component_line(run, standins, capsys) -> None:
    idx = next(i for i, s in enumerate(run.steps) if s["name"] == "oauth_login")
    run.steps[idx] = step(
        "oauth_login",
        "the App returns an authorize URL; CANNOT TELL: no way past the page",
        cannot_tell="no way past the page",
    )
    run.actions.discard(OAUTH)

    code, lines = checked(run, capsys)

    assert code == 3, lines
    assert "PASS journey oauth_login: the App returns an authorize URL" in lines
    assert "CANNOT TELL journey oauth_login: no way past the page" in lines
    assert "CANNOT TELL component social sign-in: oauth_login: no way past the page" in lines


def test_without_the_weekly_report_its_action_is_not_checked(run, standins, capsys) -> None:
    run.actions.discard("canary_report_generated")

    code, lines = checked(run, capsys, "--no-presigned-fetch")

    assert code == 0, lines
    unchecked = of(lines, "NOT CHECKED")
    assert any("canary_report_generated: the journey ran without --summary" in u for u in unchecked)
    assert "NOT CHECKED component model call: the check ran without --summary" in lines
    assert "NOT CHECKED component record and replay: the check ran without --summary" in lines


def test_a_read_only_run_reads_only_what_it_leaves(run, standins, capsys) -> None:
    run.steps = [step("health", "healthy"), step("list", "1 todo(s)")]
    run.actions = set()
    run.mail = []
    run.spans = {"GET /api/todos": SERVICE}

    code, lines = checked(run, capsys, "--read-only")

    assert code == 0, lines
    assert "PASS component configuration" in lines
    assert "PASS component trace" in lines
    assert f"PASS spans a span of the run: trace {TRACE}" in lines
    assert "NOT CHECKED component PostgreSQL: a read-only run takes no action" in lines


def test_a_read_only_run_with_no_span_fails(run, standins, capsys) -> None:
    run.steps = [step("health", "healthy")]
    run.spans = {}

    code, lines = checked(run, capsys, "--read-only")

    assert code == 1, lines
    assert f"spans a span of the run: not found for trace {TRACE}" in of(lines, "FAIL")
    assert any(line.startswith("FAIL component trace:") for line in lines)


def test_the_query_api_gives_logs_metrics_and_spans(run, signoz, capsys) -> None:
    code, lines = checked(run, capsys)

    # Non-SigNoz readers (openpanel, mail, prefect, llm_replay) are unset -> CANNOT TELL (exit 3).
    assert code == 3, lines
    for signal in ("logs", "metrics"):
        for action in EVERY_OPERATION:
            assert f"PASS {signal} {action}" in lines
    assert f"PASS spans {check.REMINDER_SPAN}" in lines
    assert "PASS component log" in lines
    assert "PASS component trace" in lines
    assert "PASS component metric" in lines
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
        (
            lambda run: run.spans.update({check.REMINDER_SPAN: SERVICE}),
            [f"spans {check.REMINDER_SPAN}: not found for trace {TRACE}"],
        ),
    ],
)
def test_what_the_query_api_does_not_hold_fails(run, signoz, capsys, damage, failed) -> None:
    damage(run)

    code, lines = checked(run, capsys)

    non_comp_fails = [line for line in of(lines, "FAIL") if not line.startswith("component ")]
    assert code == 1 and non_comp_fails == failed, lines


def test_a_store_that_ignores_the_filters_proves_nothing(run, signoz, capsys) -> None:
    run.ignores_filters = True

    code, lines = checked(run, capsys)

    unread = [line for line in of(lines, "CANNOT TELL") if not line.startswith("component ")]
    assert code == 3, lines
    assert {"logs", "metrics", "spans"} <= {line.split()[0] for line in unread}
    assert any("answers for a run that does not exist" in line for line in unread)


def test_more_lines_than_one_query_reads_cannot_tell_what_is_missing(
    run, signoz, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(check, "SIGNOZ_ROWS", 2)

    code, lines = checked(run, capsys)

    unread = [
        line
        for line in of(lines, "CANNOT TELL")
        if line.startswith("logs ") and "more than 2 lines match" in line
    ]
    assert code == 3 and not of(lines, "FAIL"), lines
    assert len(unread) == len(EVERY_OPERATION) - 2


@pytest.mark.parametrize("status", [401, 302])
def test_a_refused_query_cannot_tell_and_follows_no_redirect(run, signoz, capsys, status) -> None:
    run.statuses["/api/v5/query_range"] = status

    code, lines = checked(run, capsys)

    assert code == 3 and not of(lines, "FAIL"), lines
    unread = [
        line for line in of(lines, "CANNOT TELL") if line.split()[0] in {"logs", "metrics", "spans"}
    ]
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

    code, lines = checked(run, capsys)

    unread = [
        line
        for line in of(lines, "CANNOT TELL")
        if line.split()[0].rstrip(":") in {"logs", "metrics", "spans"}
    ]
    assert code == 3 and not of(lines, "FAIL"), lines
    assert unread and all(why in line for line in unread), lines
    signals = {line.split()[0].rstrip(":") for line in unread}
    assert signals == {"logs", "metrics", "spans"}, lines


def test_a_variable_of_the_journey_that_is_wrong_cannot_tell(monkeypatch, capsys) -> None:
    monkeypatch.setenv("JOURNEY_ADDRESS", "one-address@example.com")

    code = check.main(["http://127.0.0.1:9", "--read-only"])

    out = capsys.readouterr().out
    assert code == 3, out
    assert "CANNOT TELL journey: JOURNEY_ADDRESS" in out
    assert "one-address" not in out
