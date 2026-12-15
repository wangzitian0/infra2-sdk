"""Starter App environment contract (#392)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class Settings(BaseModel):
    """Variables declared here are checked at startup and exported to `env.manifest.json`."""

    database_url: str = Field(
        description="PostgreSQL connection URL",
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
