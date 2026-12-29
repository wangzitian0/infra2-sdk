"""Pytest plugin exposing ``infra2_sdk.testkit`` database fixtures (docs/testkit.md, #519)."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator, Sequence

import pytest

from infra2_sdk.testkit import standin_env, test_database


@pytest.fixture(scope="session")
def testkit_env() -> dict[str, str]:
    """Default settings for host-exposed stand-ins, overridden by ``os.environ``."""
    return standin_env()


@pytest.fixture(scope="session")
def testkit_migration_command() -> Sequence[str] | Callable[[str], object]:
    """Migration command run once per test process to build ``migrated_database``."""
    return (sys.executable, "-m", "alembic", "upgrade", "head")


@pytest.fixture(scope="session")
def migrated_database(
    testkit_env: dict[str, str],
    testkit_migration_command: Sequence[str] | Callable[[str], object],
) -> Iterator[str]:
    """Template database migrated once per pytest process with zero lingering sessions."""
    with test_database(
        testkit_env["DATABASE_URL"],
        migrate=testkit_migration_command,
        prefix="migrated",
    ) as url:
        yield url


@pytest.fixture
def database(migrated_database: str) -> Iterator[str]:
    """Empty migrated database cloned per test from ``migrated_database`` and force-dropped."""
    with test_database(
        migrated_database,
        template=migrated_database,
        prefix="test",
    ) as url:
        yield url
