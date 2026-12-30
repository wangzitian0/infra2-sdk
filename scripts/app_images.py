#!/usr/bin/env python3
"""Build the images of an App, and publish the ones whose journeys passed (docs/app-images.md).

Run by `.github/workflows/app-images-verify.yml` (`plan`, `build`, `verify`, `report`) and
`app-images-publish.yml` (`publish`, `report`). `--images` is a JSON object from a compose
service to its GHCR repository; the image of a commit is `<repository>:<sha7>`.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

_REPOSITORY_RE = re.compile(r"ghcr\.io(/[a-z0-9]+([._-]+[a-z0-9]+)*){2,}")
_SERVICE_RE = re.compile(r"[a-zA-Z0-9_-]+")
_DIGEST_SCRIPT = Path(__file__).with_name("registry_tag_digest.sh")
_DEFAULT_COMPOSE_NAMES = frozenset(
    {"compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"}
)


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


def _refs(args: argparse.Namespace) -> dict[str, str]:
    """The image of this commit of each service."""
    return {s: f"{repo}:{args.sha[:7]}" for s, repo in _images(args.images).items()}


def _local_ids(refs: Sequence[str]) -> dict[str, str]:
    ids = {}
    for ref in refs:
        if not (image_id := _image_id(ref)):
            raise ReleaseError(f"no local image {ref}")
        ids[ref] = image_id
    return ids


def _docker(*argv: str) -> str:
    # COMPOSE_PROFILES: a service of a profile is part of the stack too.
    env = {**os.environ, "COMPOSE_PROFILES": "*"}
    result = subprocess.run(["docker", *argv], env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise ReleaseError(f"docker {argv[0]} failed: {result.stderr.strip()}")
    return result.stdout


def _ran(service: str, image_id: str) -> bool:
    """Whether a container of `service` runs the image, or ran it and exited 0."""
    containers = _docker("compose", "ps", "-a", "-q", service).split()
    if not containers:
        return False
    form = "{{.Image}} {{.State.Status}} {{.State.ExitCode}}"
    for line in _docker("inspect", "--format", form, *containers).splitlines():
        image, status, code = line.split()
        if image == image_id and (status == "running" or (status, code) == ("exited", "0")):
            return True
    return False


def _output(name: str, payload: dict) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
        fh.write(f"{name}={json.dumps(payload, separators=(',', ':'))}\n")


def _json_object(text: str) -> dict:
    """A JSON object that a step or a job output carried; `{}` when it carried none."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _default_override(compose: Path) -> Path | None:
    """Return sibling `compose.override.yaml` for a default compose filename when present."""
    if compose.name not in _DEFAULT_COMPOSE_NAMES:
        return None
    candidate = compose.parent / "compose.override.yaml"
    if candidate.is_file() and candidate.resolve() != compose.resolve():
        return candidate
    return None


def _split_compose_files(raw: str) -> list[Path]:
    parts = [part.strip() for part in raw.split(":") if part.strip()]
    if not parts:
        raise ReleaseError("compose-file must not be empty")
    return [Path(part) for part in parts]


def plan(args: argparse.Namespace) -> None:
    """Make each later `docker compose` of the job use the images of this commit."""
    images = _images(args.images)
    files = _split_compose_files(args.compose_file)
    if args.override_file:
        files.append(Path(args.override_file))
    elif len(files) == 1 and (override := _default_override(files[0])) is not None:
        files.append(override)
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


def _has_oci_include(compose: Path) -> bool:
    """Whether `compose` references an `oci://` include that `buildx bake` cannot open."""
    return any(
        "oci://" in line.split("#", 1)[0] for line in compose.read_text("utf-8").splitlines()
    )


def _compose_file_args(
    compose_files: Sequence[Path], base_dir: Path, override: Path | None = None
) -> list[str]:
    base_resolved = base_dir.resolve()
    file_args: list[str] = []
    for f in compose_files:
        file_args += ["-f", os.path.relpath(f.resolve(), base_resolved)]
    if override is not None:
        file_args += ["-f", os.path.relpath(override.resolve(), base_resolved)]
    return file_args


def _resolve_compose(
    compose_files: Sequence[Path], out: Path, override: Path | None = None
) -> Path:
    """Write a standalone compose file with `oci://` includes resolved by Compose."""
    # COMPOSE_PROFILES: include profiled services so bake can build any service in --images.
    env = {**os.environ, "COMPOSE_PROFILES": "*"}
    base_dir = compose_files[0].parent
    file_args = _compose_file_args(compose_files, base_dir, override)
    result = subprocess.run(
        [
            "docker",
            "compose",
            *file_args,
            "config",
            "--no-interpolate",
            "--no-normalize",
        ],
        cwd=base_dir,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ReleaseError(f"docker compose config failed: {result.stderr.strip()}")
    out.write_text(result.stdout, encoding="utf-8")
    return out


def build(args: argparse.Namespace) -> None:
    """Build with bake: load the images, or (`--cache-write`) only write `:buildcache`."""
    images = _images(args.images)
    compose_files = _split_compose_files(args.compose_file)
    base_dir = compose_files[0].parent
    override = (
        None
        if args.override_file or len(compose_files) != 1
        else _default_override(compose_files[0])
    )
    sets: list[str] = []
    for service, repository in images.items():
        cache = f"type=registry,ref={repository}:buildcache"
        sets.append(f"{service}.tags={_ref(repository, args.sha)}")
        sets.append(f"{service}.args.GIT_COMMIT_SHA={args.sha}")
        if args.cache_read or args.cache_write:
            sets.append(f"{service}.cache-from={cache}")
        if args.cache_write:
            sets.append(f"{service}.cache-to={cache},mode=max")
    if args.cache_write:
        sets.append("*.output=type=cacheonly")
    with contextlib.ExitStack() as stack:
        if any(f.is_file() and _has_oci_include(f) for f in compose_files):
            temp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            resolved = _resolve_compose(compose_files, temp_dir / "compose.resolved.yaml", override)
            file_args = ["-f", str(resolved)]
        else:
            file_args = _compose_file_args(compose_files, base_dir, override)
        command = ["docker", "buildx", "bake", *file_args]
        if not args.cache_write:
            command.append("--load")
        # Single-manifest images: an older docker host cannot pull an index with attestations.
        command += ["--provenance=false", "--sbom=false"]
        # A context above the compose directory needs this. The checkout only: nothing else of
        # the runner, its registry login included, can enter a build.
        command.append(f"--allow=fs.read={Path.cwd()}")
        for value in sets:
            command += ["--set", value]
        # Compose-YAML bake -f resolves relative build contexts against dirname(-f);
        # _resolve_compose omits --no-path-resolution so contexts resolve to absolute paths
        # anchored at base_dir.
        if subprocess.run([*command, *images], cwd=base_dir).returncode != 0:
            raise ReleaseError("the image build failed")
    if not args.cache_write:
        # The IDs of this step: what the stack runs and publish pushes is compared with them.
        _output("images", _local_ids([_ref(repo, args.sha) for repo in images.values()]))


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
    """Record the images, only when the stack ran what was built and journeys passed."""
    refs = _refs(args)
    built = _json_object(args.built)
    if sorted(built) != sorted(refs.values()):
        raise ReleaseError(f"the build recorded no image for each of {sorted(refs.values())}")
    tests = _count_tests(args.junit)
    if tests["failed"] or not tests["passed"]:
        raise ReleaseError(f"not verified: {tests['passed']} passed, {tests['failed']} failed")
    images = _local_ids(list(refs.values()))
    for service, ref in refs.items():
        if images[ref] != built[ref]:
            raise ReleaseError(f"{ref} is not the image that was built")
        if not _ran(service, built[ref]):
            raise ReleaseError(f"no container of the service {service} ran {ref}")
    _output("verified", {"sha": args.sha, "tests": tests, "images": images})


def _push(ref: str) -> str:
    """`docker push`, three times at most. GHCR answers `unknown blob` to the first push of a
    new package.

    The tag is read again before each new push, so a tag that exists is never written over:
    its digest is returned then, and an empty string when this call pushed.
    """
    for wait in (2, 4, None):
        if subprocess.run(["docker", "push", ref]).returncode == 0:
            return ""
        if wait is None:
            raise ReleaseError(f"push of {ref} failed")
        print(f"::warning::push of {ref} failed; trying again in {wait} s", file=sys.stderr)
        time.sleep(wait)
        if held := _registry_digest(ref):
            return held


def publish(args: argparse.Namespace) -> None:
    """Push the verified images. A `:<sha7>` tag is written once."""
    refs = list(_refs(args).values())
    record = _json_object(args.verified)
    if not record.get("tests", {}).get("passed"):
        raise ReleaseError("no verification: the verify job gave no record of passed journeys")
    if record.get("sha") != args.sha or sorted(record.get("images", {})) != sorted(refs):
        raise ReleaseError(f"the verification is not of {refs} at {args.sha}")
    # Every image is checked before the first push.
    for ref in refs:
        if _image_id(ref) != record["images"][ref]:
            raise ReleaseError(f"{ref} is not the verified image")
    images: list[dict[str, str]] = []
    for ref in refs:
        if held := _registry_digest(ref) or _push(ref):
            images.append({"ref": ref, "state": "already-present", "digest": held})
        else:
            if not (digest := _registry_digest(ref)):
                raise ReleaseError(f"{ref} has no digest after the push")
            images.append({"ref": ref, "state": "published", "digest": digest})
        _write(args.out, {"images": images})


def report(args: argparse.Namespace) -> None:
    """Write the one summary of the run."""
    verification, publication = _json_object(args.verified), _read(args.publication)
    lines = [f"## Image report `{args.sha[:7]}`", ""]
    if not verification:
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
        done = {image["ref"] for image in publication["images"]}
        lines.extend(
            f"Not published, or not confirmed: `{ref}` ({args.unpublished_reason})."
            for ref in verification.get("images", {})
            if ref not in done
        )
    text = "\n".join(lines) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    if verification:
        _write(args.out.with_name("verification.json"), verification)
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
            sub.add_argument("--override-file", default="")
        if name == "plan":
            sub.add_argument("--dir", type=Path, required=True)
        if name == "build":
            sub.add_argument("--cache-read", action="store_true")
            sub.add_argument("--cache-write", action="store_true")
        if name == "verify":
            sub.add_argument("--junit", type=Path, required=True)
            sub.add_argument("--built", required=True)
        if name in ("publish", "report"):
            sub.add_argument("--verified", required=True)
        if name == "report":
            sub.add_argument("--publication", type=Path, required=True)
            sub.add_argument("--unpublished-reason", required=True)
        if name in ("publish", "report"):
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
