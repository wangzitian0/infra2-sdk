"""Black-box tests for `infra2_sdk.config` tiers, manifests, redaction registration, and CLI."""

from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field, SecretStr

from infra2_sdk.config import (
    EnvironmentManifest,
    EnvironmentTier,
    RuntimeEnvKey,
    assert_env,
    resolve_tier,
)
from infra2_sdk.telemetry import Telemetry, redact


def _run_config_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["infra2_sdk.config", *argv])
    try:
        runpy.run_module("infra2_sdk.config", run_name="__main__")
        return 0
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 0


def test_resolve_tier_all_canonical_aliases_and_preview_slots() -> None:
    assert resolve_tier("local") is EnvironmentTier.LOCAL_DEV
    assert resolve_tier("dev") is EnvironmentTier.LOCAL_DEV
    assert resolve_tier("test") is EnvironmentTier.LOCAL_TEST
    assert resolve_tier("test", github_actions=True) is EnvironmentTier.GITHUB_CI
    assert resolve_tier("sandbox") is EnvironmentTier.SANDBOX
    assert resolve_tier("sandbox", github_actions=True) is EnvironmentTier.SANDBOX
    assert resolve_tier("github_ci") is EnvironmentTier.GITHUB_CI
    assert resolve_tier("branch-main") is EnvironmentTier.PREVIEW
    assert resolve_tier("branch-feat-x") is EnvironmentTier.PREVIEW
    assert resolve_tier("branch_main") is EnvironmentTier.PREVIEW
    assert resolve_tier("staging") is EnvironmentTier.STAGING
    assert resolve_tier("prod") is EnvironmentTier.PRODUCTION
    assert resolve_tier(EnvironmentTier.PRODUCTION) is EnvironmentTier.PRODUCTION

    with pytest.raises(TypeError):
        resolve_tier(123)  # type: ignore[arg-type]
    for bad_env in (
        "qa-unknown",
        "canary",
        "branch-",
        "branch_",
        "branch--bad",
        "commit-abcdef1",
        "tag-v1-2-3",
        "canary-preview",
        "preview/canary_preview",
        "preview/branch-main",
        "preview/",
        "preview/production",
        "pr",
        "pr-42",
        "pr_42",
    ):
        with pytest.raises(ValueError, match="unknown environment"):
            resolve_tier(bad_env)


def test_manifest_from_model_fingerprint_and_offline_validation(tmp_path: Path) -> None:
    class _AppSettings(BaseModel):
        model_config = {"env_prefix": "APP_"}

        port: int = Field(default=8000, description="Listen port")
        api_key: SecretStr = Field(description="Upstream token")
        aliased: str = Field(default="a", alias="lowercase_alias")
        optional_flag: str = Field(default="", json_schema_extra={"empty_ok": True})
        dev_default_req: str = Field(
            default="local-secret",
            json_schema_extra={"required": True, "sensitive": True, "source": "external"},
        )
        prod_token: str = Field(
            default="",
            json_schema_extra={
                "empty_ok": True,
                "required_in": ["staging", "production"],
                "source": "external",
            },
        )

    with pytest.raises(TypeError, match="BaseModel"):
        EnvironmentManifest.from_model(dict)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="unknown settings fields"):
        EnvironmentManifest.from_model(
            _AppSettings, overrides={"no_such_field": {"required": True}}
        )

    with pytest.raises(ValueError, match="unknown field attributes"):
        EnvironmentManifest.from_model(_AppSettings, overrides={"port": {"requried": True}})

    m1 = EnvironmentManifest.from_model(
        _AppSettings,
        source="app-settings",
        overrides={
            "api_key": {"env": "LLM_API_KEY"},
        },
    )
    assert m1.contract_version == 3
    by_env = {f.env: f for f in m1.fields}
    assert by_env["APP_PORT"].has_default is True
    assert by_env["APP_DEV_DEFAULT_REQ"].required is True
    assert by_env["APP_DEV_DEFAULT_REQ"].has_default is True
    assert by_env["APP_DEV_DEFAULT_REQ"].sensitive is True
    field_cls = m1.fields[0].__class__
    assert set(field_cls.model_fields) == {
        "field",
        "env",
        "required",
        "required_in",
        "has_default",
        "sensitive",
        "empty_ok",
        "group",
        "description",
        "source",
    }
    assert by_env["APP_PROD_TOKEN"].required_in == (
        EnvironmentTier.STAGING,
        EnvironmentTier.PRODUCTION,
    )
    assert "LOWERCASE_ALIAS" in by_env
    assert by_env["LLM_API_KEY"].sensitive is True
    assert m1.validate_offline() == []

    # Legacy preview_exclude & unknown keys are always rejected.
    compat_payload = m1.to_dict()
    compat_payload["fields"][0]["preview_exclude"] = True
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        EnvironmentManifest.from_dict(compat_payload)

    rejected_payload = m1.to_dict()
    rejected_payload["fields"][0]["unknown_extra_attr"] = False
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        EnvironmentManifest.from_dict(rejected_payload)

    legacy_payload = m1.to_dict()
    for item in legacy_payload["fields"]:
        item.pop("required_in", None)
    legacy_loaded = EnvironmentManifest.from_dict(legacy_payload)
    assert all(f.required_in == () for f in legacy_loaded.fields)

    env_a = {"APP_PORT": " 8000 ", "LLM_API_KEY": "secret-1"}
    env_b = {"APP_PORT": "8000", "LLM_API_KEY": "secret-1"}
    assert m1.fingerprint(env_a) == m1.fingerprint(env_b)
    assert m1.fingerprint(env_a) != m1.fingerprint(
        {"APP_PORT": "8000", "LLM_API_KEY": " secret-1 "}
    )

    out_file = tmp_path / "env.manifest.json"
    out_file.write_text(m1.to_json(), encoding="utf-8")
    loaded = EnvironmentManifest.from_file(out_file)
    assert loaded == m1

    bad_payload: dict[str, Any] = m1.to_dict()
    bad_payload["contract_version"] = True
    with pytest.raises(ValueError, match="integer"):
        EnvironmentManifest.from_dict(bad_payload)
    bad_payload["contract_version"] = 2
    with pytest.raises(ValueError, match="unsupported"):
        EnvironmentManifest.from_dict(bad_payload)


def test_offline_validation_shared_env_and_field_invariants() -> None:
    bad = EnvironmentManifest.from_dict(
        {
            "source": "bad-shared",
            "fields": [
                {"field": "db", "env": "database_url", "sensitive": False},
                {"field": "bad_key", "env": "bad-name", "required": True},
                {
                    "field": "leaky",
                    "env": "CUSTOM_SECRET",
                    "sensitive": True,
                    "required": False,
                    "has_default": True,
                    "empty_ok": False,
                },
            ],
        }
    )
    issues = bad.validate_offline()
    assert any("canonical spelling DATABASE_URL" in msg for msg in issues)
    assert any("database_url" in msg and "sensitive=True" in msg for msg in issues)
    assert any("uppercase POSIX identifier" in msg for msg in issues)
    assert any("CUSTOM_SECRET" in msg and "required or empty_ok" in msg for msg in issues)

    with pytest.raises(ValueError, match="empty_ok"):
        EnvironmentManifest.from_dict(
            {
                "source": "bad",
                "fields": [{"field": "x", "env": "X_VAR", "required": True, "empty_ok": True}],
            }
        )
    with pytest.raises(ValueError, match="non-empty"):
        EnvironmentManifest.from_dict(
            {"source": "bad", "fields": [{"field": "   ", "env": "X_VAR"}]}
        )
    with pytest.raises(ValueError, match="source"):
        EnvironmentManifest(source="   ", fields=())


def test_assert_env_enforces_required_and_registers_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PROCESS_SECRET_TOKEN", "proc-secret-keep-999")
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "svc",
            "fields": [
                {
                    "field": "service",
                    "env": RuntimeEnvKey.OTEL_SERVICE_NAME.value,
                    "required": True,
                },
                {
                    "field": "custom_secret",
                    "env": "MY_SERVICE_SECRET",
                    "sensitive": True,
                    "empty_ok": True,
                    "source": "external",
                },
            ],
        }
    )

    with pytest.raises(FileNotFoundError):
        assert_env(tmp_path / "does-not-exist.json", {})

    with pytest.raises(ValueError, match="OTEL_SERVICE_NAME"):
        assert_env(manifest, {})

    with pytest.raises(ValueError, match="OTEL_SERVICE_NAME"):
        assert_env(manifest, {"OTEL_SERVICE_NAME": "   "})

    res = assert_env(
        manifest,
        {"OTEL_SERVICE_NAME": "svc", "MY_SERVICE_SECRET": "ultra-secret-value-991"},
    )
    assert res is manifest
    # Custom environ registers declared secrets cleanly; environ=None reads os.environ.
    assert "ultra-secret-value-991" not in redact("leaked: ultra-secret-value-991")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "svc")
    assert_env(manifest)
    assert "proc-secret-keep-999" not in redact("leaked: proc-secret-keep-999")
    invalid_manifest = EnvironmentManifest.from_dict(
        {
            "source": "bad-online",
            "fields": [
                {"field": "db", "env": "DATABASE_URL", "sensitive": False, "required": True}
            ],
        }
    )
    with pytest.raises(ValueError, match="sensitive=True"):
        assert_env(invalid_manifest, {"DATABASE_URL": "postgresql://u:p@h:5432/db"})


def test_a_later_assert_env_or_telemetry_init_keeps_the_earlier_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "svc",
            "fields": [
                {
                    "field": "token",
                    "env": "MY_SERVICE_SECRET",
                    "sensitive": True,
                    "required": True,
                    "source": "external",
                }
            ],
        }
    )
    process_secret = "process-secret-kept-4471"
    custom_secret = "custom-environ-secret-5582"
    third_secret = "third-environ-secret-6693"
    monkeypatch.setenv("MY_SERVICE_SECRET", process_secret)
    assert_env(manifest)
    assert process_secret not in redact(f"leak {process_secret}")

    # A second call with another environ adds its values and drops none.
    assert_env(manifest, {"MY_SERVICE_SECRET": custom_secret})
    scrubbed = redact(f"leak {process_secret} and {custom_secret}")
    assert process_secret not in scrubbed and custom_secret not in scrubbed

    # The start of the telemetry reads only the process variables, and drops none either.
    with Telemetry.init("svc", log_level=None):
        scrubbed = redact(f"leak {process_secret} and {custom_secret}")
    assert process_secret not in scrubbed and custom_secret not in scrubbed

    # A third environ still leaves the first two masked.
    assert_env(manifest, {"MY_SERVICE_SECRET": third_secret})
    scrubbed = redact(f"leak {process_secret} {custom_secret} {third_secret}")
    assert not {process_secret, custom_secret, third_secret} & set(scrubbed.split())


UPSTREAM = "https://api.partner.example/v2"


def _declare(env: dict[str, str], *, secret: tuple[str, ...] = ()) -> EnvironmentManifest:
    """A manifest that declares each variable of ``env``."""
    return EnvironmentManifest.from_dict(
        {
            "source": "svc",
            "fields": [
                {
                    "field": name.lower(),
                    "env": name,
                    "sensitive": name in secret,
                    "empty_ok": True,
                    "source": "external" if name in secret else "platform",
                }
                for name in env
            ],
        }
    )


def test_a_declared_value_prints_its_key_and_not_its_value() -> None:
    env = {"UPSTREAM_API_URL": UPSTREAM, "MY_SERVICE_SECRET": "ultra-secret-value-991"}
    assert_env(_declare(env, secret=("MY_SERVICE_SECRET",)), env)

    assert redact(f"GET {UPSTREAM}/items failed") == "GET [REDACTED:UPSTREAM_API_URL]/items failed"
    assert redact(ValueError(f"cannot reach {UPSTREAM}")) == (
        "ValueError: cannot reach [REDACTED:UPSTREAM_API_URL]"
    )
    assert redact("pw ultra-secret-value-991") == "pw [REDACTED:MY_SERVICE_SECRET]"
    # A hit by pattern or by an extra value has no variable: it stays plain.
    assert redact("Bearer abcdefghijkl1234") == "[REDACTED]"
    assert redact("x extra-value-77", extra_secrets=("extra-value-77",)) == "x [REDACTED]"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("mail partner.example.com down", "mail [REDACTED:PARTNER_DOMAIN] down"),
        ("see partner.example.com.", "see [REDACTED:PARTNER_DOMAIN]."),
        ("(partner.example.com)", "([REDACTED:PARTNER_DOMAIN])"),
        ("api.partner.example.com", "api.[REDACTED:PARTNER_DOMAIN]"),
        ("partner.example.com-eu", "[REDACTED:PARTNER_DOMAIN]-eu"),
        ("连接partner.example.com失败", "连接[REDACTED:PARTNER_DOMAIN]失败"),
        ("read /data/exports/2026/file", "read [REDACTED:EXPORT_DIR]/file"),
        # An e-mail address is left to the e-mail pass: its local part does not stay.
        ("contact bob.smith@partner.example.com now", "contact [EMAIL] now"),
        # A letter, a digit or "_" touches the value: it is not a whole token.
        ("partner.example.company", "partner.example.company"),
        ("xpartner.example.com", "xpartner.example.com"),
        ("partner.example.com_x", "partner.example.com_x"),
        ("/mnt/data/exports/2026/file", "/mnt/data/exports/2026/file"),
        ("File canary-todo/app.py", "File canary-todo/app.py"),
        ("a key canary-todo/ here", "a key [REDACTED:KEY_PREFIX] here"),
        # One plain word, one number, and a short value are never hidden.
        ("connect to localhost:5432 failed", "connect to localhost:5432 failed"),
        ("running in production", "running in production"),
        ("order 123456789012 shipped", "order 123456789012 shipped"),
        ("pick host-a", "pick host-a"),
    ],
)
def test_a_declared_value_is_hidden_as_a_whole_token_only(text: str, expected: str) -> None:
    env = {
        "PARTNER_DOMAIN": "partner.example.com",
        "EXPORT_DIR": "/data/exports/2026",
        "KEY_PREFIX": "canary-todo/",
        "DB_HOST": "localhost",
        "TIER_NAME": "production",
        "ORDER_NUMBER": "123456789012",
        "SHORT_HOST": "host-a",
    }
    assert_env(_declare(env), env)
    assert redact(text) == expected


@pytest.mark.parametrize("order", [("A_ENDPOINT", "B_ENDPOINT"), ("B_ENDPOINT", "A_ENDPOINT")])
def test_two_variables_with_one_value_print_the_name_that_sorts_first(
    order: tuple[str, str],
) -> None:
    env = dict.fromkeys(order, "https://shared.partner.example")
    assert_env(_declare(env), env)
    assert redact("to https://shared.partner.example now") == "to [REDACTED:A_ENDPOINT] now"


def test_a_secret_is_hidden_wherever_it_stands_and_the_longer_one_goes_first() -> None:
    env = {
        "A_TOKEN": "bcdefghij",
        "B_TOKEN": "zzabcdef",
        "C_TOKEN": "[REDACTED]xyz12345",
        "D_TOKEN": "secret-value-77",
    }
    assert_env(_declare(env, secret=tuple(env)), env)
    # No whole-token rule on the secret tier: a neighbour of any kind does not save the value.
    assert redact("xsecret-value-77y 连接secret-value-77失败") == (
        "x[REDACTED:D_TOKEN]y 连接[REDACTED:D_TOKEN]失败"
    )
    # Overlap: the longer secret goes first, the shorter one keeps what is left of it.
    assert redact("zzabcdefghij") == "zza[REDACTED:A_TOKEN]"
    # A secret that starts like a placeholder is hidden whole.
    assert redact("val [REDACTED]xyz12345 end") == "val [REDACTED:C_TOKEN] end"


@pytest.mark.parametrize("order", [("A_TOKEN", "Z_TOKEN"), ("Z_TOKEN", "A_TOKEN")])
def test_equal_length_secrets_that_overlap_go_in_the_order_of_their_values(
    order: tuple[str, str],
) -> None:
    """Not in the order of the environment and not in the order of the names: the text has the
    same masks on each run."""
    values = {"Z_TOKEN": "abcdefgh1", "A_TOKEN": "bcdefgh12"}
    env = {name: values[name] for name in order}
    assert_env(_declare(env, secret=tuple(env)), env)
    assert redact("abcdefgh12") == "[REDACTED:Z_TOKEN]2"


def test_a_secret_that_equals_a_piece_of_a_placeholder_does_not_cut_it() -> None:
    env = {"X_TOKEN": "abcdefghijklm", "Y_PASSWORD": "REDACTED"}
    assert_env(_declare(env, secret=tuple(env)), env)
    assert redact("abcdefghijklm REDACTED") == "[REDACTED:X_TOKEN] [REDACTED:Y_PASSWORD]"


@pytest.mark.parametrize(
    "order", [("abc", "bcde", "a"), ("a", "bcde", "abc"), ("bcde", "a", "abc")]
)
def test_extra_values_go_one_after_the_other_longest_first(order: tuple[str, ...]) -> None:
    """One regex over all of them takes the leftmost match and leaves part of an overlapping
    value (`[REDACTED]de` for the first text)."""
    assert redact("abcde", extra_secrets=order) == "[REDACTED][REDACTED]"
    assert redact("abcd", extra_secrets=("ab", "bcd")) == "a[REDACTED]"
    # An extra value that is a piece of a placeholder does not cut it.
    assert redact("[REDACTED:A_TOKEN] pw", extra_secrets=("A_TOKEN", "pw")) == (
        "[REDACTED:A_TOKEN] [REDACTED]"
    )


def test_equal_length_extra_values_that_overlap_go_in_the_order_of_their_values() -> None:
    """The extra values are a set: the order of the call, and the order of a set of strings,
    which changes with the hash seed, must not decide which one keeps its tail."""
    pairs = [("ab", "bc"), ("de", "ef"), ("gh", "hi"), ("kl", "lm"), ("mn", "no"), ("pq", "qr")]
    for first, second in pairs:
        for given in ((first, second), (second, first)):
            assert redact(first + second[-1], extra_secrets=given) == f"[REDACTED]{second[-1]}"


def test_an_empty_extra_value_hides_nothing() -> None:
    assert redact("abc", extra_secrets=("",)) == "abc"
    assert redact("abc b", extra_secrets=("", "b")) == "a[REDACTED]c [REDACTED]"


def test_a_value_that_a_secret_variable_also_holds_is_a_secret() -> None:
    env = {
        "A_ENDPOINT": "https://shared.partner.example",
        "Z_SERVICE_TOKEN": "https://shared.partner.example",
    }
    assert_env(_declare(env, secret=("Z_SERVICE_TOKEN",)), env)
    assert redact("to https://shared.partner.example/x") == "to [REDACTED:Z_SERVICE_TOKEN]/x"


def test_a_declared_value_inside_a_longer_one_does_not_cut_the_longer_one() -> None:
    env = {"BASE_URL": "https://api.partner.example", "VERSIONED_URL": f"{UPSTREAM}"}
    assert_env(_declare(env), env)
    assert redact(f"a {UPSTREAM} b https://api.partner.example c") == (
        "a [REDACTED:VERSIONED_URL] b [REDACTED:BASE_URL] c"
    )


def test_the_identity_variables_and_their_copies_stay_in_the_logs() -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    env = {
        "GIT_COMMIT_SHA": sha,
        "SERVICE_VERSION": "release-2026-12-18",
        "OTEL_SERVICE_NAME": "platform-todo-api",
        # The Canary repeats the service name in an own variable.
        "CANARY_SERVICE_NAME": "platform-todo-api",
        "UPSTREAM_API_URL": UPSTREAM,
    }
    assert_env(_declare(env), env)
    text = f"{sha} release-2026-12-18 platform-todo-api"
    assert redact(text) == text
    assert redact(UPSTREAM) == "[REDACTED:UPSTREAM_API_URL]"


def test_a_url_value_prints_its_key_although_the_url_pass_strips_it_first() -> None:
    db_url = "postgresql://app:pw-secret-123@db.internal:5432/app"
    callback = "https://hooks.partner.example/cb?token=abc123456789"
    env = {"DATABASE_URL": db_url, "CALLBACK_URL": callback}
    assert_env(_declare(env, secret=("DATABASE_URL",)), env)
    assert redact(f"connect {db_url} failed") == "connect [REDACTED:DATABASE_URL] failed"
    assert redact(f"post {callback} now") == "post [REDACTED:CALLBACK_URL] now"
    assert "pw-secret-123" not in redact("bare pw-secret-123 password")


def test_the_form_of_a_url_value_is_a_bounded_config_value_with_a_host() -> None:
    db_url = "postgresql://app:pw-secret-123@db.internal:5432/app"
    env = {"DATABASE_URL": db_url, "PROXY_URL": "https://user:pw@"}
    assert_env(_declare(env, secret=("DATABASE_URL",)), env)
    # The URL without its password is the same variable, whole token only.
    assert redact("connect postgresql://db.internal:5432/app ok") == (
        "connect [REDACTED:DATABASE_URL] ok"
    )
    assert redact("postgresql://db.internal:5432/app_staging") == (
        "postgresql://db.internal:5432/app_staging"
    )
    # A form without a host ("https://") would hide every URL: it is not registered.
    assert redact("visit https://example.com/docs") == "visit https://example.com/docs"
    assert redact("use https:// only") == "use https:// only"


def test_a_value_pass_does_not_cut_a_placeholder() -> None:
    env = {"SOME_API_TOKEN": "token-value-12345", "ECHO_NAME": "SOME_API_TOKEN"}
    assert_env(_declare(env, secret=("SOME_API_TOKEN",)), env)
    # A config value that equals the name in a placeholder, and an extra secret that is a
    # substring of it, leave the placeholder whole.
    assert redact("pw token-value-12345 and SOME_API_TOKEN") == (
        "pw [REDACTED:SOME_API_TOKEN] and [REDACTED:ECHO_NAME]"
    )
    assert redact("pw token-value-12345 TOKEN", extra_secrets=("TOKEN",)) == (
        "pw [REDACTED:SOME_API_TOKEN] [REDACTED]"
    )


def test_a_later_assert_env_keeps_the_earlier_declared_values() -> None:
    first, second = "https://first.partner.example", "https://second.partner.example"
    manifest = _declare({"UPSTREAM_API_URL": ""})
    assert_env(manifest, {"UPSTREAM_API_URL": first})
    assert_env(manifest, {"UPSTREAM_API_URL": second})
    assert redact(f"{first} {second}") == "[REDACTED:UPSTREAM_API_URL] [REDACTED:UPSTREAM_API_URL]"


def test_config_cli_export_and_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    manifest_file = tmp_path / "manifest.json"
    monkeypatch.syspath_prepend(str(repo_root / "canary" / "todo"))
    monkeypatch.setenv("CANARY_SERVICE_NAME", "cli-test")

    assert (
        _run_config_cli(
            monkeypatch,
            [
                "export",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(manifest_file),
            ],
        )
        == 0
    )
    assert json.loads(manifest_file.read_text(encoding="utf-8"))["contract_version"] == 3
    assert (
        _run_config_cli(
            monkeypatch,
            [
                "check",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(manifest_file),
            ],
        )
        == 0
    )

    # Invalid module returns clean exit 1 (no traceback).
    assert (
        _run_config_cli(
            monkeypatch, ["export", "no_such_module:Settings", "--json", str(manifest_file)]
        )
        == 1
    )

    stale_payload = json.loads(manifest_file.read_text(encoding="utf-8"))
    stale_payload["source"] = "stale"
    manifest_file.write_text(json.dumps(stale_payload), encoding="utf-8")
    assert (
        _run_config_cli(
            monkeypatch,
            [
                "check",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(manifest_file),
            ],
        )
        == 1
    )


def test_from_model_refuses_a_field_with_two_environment_names() -> None:
    from pydantic import AliasChoices

    class _TwoNames(BaseModel):
        token: str = Field(validation_alias=AliasChoices("NEW_TOKEN", "OLD_TOKEN"))

    with pytest.raises(ValueError, match="'token' has 2 environment names"):
        EnvironmentManifest.from_model(_TwoNames)

    class _OneName(BaseModel):
        token: str = Field(validation_alias=AliasChoices("ONLY_TOKEN"))

    (field,) = EnvironmentManifest.from_model(_OneName).fields
    assert field.env == "ONLY_TOKEN"


def test_from_model_include_shared_env_includes_sensitive_with_source() -> None:
    class _Svc(BaseModel):
        otel_service_name: str = Field(default="svc", alias="OTEL_SERVICE_NAME")
        custom_db: str = Field(
            alias="CUSTOM_DB", json_schema_extra={"sensitive": True, "required": True}
        )
        port: str = Field(default="8000", alias="CUSTOM_PORT")

    with pytest.raises(TypeError, match="sequence"):
        EnvironmentManifest.from_model(_Svc, include_shared_env="telemetry")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="sequence"):
        EnvironmentManifest.from_model(_Svc, include_shared_env=b"telemetry")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown shared_env group"):
        EnvironmentManifest.from_model(_Svc, include_shared_env=("telemetry", "bogus_group"))

    manifest = EnvironmentManifest.from_model(
        _Svc,
        source="svc",
        overrides={"custom_db": {"env": "DATABASE_URL"}},
        include_shared_env=("runtime_identity", "telemetry", "storage", "llm", "telemetry"),
    )
    assert manifest.validate_offline() == []
    by_env = {f.env: f for f in manifest.fields}

    # Declared fields stay intact and are not duplicated; colliding field names disambiguate.
    assert by_env["OTEL_SERVICE_NAME"].field == "otel_service_name"
    assert by_env["OTEL_SERVICE_NAME"].source == "platform"
    assert by_env["DATABASE_URL"].sensitive is True
    assert by_env["DATABASE_URL"].source == "generated"
    assert by_env["CUSTOM_PORT"].field == "port"
    assert by_env["PORT"].field == "shared_port"

    # Non-sensitive shared keys from requested groups are included with safe defaults and source.
    for non_sensitive, expected_source in (
        ("PORT", "platform"),
        ("ENVIRONMENT", "platform"),
        ("OTEL_EXPORTER_OTLP_ENDPOINT", "platform"),
        ("S3_BUCKET", "platform"),
        ("LLM_PROVIDER", "platform"),
    ):
        fld = by_env[non_sensitive]
        assert (fld.required, fld.has_default, fld.sensitive, fld.empty_ok, fld.source) == (
            False,
            True,
            False,
            True,
            expected_source,
        )
        expected_field = "shared_port" if non_sensitive == "PORT" else non_sensitive.lower()
        assert fld.field == expected_field

    # Sensitive shared keys are also included with empty_ok=True and their canonical source (#680).
    for sensitive_key, expected_source in (
        ("OTEL_EXPORTER_OTLP_HEADERS", "external"),
        ("REDIS_URL", "generated"),
        ("S3_ACCESS_KEY", "service"),
        ("S3_SECRET_KEY", "service"),
        ("LLM_API_KEY", "external"),
    ):
        fld = by_env[sensitive_key]
        assert (fld.required, fld.has_default, fld.sensitive, fld.empty_ok, fld.source) == (
            False,
            True,
            True,
            True,
            expected_source,
        )


def test_assert_env_tier_aware_code_defaults_and_fail_closed() -> None:
    class _TierSettings(BaseModel):
        jwt_secret: str = Field(
            default="local-only-jwt-secret",
            json_schema_extra={"required": True, "sensitive": True, "source": "generated"},
        )
        database_url: str = Field(json_schema_extra={"sensitive": True})

    manifest = EnvironmentManifest.from_model(_TierSettings, source="tier-app")
    assert {(f.env, f.required, f.has_default) for f in manifest.fields} == {
        ("JWT_SECRET", True, True),
        ("DATABASE_URL", True, False),
    }

    # LOCAL_DEV, LOCAL_TEST, and SANDBOX allow required+has_default to fall back to code default.
    for local_env in (
        {"ENVIRONMENT": "local_dev", "DATABASE_URL": "postgresql://u:p@h/db"},
        {"ENVIRONMENT": "dev", "DATABASE_URL": "postgresql://u:p@h/db"},
        {"ENVIRONMENT": "local_test", "DATABASE_URL": "postgresql://u:p@h/db"},
        {"ENVIRONMENT": "test", "DATABASE_URL": "postgresql://u:p@h/db"},
        {"ENVIRONMENT": "sandbox", "DATABASE_URL": "postgresql://u:p@h/db"},
    ):
        assert assert_env(manifest, local_env) is manifest
    assert (
        assert_env(manifest, {"DATABASE_URL": "postgresql://u:p@h/db"}, tier="local_dev")
        is manifest
    )
    assert (
        assert_env(
            manifest,
            {"DATABASE_URL": "postgresql://u:p@h/db"},
            tier=EnvironmentTier.LOCAL_TEST,
        )
        is manifest
    )

    # Explicitly blank env var still fails even in local_dev; required+not has_default still fails.
    with pytest.raises(ValueError, match="JWT_SECRET"):
        assert_env(
            manifest,
            {
                "ENVIRONMENT": "local_dev",
                "DATABASE_URL": "postgresql://u:p@h/db",
                "JWT_SECRET": "  ",
            },
        )
    with pytest.raises(ValueError, match="DATABASE_URL"):
        assert_env(manifest, {"ENVIRONMENT": "local_dev"})

    # Deployed tiers, GITHUB_CI (ENVIRONMENT=test with GITHUB_ACTIONS=true), and None fail closed.
    for env_dict, tier_arg in (
        ({"DATABASE_URL": "postgresql://u:p@h/db"}, None),
        (
            {
                "ENVIRONMENT": "test",
                "GITHUB_ACTIONS": "true",
                "DATABASE_URL": "postgresql://u:p@h/db",
            },
            None,
        ),
        ({"ENVIRONMENT": "preview", "DATABASE_URL": "postgresql://u:p@h/db"}, None),
        ({"ENVIRONMENT": "staging", "DATABASE_URL": "postgresql://u:p@h/db"}, None),
        ({"ENVIRONMENT": "production", "DATABASE_URL": "postgresql://u:p@h/db"}, None),
        ({"DATABASE_URL": "postgresql://u:p@h/db"}, EnvironmentTier.GITHUB_CI),
        ({"DATABASE_URL": "postgresql://u:p@h/db"}, "prod"),
    ):
        with pytest.raises(ValueError, match="JWT_SECRET"):
            assert_env(manifest, env_dict, tier=tier_arg)

    # Invalid runtime ENVIRONMENT fails closed immediately rather than skipping tier validation.
    with pytest.raises(ValueError, match="unknown environment"):
        assert_env(
            manifest,
            {"ENVIRONMENT": "unknown-env", "DATABASE_URL": "postgresql://u:p@h/db"},
        )
    with pytest.raises(ValueError, match="unknown environment"):
        assert_env(manifest, {"DATABASE_URL": "postgresql://u:p@h/db"}, tier="not-a-tier")


def test_required_in_and_tolerant_read_strict_author(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError):
        EnvironmentManifest.from_dict(
            {
                "source": "bad",
                "fields": [{"field": "x", "env": "X_VAR", "required_in": ("not_a_tier",)}],
            }
        )
    with pytest.raises(ValueError, match="sequence"):
        EnvironmentManifest.from_dict(
            {
                "source": "bad",
                "fields": [{"field": "x", "env": "X_VAR", "required_in": "production"}],
            }
        )

    manifest = EnvironmentManifest.from_dict(
        {
            "source": "tier-req",
            "fields": [
                {"field": "base", "env": "BASE_VAR", "required": True},
                {
                    "field": "prod_only",
                    "env": "PROD_SECRET",
                    "sensitive": True,
                    "empty_ok": True,
                    "required_in": ["staging", "production"],
                    "source": "external",
                },
            ],
        }
    )
    # Fail closed when manifest uses required_in and neither tier nor ENVIRONMENT is provided.
    with pytest.raises(ValueError, match="ENVIRONMENT"):
        assert_env(manifest, {"BASE_VAR": "ok"})
    # Explicit tier or ENVIRONMENT enforces required_in.
    assert_env(manifest, {"BASE_VAR": "ok"}, tier="local_dev")
    with pytest.raises(ValueError, match="PROD_SECRET"):
        assert_env(manifest, {"BASE_VAR": "ok"}, tier=EnvironmentTier.PRODUCTION)
    with pytest.raises(ValueError, match="PROD_SECRET"):
        assert_env(manifest, {"BASE_VAR": "ok", "ENVIRONMENT": "staging"})
    assert_env(
        manifest,
        {"BASE_VAR": "ok", "ENVIRONMENT": "prod", "PROD_SECRET": "top-secret-val"},
    )

    # Every read (`from_dict`, `from_file`, `assert_env` of a path) rejects unknown keys.
    future_payload = manifest.to_dict()
    future_payload["future_attr"] = "x"
    future_payload["fields"][0]["future_attr"] = "x"
    future_file = tmp_path / "future.env.manifest.json"
    future_file.write_text(json.dumps(future_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="Extra inputs"):
        EnvironmentManifest.from_dict(future_payload)
    with pytest.raises(ValueError, match="Extra inputs"):
        EnvironmentManifest.from_file(future_file)
    with pytest.raises(ValueError, match="future_attr"):
        assert_env(future_file, {"BASE_VAR": "ok"}, tier="local_dev")

    # Authoring CLI (`config check`) rejects extra fields with exit 1.
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(repo_root / "canary" / "todo"))
    canary_manifest = json.loads((repo_root / "canary" / "todo" / "env.manifest.json").read_text())
    canary_manifest["future_attr"] = "x"
    bad_canary = tmp_path / "bad.env.manifest.json"
    bad_canary.write_text(json.dumps(canary_manifest), encoding="utf-8")
    assert (
        _run_config_cli(
            monkeypatch,
            [
                "check",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(bad_canary),
            ],
        )
        == 1
    )


def test_config_cli_assert_and_include_shared_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(repo_root / "canary" / "todo"))
    shared_manifest = tmp_path / "shared.manifest.json"

    assert (
        _run_config_cli(
            monkeypatch,
            [
                "export",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--include-shared-env",
                "runtime_identity",
                "telemetry",
                "--json",
                str(shared_manifest),
            ],
        )
        == 0
    )
    exported = json.loads(shared_manifest.read_text(encoding="utf-8"))
    exported_envs = {entry["env"] for entry in exported["fields"]}
    assert {"OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_RESOURCE_ATTRIBUTES", "SERVICE_VERSION"} <= (
        exported_envs
    )
    exported_by_env = {entry["env"]: entry for entry in exported["fields"]}
    assert exported_by_env["OTEL_EXPORTER_OTLP_HEADERS"]["sensitive"] is True
    assert exported_by_env["OTEL_EXPORTER_OTLP_HEADERS"]["empty_ok"] is True
    assert exported_by_env["OTEL_EXPORTER_OTLP_HEADERS"]["source"] == "external"
    assert (
        _run_config_cli(
            monkeypatch,
            [
                "check",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--include-shared-env",
                "runtime_identity",
                "telemetry",
                "--json",
                str(shared_manifest),
            ],
        )
        == 0
    )
    assert (
        _run_config_cli(
            monkeypatch,
            [
                "check",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(shared_manifest),
            ],
        )
        == 1
    )
    capsys.readouterr()

    # assert CLI validates deployed-required variables even when ENVIRONMENT is unset/local.
    tier_manifest = EnvironmentManifest.from_dict(
        {
            "source": "cli-assert-test",
            "fields": [
                {"field": "base", "env": "BASE_VAR", "required": True},
                {
                    "field": "sec_agent",
                    "env": "SEC_USER_AGENT",
                    "required": False,
                    "has_default": True,
                    "required_in": ["preview", "staging", "production"],
                    "source": "platform",
                },
                {
                    "field": "db",
                    "env": "DATABASE_URL",
                    "sensitive": True,
                    "required": True,
                    "source": "generated",
                },
            ],
        }
    )
    assert_path = tmp_path / "assert.manifest.json"
    assert_path.write_text(tier_manifest.to_json(), encoding="utf-8")

    monkeypatch.setenv("BASE_VAR", "ok")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret-assert-pw@db:5432/app")
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)

    assert _run_config_cli(monkeypatch, ["assert", str(assert_path), "--tier", "local_dev"]) == 0

    # --deployed clamps unset, invalid, or local/sandbox ENVIRONMENT tiers to production.
    for env_val in (None, "dev", "sandbox", "unknown-env"):
        if env_val is None:
            monkeypatch.delenv("ENVIRONMENT", raising=False)
        else:
            monkeypatch.setenv("ENVIRONMENT", env_val)
        assert _run_config_cli(monkeypatch, ["assert", str(assert_path), "--deployed"]) == 1
        err = capsys.readouterr().err
        assert "SEC_USER_AGENT" in err
        assert "secret-assert-pw" not in err

    monkeypatch.setenv("SEC_USER_AGENT", "agent@example.test")
    assert _run_config_cli(monkeypatch, ["assert", str(assert_path), "--deployed"]) == 0
    assert (
        _run_config_cli(
            monkeypatch,
            ["assert", str(assert_path), "--tier", "invalid-tier", "--deployed"],
        )
        == 1
    )


def test_config_cli_check_manifest_and_against_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    frontend = tmp_path / "frontend.manifest.json"
    backend = tmp_path / "backend.manifest.json"
    frontend.write_text(
        json.dumps(
            {
                "contract_version": 3,
                "source": "apps/frontend",
                "fields": [
                    {
                        "field": "database_url",
                        "env": "DATABASE_URL",
                        "required": True,
                        "has_default": False,
                        "sensitive": True,
                        "empty_ok": False,
                        "group": "storage",
                        "source": "generated",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    backend.write_text(
        json.dumps(
            {
                "contract_version": 3,
                "source": "apps/backend",
                "fields": [
                    {
                        "field": "database_url",
                        "env": "DATABASE_URL",
                        "required": True,
                        "has_default": False,
                        "sensitive": True,
                        "empty_ok": False,
                        "group": "storage",
                        "source": "generated",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert (
        _run_config_cli(
            monkeypatch,
            ["check-manifest", str(frontend), "--against", str(backend)],
        )
        == 0
    )

    # Mismatch in empty_ok/required/sensitive across manifests fails cleanly with exit 1.
    backend.write_text(
        json.dumps(
            {
                "contract_version": 3,
                "source": "apps/backend",
                "fields": [
                    {
                        "field": "database_url",
                        "env": "DATABASE_URL",
                        "required": False,
                        "has_default": True,
                        "sensitive": True,
                        "empty_ok": True,
                        "group": "storage",
                        "source": "generated",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert (
        _run_config_cli(
            monkeypatch,
            ["check-manifest", str(frontend), "--against", str(backend)],
        )
        == 1
    )
    assert "mismatch" in capsys.readouterr().err

    # Strict v3 schema rejects unknown legacy fields on check-manifest.
    frontend_extra = tmp_path / "frontend-extra.manifest.json"
    frontend_extra.write_text(
        json.dumps(
            {
                "contract_version": 3,
                "source": "apps/frontend",
                "fields": [{"field": "x", "env": "FOO", "preview_exclude": True}],
            }
        ),
        encoding="utf-8",
    )
    assert _run_config_cli(monkeypatch, ["check-manifest", str(frontend_extra)]) == 1


def test_assert_env_exclude_envs_and_cli_fail_closed_on_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "multi-role-app",
            "fields": [
                {
                    "field": "database_url",
                    "env": "DATABASE_URL",
                    "required": True,
                    "has_default": False,
                    "sensitive": True,
                    "empty_ok": False,
                    "source": "generated",
                },
                {
                    "field": "web_port",
                    "env": "WEB_PORT",
                    "required": False,
                    "has_default": True,
                    "sensitive": False,
                    "empty_ok": False,
                    "required_in": ["production"],
                    "source": "platform",
                },
            ],
        }
    )
    mpath = tmp_path / "env.manifest.json"
    mpath.write_text(manifest.to_json(), encoding="utf-8")

    # Without WEB_PORT in production, assert fails; with exclude_envs={"WEB_PORT"} it passes.
    prod_env = {"ENVIRONMENT": "production", "DATABASE_URL": "postgresql://u:SecretDbPw@h/db"}
    with pytest.raises(ValueError, match="WEB_PORT"):
        assert_env(manifest, prod_env)
    assert_env(manifest, prod_env, exclude_envs={"WEB_PORT"})
    assert "SecretDbPw" not in redact(f"leaked {prod_env['DATABASE_URL']}")

    # Typo in exclude_envs fails closed immediately.
    with pytest.raises(ValueError, match="unknown excluded variable"):
        assert_env(manifest, prod_env, exclude_envs={"TYPO_VAR"})

    # CLI --deployed --exclude-env WEB_PORT works cleanly without bash shims.
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:SecretDbPw@h/db")
    monkeypatch.delenv("WEB_PORT", raising=False)
    assert _run_config_cli(monkeypatch, ["assert", str(mpath), "--deployed"]) == 1
    capsys.readouterr()
    assert (
        _run_config_cli(
            monkeypatch,
            ["assert", str(mpath), "--deployed", "--exclude-env", "WEB_PORT"],
        )
        == 0
    )


def test_assert_env_and_cli_enforce_shared_env_group_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    canary_manifest = repo_root / "canary" / "todo" / "env.manifest.json"
    base_canary = {
        "DATABASE_URL": "postgresql://u:p@db:5432/todo",
        "INFRA_SERVICE_ID": "todo/app",
    }

    # Unset LLM_* passes both assert_env and CLI on canary/todo/env.manifest.json.
    assert_env(canary_manifest, dict(base_canary))
    for var in (
        "LLM_PROVIDER",
        "LLM_BASE_URL",
        "LLM_API_KEY",
        "LLM_SMALL_MODEL",
        "OPENPANEL_CLIENT_ID",
        "OPENPANEL_API_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DATABASE_URL", base_canary["DATABASE_URL"])
    monkeypatch.setenv("INFRA_SERVICE_ID", base_canary["INFRA_SERVICE_ID"])
    assert _run_config_cli(monkeypatch, ["assert", str(canary_manifest)]) == 0

    # LLM_API_KEY without LLM_PROVIDER fails assert_env and CLI naming LLM_PROVIDER.
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        assert_env(canary_manifest, {**base_canary, "LLM_API_KEY": "sk-partial-key"})
    monkeypatch.setenv("LLM_API_KEY", "sk-partial-key")
    assert _run_config_cli(monkeypatch, ["assert", str(canary_manifest)]) == 1
    assert "LLM_PROVIDER" in capsys.readouterr().err

    # Also enforced when llm group is added via --include-shared-env (includes sensitive keys).
    class _MinimalSettings(BaseModel):
        app_name: str = Field(default="svc")

    llm_shared_manifest = EnvironmentManifest.from_model(
        _MinimalSettings, source="llm-shared", include_shared_env=("llm",)
    )
    llm_by_env = {f.env: f for f in llm_shared_manifest.fields}
    assert llm_by_env["LLM_API_KEY"].sensitive is True
    assert llm_by_env["LLM_API_KEY"].empty_ok is True
    assert llm_by_env["LLM_API_KEY"].source == "external"
    assert_env(llm_shared_manifest, {})
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        assert_env(llm_shared_manifest, {"LLM_API_KEY": "sk-partial-key"})
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        assert_env(llm_shared_manifest, {"LLM_PROVIDER": "zai"})
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        assert_env(
            llm_shared_manifest,
            {"LLM_PROVIDER": "openai-compatible", "LLM_API_KEY": "sk-ok"},
        )
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        assert_env(
            llm_shared_manifest,
            {"LLM_PROVIDER": "OPENAI-COMPATIBLE", "LLM_API_KEY": "sk-ok"},
        )
    assert_env(
        llm_shared_manifest,
        {
            "LLM_PROVIDER": "openai-compatible",
            "LLM_API_KEY": "sk-ok",
            "LLM_BASE_URL": "https://llm.example.test/v1",
        },
    )

    # CLI check on an exported --include-shared-env llm manifest.
    llm_manifest_path = tmp_path / "llm-shared.manifest.json"
    llm_manifest_path.write_text(llm_shared_manifest.to_json(), encoding="utf-8")
    monkeypatch.setenv("LLM_API_KEY", "sk-partial-key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert _run_config_cli(monkeypatch, ["assert", str(llm_manifest_path)]) == 1
    assert "LLM_PROVIDER" in capsys.readouterr().err

    # auth group: OAuth half-configured fails naming secret/public_url/token_secret; unset passes.
    auth_manifest = EnvironmentManifest.from_model(
        _MinimalSettings, source="auth-shared", include_shared_env=("auth",)
    )
    assert_env(auth_manifest, {})
    assert_env(
        auth_manifest,
        {"APP_PUBLIC_URL": "https://app.example.test", "AUTH_TOKEN_SECRET": "x" * 32},
    )
    with pytest.raises(ValueError) as auth_exc:
        assert_env(auth_manifest, {"GOOGLE_OAUTH_CLIENT_ID": "google-cid"})
    auth_msg = str(auth_exc.value)
    for req in ("APP_PUBLIC_URL", "AUTH_TOKEN_SECRET", "GOOGLE_OAUTH_CLIENT_SECRET"):
        assert req in auth_msg
    assert_env(
        auth_manifest,
        {
            "GOOGLE_OAUTH_CLIENT_ID": "google-cid",
            "GOOGLE_OAUTH_CLIENT_SECRET": "google-sec",
            "APP_PUBLIC_URL": "https://app.example.test",
            "AUTH_TOKEN_SECRET": "x" * 32,
        },
    )

    # analytics group: OPENPANEL_CLIENT_ID requires OPENPANEL_API_URL; API_URL alone passes.
    analytics_manifest = EnvironmentManifest.from_model(
        _MinimalSettings, source="analytics-shared", include_shared_env=("analytics",)
    )
    assert_env(analytics_manifest, {})
    assert_env(analytics_manifest, {"OPENPANEL_API_URL": "http://openpanel.internal:3000"})
    assert_env(canary_manifest, {**base_canary, "OPENPANEL_API_URL": "http://op.internal:3000"})
    with pytest.raises(ValueError, match="OPENPANEL_API_URL"):
        assert_env(analytics_manifest, {"OPENPANEL_CLIENT_ID": "op-client-id"})
    assert_env(
        analytics_manifest,
        {
            "OPENPANEL_CLIENT_ID": "op-client-id",
            "OPENPANEL_API_URL": "http://openpanel.internal:3000",
        },
    )


def test_llm_from_env_and_assert_env_report_same_missing_variable() -> None:
    from infra2_sdk.llm import LlmSettings

    class _EmptySettings(BaseModel):
        app_name: str = Field(default="svc")

    llm_manifest = EnvironmentManifest.from_model(
        _EmptySettings, source="llm-parity", include_shared_env=("llm",)
    )
    cases = (
        ({"LLM_API_KEY": "sk-only"}, "LLM_PROVIDER"),
        ({"LLM_PROVIDER": "zai"}, "LLM_API_KEY"),
        ({"LLM_BASE_URL": "https://llm.example.test/v1"}, "LLM_PROVIDER"),
        ({"LLM_SMALL_MODEL": "glm-5.3-flash"}, "LLM_PROVIDER"),
        ({"LLM_PROVIDER": "openai-compatible", "LLM_API_KEY": "sk-ok"}, "LLM_BASE_URL"),
        ({"LLM_PROVIDER": "OPENAI-COMPATIBLE", "LLM_API_KEY": "sk-ok"}, "LLM_BASE_URL"),
    )
    for partial_env, expected_missing in cases:
        with pytest.raises(ValueError, match=expected_missing):
            assert_env(llm_manifest, partial_env)
        with pytest.raises(ValueError, match=f"{expected_missing} is required"):
            LlmSettings.from_env(partial_env)


def test_export_include_shared_env_telemetry_excludes_browser_keys(tmp_path: Path) -> None:
    import subprocess

    starter_dir = Path(__file__).resolve().parents[1] / "starter"
    out_file = tmp_path / "out.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.config",
            "export",
            "settings:Settings",
            "--json",
            str(out_file),
            "--source",
            "starter",
            "--include-shared-env",
            "telemetry",
        ],
        cwd=starter_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    env_names = [field["env"] for field in payload["fields"]]
    assert any(name.startswith("OTEL_") for name in env_names), env_names
    assert not any(name.startswith("NEXT_PUBLIC_") for name in env_names), env_names


def test_manifest_rejects_unknown_source() -> None:
    with pytest.raises(ValueError, match="platform.*generated.*service.*external"):
        EnvironmentManifest.from_dict(
            {
                "contract_version": 3,
                "source": "svc",
                "fields": [
                    {
                        "field": "token",
                        "env": "API_TOKEN",
                        "sensitive": True,
                        "required": True,
                        "source": "typed",
                    }
                ],
            }
        )


def test_manifest_source_round_trip_and_omits_unset() -> None:
    manifest = EnvironmentManifest.from_dict(
        {
            "contract_version": 3,
            "source": "svc",
            "fields": [
                {"field": "env", "env": "ENVIRONMENT", "source": "platform"},
                {"field": "db", "env": "DATABASE_URL", "sensitive": True, "source": "generated"},
                {"field": "op", "env": "OPENPANEL_CLIENT_ID", "source": "service"},
                {"field": "llm", "env": "LLM_API_KEY", "sensitive": True, "source": "external"},
                {"field": "plain", "env": "PLAIN_DEFAULT", "has_default": True},
            ],
        }
    )
    payload = manifest.to_dict()
    by_env = {f["env"]: f for f in payload["fields"]}
    assert by_env["ENVIRONMENT"]["source"] == "platform"
    assert by_env["DATABASE_URL"]["source"] == "generated"
    assert by_env["OPENPANEL_CLIENT_ID"]["source"] == "service"
    assert by_env["LLM_API_KEY"]["source"] == "external"
    assert "source" not in by_env["PLAIN_DEFAULT"]
    assert EnvironmentManifest.from_dict(payload) == manifest


def test_offline_validation_rejects_missing_source() -> None:
    manifest = EnvironmentManifest.from_dict(
        {
            "contract_version": 3,
            "source": "svc",
            "fields": [
                {"field": "tok", "env": "API_TOKEN", "sensitive": True, "empty_ok": True},
                {"field": "req", "env": "REQ_VAR", "has_default": False, "required": True},
                {
                    "field": "tier_var",
                    "env": "TIER_VAR",
                    "has_default": True,
                    "required_in": ["production"],
                },
                {"field": "plain", "env": "PLAIN_VAR", "has_default": True},
            ],
        }
    )
    errors = manifest.validate_offline()
    assert any("API_TOKEN" in e and "source is required" in e for e in errors)
    assert any("REQ_VAR" in e and "source is required" in e for e in errors)
    assert any("TIER_VAR" in e and "source is required" in e for e in errors)
    assert not any("PLAIN_VAR" in e for e in errors)
