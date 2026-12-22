#!/usr/bin/env python3
"""Build the images of an App, and publish the ones whose journeys passed (docs/app-images.md).

Run by `.github/workflows/app-images-verify.yml` (`plan`, `build`, `verify`, `report`) and
`app-images-publish.yml` (`publish`, `report`). `--images` is a JSON object from a compose
service to its GHCR repository; the image of a commit is `<repository>:<sha7>`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

_REPOSITORY_RE = re.compile(r"ghcr\.io(/[a-z0-9]+([._-]+[a-z0-9]+)*){2,}")
_SERVICE_RE = re.compile(r"[a-zA-Z0-9_-]+")
_DIGEST_SCRIPT = Path(__file__).with_name("registry_tag_digest.sh")


class ReleaseError(Exception):
    """The run must fail: the reason is the message."""


def _images(text: str) -> dict[str, str]:
    try:
        images = json.loads(text)
    except json.JSONDecodeError:
        images = None
    if not isinstance(images, dict) or not images:
        raise ReleaseError("images must be a non-empty JSON object: {service: repository}")
    for service, repository in images.items():
        if not _SERVICE_RE.fullmatch(service):
            raise ReleaseError(f"{service!r} is not a compose service name")
        if not isinstance(repository, str) or not _REPOSITORY_RE.fullmatch(repository):
            raise ReleaseError(f"{repository!r} is not a lowercase ghcr.io repository with no tag")
    if len(set(images.values())) != len(images):
        raise ReleaseError("two services name one repository")
    return images


def _ref(repository: str, sha: str) -> str:
    return f"{repository}:{sha[:7]}"


def _image_id(ref: str) -> str:
    result = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _registry_digest(ref: str) -> str:
    """The digest the registry holds for `ref`, or `""` when it has no such tag.

    Any other answer stops the run: a tag that could not be read is not absent.
    """
    repository, tag = ref.rsplit(":", 1)
    result = subprocess.run(
        ["bash", str(_DIGEST_SCRIPT), repository, tag], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise ReleaseError(f"could not read {ref} in the registry: {result.stderr.strip()}")
    return result.stdout.strip()


def _read(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def plan(args: argparse.Namespace) -> None:
    """Make each later `docker compose` of the job use the images of this commit."""
    images = _images(args.images)
    files = [Path(f) for f in (args.compose_file, args.override_file) if f]
    for file in files:
        if not file.is_file():
            raise ReleaseError(f"no compose file {file}")
    pin = (args.dir / "compose.images.json").resolve()
    services = {s: {"image": _ref(repo, args.sha)} for s, repo in images.items()}
    _write(pin, {"services": services})
    compose = ":".join(str(f) for f in (*(f.resolve() for f in files), pin))
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as fh:
        fh.write(f"COMPOSE_FILE={compose}\n")
        fh.write(f"SERVICE_VERSION={args.sha[:7]}\n")
        fh.write(f"GIT_COMMIT_SHA={args.sha}\n")


def build(args: argparse.Namespace) -> None:
    """Build with bake: load the images, or (`--cache-write`) only write `:buildcache`."""
    images = _images(args.images)
    compose = Path(args.compose_file)
    sets: list[str] = []
    for service, repository in images.items():
        cache = f"type=registry,ref={repository}:buildcache"
        sets.append(f"{service}.tags={_ref(repository, args.sha)}")
        if args.cache_read or args.cache_write:
            sets.append(f"{service}.cache-from={cache}")
        if args.cache_write:
            sets.append(f"{service}.cache-to={cache},mode=max")
    if args.cache_write:
        sets.append("*.output=type=cacheonly")
    command = ["docker", "buildx", "bake", "-f", compose.name]
    if not args.cache_write:
        command.append("--load")
    # Single-manifest images: an older docker host cannot pull an index with attestations.
    command += ["--provenance=false", "--sbom=false"]
    # A context above the compose directory needs this. The checkout only: nothing else of
    # the runner, its registry login included, can enter a build.
    command.append(f"--allow=fs.read={Path.cwd()}")
    for value in sets:
        command += ["--set", value]
    # bake resolves a relative build context against the working directory.
    if subprocess.run([*command, *images], cwd=compose.parent).returncode != 0:
        raise ReleaseError("the image build failed")


def _count_tests(junit: Path) -> dict[str, int]:
    if not junit.is_file():
        raise ReleaseError(f"no JUnit report at {junit}")
    counts = {"passed": 0, "failed": 0, "skipped": 0}
    for case in ET.parse(junit).getroot().iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            counts["failed"] += 1
        elif case.find("skipped") is not None:
            counts["skipped"] += 1
        else:
            counts["passed"] += 1
    return counts


def verify(args: argparse.Namespace) -> None:
    """Record the images, only when journeys ran and none failed."""
    refs = [_ref(repo, args.sha) for repo in _images(args.images).values()]
    tests = _count_tests(args.junit)
    if tests["failed"] or not tests["passed"]:
        raise ReleaseError(f"not verified: {tests['passed']} passed, {tests['failed']} failed")
    images = {}
    for ref in refs:
        if not (image_id := _image_id(ref)):
            raise ReleaseError(f"no local image {ref}")
        images[ref] = image_id
    _write(args.out, {"sha": args.sha, "tests": tests, "images": images})


def publish(args: argparse.Namespace) -> None:
    """Push the verified images. A `:<sha7>` tag is written once."""
    refs = [_ref(repo, args.sha) for repo in _images(args.images).values()]
    record = _read(args.verification)
    if record is None or not record.get("tests", {}).get("passed"):
        raise ReleaseError(f"no verification at {args.verification}")
    # The job that ran the code of the App wrote the record: it names no other image.
    if record.get("sha") != args.sha or sorted(record.get("images", {})) != sorted(refs):
        raise ReleaseError(f"the verification is not of {refs} at {args.sha}")
    # Every image is checked before the first push.
    for ref in refs:
        if _image_id(ref) != record["images"][ref]:
            raise ReleaseError(f"{ref} is not the verified image")
    images: list[dict[str, str]] = []
    for ref in refs:
        if digest := _registry_digest(ref):
            images.append({"ref": ref, "state": "already-present", "digest": digest})
        else:
            if subprocess.run(["docker", "push", ref]).returncode != 0:
                raise ReleaseError(f"push of {ref} failed")
            if not (digest := _registry_digest(ref)):
                raise ReleaseError(f"{ref} has no digest after the push")
            images.append({"ref": ref, "state": "published", "digest": digest})
        _write(args.out, {"images": images})


def report(args: argparse.Namespace) -> None:
    """Write the one summary of the run."""
    verification, publication = _read(args.verification), _read(args.publication)
    lines = [f"## Image report `{args.sha[:7]}`", ""]
    if verification is None:
        lines.append("Not verified: the images of this run have no passing journey record.")
    else:
        tests = verification["tests"]
        lines.append(
            f"Verified: {tests['passed']} journeys passed, {tests['skipped']} skipped "
            "(images built from this commit)."
        )
        lines.extend(f"- built `{ref}` = `{i}`" for ref, i in verification["images"].items())
    lines.append("")
    if publication is None:
        lines.append(f"Published: none ({args.unpublished_reason}).")
    else:
        lines.append("Published:")
        for image in publication["images"]:
            note = (
                ""
                if image["state"] == "published"
                else " (tag already present, not overwritten; this run did not push it)"
            )
            lines.append(f"- `{image['ref']}` `{image['digest']}`{note}")
    text = "\n".join(lines) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    print(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler in (
        ("plan", plan),
        ("build", build),
        ("verify", verify),
        ("publish", publish),
        ("report", report),
    ):
        sub = commands.add_parser(name, help=handler.__doc__)
        sub.set_defaults(handler=handler)
        sub.add_argument("--sha", required=True)
        if name != "report":
            sub.add_argument("--images", required=True)
        if name in ("plan", "build"):
            sub.add_argument("--compose-file", required=True)
        if name == "plan":
            sub.add_argument("--override-file", default="")
            sub.add_argument("--dir", type=Path, required=True)
        if name == "build":
            sub.add_argument("--cache-read", action="store_true")
            sub.add_argument("--cache-write", action="store_true")
        if name == "verify":
            sub.add_argument("--junit", type=Path, required=True)
        if name in ("publish", "report"):
            sub.add_argument("--verification", type=Path, required=True)
        if name == "report":
            sub.add_argument("--publication", type=Path, required=True)
            sub.add_argument("--unpublished-reason", required=True)
        if name in ("verify", "publish", "report"):
            sub.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except (ReleaseError, ET.ParseError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
