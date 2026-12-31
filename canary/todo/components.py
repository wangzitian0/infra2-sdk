"""One list of the 17 components of Canary Todo. Standard library only.

`journey.py`, `check.py`, and `app.py` read this table so the journey steps, the read-backs, the
variables, and the `/api/health` verdicts never drift apart.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Component:
    """One component of Canary Todo and how every environment proves it."""

    name: str
    steps: tuple[str, ...]
    read_backs: tuple[str, ...]
    variables: tuple[str, ...]
    mode: str = "write"  # "always" (read-only too), "write", or "summary"


COMPONENTS: tuple[Component, ...] = (
    Component(
        name="configuration",
        steps=("health",),
        read_backs=(),
        variables=("ENVIRONMENT", "INFRA_SERVICE_ID"),
        mode="always",
    ),
    Component(
        name="PostgreSQL",
        steps=("create", "list", "update", "delete_todo"),
        read_backs=(),
        variables=("DATABASE_URL",),
    ),
    Component(
        name="Redis",
        steps=("session_start", "session_view", "session_end"),
        read_backs=(),
        variables=("REDIS_URL",),
    ),
    Component(
        name="S3",
        steps=("avatar_upload", "avatar_download", "avatar_link", "avatar_delete"),
        read_backs=(),
        variables=("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY"),
    ),
    Component(
        name="accounts",
        steps=(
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
        read_backs=(),
        variables=("DATABASE_URL", "REDIS_URL"),
    ),
    Component(
        name="account mails",
        steps=("verify_email", "reset_password"),
        read_backs=("account_mails",),
        variables=("APP_PUBLIC_URL", "AUTH_TOKEN_SECRET", "NOTIFY_URLS"),
    ),
    Component(
        name="social sign-in",
        steps=("oauth_login",),
        read_backs=(),
        variables=(
            "APP_PUBLIC_URL",
            "AUTH_TOKEN_SECRET",
            "GOOGLE_OAUTH_CLIENT_ID",
            "GOOGLE_OAUTH_CLIENT_SECRET",
        ),
    ),
    Component(
        name="model call",
        steps=("summary",),
        read_backs=(),
        variables=("LLM_PROVIDER", "LLM_API_KEY", "LLM_SMALL_MODEL", "LLM_LARGE_MODEL"),
        mode="summary",
    ),
    Component(
        name="record and replay",
        steps=(),
        read_backs=("llm_replay",),
        variables=("LLM_PROVIDER", "LLM_API_KEY", "LLM_SMALL_MODEL"),
        mode="summary",
    ),
    Component(
        name="job on demand",
        steps=("remind",),
        read_backs=(),
        variables=("PREFECT_API_URL",),
    ),
    Component(
        name="scheduled job",
        steps=(),
        read_backs=("scheduled_job",),
        variables=("PREFECT_API_URL", "REMINDER_SWEEP_CRON"),
    ),
    Component(
        name="notification",
        steps=("remind", "reminder"),
        read_backs=("mail",),
        variables=("NOTIFY_URLS",),
    ),
    Component(
        name="log",
        steps=(),
        read_backs=("logs",),
        variables=("OTEL_SERVICE_NAME", "OTEL_EXPORTER_OTLP_ENDPOINT"),
    ),
    Component(
        name="trace",
        steps=(),
        read_backs=("spans",),
        variables=("OTEL_SERVICE_NAME", "OTEL_EXPORTER_OTLP_ENDPOINT"),
        mode="always",
    ),
    Component(
        name="metric",
        steps=(),
        read_backs=("metrics",),
        variables=("OTEL_SERVICE_NAME", "OTEL_EXPORTER_OTLP_ENDPOINT"),
    ),
    Component(
        name="product event",
        steps=(),
        read_backs=("events",),
        variables=("OPENPANEL_API_URL", "OPENPANEL_CLIENT_ID"),
    ),
    Component(
        name="browser trace and event",
        steps=(),
        read_backs=("browser",),
        variables=(
            "OPENPANEL_API_URL",
            "OPENPANEL_CLIENT_ID",
            "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT",
        ),
    ),
)

COMPONENTS_BY_NAME: dict[str, Component] = {item.name: item for item in COMPONENTS}
ALL_READ_BACKS: frozenset[str] = frozenset(
    read_back for item in COMPONENTS for read_back in item.read_backs
)


_MAIL_SCHEMES = ("mailto://", "mailtos://", "smtp://", "smtps://")


def _has_mail_channel(notify_urls: str) -> bool:
    for raw_line in notify_urls.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        tag, _, target = line.partition("=")
        if tag.strip().lower() == "mail" and target.strip().lower().startswith(_MAIL_SCHEMES):
            return True
    return False


def missing_component_variables(component: Component, values: Mapping[str, str]) -> tuple[str, ...]:
    """Return the variable names required by ``component`` that are unset or empty."""
    missing: list[str] = []
    for var in component.variables:
        raw = str(values.get(var, "") or "").strip()
        if not raw or (
            component.name == "account mails"
            and var == "NOTIFY_URLS"
            and not _has_mail_channel(raw)
        ):
            missing.append(var)
    return tuple(missing)
