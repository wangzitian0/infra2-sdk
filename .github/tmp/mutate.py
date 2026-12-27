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
    "wrong S3 secret": (
        "      <<: *s3\n",
        "      <<: *s3\n      S3_SECRET_KEY: wrong-secret\n",
    ),
}
KEEP = ("AssertionError", "SystemExit", "stack:", "canary check s3", "refused POST", "assert ")

original = COMPOSE.read_text()
for name, (before, after) in MUTATIONS.items():
    assert original.count(before) == 1, name
    COMPOSE.write_text(original.replace(before, after))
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
    assert run.returncode != 0, f"{name}: the stack check stayed green"
COMPOSE.write_text(original)
