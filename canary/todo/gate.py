"""The gate of the Canary Todo against a running slot: the checks that the App owns (#324).

Each runtime hook after a deploy (`preview_gate`, `staging_gate`, `prod_gate`,
`scheduled_audit`) runs this script through `python -m infra2_sdk.delivery run <cell>`:

    python3 gate.py <base_url> --service <key> [--expected-version vX.Y.Z] [--sso]

The gate reads the slot once. It does not wait: in each of these cells the check `health` that
the manifest inherits from the SDK (`delivery poll`) runs first and waits until the slot answers
200 with a healthy body.

- `GET /api/health` answers 200 with `status: healthy`. A failed check of a dependency gives
  `status: degraded`; the message names it from `reasons`.
- `--service`: the `infra_service_id` of the answer equals it. It is required. The gate rows pass
  `INFRA_SERVICE_ID`, the key that the platform sets in the App and in the hook, and their shell
  stops when it is not set. (`service` of the SDK body is the telemetry name of the instance.)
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
import json
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence

RELEASE_TAG = re.compile(r"v(\d+\.\d+\.\d+)")
SSO_STATUSES = frozenset({301, 302, 303, 307, 308, 401, 403})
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
) -> list[str]:
    """The failed checks of the slot at ``base_url``; an empty list when each check passes."""
    base = base_url.rstrip("/")
    status, body = _request(f"{base}/api/health")
    if status != 200:
        return [f"GET /api/health: HTTP {status}"]
    try:
        doc = json.loads(body)
    except ValueError:
        return ["GET /api/health: the body is not JSON"]
    if not isinstance(doc, dict):
        return ["GET /api/health: the body is not a JSON object"]
    problems: list[str] = []
    if doc.get("status") != "healthy":
        problems.append(
            f"GET /api/health: status={doc.get('status')!r} reasons={doc.get('reasons')!r}"
        )
    if doc.get("infra_service_id") != service:
        problems.append(f"infra_service_id is {doc.get('infra_service_id')!r}, not {service!r}")
    if expected_version is not None:
        problems.extend(_release_problems(doc, expected_version))
    if sso:
        sso_status, _ = _request(f"{base}/api/todos/summary", method="POST", data=b"{}")
        if sso_status not in SSO_STATUSES:
            problems.append(f"POST /api/todos/summary without a login: HTTP {sso_status}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url")
    parser.add_argument("--service", required=True)
    parser.add_argument("--expected-version", default=None)
    parser.add_argument("--sso", action="store_true")
    args = parser.parse_args(argv)
    try:
        problems = check(
            args.base_url,
            service=args.service,
            expected_version=args.expected_version,
            sso=args.sso,
        )
    except OSError as exc:
        problems = [f"{args.base_url}: no HTTP answer: {exc}"]
    for problem in problems:
        print(f"gate: {problem}", file=sys.stderr)
    if not problems:
        print(f"gate: {args.base_url} passed")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
