"""Command line of the checks around a deploy: health and surface probing, the PostgreSQL
schema gate, and the check of the tasks that an App declares."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, field_validator, model_validator

from infra2_sdk import _schema_gate
from infra2_sdk._core import (
    API_HEALTH_PATH,
    HEALTH_PATH,
    ContractModel,
    compute_backoff_delay,
    default_user_agent,
    parse_retry_after,
    redact_url,
    redact_value,
    validate_http_url,
    validate_positive_float,
)

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_UNHEALTHY_STATUSES = frozenset(
    {"unhealthy", "degraded", "not_ready", "fail", "failed", "error", "down"}
)
_HEALTHY_STATUSES = frozenset({"healthy", "ready", "alive", "ok", "pass"})

# The tasks that only read: a declaration that lets one of them write is wrong.
_READ_ONLY_TASKS = frozenset({"health_probe", "schema_check", "readonly_smoke"})


class _Task(ContractModel):
    """One task that an App declares. Each key is required, so nothing is assumed."""

    name: Literal["health_probe", "schema_check", "app_verify", "app_benchmark", "readonly_smoke"]
    command: tuple[Annotated[str, Field(pattern=r"\S")], ...] = Field(min_length=1)
    writes: StrictBool
    needs: tuple[
        Literal["database", "running_service", "dataset", "real_llm", "real_provider"], ...
    ]
    timeout_seconds: int = Field(gt=0, strict=True)

    @model_validator(mode="after")
    def _reads_only(self) -> _Task:
        if self.writes and self.name in _READ_ONLY_TASKS:
            raise ValueError(f"task {self.name!r} only reads: writes must be false")
        return self


class _TaskDeclaration(ContractModel):
    """The ``tasks.manifest.json`` of an App."""

    tasks: tuple[_Task, ...] = Field(min_length=1)

    @field_validator("tasks")
    @classmethod
    def _unique_names(cls, value: tuple[_Task, ...]) -> tuple[_Task, ...]:
        if len({task.name for task in value}) != len(value):
            raise ValueError("a task name is declared twice")
        return value


# `runpy` can run this module outside `sys.modules`: give pydantic the names of the annotations.
for _model in (_Task, _TaskDeclaration):
    _model.model_rebuild(_types_namespace=dict(globals()))


_HttpGetResult = tuple[int, bytes] | tuple[int, bytes, Mapping[str, str]]
_HttpGet = Callable[[str, float], _HttpGetResult]


class _HealthPollResult(ContractModel):
    ok: bool
    attempts: int
    status_code: int | None = None
    observed_version: str = ""
    detail: str = ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, hdrs: Any, newurl: str):
        return None


_MAX_HEALTH_BODY_BYTES = 1_048_576


def _default_http_get(
    url: str, timeout_seconds: float, *, include_headers: bool = False
) -> _HttpGetResult:
    status, body, headers = _default_http_request(url, timeout_seconds)
    return (status, body, headers) if include_headers else (status, body)


_DEFAULT_HTTP_GET_IMPL = _default_http_get


def _parse_expect_status(
    items: Sequence[str],
) -> tuple[tuple[str, str, tuple[int, ...]], ...]:
    parsed: list[tuple[str, str, tuple[int, ...]]] = []
    for raw in items:
        text = raw.strip()
        method_raw, sep1, rest = text.partition(":")
        path_raw, sep2, codes_raw = rest.partition("=")
        method = method_raw.strip().upper()
        path = path_raw.strip()
        if not sep1 or not sep2 or method not in _HTTP_METHODS or not path.startswith("/"):
            raise ValueError(f"invalid --expect-status {raw!r}; expected METHOD:/path=CODE[,CODE2]")
        codes: list[int] = []
        for token in codes_raw.split(","):
            part = token.strip()
            if not part.isdigit():
                raise ValueError(f"invalid status code {part!r} in --expect-status {raw!r}")
            code = int(part)
            if not (100 <= code <= 599):
                raise ValueError(f"status code {code} out of 100..599 range in {raw!r}")
            codes.append(code)
        if not codes:
            raise ValueError(f"missing expected status code(s) in --expect-status {raw!r}")
        parsed.append((method, path, tuple(dict.fromkeys(codes))))
    return tuple(parsed)


def _version_matches_exact(expected: str, payload: Mapping[str, Any]) -> tuple[bool, list[str]]:
    exp = expected.strip()
    candidates = [
        str(payload.get(k) or "").strip()
        for k in ("service_version", "version")
        if str(payload.get(k) or "").strip()
        and str(payload.get(k) or "").strip().lower() != "unknown"
    ]
    if not exp:
        return True, candidates
    return any(cand == exp for cand in candidates), candidates


def _sha_matches_hex(expected_sha: str, candidates: Sequence[str]) -> bool:
    exp_l = expected_sha.strip().lower()
    if not _HEX_SHA_RE.fullmatch(exp_l):
        return False
    for raw in candidates:
        cand_l = raw.strip().lower()
        if not cand_l or cand_l == "unknown" or not _HEX_SHA_RE.fullmatch(cand_l):
            continue
        if cand_l == exp_l or cand_l.startswith(exp_l) or exp_l.startswith(cand_l):
            return True
    return False


def _poll_until_healthy(
    url: str,
    *,
    expected_version: str | None = None,
    expected_sha: str | None = None,
    expected_digest: str | None = None,
    timeout_seconds: float = 60.0,
    request_timeout_seconds: float = 5.0,
    interval_seconds: float = 2.0,
    http_get: _HttpGet | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> _HealthPollResult:
    res = _probe_surface(
        url=url,
        expected_version=expected_version,
        expected_sha=expected_sha,
        expected_digest=expected_digest,
        timeout_seconds=timeout_seconds,
        request_timeout_seconds=request_timeout_seconds,
        interval_seconds=interval_seconds,
        http_get=http_get,
        quiet=True,
        monotonic=monotonic,
        sleep=sleep,
    )
    base = (res.get("targets") or {}).get("base") or {}
    return _HealthPollResult(
        ok=bool(res["ok"]),
        attempts=int(res["attempts"]),
        status_code=base.get("status_code"),
        observed_version=str(base.get("observed_version") or ""),
        detail="ok"
        if res["ok"]
        else str(base.get("detail") or res.get("detail") or "health poll timed out"),
    )


def _default_http_request(
    url: str,
    timeout_seconds: float,
    *,
    method: str = "GET",
    body: bytes | None = None,
) -> tuple[int, bytes, Mapping[str, str]]:
    headers: dict[str, str] = {
        "User-Agent": default_user_agent(),
        "Accept": "application/json",
    }
    data = body
    if method in {"POST", "PUT", "PATCH"}:
        if data is None:
            data = b"{}"
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method=method,
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:  # noqa: S310
            resp_body = resp.read(_MAX_HEALTH_BODY_BYTES)
            return int(resp.status), resp_body, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        with exc:
            resp_body = exc.read(_MAX_HEALTH_BODY_BYTES) if hasattr(exc, "read") else b""
            return int(exc.code), resp_body, dict(exc.headers or {})


def _parse_surface_components(items: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw in items:
        name, sep, url = raw.partition("=")
        comp_name = name.strip()
        comp_url = url.strip()
        if not sep or not comp_name or not comp_url:
            raise ValueError(f"invalid --component {raw!r}; expected NAME=URL")
        validate_http_url(comp_url, label=f"component {comp_name!r} url")
        if comp_name == "base" or comp_name in parsed:
            raise ValueError(f"duplicate or reserved component name {comp_name!r}")
        parsed[comp_name] = comp_url
    return parsed


def _health_probe_urls(target_url: str) -> tuple[str, ...]:
    from urllib.parse import urlsplit

    path = urlsplit(target_url).path.rstrip("/")
    if path.endswith((API_HEALTH_PATH, HEALTH_PATH, ".json")):
        return (target_url,)
    base = target_url.rstrip("/")
    if not path:
        return (f"{base}{API_HEALTH_PATH}", f"{base}{HEALTH_PATH}")
    return (f"{base}{API_HEALTH_PATH}", f"{base}{HEALTH_PATH}", target_url)


def _surface_root_url(base_url: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(base_url)
    cleaned_path = parts.path.rstrip("/")
    for suffix in (API_HEALTH_PATH, HEALTH_PATH):
        if cleaned_path.endswith(suffix):
            cleaned_path = cleaned_path[: -len(suffix)]
            break
    return urlunsplit((parts.scheme, parts.netloc, cleaned_path.rstrip("/"), "", "")).rstrip("/")


def _identity_field(payload: Mapping[str, Any], field: str) -> str:
    """Return a stripped identity field of a health payload, 'unknown' counting as missing."""
    val = str(payload.get(field) or "").strip()
    return "" if val.lower() == "unknown" else val


def _evaluate_surface_health(
    target_url: str,
    *,
    is_base: bool,
    has_base: bool,
    expected_version: str | None,
    expected_sha: str | None,
    expected_digest: str | None,
    timeout_seconds: float,
    http_get: _HttpGet | None = None,
) -> tuple[dict[str, Any], float | None]:
    use_default = http_get is None and _default_http_get is _DEFAULT_HTTP_GET_IMPL
    getter: _HttpGet = _default_http_get if http_get is None else http_get
    candidates = _health_probe_urls(target_url)
    last_status: int | None = None
    last_body = b""
    last_headers: Mapping[str, str] = {}
    probed_url = candidates[0]
    for idx, cand in enumerate(candidates):
        probed_url = cand
        raw_resp = (
            _default_http_get(cand, timeout_seconds, include_headers=True)
            if use_default
            else getter(cand, timeout_seconds)
        )
        if len(raw_resp) == 3:
            status_code, body, headers = raw_resp
        else:
            status_code, body = raw_resp
            headers = {}
        last_status, last_body, last_headers = status_code, body, headers
        if idx + 1 < len(candidates) and status_code in (404, 405):
            continue
        break

    payload: Mapping[str, Any] = {}
    json_valid = False
    if last_body:
        try:
            parsed = json.loads(last_body.decode("utf-8", errors="replace"))
            if isinstance(parsed, Mapping):
                payload = parsed
                json_valid = True
        except json.JSONDecodeError:
            payload = {}

    ver_ok, version_candidates = (
        _version_matches_exact(expected_version, payload)
        if expected_version
        else _version_matches_exact("", payload)
    )
    git_sha = _identity_field(payload, "git_sha")
    sha_candidates = [git_sha] if git_sha else []
    observed_version = (
        sha_candidates[0]
        if sha_candidates and not version_candidates
        else (version_candidates[0] if version_candidates else "")
    )
    if not observed_version and sha_candidates:
        observed_version = sha_candidates[0]
    digest_val = _identity_field(payload, "image_digest")
    retry_after: float | None = None
    ok = False
    detail = ""

    if last_status == 200:
        status_val = str(payload.get("status") or "").strip().lower()
        has_version_manifest_component = (
            not is_base
            and "ok" not in payload
            and not status_val
            and (bool(expected_version or expected_sha) or (not has_base and bool(expected_digest)))
            and bool(version_candidates or sha_candidates or digest_val)
        )
        if not json_valid:
            detail = "invalid health JSON"
        elif payload.get("ok") is False:
            detail = "ok=false"
        elif status_val in _UNHEALTHY_STATUSES:
            detail = f"status={status_val}"
        elif not (
            payload.get("ok") is True
            or status_val in _HEALTHY_STATUSES
            or has_version_manifest_component
        ):
            detail = "missing positive health indicator"
        elif expected_version and not ver_ok:
            detail = f"version mismatch: expected {expected_version!r}, got {version_candidates!r}"
        elif (
            expected_digest and (is_base or not has_base) and digest_val != expected_digest.strip()
        ):
            detail = (
                f"digest mismatch: expected {expected_digest.strip()!r}, got {digest_val!r}"
                if digest_val
                else f"missing image_digest for expected {expected_digest.strip()!r}"
            )
        elif expected_sha:
            if not sha_candidates:
                detail = f"missing sha for expected {expected_sha!r}"
            elif not _sha_matches_hex(expected_sha, sha_candidates):
                detail = f"sha mismatch: expected {expected_sha!r}, got {sha_candidates!r}"
            else:
                ok = True
                detail = "ok"
        else:
            ok = True
            detail = "ok"
    else:
        detail = f"HTTP {last_status}"
        if last_status == 429:
            retry_after = parse_retry_after(last_headers)

    return (
        {
            "ok": ok,
            "url": redact_url(probed_url),
            "status_code": last_status,
            "observed_version": observed_version,
            "detail": redact_value(detail),
        },
        retry_after,
    )


def _probe_surface(
    *,
    url: str | None = None,
    components: Mapping[str, str] | None = None,
    expected_version: str | None = None,
    expected_sha: str | None = None,
    expected_digest: str | None = None,
    expect_statuses: Sequence[str] = (),
    timeout_seconds: float = 80.0,
    request_timeout_seconds: float = 5.0,
    interval_seconds: float = 5.0,
    as_json: bool = False,
    quiet: bool = False,
    http_get: _HttpGet | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    comp_map = dict(components or {})
    if not url and not comp_map:
        raise ValueError("give --url or at least one --component")
    if expect_statuses and not url:
        raise ValueError("--expect-status requires --url")
    if url:
        validate_http_url(url, label="surface url")
    for comp_name, comp_url in comp_map.items():
        validate_http_url(comp_url, label=f"component {comp_name!r} url")
    if expected_sha is not None and not _HEX_SHA_RE.fullmatch(expected_sha.strip()):
        raise ValueError(f"--expected-sha must be a 7-64 char hex string, not {expected_sha!r}")
    if expected_digest is not None:
        cleaned_dig = expected_digest.strip()
        if not cleaned_dig or cleaned_dig.lower() == "unknown":
            raise ValueError(
                f"--expected-digest must be a concrete digest, not {expected_digest!r}"
            )
    parsed_status_checks = _parse_expect_status(expect_statuses) if expect_statuses else ()
    for label, val in (
        ("timeout_seconds", timeout_seconds),
        ("request_timeout_seconds", request_timeout_seconds),
        ("interval_seconds", interval_seconds),
    ):
        validate_positive_float(val, label=label)

    targets: list[tuple[str, str, bool]] = []
    if url:
        targets.append(("base", url, True))
    for comp_name, comp_url in comp_map.items():
        targets.append((comp_name, comp_url, False))

    deadline = monotonic() + timeout_seconds
    attempts = 0
    rate_limit_streak = 0
    last_targets: dict[str, dict[str, Any]] = {}
    last_status_checks: list[dict[str, Any]] = []

    while True:
        attempts += 1
        remaining = deadline - monotonic()
        eff_timeout = min(request_timeout_seconds, max(0.1, remaining))
        wait_seconds = interval_seconds
        saw_429 = False
        retry_after_max: float | None = None
        current_targets: dict[str, dict[str, Any]] = {}
        current_status_checks: list[dict[str, Any]] = []
        failures: list[str] = []

        for name, target_url, is_base in targets:
            try:
                res, retry_after = _evaluate_surface_health(
                    target_url,
                    is_base=is_base,
                    has_base=bool(url),
                    expected_version=expected_version,
                    expected_sha=expected_sha,
                    expected_digest=expected_digest,
                    timeout_seconds=eff_timeout,
                    http_get=http_get,
                )
            except Exception as exc:  # noqa: BLE001
                res = {
                    "ok": False,
                    "url": redact_url(target_url),
                    "status_code": None,
                    "observed_version": "",
                    "detail": redact_value(exc, extra_secrets=(target_url,)),
                }
                retry_after = None
            current_targets[name] = res
            if res["status_code"] == 429:
                saw_429 = True
                if retry_after is not None:
                    retry_after_max = (
                        retry_after
                        if retry_after_max is None
                        else max(retry_after_max, retry_after)
                    )
            if not res["ok"]:
                failures.append(f"{name}: {res['detail']}")

        if parsed_status_checks and url:
            root_url = _surface_root_url(url)
            for method, path, allowed_codes in parsed_status_checks:
                check_url = f"{root_url}{path}"
                try:
                    sc_status, _sc_body, sc_headers = _default_http_request(
                        check_url, eff_timeout, method=method
                    )
                    if sc_status in allowed_codes:
                        current_status_checks.append(
                            {
                                "ok": True,
                                "method": method,
                                "path": path,
                                "url": redact_url(check_url),
                                "status_code": sc_status,
                                "expected": list(allowed_codes),
                                "detail": "ok",
                            }
                        )
                    else:
                        exp_str = ",".join(str(c) for c in allowed_codes)
                        sc_detail = f"{method} {path} returned HTTP {sc_status}, expected {exp_str}"
                        current_status_checks.append(
                            {
                                "ok": False,
                                "method": method,
                                "path": path,
                                "url": redact_url(check_url),
                                "status_code": sc_status,
                                "expected": list(allowed_codes),
                                "detail": sc_detail,
                            }
                        )
                        failures.append(f"expect_status: {sc_detail}")
                        if sc_status == 429 and (ra := parse_retry_after(sc_headers)) is not None:
                            saw_429 = True
                            retry_after_max = (
                                ra if retry_after_max is None else max(retry_after_max, ra)
                            )
                except Exception as exc:  # noqa: BLE001
                    sc_detail = redact_value(exc, extra_secrets=(check_url,))
                    current_status_checks.append(
                        {
                            "ok": False,
                            "method": method,
                            "path": path,
                            "url": redact_url(check_url),
                            "status_code": None,
                            "expected": list(allowed_codes),
                            "detail": sc_detail,
                        }
                    )
                    failures.append(f"expect_status: {sc_detail}")

        last_targets = current_targets
        last_status_checks = current_status_checks
        if not failures:
            out: dict[str, Any] = {
                "ok": True,
                "attempts": attempts,
                "targets": last_targets,
                "detail": "ok",
            }
            if url:
                out["url"] = redact_url(url)
            if last_status_checks:
                out["status_checks"] = last_status_checks
            return out

        if saw_429:
            rate_limit_streak += 1
            wait_seconds = compute_backoff_delay(
                rate_limit_streak - 1,
                backoff_base=interval_seconds,
                max_backoff=30.0,
                retry_after=retry_after_max,
                jitter=retry_after_max is None,
            )
        else:
            rate_limit_streak = 0

        remaining = deadline - monotonic()
        if remaining <= 0:
            out = {
                "ok": False,
                "attempts": attempts,
                "targets": last_targets,
                "detail": redact_value("; ".join(failures)),
            }
            if url:
                out["url"] = redact_url(url)
            if last_status_checks:
                out["status_checks"] = last_status_checks
            return out

        if not quiet:
            progress_stream = sys.stderr if as_json else sys.stdout
            print(
                f"surface: attempt {attempts} waiting ({redact_value('; '.join(failures))})",
                file=progress_stream,
                flush=True,
            )
        sleep(min(wait_seconds, remaining))


def _add_identity_probe_args(
    parser: argparse.ArgumentParser,
    *,
    timeout_default: float,
    interval_default: float,
) -> None:
    parser.add_argument("--expected-sha", default=None, help="Expected git commit SHA (hex)")
    parser.add_argument("--expected-version", default=None, help="Expected exact service version")
    parser.add_argument("--expected-digest", default=None, help="Expected image digest")
    parser.add_argument("--timeout-seconds", type=float, default=timeout_default)
    parser.add_argument("--interval-seconds", type=float, default=interval_default)


def _main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m infra2_sdk.delivery`` subcommands."""
    arg_list = list(sys.argv[1:] if argv is None else argv)
    if arg_list and arg_list[0] == "check-schema":
        return _schema_gate.run_check_schema_cli(arg_list[1:])
    if arg_list and arg_list[0] == "start-schema":
        return _schema_gate.run_start_schema_cli(arg_list[1:])

    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.delivery")
    sub = parser.add_subparsers(dest="command", required=True)

    tasks_p = sub.add_parser(
        "check-tasks", help="Validate the tasks that an App declares; no network."
    )
    tasks_p.add_argument("manifest", type=Path, help="Path to tasks.manifest.json")

    poll_p = sub.add_parser("poll", help="Poll a live HTTP health endpoint until convergence.")
    poll_p.add_argument("--url", required=True)
    _add_identity_probe_args(poll_p, timeout_default=60.0, interval_default=2.0)

    surf_p = sub.add_parser(
        "surface",
        help="Probe live App and component health surfaces, version/SHA/digest, and status routes.",
    )
    surf_p.add_argument(
        "--url",
        default=None,
        help="Base URL of the deployed service (defaults to $APP_URL when omitted)",
    )
    surf_p.add_argument(
        "--component",
        action="append",
        dest="components",
        default=[],
        metavar="NAME=URL",
        help="Named component health URL to probe alongside --url (repeatable)",
    )
    _add_identity_probe_args(surf_p, timeout_default=80.0, interval_default=5.0)
    surf_p.add_argument(
        "--expect-status",
        action="append",
        dest="expect_statuses",
        default=[],
        metavar="METHOD:/path=CODE[,CODE2]",
        help="Verify HTTP status code of an additional route under --url (repeatable)",
    )
    surf_p.add_argument("--json", action="store_true", help="Emit JSON-only stdout")

    sub.add_parser("check-schema", help="Run PostgreSQL schema/enum/Alembic pre-deploy gate.")
    sub.add_parser(
        "start-schema",
        help="Run Alembic upgrade head, or verify compatibility and skip on an unknown revision.",
    )

    args = parser.parse_args(arg_list)
    try:
        if args.command == "check-tasks":
            declared = _TaskDeclaration.model_validate_json(args.manifest.read_bytes())
            print(f"tasks ok: {', '.join(task.name for task in declared.tasks)}")
            return 0
        if args.command == "surface":
            url_from_env = args.url is None
            url = (
                args.url.strip() or None
                if args.url is not None
                else os.environ.get("APP_URL", "").strip() or None
            )
            if args.expected_version is not None:
                expected_version = args.expected_version.strip() or None
            elif url_from_env:
                env_ver = os.environ.get("APP_VERSION_REF", "").strip()
                expected_version = env_ver if env_ver and env_ver != "local" else None
            else:
                expected_version = None

            if args.expected_sha is not None:
                expected_sha = args.expected_sha.strip() or None
            elif url_from_env:
                expected_sha = os.environ.get("APP_COMMIT_SHA", "").strip() or None
            else:
                expected_sha = None

            components = _parse_surface_components(args.components)
            surface_res = _probe_surface(
                url=url,
                components=components,
                expected_version=expected_version,
                expected_sha=expected_sha,
                expected_digest=args.expected_digest,
                expect_statuses=args.expect_statuses,
                timeout_seconds=args.timeout_seconds,
                interval_seconds=args.interval_seconds,
                as_json=args.json,
            )
            print(json.dumps(surface_res, sort_keys=True), flush=True)
            return 0 if surface_res["ok"] else 1

        res = _poll_until_healthy(
            args.url,
            expected_version=args.expected_version,
            expected_sha=args.expected_sha,
            expected_digest=args.expected_digest,
            timeout_seconds=args.timeout_seconds,
            interval_seconds=args.interval_seconds,
        )
        print(json.dumps(res.to_dict(), sort_keys=True))
        return 0 if res.ok else 1
    except (ValueError, OSError) as exc:
        print(f"error: {redact_value(exc)}", file=sys.stderr)
        return 1


def __dir__() -> list[str]:
    return sorted(__all__)


__all__: tuple[str, ...] = ()

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
