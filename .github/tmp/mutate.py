"""Temporary: break one thing at a time and keep what the stack check says."""

import os
import subprocess
from pathlib import Path

COMPOSE = Path("canary/todo/compose.yaml")
MUTATIONS = {
    "wrong OTLP endpoint": (
        "OTEL_EXPORTER_OTLP_ENDPOINT: http://otlp:4318\n      OTEL_SERVICE_NAME: platform-todo\n",
        "OTEL_EXPORTER_OTLP_ENDPOINT: http://otlp:4999\n      OTEL_SERVICE_NAME: platform-todo\n",
    ),
    "missing OpenPanel client id": (
        "OPENPANEL_CLIENT_ID: local-canary-client",
        'OPENPANEL_CLIENT_ID: ""',
    ),
    "wrong OpenPanel path": (
        "OPENPANEL_API_URL: http://openpanel:4400\n",
        "OPENPANEL_API_URL: http://openpanel:4400/api\n",
    ),
    "OpenPanel client id that the receiver does not take": (
        "TESTKIT_OPENPANEL_CLIENT_ID=local-canary-client",
        "TESTKIT_OPENPANEL_CLIENT_ID=another-client",
    ),
    "wrong model key": ("LLM_API_KEY: local-test-llm-key", "LLM_API_KEY: wrong-key"),
    "wrong S3 secret": (
        "      <<: *s3\n",
        "      <<: *s3\n      S3_SECRET_KEY: wrong-secret\n",
    ),
}
KEEP = ("AssertionError", "SystemExit", "stack:", "canary check s3", "refused POST", "assert ")

ENV = Path("canary/todo/testkit.env")
for name, (before, after) in MUTATIONS.items():
    target = ENV if before.startswith("TESTKIT_") else COMPOSE
    original = target.read_text()
    assert original.count(before) == 1, name
    target.write_text(original.replace(before, after))
    run = subprocess.run(
        ["uv", "run", "--no-sync", "python", "canary/todo/stack_check.py"],
        capture_output=True,
        text=True,
        env=os.environ | {"SKIP_COMPOSE_BUILD": "1"},
    )
    output = run.stdout + run.stderr
    print(f"::group::{name}\n{output}\n::endgroup::")
    lines = output.splitlines()
    kept = [line[:300] for line in lines if any(word in line for word in KEEP)]
    text = "\n".join([f"exit {run.returncode}", *kept[-14:], "tail:", *lines[-4:]])[:3000]
    escaped = text.replace("%", "%25").replace("\n", "%0A")
    print(f"::notice title={name}::{escaped}")
    target.write_text(original)
    assert run.returncode != 0, f"{name}: the stack check stayed green"
