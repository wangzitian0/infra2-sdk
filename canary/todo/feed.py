"""The list that everyone reads, from Redis: newest first. PostgreSQL stays the one source.

Each change to a todo or to an author bumps a version. The list of one version is a sorted set of
ids by the time of creation, and a hash of the rows. A read that finds none builds it from the
database. A list that a change overtook is stored under the old version, which nobody reads again.
A list lives `FEED_TTL_SECONDS` at most, for a writer that could not bump the version. A Redis
that does not answer costs speed only: the list comes from the database.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

FEED_TTL_SECONDS = 15
LOGGER = logging.getLogger("platform-todo-feed")


def _score(item: dict[str, Any]) -> float:
    return datetime.fromisoformat(str(item["created_at"]).replace("Z", "+00:00")).timestamp()


def _member(item: dict[str, Any]) -> str:
    # Same second: Redis orders by the member text, so the width is fixed and the newer id wins.
    return f"{item['id']:012d}"


def read(
    client: Any, prefix: str, load: Callable[[], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The list of the current version, or ``load()`` (newest first), which is then kept."""
    try:
        version = client.get(f"{prefix}version") or b"0"
        key = f"{prefix}{version.decode() if isinstance(version, bytes) else version}:"
        if members := client.zrevrange(f"{key}ids", 0, -1):
            rows = client.hmget(f"{key}rows", members)
            if all(row is not None for row in rows):
                return [json.loads(row) for row in rows]
    except Exception as exc:  # noqa: BLE001 - no cache: the database answers
        LOGGER.warning("feed cache not read: %s", type(exc).__name__)
        return load()
    items = load()
    if items:
        try:
            pipe = client.pipeline()  # MULTI: a reader sees the whole list or none of it
            pipe.zadd(f"{key}ids", {_member(item): _score(item) for item in items})
            pipe.hset(f"{key}rows", mapping={_member(item): json.dumps(item) for item in items})
            pipe.expire(f"{key}ids", FEED_TTL_SECONDS)
            pipe.expire(f"{key}rows", FEED_TTL_SECONDS)
            pipe.execute()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("feed cache not written: %s", type(exc).__name__)
    return items


def changed(client: Any, prefix: str) -> None:
    """Call after a change is committed: the next read builds the list again."""
    try:
        client.incr(f"{prefix}version")
    except Exception as exc:  # noqa: BLE001 - the list expires by itself
        LOGGER.warning("feed cache not cleared: %s", type(exc).__name__)
