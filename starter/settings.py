"""Starter App environment contract (#392, #677)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class Settings(BaseModel):
    """Variables declared here are checked at startup and exported to `env.manifest.json`."""

    environment: str = Field(
        default="local_dev",
        description="Deployment environment tier (local_dev, local_test, staging, production)",
        json_schema_extra={"required_in": ["staging", "production"]},
    )
    database_url: str = Field(
        description="PostgreSQL connection URL",
        json_schema_extra={"sensitive": True},
    )
    redis_url: str = Field(
        description="Redis connection URL",
        json_schema_extra={"sensitive": True},
    )
    webhook_secret: str = Field(
        default="",
        description="Webhook signing secret required in staging and production",
        json_schema_extra={
            "sensitive": True,
            "empty_ok": True,
            "required_in": ["staging", "production"],
        },
    )
    auth_token_secret: str = Field(
        default="",
        description="HMAC secret for account verification and password-reset tokens",
        json_schema_extra={
            "sensitive": True,
            "empty_ok": True,
            "required_in": ["staging", "production"],
        },
    )
    app_public_url: str = Field(
        default="",
        description="Canonical public http/https origin URL of the application",
        json_schema_extra={
            "empty_ok": True,
            "required_in": ["staging", "production"],
        },
    )
    notify_urls: str = Field(
        default="",
        description="Optional notification channel URLs (newline or comma separated)",
        json_schema_extra={"sensitive": True, "empty_ok": True},
    )
    port: str = Field(
        default="8000",
        description="Host TCP port published by compose.prod.yaml",
    )
    forwarded_allow_ips: str = Field(
        default="",
        description="Comma-separated reverse-proxy IPs or hostnames trusted for X-Forwarded-For",
    )
