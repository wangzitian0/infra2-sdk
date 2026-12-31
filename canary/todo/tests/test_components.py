"""Pin the 17-component matrix in `components.py` against `journey.py`, `check.py`, and manifest."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from components import ALL_READ_BACKS, COMPONENTS, missing_component_variables

TODO_DIR = Path(__file__).resolve().parents[1]

EXPECTED_COMPONENTS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("configuration", ("health",), ()),
    ("PostgreSQL", ("create", "list", "update", "delete_todo"), ()),
    ("Redis", ("session_start", "session_view", "session_end"), ()),
    ("S3", ("avatar_upload", "avatar_download", "avatar_link", "avatar_delete"), ()),
    (
        "accounts",
        (
            "register",
            "login",
            "bearer_auth",
            "api_key_auth",
            "change_password",
            "sign_out_everywhere",
            "sign_in_limit",
            "logout",
            "account_delete",
        ),
        (),
    ),
    ("account mails", ("verify_email", "reset_password"), ("account_mails",)),
    ("social sign-in", ("oauth_login",), ()),
    ("model call", ("summary",), ()),
    ("record and replay", (), ("llm_replay",)),
    ("job on demand", ("remind",), ()),
    ("scheduled job", (), ("scheduled_job",)),
    ("notification", ("remind", "reminder"), ("mail",)),
    ("log", (), ("logs",)),
    ("trace", (), ("spans",)),
    ("metric", (), ("metrics",)),
    ("product event", (), ("events",)),
    ("browser trace and event", (), ("browser",)),
)


def _journey_step_names() -> set[str]:
    tree = ast.parse((TODO_DIR / "journey.py").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "step"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.add(node.args[0].value)
    return names


def test_components_list_matches_pinned_contract() -> None:
    actual = tuple((item.name, item.steps, item.read_backs) for item in COMPONENTS)
    assert actual == EXPECTED_COMPONENTS
    assert len(COMPONENTS) == 17


def test_each_component_has_steps_or_read_backs_and_declared_variables() -> None:
    manifest = json.loads((TODO_DIR / "env.manifest.json").read_text(encoding="utf-8"))
    declared = {field["env"] for field in manifest["fields"]}
    journey_steps = _journey_step_names()
    known_read_backs = {
        "events",
        "logs",
        "metrics",
        "spans",
        "mail",
        "account_mails",
        "scheduled_job",
        "llm_replay",
        "browser",
    }

    for component in COMPONENTS:
        assert component.steps or component.read_backs, component.name
        assert component.variables, component.name
        assert set(component.steps) <= journey_steps, (component.name, component.steps)
        assert set(component.read_backs) <= known_read_backs, (component.name, component.read_backs)
        missing_from_manifest = sorted(set(component.variables) - declared)
        assert not missing_from_manifest, (component.name, missing_from_manifest)

    assert known_read_backs == ALL_READ_BACKS


def test_account_mails_requires_mail_channel_in_notify_urls() -> None:
    account_mails = next(c for c in COMPONENTS if c.name == "account mails")
    base = {
        "APP_PUBLIC_URL": "http://127.0.0.1:8000",
        "AUTH_TOKEN_SECRET": "s" * 32,
        "NOTIFY_URLS": "reminder=json://mail:8025/received",
    }
    assert missing_component_variables(account_mails, base) == ("NOTIFY_URLS",)
    with_mail = base | {"NOTIFY_URLS": "mail=mailto://mail:1025?from=a@b&to=c@d"}
    assert missing_component_variables(account_mails, with_mail) == ()
    bad_scheme = base | {"NOTIFY_URLS": "mail=http://not-mail.example"}
    assert missing_component_variables(account_mails, bad_scheme) == ("NOTIFY_URLS",)


def test_every_testkit_standin_has_a_component_entry() -> None:
    import yaml

    testkit = yaml.safe_load(
        (TODO_DIR.parents[1] / "src/infra2_sdk/data/testkit.yaml").read_text(encoding="utf-8")
    )
    standin_names = set(testkit["services"]) - {"otlp-signals"}
    all_vars = {var for comp in COMPONENTS for var in comp.variables}
    required_var_for_service = {
        "postgres": "DATABASE_URL",
        "redis": "REDIS_URL",
        "s3": "S3_ENDPOINT",
        "otlp": "OTEL_EXPORTER_OTLP_ENDPOINT",
        "openpanel": "OPENPANEL_API_URL",
        "llm": "LLM_API_KEY",
        "prefect": "PREFECT_API_URL",
        "mail": "NOTIFY_URLS",
        "oauth": "GOOGLE_OAUTH_CLIENT_ID",
    }
    assert set(required_var_for_service) == standin_names
    assert set(required_var_for_service.values()) <= all_vars
