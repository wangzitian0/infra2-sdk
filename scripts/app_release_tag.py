#!/usr/bin/env python3
"""Cut the release tag of an App from green post-merge CI runs (or legacy infra2 ledger).

Run by the reusable workflow `.github/workflows/app-release-tag.yml` in the checkout of an
App. It picks the newest commit of `main` that is newer than the newest release tag, has no
tag, and passes either:

- `--evidence ci` (default): post-merge `push` GitHub Actions runs on `main` for that commit
  completed successfully (excluding the release-tag workflow itself); or
- `--evidence ledger` (legacy): a passing `preview.runtime` `post` record in the
  `delivery-ledger` branch of `wangzitian0/infra2`.

Then, in this order:

1. every source image (`<source prefix><7 hex>`) of the commit exists in the registry;
2. each image gets the release tag image, and a tag image that exists with another digest
   fails the run;
3. the digest of each tag image is read again and equals the source digest;
4. the git tag is created at the commit through the API, and an existing tag fails the run.

The images come first, so a run that stops leaves no git tag without images. The next run
resumes: it finds the commit whose images already carry the version and finishes it. GitHub
sends `X-Accepted-Github-Permissions: contents=write; contents=write,workflows=write` on every
403 from `POST /repos/{repo}/git/refs`, so a skip is allowed only when `.github/workflows` on
the commit actually differs from `origin/<branch>`. For a non-resumed commit whose workflows
differ, the commit is skipped before any image is promoted and the version is kept for the next
candidate. For a resumed commit whose workflows differ and that hits HTTP 403 with `workflows`
in the permission header, that commit and version are skipped and the next free patch version is
tried for the remaining eligible commits newest-first. A 403 when `.github/workflows` does not
differ from `origin/<branch>` fails the run with exit code 1. If no eligible commit can be
tagged, the run exits 0 with no action. A tag pushed with the `GITHUB_TOKEN` of a workflow
starts no workflow that runs on a tag push, so the rename of the images cannot be left to one.

The verdict is read from the fields `schema`, `env`, `phase`, `verdict`, `subject`, `units` and
`finished_at` of a stage record and from the `head_branch` and `records` of its run; infra2
owns the record (`common/deploy/stage_record.py`). An unreadable ledger, an unknown `schema`,
or a record that misses a field is an error, never "no verdict".

Exit codes: 0 tagged, dry run, or nothing to tag; 1 a step failed; 2 a wrong argument;
3 the evidence could not be read.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LEDGER_URL = "https://github.com/wangzitian0/infra2.git"
LEDGER_BRANCH = "delivery-ledger"
LEDGER_DIR = "runs/deploy"
# The `schema` of a ledger entry and of a stage record that this script reads.
KNOWN_SCHEMA = 1
PREVIEW_ENV = "preview.runtime"
PREVIEW_PHASE = "post"
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_RE = re.compile(r"^ghcr\.io/[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)+$")
EXIT_STEP, EXIT_EVIDENCE = 1, 3
BUMPS = ("patch", "minor", "major")
EVIDENCE_MODES = ("ci", "ledger")
_RELEASE_TAG_WORKFLOW_SUFFIXES = ("/release-tag.yml", "/app-release-tag.yml")

DigestOf = Callable[[str, str], str]
Retag = Callable[[str, str, str], None]
CreateTag = Callable[[str, str], None]
RefExists = Callable[[str], bool]
ReadLedger = Callable[[Sequence[str]], list[Mapping[str, Any]]]
ReadVerdicts = Callable[[Sequence[str]], dict[str, tuple[str, str]]]


class EvidenceError(Exception):
    """The ledger cannot be read as evidence: the run is red, never "no verdict"."""


class StepError(Exception):
    """A step of the promotion failed."""


class _NoReleaseTagError(StepError):
    """The branch or repository has no release tag yet."""


class WorkflowPermissionTagError(StepError):
    """GitHub refused tag creation with HTTP 403 requiring the `workflows` permission."""


def parse_tag(tag: str) -> tuple[int, int, int] | None:
    match = TAG_RE.match(tag)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def bump_version(tag: str, bump: str) -> str:
    parts = parse_tag(tag)
    if parts is None or bump not in BUMPS:
        raise ValueError(f"cannot bump {tag!r} by {bump!r}")
    major, minor, patch = parts
    if bump == "major":
        return f"v{major + 1}.0.0"
    if bump == "minor":
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor}.{patch + 1}"


def _field(mapping: Mapping[str, Any], name: str, kind: type, where: str) -> Any:
    value = mapping.get(name)
    if not isinstance(value, kind):
        raise EvidenceError(f"{where}: field {name!r} is missing or not a {kind.__name__}")
    return value


def verdicts(entries: Iterable[Mapping[str, Any]], app: str) -> dict[str, tuple[str, str]]:
    """The newest Preview verdict of each commit of `app`: sha -> (finished_at, verdict).

    Only a run of `main` counts, as in infra2: a run of another branch never does.
    """
    found: dict[str, tuple[str, str]] = {}
    for entry in entries:
        where = f"entry of run {entry.get('run_id', '?')}"
        if entry.get("schema") != KNOWN_SCHEMA:
            raise EvidenceError(f"{where}: unknown schema {entry.get('schema')!r}")
        # The API gives a run no branch now and then: infra2 writes null, and null is not main.
        if "head_branch" not in entry or not isinstance(entry["head_branch"], str | None):
            raise EvidenceError(f"{where}: field 'head_branch' is not a string or null")
        head_branch = entry["head_branch"]
        records = _field(entry, "records", list, where)
        if head_branch != "main":
            continue
        for item in records:
            if not isinstance(item, Mapping) or not isinstance(item.get("record"), Mapping):
                raise EvidenceError(f"{where}: a record row has no `record` object")
            record = item["record"]
            if record.get("env") != PREVIEW_ENV or record.get("phase") != PREVIEW_PHASE:
                continue
            if record.get("schema") != KNOWN_SCHEMA:
                raise EvidenceError(f"{where}: unknown record schema {record.get('schema')!r}")
            subject = _field(record, "subject", str, where)
            units = _field(record, "units", list, where)
            verdict = _field(record, "verdict", str, where)
            finished = _field(record, "finished_at", str, where)
            sha = subject.removeprefix("sha:")
            if not subject.startswith("sha:") or not SHA_RE.match(sha):
                raise EvidenceError(f"{where}: subject {subject!r} is not sha:<40 hex>")
            if verdict not in ("pass", "fail"):
                raise EvidenceError(f"{where}: verdict {verdict!r} is not pass or fail")
            if f"app:{app}@{sha}" not in units:
                continue
            if sha not in found or finished >= found[sha][0]:
                found[sha] = (finished, verdict)
    return found


def eligible(
    commits_newest_first: Sequence[str],
    tagged: Collection[str],
    verdict_of: Mapping[str, tuple[str, str]],
) -> list[str]:
    """The commits with no tag and a passing record of their own, newest first."""
    return [
        sha
        for sha in commits_newest_first
        if sha not in tagged and verdict_of.get(sha, ("", ""))[1] == "pass"
    ]


def _git(checkout: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise StepError(f"git {' '.join(args)}: timed out") from exc
    if result.returncode != 0:
        raise StepError(f"git {' '.join(args)}: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def newest_tag(checkout: Path, branch: str) -> tuple[str, str]:
    """The release tag of the highest version on `origin/<branch>`, and its commit."""
    merged = _git(checkout, "tag", "--merged", f"origin/{branch}", "--list", "v*").split()
    versions = sorted((t for t in merged if parse_tag(t)), key=lambda t: parse_tag(t) or (0, 0, 0))
    if not versions:
        raise _NoReleaseTagError(
            f"origin/{branch} has no release tag: the first tag is cut by hand"
        )
    tag = versions[-1]
    return tag, _git(checkout, "rev-parse", f"{tag}^{{commit}}")


def _is_ancestor(checkout: Path, sha: str, base: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(checkout), "merge-base", "--is-ancestor", sha, base],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode not in (0, 1):
        raise StepError(f"git merge-base --is-ancestor: {result.stderr.strip()[:300]}")
    return result.returncode == 0


def _workflows_differ_from_branch_tip(checkout: Path, sha: str, branch: str) -> bool:
    """Return True if `.github/workflows` on `sha` differs from `origin/<branch>`."""
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "diff",
                "--quiet",
                sha,
                f"origin/{branch}",
                "--",
                ".github/workflows",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise StepError(
            f"git diff --quiet {sha} origin/{branch} -- .github/workflows: timed out"
        ) from exc
    if result.returncode not in (0, 1):
        raise StepError(
            f"git diff --quiet {sha} origin/{branch} -- .github/workflows: "
            f"{result.stderr.strip()[:300]}"
        )
    return result.returncode == 1


def commits_after(checkout: Path, branch: str, base: str) -> list[str]:
    """The commits on the first-parent line of `origin/<branch>` after `base`, newest first.

    A merge commit counts and the commits of its branch do not: Preview checks the commit that
    `main` holds. The order is the order of the line, not the date of a commit.
    """
    found: list[str] = []
    for sha in _git(checkout, "rev-list", "--first-parent", f"origin/{branch}").split():
        if _is_ancestor(checkout, sha, base):
            break
        if _is_ancestor(checkout, base, sha):  # a commit that lacks the tagged one is no candidate
            found.append(sha)
    return found


def highest_tag(checkout: Path) -> str:
    """The release tag of the highest version in the repository, as infra2 does."""
    tags = [t for t in _git(checkout, "tag", "--list", "v*").split() if parse_tag(t)]
    if not tags:
        raise _NoReleaseTagError("the repository has no release tag: the first tag is cut by hand")
    return max(tags, key=lambda t: parse_tag(t) or (0, 0, 0))


def tagged_commits(checkout: Path) -> set[str]:
    """Each commit that a release tag `vX.Y.Z` points at, an annotated tag included."""
    out = _git(
        checkout,
        "for-each-ref",
        "refs/tags/v*",
        "--format=%(refname) %(objectname) %(*objectname)",
    )
    found: set[str] = set()
    for line in out.splitlines():
        name, *shas = line.split()
        if parse_tag(name.removeprefix("refs/tags/")):
            found.update(sha for sha in shas if SHA_RE.match(sha))
    return found


def promote(
    images: Sequence[str],
    source_prefix: str,
    short: str,
    tag: str,
    digest_of: DigestOf,
    retag: Retag,
) -> list[dict[str, str]]:
    """Give each image the tag image, all or nothing as far as a registry allows."""
    source_tag = f"{source_prefix}{short}"
    plan: list[tuple[str, str, str]] = []
    for image in images:
        source = digest_of(image, source_tag)
        if not source:
            raise StepError(
                f"{image}:{source_tag} is not in the registry; CI pushes it before a release"
            )
        have = digest_of(image, tag)
        if have and have != source:
            raise StepError(f"{image}:{tag} exists with digest {have}; the source is {source}")
        plan.append((image, source, have))
    for image, source, have in plan:
        if not have:
            retag(image, source, tag)
        now = digest_of(image, tag)
        if now != source:
            raise StepError(
                f"{image}:{tag} reads {now or 'nothing'} after the rename; wanted {source}"
            )
    return [{"image": image, "digest": source} for image, source, _ in plan]


def resume_commit(
    candidates: Sequence[str],
    images: Sequence[str],
    source_prefix: str,
    version: str,
    digest_of: DigestOf,
) -> str | None:
    """The commit whose images already carry `version` after a stopped run, or None.

    Each image that carries `version` must equal the source image of the commit: an image that
    two commits share does not decide between them.
    """
    carried = {image: digest_of(image, version) for image in images}
    carried = {image: digest for image, digest in carried.items() if digest}
    if not carried:
        return None
    for sha in candidates:
        if all(
            digest_of(image, f"{source_prefix}{sha[:7]}") == digest
            for image, digest in carried.items()
        ):
            return sha
    raise StepError(
        f"{', '.join(f'{image}:{version}' for image in carried)} exist with digests that no "
        "commit waiting for a tag has; delete those tag images (docs/app-release-tag.md) or cut "
        "the tag by hand"
    )


def run(
    *,
    checkout: Path,
    branch: str,
    app: str = "",
    images: Sequence[str],
    source_prefix: str,
    bump: str,
    dry_run: bool,
    now: datetime,
    read_ledger: ReadLedger | None = None,
    read_verdicts: ReadVerdicts | None = None,
    evidence: str = "ledger",
    digest_of: DigestOf,
    retag: Retag,
    create_tag: CreateTag,
    tag_exists_remote: RefExists,
) -> dict[str, Any]:
    try:
        base_tag, base_commit = newest_tag(checkout, branch)
        version = bump_version(highest_tag(checkout), bump)
    except _NoReleaseTagError:
        return {
            "action": "none",
            "base": "",
            "reason": (
                f"origin/{branch} has no release tag yet; cut the initial tag (for example "
                "v0.1.0) manually or via workflow_dispatch after promoting its <sha7> image "
                "before automatic tagging starts"
            ),
            "warning": (
                f"origin/{branch} has no release tag yet; skipping automatic release tagging"
            ),
        }
    candidates = commits_after(checkout, branch, base_commit)
    tagged = tagged_commits(checkout)
    untagged = [sha for sha in candidates if sha not in tagged]
    months = _months(now)
    if read_verdicts is not None:
        verdict_of = read_verdicts(untagged)
        effective_evidence = "ci" if evidence == "ci" else evidence
    else:
        if read_ledger is None:
            raise EvidenceError("no verdict reader configured")
        verdict_of = verdicts(read_ledger(months), app)
        effective_evidence = "ledger"
    waiting = eligible(candidates, tagged, verdict_of)
    if not waiting:
        if effective_evidence == "ci":
            result: dict[str, Any] = {
                "action": "none",
                "base": base_tag,
                "reason": f"no untagged commit after {base_tag} has passing push CI runs",
            }
            if untagged and not verdict_of:
                result["warning"] = (
                    f"no completed push CI runs found on {branch} for untagged commit(s) "
                    f"after {base_tag}"
                )
        else:
            result = {
                "action": "none",
                "base": base_tag,
                "reason": f"no untagged commit after {base_tag} has a passing Preview record",
            }
            if not verdict_of:
                result["warning"] = (
                    f"the ledger holds no Preview record of app {app!r} for {', '.join(months)}; "
                    "check the name of the app"
                )
        return result
    if dry_run:
        return {
            "action": "dry-run",
            "base": base_tag,
            "tag": version,
            "commit": waiting[0],
            "images": [f"{image}:{version}" for image in images],
        }
    # A stopped run left images with this version: finish that commit before a newer one.
    # GitHub sends `X-Accepted-Github-Permissions: ... workflows=write` on every git-refs 403,
    # so only skip a commit when `.github/workflows` actually differs from `origin/<branch>`.
    # Skip non-resumed commits before promoting images to avoid orphan GHCR tags (#455).
    remaining = list(waiting)
    skipped: list[dict[str, str]] = []
    while remaining:
        resumed = resume_commit(remaining, images, source_prefix, version, digest_of)
        sha = resumed or remaining[0]
        if resumed is None and _workflows_differ_from_branch_tip(checkout, sha, branch):
            skipped.append(
                {
                    "tag": "(not promoted)",
                    "commit": sha,
                    "reason": f".github/workflows differs from origin/{branch}",
                }
            )
            remaining.remove(sha)
            continue
        if tag_exists_remote(version):
            raise StepError(f"{version} exists in the repository now; a run or a person cut it")
        promoted = promote(images, source_prefix, sha[:7], version, digest_of, retag)
        try:
            create_tag(version, sha)
        except WorkflowPermissionTagError as exc:
            if not _workflows_differ_from_branch_tip(checkout, sha, branch):
                raise StepError(str(exc)) from exc
            skipped.append(
                {
                    "tag": version,
                    "commit": sha,
                    "reason": (
                        f"HTTP 403 requiring `workflows` permission; images already carry {version}"
                    ),
                }
            )
            remaining.remove(sha)
            version = bump_version(version, "patch")
            continue
        result = {"base": base_tag, "tag": version, "commit": sha, "images": promoted}
        if skipped:
            result["skipped"] = skipped
        result["action"] = "tagged"
        return result
    return {
        "action": "none",
        "base": base_tag,
        "reason": (
            f"no eligible commit after {base_tag} could be tagged "
            f"(all {len(skipped)} skipped because `.github/workflows` differs from origin/{branch})"
        ),
        "skipped": skipped,
    }


def _months(now: datetime) -> list[str]:
    """The ledger folders `YYYY/MM` of this month and the month before it."""
    year, month = now.year, now.month
    before = (year - 1, 12) if month == 1 else (year, month - 1)
    return [f"{year:04d}/{month:02d}", f"{before[0]:04d}/{before[1]:02d}"]


def read_ledger_from_git(url: str, months: Sequence[str]) -> list[Mapping[str, Any]]:
    """Clone the ledger branch (depth 1, no blobs, only the folders of `months`) and read it."""
    with tempfile.TemporaryDirectory(prefix="ledger-") as tmp:
        dest = Path(tmp) / "ledger"
        try:
            clone = subprocess.run(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--sparse",
                    "--branch",
                    LEDGER_BRANCH,
                    url,
                    str(dest),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired as exc:
            raise EvidenceError(f"cloning {LEDGER_BRANCH} of {url}: timed out") from exc
        if clone.returncode != 0:
            raise EvidenceError(
                f"cannot clone {LEDGER_BRANCH} of {url}: {clone.stderr.strip()[:300]}"
            )
        folders = [f"{LEDGER_DIR}/{month}" for month in months]
        try:
            _git(dest, "sparse-checkout", "set", "--cone", *folders)
        except StepError as exc:
            raise EvidenceError(str(exc)) from exc
        entries: list[Mapping[str, Any]] = []
        for path in sorted((dest / LEDGER_DIR).glob("*/*/*.json")):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise EvidenceError(f"cannot read {path.relative_to(dest)}: {exc}") from exc
            if not isinstance(entry, Mapping):
                raise EvidenceError(f"{path.relative_to(dest)} is not a JSON object")
            entries.append(entry)
        if not entries:
            raise EvidenceError(f"no entry under {LEDGER_DIR} for {', '.join(months)}")
        return entries


def _registry_digest(script: Path) -> DigestOf:
    def digest_of(image: str, tag: str) -> str:
        result = subprocess.run(
            [str(script.resolve()), image, tag],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=tempfile.gettempdir(),  # the App checkout must not be on the path of python3
            env={**os.environ, "PYTHONSAFEPATH": "1"},
        )
        if result.returncode != 0:
            raise StepError(f"digest of {image}:{tag}: {result.stderr.strip()[:300]}")
        return result.stdout.strip()

    return digest_of


def _registry_retag(image: str, digest: str, tag: str) -> None:
    result = subprocess.run(
        [
            "docker",
            "buildx",
            "imagetools",
            "create",
            "--prefer-index=false",  # a plain manifest stays one, so the digest stays
            "-t",
            f"{image}:{tag}",
            f"{image}@{digest}",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise StepError(f"imagetools create {image}:{tag}: {result.stderr.strip()[:300]}")


def _self_workflow_path(workflow_ref: str) -> str:
    """Extract repo-relative workflow path from GITHUB_WORKFLOW_REF."""
    if not workflow_ref:
        return ""
    before_at = workflow_ref.split("@", 1)[0]
    marker = "/.github/workflows/"
    if marker in before_at:
        return ".github/workflows/" + before_at.split(marker, 1)[1]
    return ""


def _workflow_matches(run_item: Mapping[str, Any], needle: str) -> bool:
    if not needle:
        return False
    name = str(run_item.get("name") or "")
    path = str(run_item.get("path") or "")
    base = Path(path).name if path else ""
    return needle in (name, path, base)


def _fetch_workflow_runs(url: str, token: str) -> list[Mapping[str, Any]]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "infra2-sdk-app-release-tag",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            if response.status != 200:
                raise EvidenceError(f"GET {url}: HTTP {response.status}")
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise EvidenceError(f"GET {url}: HTTP {exc.code} {exc.read()[:200]!r}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise EvidenceError(f"GET {url}: {exc}") from exc
    if not isinstance(payload, Mapping) or not isinstance(payload.get("workflow_runs"), list):
        raise EvidenceError(f"GET {url}: missing 'workflow_runs' list")
    runs: list[Mapping[str, Any]] = []
    for item in payload["workflow_runs"]:
        if not isinstance(item, Mapping):
            raise EvidenceError(f"GET {url}: workflow run item is not an object")
        for key in ("head_sha", "status", "updated_at", "name", "path"):
            if not isinstance(item.get(key), str):
                raise EvidenceError(f"GET {url}: workflow run field {key!r} is not a string")
        if "head_branch" not in item or not isinstance(item["head_branch"], str | None):
            raise EvidenceError(f"GET {url}: workflow run field 'head_branch' invalid")
        if "conclusion" not in item or not isinstance(item["conclusion"], str | None):
            raise EvidenceError(f"GET {url}: workflow run field 'conclusion' invalid")
        if not SHA_RE.match(item["head_sha"]):
            raise EvidenceError(f"GET {url}: invalid head_sha {item['head_sha']!r}")
        runs.append(item)
    return runs


def read_ci_verdicts_from_api(
    repo: str,
    branch: str,
    token: str,
    commits: Sequence[str],
    *,
    ci_workflow: str = "",
    self_workflow: str = "",
) -> dict[str, tuple[str, str]]:
    """Evaluate post-merge push CI workflow verdicts for candidate commits on `branch`."""
    if not commits:
        return {}
    if not repo:
        raise EvidenceError("GITHUB_REPOSITORY is required for --evidence=ci")
    wanted = set(commits)
    base_url = f"https://api.github.com/repos/{repo}/actions/runs"
    branch_q = urllib.parse.quote(branch, safe="")
    all_runs: list[Mapping[str, Any]] = []
    for sha in commits:
        for page in range(1, 11):
            page_runs = _fetch_workflow_runs(
                f"{base_url}?event=push&branch={branch_q}&head_sha={sha}&per_page=100&page={page}",
                token,
            )
            all_runs.extend(page_runs)
            if len(page_runs) < 100:
                break
        else:
            raise EvidenceError(
                f"more than 1000 push workflow runs for {sha}; cannot prove verdict"
            )

    grouped: dict[str, dict[str, Mapping[str, Any]]] = {}
    for item in all_runs:
        sha = str(item["head_sha"])
        if sha not in wanted or item.get("head_branch") != branch:
            continue
        path = str(item.get("path") or "")
        if ci_workflow:
            if not _workflow_matches(item, ci_workflow):
                continue
        else:
            if self_workflow and _workflow_matches(item, self_workflow):
                continue
            if path.endswith(_RELEASE_TAG_WORKFLOW_SUFFIXES):
                continue
        wf_key = str(item.get("workflow_id") or path or item.get("name"))
        per_wf = grouped.setdefault(sha, {})
        prev = per_wf.get(wf_key)
        rank = (str(item.get("updated_at") or ""), int(item.get("id") or 0))
        prev_rank = (
            (str(prev.get("updated_at") or ""), int(prev.get("id") or 0)) if prev else ("", -1)
        )
        if prev is None or rank >= prev_rank:
            per_wf[wf_key] = item

    found: dict[str, tuple[str, str]] = {}
    for sha in commits:
        per_wf = grouped.get(sha)
        if not per_wf:
            continue
        newest_runs = list(per_wf.values())
        if any(r.get("status") != "completed" for r in newest_runs):
            continue
        finished_at = max(str(r.get("updated_at") or "") for r in newest_runs)
        conclusions = [r.get("conclusion") for r in newest_runs]
        if any(c == "success" for c in conclusions) and all(
            c in ("success", "skipped") for c in conclusions
        ):
            found[sha] = (finished_at, "pass")
        else:
            found[sha] = (finished_at, "fail")
    return found


def _api_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "infra2-sdk-app-release-tag",
    }


def _api_create_tag(repo: str, token: str) -> CreateTag:
    def create_tag(tag: str, sha: str) -> None:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/git/refs",
            data=json.dumps({"ref": f"refs/tags/{tag}", "sha": sha}).encode(),
            method="POST",
            headers=_api_headers(token),
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                if response.status != 201:
                    raise StepError(f"create tag {tag}: HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            accepted = str(
                exc.headers.get("X-Accepted-Github-Permissions", "") if exc.headers else ""
            )
            if exc.code == 403 and "workflows" in accepted.lower():
                raise WorkflowPermissionTagError(_forbidden_tag_message(tag, sha)) from exc
            raise StepError(f"create tag {tag}: HTTP {exc.code} {exc.read()[:200]!r}") from exc

    return create_tag


def _forbidden_tag_message(tag: str, sha: str) -> str:
    """The one message for a 403 on tag creation whose header mentions `workflows` (#445, #455).

    GitHub sends `X-Accepted-Github-Permissions: contents=write; contents=write,workflows=write`
    on every 403 from `POST /repos/{repo}/git/refs`, including non-workflow permission errors.
    The caller must verify that `.github/workflows` on `sha` actually differs from the branch
    tip before treating this error as a workflow-permission skip; otherwise it re-raises as a
    plain `StepError` and fails the run. A 403 without `workflows` in that header keeps the
    generic message. When the images already carry the tag, a person creates the ref and the
    next run goes on from there.
    """
    return (
        f"create tag {tag} at {sha}: HTTP 403 (Resource not accessible by integration). "
        "GitHub returned a header listing the `workflows` permission (sent on every git-refs 403; "
        "skip only when `.github/workflows` differs from the branch tip). The images already carry "
        f"{tag}. Recovery: if workflows differ, a person with write access creates the tag at this "
        f"commit (`git tag {tag} {sha} && git push origin {tag}`) and the next run continues from "
        "it; otherwise check the token permissions. "
        "See docs/app-release-tag.md of infra2-sdk, section `A run that stays red`."
    )


def _api_tag_exists(repo: str, token: str) -> RefExists:
    def tag_exists(tag: str) -> bool:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/git/ref/tags/{tag}",
            headers=_api_headers(token),
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                return response.status == 200
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise StepError(f"read tag {tag}: HTTP {exc.code}") from exc

    return tag_exists


def image_arg(value: str) -> str:
    if not IMAGE_RE.match(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a lowercase ghcr.io repository")
    return value


def _format_summary(result: Mapping[str, Any]) -> str:
    """Format a concise markdown summary for `GITHUB_STEP_SUMMARY`."""
    lines = ["### App release tag", ""]
    action = result.get("action")
    if action == "tagged":
        lines.append(f"- Action: `tagged` `{result['tag']}` at `{result['commit']}`")
    elif action == "dry-run":
        lines.append(f"- Action: `dry-run` (would tag `{result['tag']}` at `{result['commit']}`)")
    else:
        lines.append(f"- Action: `none` — {result.get('reason', 'nothing to tag')}")
    skipped = result.get("skipped") or []
    if skipped:
        lines.append("")
        lines.append("Skipped un-taggable commit(s) (`.github/workflows` differs from branch tip):")
        for item in skipped:
            lines.append(f"- `{item['tag']}` at `{item['commit']}`: {item['reason']}")
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument(
        "--app", default="", help="unit name in the Preview record (required for --evidence=ledger)"
    )
    parser.add_argument(
        "--image", action="append", required=True, type=image_arg, help="lowercase GHCR repository"
    )
    parser.add_argument(
        "--source-prefix", default="", help="prefix of the 7-hex source tag, e.g. sha-"
    )
    parser.add_argument("--bump", choices=BUMPS, default="patch")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument("--evidence", choices=EVIDENCE_MODES, default="ci")
    parser.add_argument(
        "--ci-workflow",
        default="",
        help="optional CI workflow file or name required on push to branch (--evidence=ci)",
    )
    parser.add_argument("--ledger-url", default=LEDGER_URL)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.evidence == "ledger" and not args.app:
        parser.error("--app is required when --evidence=ledger")
    repo, token = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", "")
    if not args.dry_run and not (repo and token):
        print("app_release_tag: GITHUB_REPOSITORY and GITHUB_TOKEN are required", file=sys.stderr)
        return EXIT_STEP
    self_wf = _self_workflow_path(os.environ.get("GITHUB_WORKFLOW_REF", "")) or os.environ.get(
        "GITHUB_WORKFLOW", ""
    )
    try:
        if args.evidence == "ci":
            result = run(
                checkout=args.checkout,
                branch=args.branch,
                app=args.app,
                images=args.image,
                source_prefix=args.source_prefix,
                bump=args.bump,
                dry_run=args.dry_run,
                now=datetime.now(UTC),
                evidence="ci",
                read_verdicts=lambda commits: read_ci_verdicts_from_api(
                    repo,
                    args.branch,
                    token,
                    commits,
                    ci_workflow=args.ci_workflow,
                    self_workflow=self_wf,
                ),
                digest_of=_registry_digest(Path(__file__).with_name("registry_tag_digest.sh")),
                retag=_registry_retag,
                create_tag=_api_create_tag(repo, token),
                tag_exists_remote=_api_tag_exists(repo, token),
            )
        else:
            result = run(
                checkout=args.checkout,
                branch=args.branch,
                app=args.app,
                images=args.image,
                source_prefix=args.source_prefix,
                bump=args.bump,
                dry_run=args.dry_run,
                now=datetime.now(UTC),
                evidence="ledger",
                read_ledger=lambda months: read_ledger_from_git(args.ledger_url, months),
                digest_of=_registry_digest(Path(__file__).with_name("registry_tag_digest.sh")),
                retag=_registry_retag,
                create_tag=_api_create_tag(repo, token),
                tag_exists_remote=_api_tag_exists(repo, token),
            )
    except EvidenceError as exc:
        print(f"::error::app_release_tag: the evidence cannot be read: {exc}", file=sys.stderr)
        return EXIT_EVIDENCE
    except (StepError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"::error::app_release_tag: {exc}", file=sys.stderr)
        return EXIT_STEP
    if result.get("warning"):
        print(f"::warning::app_release_tag: {result['warning']}", file=sys.stderr)
    for item in result.get("skipped") or []:
        print(
            f"::warning::app_release_tag: skipped {item['tag']} at {item['commit']}: "
            f"{item['reason']}",
            file=sys.stderr,
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(_format_summary(result))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"action={result['action']}\n")
            cut = result["action"] == "tagged"  # a dry run plans a tag and cuts none
            handle.write(f"tag={result['tag'] if cut else ''}\n")
            handle.write(f"commit={result['commit'] if cut else ''}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
