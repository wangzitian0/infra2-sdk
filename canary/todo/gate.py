"""The gate of the Canary Todo against a running slot: the checks that the App owns (#324).

Each runtime hook after a deploy (`preview_gate`, `staging_gate`, `prod_gate`,
`scheduled_audit`) runs this script through `python -m infra2_sdk.delivery run <cell>`:

    python3 gate.py <base_url> --service <key> [--expected-version vX.Y.Z]
        [--sso] [--max-verdict-age 180]

- `GET /api/health` answers 200 with `ok`, `status: healthy` and a canary verdict that is `ok`
  and at most `--max-verdict-age` seconds old, and not more than 60 s in the future. Network
  errors and transient 502/503/504 responses on `GET /api/health` get 3 tries, 3 s apart. With
  `--cold-start-seconds N`, the gate instead polls every 3 s for up to N s through these errors
  and until the canary verdict has a `checked_at`.
- `--service`: the `service` of the answer equals it. It is required. The gate rows pass
  `INFRA_SERVICE_ID`, the key that the platform sets in the App and in the hook, and their shell
  stops when it is not set.
- `--expected-version vX.Y.Z`: the infra2-sdk release of the slot. The `version` of the answer
  equals `vX.Y.Z`, and its `sdk_version` (the installed infra2-sdk) equals `X.Y.Z`: the image
  runs the release that the slot names. Without the option the gate checks no release. Another
  value fails, also an empty one: `local`, the default of `delivery run`, names no release, so a
  release gate needs `--version-ref vX.Y.Z`. The release gates pass `APP_VERSION_REF`, and their
  shell stops when it is not set.
- `--sso`: a `POST /api/todos/summary` without a login gets an SSO answer (301, 302, 303, 307,
  308, 401 or 403), never 200: the LLM route is not open.

The platform checks its own facts (the image digest, the infra2 commit of a deploy) in its own code.
Exit 0 when each check passes, else 1 with one line for each failed check.
"""

from __future__ import annotations

import argparse
import calendar
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence

RELEASE_TAG = re.compile(r"v(\d+\.\d+\.\d+)")
SSO_STATUSES = frozenset({301, 302, 303, 307, 308, 401, 403})
RETRYABLE_HEALTH_STATUSES = frozenset({502, 503, 504})
TRIES = 3
FUTURE_SLACK_SECONDS = 60.0  # clock skew between the slot and the caller
PAUSE_SECONDS = 3.0
TIMEOUT_SECONDS = 10.0
USER_AGENT = "canary-todo-gate/1.0"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _request(url: str, *, method: str = "GET", data: bytes | None = None) -> tuple[int, str]:
    """One request with no redirect: ``(status, body)``. A network error raises ``OSError``."""
    opener = urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
    )
    try:
        with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return int(err.code), (err.read().decode("utf-8", "replace") if err.fp else "")


def _with_tries(
    url: str, *, retry_statuses: frozenset[int] = frozenset(), **kwargs: object
) -> tuple[int, str]:
    for attempt in range(1, TRIES + 1):
        try:
            status, body = _request(url, **kwargs)  # type: ignore[arg-type]
        except OSError as exc:
            if attempt == TRIES:
                raise OSError(f"{url}: no HTTP answer after {TRIES} tries: {exc}") from exc
        else:
            if status not in retry_statuses or attempt == TRIES:
                return status, body
        time.sleep(PAUSE_SECONDS)
    raise AssertionError("unreachable")


def _poll_until(url: str, *, deadline: float, window: float) -> tuple[int, str]:
    """One request per pause until ``deadline``: a cold start answers 503 or refuses the
    connection until its first verdict. The last answer is returned at the deadline."""
    while True:
        try:
            status, body = _request(url)
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise OSError(f"{url}: no HTTP answer within {window:g}s: {exc}") from exc
        else:
            if status not in RETRYABLE_HEALTH_STATUSES or time.monotonic() >= deadline:
                return status, body
        time.sleep(min(PAUSE_SECONDS, max(0.05, deadline - time.monotonic())))


def _verdict_age(checked_at: object) -> float | None:
    try:
        stamp = calendar.timegm(time.strptime(str(checked_at), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None
    return time.time() - stamp


def _release_problems(doc: dict, expected_version: str) -> list[str]:
    """The slot runs the infra2-sdk release ``expected_version`` (``vX.Y.Z``) and reports it."""
    tag = RELEASE_TAG.fullmatch(expected_version)
    if tag is None:
        return [f"--expected-version {expected_version!r} is not a release tag vX.Y.Z"]
    problems: list[str] = []
    if doc.get("version") != expected_version:
        problems.append(f"version is {doc.get('version')!r}, not {expected_version!r}")
    if doc.get("sdk_version") != tag.group(1):
        problems.append(f"sdk_version is {doc.get('sdk_version')!r}, not {tag.group(1)!r}")
    return problems


def check(
    base_url: str,
    *,
    service: str,
    expected_version: str | None = None,
    sso: bool = False,
    max_verdict_age: float = 180.0,
    cold_start_seconds: float = 0.0,
) -> list[str]:
    """The failed checks of the slot at ``base_url``; an empty list when each check passes."""
    base = base_url.rstrip("/")
    problems: list[str] = []
    window = max(0.0, float(cold_start_seconds))
    deadline = time.monotonic() + window
    while True:
        if window > 0:
            status, body = _poll_until(f"{base}/api/health", deadline=deadline, window=window)
        else:
            status, body = _with_tries(
                f"{base}/api/health", retry_statuses=RETRYABLE_HEALTH_STATUSES
            )
        if status != 200:
            return [f"GET /api/health: HTTP {status}"]
        try:
            doc = json.loads(body)
        except ValueError:
            return ["GET /api/health: the body is not JSON"]
        canary = doc.get("canary") or {}
        if canary.get("checked_at") or time.monotonic() >= deadline:
            break
        time.sleep(min(PAUSE_SECONDS, max(0.05, deadline - time.monotonic())))
    if doc.get("ok") is not True or doc.get("status") != "healthy" or canary.get("ok") is not True:
        problems.append(
            f"GET /api/health: ok={doc.get('ok')!r} status={doc.get('status')!r} canary={canary!r}"
        )
    age = _verdict_age(canary.get("checked_at"))
    if age is None or age > max_verdict_age or age < -FUTURE_SLACK_SECONDS:
        problems.append(f"the canary verdict is {age!r} s old (at most {max_verdict_age:g} s)")
    if doc.get("service") != service:
        problems.append(f"service is {doc.get('service')!r}, not {service!r}")
    if expected_version is not None:
        problems.extend(_release_problems(doc, expected_version))
    if sso:
        sso_status, _ = _with_tries(f"{base}/api/todos/summary", method="POST", data=b"{}")
        if sso_status not in SSO_STATUSES:
            problems.append(f"POST /api/todos/summary without a login: HTTP {sso_status}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url")
    parser.add_argument("--service", required=True)
    parser.add_argument("--expected-version", default=None)
    parser.add_argument("--sso", action="store_true")
    parser.add_argument("--max-verdict-age", type=float, default=180.0)
    parser.add_argument("--cold-start-seconds", type=float, default=0.0)
    args = parser.parse_args(argv)
    try:
        problems = check(
            args.base_url,
            service=args.service,
            expected_version=args.expected_version,
            sso=args.sso,
            max_verdict_age=args.max_verdict_age,
            cold_start_seconds=args.cold_start_seconds,
        )
    except OSError as exc:
        problems = [str(exc)]
    for problem in problems:
        print(f"gate: {problem}", file=sys.stderr)
    if not problems:
        print(f"gate: {args.base_url} passed")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
