"""The stand-ins, read as their clients read them: over HTTP and on the command line."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from pydantic import BaseModel
from pydantic_ai import models

from infra2_sdk.analytics import track_event
from infra2_sdk.llm import LlmSettings, create_llm_agent

CLI = [sys.executable, "-m", "infra2_sdk.testkit"]


@contextmanager
def receiver(kind: str, *args: str, **env: str) -> Iterator[str]:
    """One receiver in its own process, as the compose file runs it; yields its base URL."""
    with subprocess.Popen(
        [*CLI, "serve", kind, "--port", "0", *args],
        stdout=subprocess.PIPE,
        text=True,
        env=os.environ | env,
    ) as process:
        try:
            port = re.search(r"port (\d+)", process.stdout.readline()).group(1)
            yield f"http://127.0.0.1:{port}"
        finally:
            process.kill()


def post(url: str, body: bytes, headers: dict[str, str]) -> int:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def get(url: str) -> object:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read())


def test_openpanel_takes_the_event_of_the_sdk_and_refuses_a_broken_one() -> None:
    event = json.dumps({"type": "track", "payload": {"name": "made"}}).encode()
    client = {"openpanel-client-id": "c1"}
    with receiver("openpanel") as url:
        assert track_event("made", client_id="c1", api_url=url, background=False) is True
        assert post(f"{url}/track", event, {}) == 401
        assert post(f"{url}/events", event, client) == 404
        assert post(f"{url}/track", b"name=made", client) == 400
        assert post(f"{url}/track", b'{"type": "track", "payload": {}}', client) == 400
        seen = get(f"{url}/received")
        assert [e["body"]["payload"]["name"] for e in seen["accepted"]] == ["made"]
        assert [e["path"] for e in seen["refused"]] == ["/track", "/events", "/track", "/track"]
        assert get(f"{url}/healthcheck") == {"ok": True}


class Summary(BaseModel):
    headline: str


async def test_the_model_answers_a_real_client_with_the_given_text(monkeypatch) -> None:
    # Another test module turns real requests off for the whole run.
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    answer = '{"headline": "from the stand-in"}'
    with receiver("llm", TESTKIT_LLM_ANSWER=answer) as url:
        settings = LlmSettings(provider="zai", api_key="k", small_model="m", base_url=f"{url}/v1")

        def agent(**kwargs: object):
            return create_llm_agent("testkit.check", role="small", settings=settings, **kwargs)

        assert (await agent(output_type=Summary).run("hi")).output.headline == "from the stand-in"
        async with agent().run_stream("hi") as run:
            assert await run.get_output() == answer
        asked = get(f"{url}/received")["accepted"]
        assert [bool(a["body"].get("stream")) for a in asked] == [False, True]


@pytest.mark.parametrize(
    ("headers", "body", "status"),
    [
        ({}, {"model": "m", "messages": [{"role": "user"}]}, 401),
        ({"Authorization": "Bearer "}, {"model": "m", "messages": [{"role": "user"}]}, 401),
        ({"Authorization": "Bearer k"}, {"messages": [{"role": "user"}]}, 400),
        ({"Authorization": "Bearer k"}, {"model": "m", "messages": []}, 400),
        ({"Authorization": "Bearer k"}, {"model": "m", "messages": [{}]}, 400),
        ({"Authorization": "Bearer k"}, [], 400),
    ],
)
def test_the_model_refuses_what_a_provider_refuses(
    headers: dict[str, str], body: object, status: int
) -> None:
    with receiver("llm") as url:
        assert post(f"{url}/v1/chat/completions", json.dumps(body).encode(), headers) == status


def test_the_collector_file_reads_as_service_and_signal(tmp_path: Path) -> None:
    def batch(key: str, service: str) -> str:
        attributes = [{"key": "service.name", "value": {"stringValue": service}}]
        return json.dumps({key: [{"resource": {"attributes": attributes}}]})

    file = tmp_path / "signals.jsonl"
    with receiver("otlp", "--signals-file", str(file)) as url:
        assert get(f"{url}/signals") == {}
        lines = [batch("resourceSpans", "web"), batch("resourceLogs", "web")]
        lines += [batch("resourceMetrics", "worker"), '{"resourceSpans": [']
        file.write_text("\n".join(lines), encoding="utf-8")
        assert get(f"{url}/signals") == {"web": ["logs", "traces"], "worker": ["metrics"]}
        assert post(f"{url}/v1/traces", b"{}", {}) == 404


def test_the_commands_run_compose_on_the_file_of_the_package(tmp_path: Path) -> None:
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "$@"\n', encoding="utf-8")
    docker.chmod(0o755)
    env = os.environ | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    def run(*args: str) -> str:
        return subprocess.run(
            [*CLI, *args], capture_output=True, text=True, check=True, env=env
        ).stdout.strip()

    compose_file = run("compose-file")
    assert Path(compose_file).is_file()
    prefix = f"compose --project-name infra2-testkit --file {compose_file}"
    assert run("up", "otlp", "s3") == f"{prefix} up --detach --wait otlp-signals s3"
    assert run("down") == f"{prefix} --profile prefect down --volumes"
    refused = subprocess.run([*CLI, "up", "mysql"], capture_output=True, text=True, check=False)
    assert refused.returncode == 2 and "mysql" in refused.stderr
