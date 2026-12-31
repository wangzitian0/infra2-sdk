#!/usr/bin/env python3
"""Cut the release tag of an App from green post-merge CI runs.

Run by the reusable workflow `.github/workflows/app-release-tag.yml` in the checkout of an
App. It picks the newest commit of `main` that is newer than the newest release tag, has no
tag, and whose post-merge `push` GitHub Actions runs on `main` completed successfully
(excluding the release-tag workflow itself).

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
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_RE = re.compile(r"^ghcr\.io/[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)+$")
EXIT_STEP, EXIT_EVIDENCE = 1, 3
BUMPS = ("patch", "minor", "major")
_RELEASE_TAG_WORKFLOW_SUFFIXES = ("/release-tag.yml", "/app-release-tag.yml")
_CACHE_JOB_NAME = "write the image build cache"

DigestOf = Callable[[str, str], str]
Retag = Callable[[str, str, str], None]
CreateTag = Callable[[str, str], None]
RefExists = Callable[[str], bool]
ReadVerdicts = Callable[[Sequence[str]], dict[str, tuple[str, str]]]


class EvidenceError(Exception):
    """The CI evidence cannot be read: the run is red, never "no verdict"."""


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
    images: Sequence[str],
    source_prefix: str,
    bump: str,
    dry_run: bool,
    read_verdicts: ReadVerdicts,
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
                "v0.1.0) manually after promoting its <sha7> image before automatic tagging starts"
            ),
            "warning": (
                f"origin/{branch} has no release tag yet; skipping automatic release tagging"
            ),
        }
    candidates = commits_after(checkout, branch, base_commit)
    tagged = tagged_commits(checkout)
    untagged = [sha for sha in candidates if sha not in tagged]
    verdict_of = read_verdicts(untagged)
    waiting = eligible(candidates, tagged, verdict_of)
    if not waiting:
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


def _fetch_run_jobs(url: str, token: str) -> list[Mapping[str, Any]]:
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
    if not isinstance(payload, Mapping) or not isinstance(payload.get("jobs"), list):
        raise EvidenceError(f"GET {url}: missing 'jobs' list")
    jobs: list[Mapping[str, Any]] = []
    for item in payload["jobs"]:
        if not isinstance(item, Mapping):
            raise EvidenceError(f"GET {url}: job item is not an object")
        for key in ("name", "status"):
            if not isinstance(item.get(key), str):
                raise EvidenceError(f"GET {url}: job field {key!r} is not a string")
        if "conclusion" not in item or not isinstance(item["conclusion"], str | None):
            raise EvidenceError(f"GET {url}: job field 'conclusion' invalid")
        steps = item.get("steps")
        if steps is not None and not isinstance(steps, list):
            raise EvidenceError(f"GET {url}: job field 'steps' is not a list")
        jobs.append(item)
    return jobs


def _is_self_tagger_job(job: Mapping[str, Any]) -> bool:
    if job.get("status") == "completed":
        return False
    name_low = str(job.get("name") or "").lower()
    if (
        name_low == "tag (newest commit with passing ci)"
        or name_low.endswith(" / tag (newest commit with passing ci)")
        or "release-tag" in name_low
        or "app-release-tag" in name_low
    ):
        return True
    for step in job.get("steps") or ():
        if isinstance(step, Mapping) and str(step.get("name") or "") == "Cut the tag":
            return True
    return False


def _is_cache_job(job: Mapping[str, Any]) -> bool:
    if job.get("status") != "completed" or job.get("conclusion") == "cancelled":
        return False
    name_low = str(job.get("name") or "").lower()
    return name_low == _CACHE_JOB_NAME or name_low.endswith(f" / {_CACHE_JOB_NAME}")


def _parse_workflow_jobs_from_yaml(text: str, source: str) -> dict[str, dict[str, str]]:
    """Return `{job_id: {"name": ..., "uses": ...}}` from a GitHub Actions workflow YAML."""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return _parse_workflow_jobs_stdlib(text, source)
    try:
        doc = yaml.safe_load(text)
    except Exception as exc:
        raise EvidenceError(f"cannot parse workflow {source}: {exc}") from exc
    if not isinstance(doc, Mapping) or not isinstance(doc.get("jobs"), Mapping):
        raise EvidenceError(f"workflow {source} has no 'jobs' mapping")
    jobs: dict[str, dict[str, str]] = {}
    for job_id, spec in doc["jobs"].items():
        if not isinstance(job_id, str) or not isinstance(spec, Mapping):
            continue
        jobs[job_id] = {
            "name": str(spec.get("name") or "") if isinstance(spec.get("name"), str) else "",
            "uses": str(spec.get("uses") or "") if isinstance(spec.get("uses"), str) else "",
        }
    return jobs


def _parse_workflow_jobs_stdlib(text: str, source: str) -> dict[str, dict[str, str]]:
    """Minimal indentation fallback parser for workflow `jobs:` when PyYAML is absent."""
    jobs: dict[str, dict[str, str]] = {}
    in_jobs = False
    jobs_indent = -1
    job_indent = -1
    attr_indent = -1
    current_job: str | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if not in_jobs:
            if indent == 0 and re.sub(r"\s+#.*$", "", stripped) == "jobs:":
                in_jobs = True
                jobs_indent = indent
            continue
        if indent <= jobs_indent:
            break
        if job_indent == -1:
            job_indent = indent
        no_comment = re.sub(r"\s+#.*$", "", stripped)
        if indent == job_indent and no_comment.endswith(":") and not no_comment.startswith("- "):
            current_job = no_comment[:-1].strip().strip("'\"")
            attr_indent = -1
            if current_job:
                jobs[current_job] = {"name": "", "uses": ""}
        elif current_job and indent > job_indent and not stripped.startswith("- "):
            if attr_indent == -1:
                attr_indent = indent
            if indent != attr_indent:
                continue
            for field in ("name", "uses"):
                if stripped.startswith(f"{field}:"):
                    val = re.sub(r"\s+#.*$", "", stripped.split(":", 1)[1].strip())
                    if val and not val.startswith("|") and not val.startswith(">"):
                        jobs[current_job][field] = val.strip("'\"")
    if not in_jobs:
        raise EvidenceError(f"workflow {source} has no 'jobs' mapping")
    return jobs


def _read_declared_workflow_jobs(
    checkout: Path | None, sha: str, workflow_path: str
) -> dict[str, dict[str, str]] | None:
    """Read declared job IDs from `<sha>:<workflow_path>` in `checkout` when available."""
    if checkout is None or not workflow_path:
        return None
    norm = workflow_path.split("@", 1)[0].strip()
    if not norm.startswith(".github/workflows/"):
        return None
    exists = subprocess.run(
        ["git", "-C", str(checkout), "cat-file", "-e", f"{sha}:{norm}"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if exists.returncode != 0:
        return None
    shown = _git(checkout, "show", f"{sha}:{norm}")
    return _parse_workflow_jobs_from_yaml(shown, f"{sha}:{norm}")


def _job_entry_matches_label(entry_name_low: str, label_low: str) -> bool:
    return (
        entry_name_low == label_low
        or entry_name_low.startswith(f"{label_low} (")
        or entry_name_low.startswith(f"{label_low} / ")
    )


def _declared_job_present(
    job_id: str,
    spec: Mapping[str, str],
    all_job_names_low: Sequence[str],
) -> bool:
    raw_name = (spec.get("name") or "").strip()
    if raw_name:
        if "${{" in raw_name:
            prefix = raw_name.split("${{", 1)[0].strip().lower()
            if not prefix:
                return True
            return any(name.startswith(prefix) for name in all_job_names_low)
        target = raw_name.lower()
        return any(_job_entry_matches_label(name, target) for name in all_job_names_low)
    return any(_job_entry_matches_label(name, job_id.lower()) for name in all_job_names_low)


def _is_declared_self_tagger(job_id: str, spec: Mapping[str, str]) -> bool:
    uses_path = (spec.get("uses") or "").split("@", 1)[0].strip()
    if uses_path.endswith(_RELEASE_TAG_WORKFLOW_SUFFIXES):
        return True
    name_low = (spec.get("name") or "").strip().lower()
    return (
        job_id.lower() in {"release-tag", "app-release-tag"}
        or name_low == "tag (newest commit with passing ci)"
        or name_low.endswith(" / tag (newest commit with passing ci)")
    )


def _effective_current_run_conclusion(
    repo: str,
    token: str,
    run_id: int,
    *,
    declared_jobs: Mapping[str, Mapping[str, str]] | None = None,
) -> str | None:
    jobs_url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/jobs"
    all_jobs: list[Mapping[str, Any]] = []
    for page in range(1, 11):
        page_jobs = _fetch_run_jobs(f"{jobs_url}?per_page=100&page={page}", token)
        all_jobs.extend(page_jobs)
        if len(page_jobs) < 100:
            break
    else:
        raise EvidenceError(f"more than 1000 jobs in workflow run {run_id}; cannot prove verdict")
    self_jobs = [job for job in all_jobs if _is_self_tagger_job(job)]
    if len(self_jobs) > 1:
        raise EvidenceError(
            f"ambiguous release-tag jobs in workflow run {run_id}: "
            f"{[job.get('name') for job in self_jobs]}"
        )
    if declared_jobs is not None:
        all_names_low = [str(job.get("name") or "").lower() for job in all_jobs]
        for job_id, spec in declared_jobs.items():
            if _is_declared_self_tagger(job_id, spec):
                continue
            if not _declared_job_present(job_id, spec, all_names_low):
                return None
    self_ids = {id(job) for job in self_jobs}
    check_jobs = [job for job in all_jobs if id(job) not in self_ids and not _is_cache_job(job)]
    if not check_jobs:
        return None
    if any(job.get("status") != "completed" for job in check_jobs):
        return None
    conclusions = [job.get("conclusion") for job in check_jobs]
    if any(c == "success" for c in conclusions) and all(
        c in ("success", "skipped") for c in conclusions
    ):
        return "success"
    return "failure"


def read_ci_verdicts_from_api(
    repo: str,
    branch: str,
    token: str,
    commits: Sequence[str],
    *,
    ci_workflow: str = "",
    self_workflow: str = "",
    current_run_id: int | None = None,
    checkout: Path | None = None,
) -> dict[str, tuple[str, str]]:
    """Evaluate post-merge push CI workflow verdicts for candidate commits on `branch`."""
    if not commits:
        return {}
    if not repo:
        raise EvidenceError("GITHUB_REPOSITORY is required")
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
            if (
                self_workflow
                and self_workflow.endswith(_RELEASE_TAG_WORKFLOW_SUFFIXES)
                and _workflow_matches(item, self_workflow)
            ):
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
        conclusions: list[str | None] = []
        pending = False
        for run_item in newest_runs:
            if run_item.get("status") == "completed":
                conclusions.append(run_item.get("conclusion"))
            elif current_run_id is not None and int(run_item.get("id") or 0) == current_run_id:
                declared = _read_declared_workflow_jobs(
                    checkout, sha, str(run_item.get("path") or "")
                )
                eff = _effective_current_run_conclusion(
                    repo, token, current_run_id, declared_jobs=declared
                )
                if eff is None:
                    pending = True
                    break
                conclusions.append(eff)
            else:
                pending = True
                break
        if pending:
            continue
        finished_at = max(str(r.get("updated_at") or "") for r in newest_runs)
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
        "--image", action="append", required=True, type=image_arg, help="lowercase GHCR repository"
    )
    parser.add_argument(
        "--source-prefix", default="", help="prefix of the 7-hex source tag, e.g. sha-"
    )
    parser.add_argument("--bump", choices=BUMPS, default="patch")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument(
        "--ci-workflow",
        default="",
        help="optional CI workflow file or name required on push to branch",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    repo, token = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", "")
    if not args.dry_run and not (repo and token):
        print("app_release_tag: GITHUB_REPOSITORY and GITHUB_TOKEN are required", file=sys.stderr)
        return EXIT_STEP
    self_wf = _self_workflow_path(os.environ.get("GITHUB_WORKFLOW_REF", "")) or os.environ.get(
        "GITHUB_WORKFLOW", ""
    )
    raw_run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    current_run_id = int(raw_run_id) if raw_run_id.isdigit() else None
    try:
        result = run(
            checkout=args.checkout,
            branch=args.branch,
            images=args.image,
            source_prefix=args.source_prefix,
            bump=args.bump,
            dry_run=args.dry_run,
            read_verdicts=lambda commits: read_ci_verdicts_from_api(
                repo,
                args.branch,
                token,
                commits,
                ci_workflow=args.ci_workflow,
                self_workflow=self_wf,
                current_run_id=current_run_id,
                checkout=args.checkout,
            ),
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
