"""The environment contract of the Canary Todo: one class, read by app, worker, and config CLI.

`CanarySettings.from_environ()` reads each Canary variable for `app.py` and `worker.py`. The SDK
components get `os.environ` and read their own shared variables.
No default names a host of one platform. A deployment gives each address; a local run gives
them in `compose.yaml`. An address that is not set makes its check `unconfigured`.
The service key comes only from `INFRA_SERVICE_ID`, which the platform sets in each container.
The image holds no service key, so one image runs as each service of its SDK line.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from infra2_sdk.config import RuntimeEnvKey


def _field(default: Any, description: str, **extra: Any) -> Any:
    return Field(default=default, description=description, json_schema_extra=extra or None)


def _shared(key: RuntimeEnvKey, default: Any, description: str, **extra: Any) -> Any:
    """A shared variable of the SDK (`shared_env.yaml`) that the Canary code reads itself."""
    return Field(
        default=default,
        description=description,
        validation_alias=key.value,
        json_schema_extra=extra or None,
    )


class CanarySettings(BaseModel):
    """Each variable that the Canary code reads. The SDK components read their own shared
    variables (`shared_env.yaml`): `LlmSettings.from_env` the LLM model and provider,
    `Telemetry` the OpenTelemetry variables, `init_service` the release identity."""

    model_config = ConfigDict(populate_by_name=True)

    # Postgres: one login for the todo store and for the Postgres check.
    database_url: str = Field(
        description="PostgreSQL URL with host, user and password.",
        json_schema_extra={"sensitive": True, "group": "postgres"},
    )

    # Redis check.
    redis_url: str = _field(
        "",
        "Redis connection URL with credentials. The Redis check is unconfigured without it.",
        sensitive=True,
        empty_ok=True,
        group="redis",
    )

    # S3 check.
    s3_endpoint: str = _field("", "S3 endpoint URL of the S3 check.", empty_ok=True, group="s3")
    s3_public_endpoint: str = _field(
        "", "Optional public S3 origin for presigned URLs.", empty_ok=True, group="s3"
    )
    s3_bucket: str = _field("", "Bucket of the S3 check.", empty_ok=True, group="s3")
    s3_access_key: str = _field("", "S3 access key.", sensitive=True, empty_ok=True, group="s3")
    s3_secret_key: str = _field("", "S3 secret key.", sensitive=True, empty_ok=True, group="s3")

    # Product analytics (OpenPanel).
    openpanel_api_url: str = _shared(
        RuntimeEnvKey.OPENPANEL_API_URL,
        "",
        "OpenPanel API URL for status checks and event tracking.",
        empty_ok=True,
        group="analytics",
    )
    openpanel_client_id: str = _shared(
        RuntimeEnvKey.OPENPANEL_CLIENT_ID,
        "",
        "OpenPanel client ID for product analytics events.",
        empty_ok=True,
        group="analytics",
    )
    next_public_otel_exporter_otlp_endpoint: str = _shared(
        RuntimeEnvKey.NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT,
        "",
        "Browser-facing OTLP HTTP endpoint rendered on the page.",
        empty_ok=True,
        group="browser_telemetry",
    )
    notify_urls: str = _shared(
        RuntimeEnvKey.NOTIFY_URLS,
        "",
        "Apprise notification URLs by tag (including mail= for account mails).",
        sensitive=True,
        empty_ok=True,
        group="notify",
    )
    llm_large_model: str = _shared(
        RuntimeEnvKey.LLM_LARGE_MODEL,
        "",
        "Large LLM model identifier.",
        empty_ok=True,
        group="llm",
    )

    # The reminder: the App schedules a flow run, `reminders.py` serves it.
    prefect_api_url: str = _field(
        "",
        "Prefect API URL. Without it `POST /api/todos/{id}/remind` answers 503.",
        empty_ok=True,
        group="reminders",
    )
    reminder_sweep_cron: str = _field(
        "0 * * * *",
        "Cron expression for the scheduled reminder-sweep job.",
        group="reminders",
    )

    # Optional OAuth sign-in wired to the SDK Auth router.
    app_public_url: str = _shared(
        RuntimeEnvKey.APP_PUBLIC_URL,
        "",
        "Public origin of the App for OAuth callbacks and account mail links.",
        empty_ok=True,
        group="auth",
    )
    auth_token_secret: str = _shared(
        RuntimeEnvKey.AUTH_TOKEN_SECRET,
        "",
        "Signing secret (>=32 chars) for OAuth state and account mail tokens.",
        sensitive=True,
        empty_ok=True,
        group="auth",
    )
    google_oauth_client_id: str = _shared(
        RuntimeEnvKey.GOOGLE_OAUTH_CLIENT_ID,
        "",
        "Google OAuth client ID.",
        empty_ok=True,
        group="auth",
    )
    google_oauth_client_secret: str = _shared(
        RuntimeEnvKey.GOOGLE_OAUTH_CLIENT_SECRET,
        "",
        "Google OAuth client secret.",
        sensitive=True,
        empty_ok=True,
        group="auth",
    )
    oauth_endpoint: str = _field(
        "",
        "Optional internal OAuth provider base URL override for local/testkit runs.",
        empty_ok=True,
        group="auth",
    )
    oauth_public_endpoint: str = _field(
        "",
        "Optional browser-facing OAuth provider base URL override for local/testkit runs.",
        empty_ok=True,
        group="auth",
    )

    # The service key that the platform gives each App container. No default: without it the
    # Canary does not start.
    infra_service_id: str = Field(
        description=(
            "Service key of the App, for example `todo_v4_16/app`. The platform sets it. "
            "The status and health routes report it."
        ),
        validation_alias=RuntimeEnvKey.INFRA_SERVICE_ID.value,
        json_schema_extra={"group": "runtime_identity"},
    )

    # Telemetry name and storage prefixes for each Canary instance.
    canary_service_name: str = _field(
        "platform-todo", "Telemetry service name and logger identifier.", group="canary"
    )
    canary_domain: str = _field("localhost", "Public hostname of this canary slot.", group="canary")
    redis_key_prefix: str = _field(
        "canary:probe:", "Redis key prefix isolated per canary slot.", group="redis"
    )
    s3_key_prefix: str = _field("canary/", "S3 object prefix isolated per canary slot.", group="s3")

    # Shared variables that the Canary code reads: their names come from `RuntimeEnvKey`.
    port: int = _shared(
        RuntimeEnvKey.PORT,
        8000,
        "TCP port of the App. The worker probes it.",
        group="runtime_identity",
    )
    environment: str = _shared(
        RuntimeEnvKey.ENVIRONMENT,
        "",
        "Deployment environment. A local tier allows cross-origin requests.",
        empty_ok=True,
        group="runtime_identity",
    )
    configuration_sha256: str = _shared(
        RuntimeEnvKey.CONFIGURATION_SHA256,
        "",
        "SHA-256 of the deployed configuration. `/api/health` reports it.",
        empty_ok=True,
        group="runtime_identity",
    )
    llm_api_key: str = _shared(
        RuntimeEnvKey.LLM_API_KEY,
        "",
        "LLM API key. Without it the summary route answers `unconfigured`.",
        sensitive=True,
        empty_ok=True,
        group="llm",
    )
    git_commit_sha: str = _shared(
        RuntimeEnvKey.GIT_COMMIT_SHA,
        "",
        "Git commit SHA injected for the deployed revision.",
        empty_ok=True,
        group="runtime_identity",
    )
    service_version: str = _shared(
        RuntimeEnvKey.SERVICE_VERSION,
        "",
        "Service version tag injected from INFRA_SERVICE_VERSION.",
        empty_ok=True,
        group="runtime_identity",
    )
    otel_service_name: str = _shared(
        RuntimeEnvKey.OTEL_SERVICE_NAME,
        "",
        "OpenTelemetry service.name injected by x-capabilities otel.",
        empty_ok=True,
        group="telemetry",
    )
    otel_exporter_otlp_endpoint: str = _shared(
        RuntimeEnvKey.OTEL_EXPORTER_OTLP_ENDPOINT,
        "",
        "OpenTelemetry OTLP collector endpoint injected by x-capabilities otel.",
        empty_ok=True,
        group="telemetry",
    )
    otel_resource_attributes: str = _shared(
        RuntimeEnvKey.OTEL_RESOURCE_ATTRIBUTES,
        "",
        "OpenTelemetry resource attributes injected by the platform.",
        empty_ok=True,
        group="telemetry",
    )
    llm_provider: str = _shared(
        RuntimeEnvKey.LLM_PROVIDER,
        "",
        "Configured LLM provider identifier.",
        empty_ok=True,
        group="llm",
    )
    llm_base_url: str = _shared(
        RuntimeEnvKey.LLM_BASE_URL,
        "",
        "Optional OpenAI-compatible LLM base URL.",
        empty_ok=True,
        group="llm",
    )
    llm_small_model: str = _shared(
        RuntimeEnvKey.LLM_SMALL_MODEL,
        "",
        "Configured small/fast LLM model identifier.",
        empty_ok=True,
        group="llm",
    )

    @classmethod
    def env_name(cls, field: str) -> str:
        if field not in cls.model_fields:
            raise KeyError(field)
        alias = cls.model_fields[field].validation_alias
        return alias if isinstance(alias, str) else field.upper()

    @classmethod
    def read(cls, environ: Mapping[str, str], field: str) -> str:
        """The text of one declared variable, or an empty string. A sensitive value keeps
        its edge whitespace; a blank value reads as not set."""
        raw = environ.get(cls.env_name(field), "")
        if not raw.strip():
            return ""
        extra = cls.model_fields[field].json_schema_extra
        sensitive = isinstance(extra, Mapping) and bool(extra.get("sensitive"))
        return raw if sensitive else raw.strip()

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> CanarySettings:
        """Read each declared variable. An unset `DATABASE_URL` reads as an empty string:
        startup validation refuses it, and each caller reports it at run time. Each other
        required variable (`INFRA_SERVICE_ID`) that is not set raises `ValueError` with its
        name, and the message holds no value."""
        values: dict[str, str] = {"database_url": ""}
        for field in cls.model_fields:
            if raw := cls.read(environ, field):
                values[field] = raw
        if missing := [
            cls.env_name(name)
            for name, info in cls.model_fields.items()
            if info.is_required() and name not in values
        ]:
            raise ValueError(
                f"canary/todo: missing {len(missing)} variable(s): {', '.join(missing)}"
            )
        return cls(**values)
