#!/usr/bin/env python3
"""Cut the release tag of an App from the green Preview verdict of the infra2 ledger.

Run by the reusable workflow `.github/workflows/app-release-tag.yml` in the checkout of an
App. It picks the newest commit of `main` that is newer than the newest release tag, has no
tag, and has a passing Preview record of its own in the ledger of `wangzitian0/infra2`
(the branch `delivery-ledger`, read with one `git clone`; no token and no cross-repository
write). Then, in this order:

1. every source image (`<source prefix><7 hex>`) of the commit exists in the registry;
2. each image gets the release tag image, and a tag image that exists with another digest
   fails the run;
3. the digest of each tag image is read again and equals the source digest;
4. the git tag is created at the commit through the API, and an existing tag fails the run.

The images come first, so a run that stops leaves no git tag without images, and the next
run computes the same version and the same digests. A tag pushed with the `GITHUB_TOKEN` of
a workflow starts no workflow that runs on a tag push, so the rename of the images cannot be
left to one.

The verdict is read from six fields (`schema`, `env`, `phase`, `verdict`, `subject`, `units`)
of a stage record and from the `head_branch` of its run; infra2 owns the record
(`common/deploy/stage_record.py`). An unreadable ledger, an unknown `schema`, or a record
that misses a field is an error, never "no verdict".

Exit codes: 0 tagged, dry run, or nothing to tag; 1 a step failed; 2 the evidence could not
be read.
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
BUMPS = ("patch", "minor", "major")

DigestOf = Callable[[str, str], str]
Retag = Callable[[str, str, str], None]
CreateTag = Callable[[str, str], None]
ReadLedger = Callable[[Sequence[str]], list[Mapping[str, Any]]]


class EvidenceError(Exception):
    """The ledger cannot be read as evidence: the run is red, never "no verdict"."""


class StepError(Exception):
    """A step of the promotion failed."""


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
        if entry.get("head_branch") != "main":
            continue
        for item in entry.get("records") or []:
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


def choose(
    commits_newest_first: Sequence[str],
    tagged: Collection[str],
    verdict_of: Mapping[str, tuple[str, str]],
) -> str | None:
    """The newest commit with no tag and a passing record of its own, or None."""
    for sha in commits_newest_first:
        if sha not in tagged and verdict_of.get(sha, ("", ""))[1] == "pass":
            return sha
    return None


def _git(checkout: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(checkout), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise StepError(f"git {' '.join(args)}: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def newest_tag(checkout: Path, branch: str) -> tuple[str, str]:
    """The release tag of the highest version on `origin/<branch>`, and its commit."""
    merged = _git(checkout, "tag", "--merged", f"origin/{branch}", "--list", "v*").split()
    versions = sorted((t for t in merged if parse_tag(t)), key=lambda t: parse_tag(t) or (0, 0, 0))
    if not versions:
        raise StepError(f"origin/{branch} has no release tag: the first tag is cut by hand")
    tag = versions[-1]
    return tag, _git(checkout, "rev-parse", f"{tag}^{{commit}}")


def commits_after(checkout: Path, branch: str, base: str) -> list[str]:
    """The commits of `origin/<branch>` that are not reachable from `base`, newest first."""
    out = _git(checkout, "rev-list", f"origin/{branch}", "--not", base)
    return out.split()


def tagged_commits(checkout: Path) -> set[str]:
    """Each commit that a release tag points at, an annotated tag included."""
    out = _git(
        checkout,
        "for-each-ref",
        "refs/tags/v*",
        "--format=%(objectname) %(*objectname)",
    )
    return {sha for line in out.splitlines() for sha in line.split() if SHA_RE.match(sha)}


def tag_exists(checkout: Path, tag: str) -> bool:
    return bool(_git(checkout, "tag", "--list", tag))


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


def run(
    *,
    checkout: Path,
    branch: str,
    app: str,
    images: Sequence[str],
    source_prefix: str,
    bump: str,
    dry_run: bool,
    now: datetime,
    read_ledger: ReadLedger,
    digest_of: DigestOf,
    retag: Retag,
    create_tag: CreateTag,
) -> dict[str, Any]:
    base_tag, base_commit = newest_tag(checkout, branch)
    version = bump_version(base_tag, bump)
    months = _months(now)
    verdict_of = verdicts(read_ledger(months), app)
    sha = choose(commits_after(checkout, branch, base_commit), tagged_commits(checkout), verdict_of)
    if sha is None:
        return {
            "action": "none",
            "base": base_tag,
            "reason": f"no untagged commit after {base_tag} has a passing Preview record",
        }
    if tag_exists(checkout, version):
        raise StepError(f"{version} exists on a commit that is not on origin/{branch}")
    result: dict[str, Any] = {"action": "dry-run", "base": base_tag, "tag": version, "commit": sha}
    if dry_run:
        result["images"] = [f"{image}:{version}" for image in images]
        return result
    result["images"] = promote(images, source_prefix, sha[:7], version, digest_of, retag)
    create_tag(version, sha)
    result["action"] = "tagged"
    return result


def _months(now: datetime) -> list[str]:
    """The ledger folders `YYYY/MM` of this month and the month before it."""
    year, month = now.year, now.month
    before = (year - 1, 12) if month == 1 else (year, month - 1)
    return [f"{year:04d}/{month:02d}", f"{before[0]:04d}/{before[1]:02d}"]


def read_ledger_from_git(url: str, months: Sequence[str]) -> list[Mapping[str, Any]]:
    """Clone the ledger branch (depth 1, no blobs, only the folders of `months`) and read it."""
    with tempfile.TemporaryDirectory(prefix="ledger-") as tmp:
        dest = Path(tmp) / "ledger"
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
            [str(script), image, tag], check=False, capture_output=True, text=True, timeout=120
        )
        if result.returncode != 0:
            raise StepError(f"digest of {image}:{tag}: {result.stderr.strip()[:300]}")
        return result.stdout.strip()

    return digest_of


def _registry_retag(image: str, digest: str, tag: str) -> None:
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "create", "-t", f"{image}:{tag}", f"{image}@{digest}"],
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise StepError(f"imagetools create {image}:{tag}: {result.stderr.strip()[:300]}")


def _api_create_tag(repo: str, token: str) -> CreateTag:
    def create_tag(tag: str, sha: str) -> None:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/git/refs",
            data=json.dumps({"ref": f"refs/tags/{tag}", "sha": sha}).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "infra2-sdk-app-release-tag",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                if response.status != 201:
                    raise StepError(f"create tag {tag}: HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            raise StepError(f"create tag {tag}: HTTP {exc.code} {exc.read()[:200]!r}") from exc

    return create_tag


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--app", required=True, help="unit name in the Preview record, app:<app>@<sha>"
    )
    parser.add_argument("--image", action="append", required=True, help="lowercase GHCR repository")
    parser.add_argument(
        "--source-prefix", default="", help="prefix of the 7-hex source tag, e.g. sha-"
    )
    parser.add_argument("--bump", choices=BUMPS, default="patch")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument("--ledger-url", default=LEDGER_URL)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    repo, token = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", "")
    if not args.dry_run and not (repo and token):
        print("app_release_tag: GITHUB_REPOSITORY and GITHUB_TOKEN are required", file=sys.stderr)
        return 1
    try:
        result = run(
            checkout=args.checkout,
            branch=args.branch,
            app=args.app,
            images=args.image,
            source_prefix=args.source_prefix,
            bump=args.bump,
            dry_run=args.dry_run,
            now=datetime.now(UTC),
            read_ledger=lambda months: read_ledger_from_git(args.ledger_url, months),
            digest_of=_registry_digest(Path(__file__).with_name("registry_tag_digest.sh")),
            retag=_registry_retag,
            create_tag=_api_create_tag(repo, token),
        )
    except EvidenceError as exc:
        print(f"::error::app_release_tag: the evidence cannot be read: {exc}", file=sys.stderr)
        return 2
    except (StepError, ValueError) as exc:
        print(f"::error::app_release_tag: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"action={result['action']}\n")
            handle.write(f"tag={result.get('tag', '')}\n")
            handle.write(f"commit={result.get('commit', '')}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
