"""The release workflow accepts a tag on main or on release/X.Y of its line (#350), and keeps
the Canary image that the registry holds for a tag (#324 Slice 11).

The tests run the real scripts and the real workflow steps against a local git origin and a
local registry.
"""

from __future__ import annotations

import base64
import http.server
import os
import shutil
import socket
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_release_branch.sh"
WORKFLOWS = ROOT / ".github" / "workflows"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True, timeout=30
    )
    return result.stdout.strip()


def _commit(cwd: Path, name: str) -> str:
    (cwd / name).write_text(name, encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", name)
    return _git(cwd, "rev-parse", "HEAD")


def _set_version(cwd: Path, version: str) -> None:
    (cwd / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n', encoding="utf-8")
    _git(cwd, "add", "pyproject.toml")


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, str]]:
    """An origin with main (line 4.15), release/4.14 and release/4.15, and a clone of it.

    Commits: base (version 4.14.4, on main and on release/4.14), on_main (version 4.15.5),
    on_release (on release/4.14 only), on_release_15 (on release/4.15 only) and stray (on no
    branch of origin).
    """
    root = tmp_path_factory.mktemp("release")
    origin = root / "origin.git"
    work = root / "work"
    _git(root, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(root, "clone", "-q", str(origin), str(work))
    _set_version(work, "4.14.4")
    shas = {"base": _commit(work, "base")}
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/release/4.14")
    _set_version(work, "4.15.5")
    shas["on_main"] = _commit(work, "on_main")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    shas["on_release_15"] = _commit(work, "on_release_15")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/release/4.15")
    _git(work, "checkout", "-q", "-b", "maint", shas["base"])
    shas["on_release"] = _commit(work, "on_release")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/release/4.14")
    shas["stray"] = _commit(work, "stray")
    (work / "scripts").mkdir()
    shutil.copy2(SCRIPT, work / "scripts" / SCRIPT.name)
    return work, shas


def _check(work: Path, tag: str, commit: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), tag, commit],
        cwd=work,
        env={**os.environ, **GIT_ENV},
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(
    ("tag", "commit", "branch"),
    [
        ("v4.15.6", "on_main", "main"),  # the line of main
        ("v4.16.0", "on_main", "main"),  # a newer line
        ("v4.14.5", "on_release", "release/4.14"),  # an older line, on its branch
        ("v4.14.5", "base", "release/4.14"),  # on both branches: the older line wins
    ],
)
def test_a_tag_on_the_branch_of_its_line_passes(
    repo: tuple[Path, dict[str, str]], tag: str, commit: str, branch: str
) -> None:
    work, shas = repo
    result = _check(work, tag, shas[commit])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == branch


@pytest.mark.parametrize(
    ("tag", "commit", "message"),
    [
        # The line of main releases from main only, also when release/4.15 exists.
        ("v4.15.6", "on_release", "is not on main"),
        ("v4.15.6", "on_release_15", "is not on main"),
        # An older line releases from its own branch only.
        ("v4.14.5", "on_main", "is not on release/4.14"),
        ("v4.13.9", "on_release", "is not on release/4.13"),
        ("v3.9.0", "on_release", "is not on release/3.9"),  # an older major line
        ("v4.14.5", "stray", "is not on release/4.14"),
    ],
)
def test_a_tag_outside_the_branch_of_its_line_fails(
    repo: tuple[Path, dict[str, str]], tag: str, commit: str, message: str
) -> None:
    work, shas = repo
    result = _check(work, tag, shas[commit])
    assert result.returncode == 1
    assert message in result.stderr


@pytest.mark.parametrize(
    "tag",
    ["v4.14", "4.14.5", "v4.14.5rc1", "release/4.14", "v04.14.5", "v4.014.5", "v4.14.05"],
)
def test_a_tag_that_is_not_vxyz_fails(repo: tuple[Path, dict[str, str]], tag: str) -> None:
    work, shas = repo
    result = _check(work, tag, shas["on_release"])
    assert result.returncode == 1
    assert "is not a release tag vX.Y.Z" in result.stderr


def test_an_unreadable_version_on_main_refuses_each_tag(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "pyproject.toml").write_text('[project]\ndynamic = ["version"]\n', encoding="utf-8")
    _git(work, "add", "pyproject.toml")
    sha = _commit(work, "base")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    result = _check(work, "v4.15.6", sha)
    assert result.returncode == 1
    assert "cannot read the version of pyproject.toml on main" in result.stderr


def _release_steps() -> list[dict]:
    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    return workflow["jobs"]["release"]["steps"]


def _run_branch_step(work: Path, tmp_path: Path, tag: str, commit: str) -> tuple[int, str]:
    (step,) = [s for s in _release_steps() if s.get("id") == "branch"]
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        **GIT_ENV,
        "GITHUB_REF_NAME": tag,
        "GITHUB_SHA": commit,
        "GITHUB_OUTPUT": str(output),
    }
    # A run step with no `shell:` runs as `bash -e {0}` on Linux.
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode, output.read_text(encoding="utf-8")


def test_the_release_step_passes_and_records_the_branch(
    repo: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    work, shas = repo
    code, output = _run_branch_step(work, tmp_path, "v4.14.5", shas["on_release"])
    assert code == 0
    assert output == "branch=release/4.14\n"


def test_the_release_step_stops_the_job_when_the_check_fails(
    repo: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    work, shas = repo
    code, output = _run_branch_step(work, tmp_path, "v4.15.6", shas["on_release"])
    assert code != 0
    assert output == ""


def test_only_a_tag_on_main_becomes_the_latest_release() -> None:
    name = "Publish immutable GitHub release artifacts"
    (publish,) = [s for s in _release_steps() if s.get("name") == name]
    assert publish["env"]["LATEST"] == "${{ steps.branch.outputs.branch == 'main' }}"
    assert '"--latest=${LATEST}"' in publish["run"]


def test_release_promotes_ci_wheel_without_rebuilding() -> None:
    steps = _release_steps()
    assert not any("uv build" in str(step.get("run", "")) for step in steps)
    (download,) = [
        s
        for s in steps
        if s.get("name") == "Download verified CI package artifacts for tagged commit"
    ]
    assert "--name python-package" in download["run"]
    assert '--commit "$GITHUB_SHA"' in download["run"]
    assert "sha256sum dist/*" in download["run"]


def test_ci_runs_on_a_push_to_main_and_to_each_release_branch() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    # PyYAML reads the key `on` as True. The pattern does not match the release pull
    # request branches release/vX.Y.Z.
    assert ci[True]["push"]["branches"] == ["main", "release/[0-9]+.[0-9]+"]
    # A push run has the group of its commit: a newer push never cancels or replaces it.
    assert ci["concurrency"] == {
        "group": (
            "${{ github.workflow }}-${{ github.event_name == 'push' && github.sha || github.ref }}"
        ),
        "cancel-in-progress": "${{ github.event_name != 'push' }}",
    }


DIGEST_SCRIPT = ROOT / "scripts" / "registry_tag_digest.sh"
DIGEST = "sha256:" + "a" * 64
# Each manifest type that a push can make.
MEDIA_TYPES = [
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
]
# The tags of each repository of the local registry: status, media type and digest.
# `v4.15.0` to `v4.15.3` exist, one for each manifest type.
REGISTRY_TAGS = {
    **{f"v4.15.{n}": (200, media_type, DIGEST) for n, media_type in enumerate(MEDIA_TYPES)},
    "abcdef1": (200, MEDIA_TYPES[0], DIGEST),
    "v5.0.0": (500, "", ""),
    "v6.0.0": (200, MEDIA_TYPES[0], ""),
}
LOGIN = "Basic " + base64.b64encode(b"actor:secret").decode()


class _Registry(http.server.BaseHTTPRequestHandler):
    """Answers as ghcr.io does: a read token for a repository, then the HEAD of a manifest.

    `owner/image` is public and `owner/private` needs a login. `owner/denied` gets a token
    that the manifest address refuses. A tag gives 404 when the Accept header does not name
    its media type, as on ghcr.io.
    """

    def log_message(self, format: str, *args: object) -> None:
        return

    def _answer(self, status: int, headers: dict[str, str], body: bytes = b"") -> None:
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/token?service=ghcr.io&scope=repository:owner/image:pull":
            self._answer(200, {}, b'{"token": "pull-image"}')
        elif self.path == "/token?service=ghcr.io&scope=repository:owner/private:pull":
            if self.headers.get("Authorization") == LOGIN:
                self._answer(200, {}, b'{"token": "pull-private"}')
            else:
                self._answer(403, {})
        elif self.path == "/token?service=ghcr.io&scope=repository:owner/denied:pull":
            self._answer(200, {}, b'{"token": "pull-other"}')
        else:
            self._answer(400, {})

    def do_HEAD(self) -> None:
        # The path is /v2/owner/<name>/manifests/<tag>.
        _, _, _, name, _, tag = self.path.split("/")
        if self.headers.get("Authorization") != f"Bearer pull-{name}":
            self._answer(401, {})
            return
        status, media_type, digest = REGISTRY_TAGS.get(tag, (404, "", ""))
        accepted = [a.strip() for a in ",".join(self.headers.get_all("Accept", [])).split(",")]
        if status == 200 and media_type not in accepted:
            status = 404
        headers = {"Content-Type": media_type} if status == 200 else {}
        if status == 200 and digest:
            headers["Docker-Content-Digest"] = digest
        self._answer(status, headers)


@pytest.fixture(scope="module")
def registry() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Registry)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _closed_address() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def _registry_env(url: str, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"REGISTRY_USER", "REGISTRY_TOKEN"}}
    return {**env, "REGISTRY_URL": url, **extra}


def _digest(url: str, image: str, tag: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(DIGEST_SCRIPT), image, tag],
        cwd=ROOT,
        env=_registry_env(url, **extra),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(
    ("image", "tag", "login", "printed"),
    [
        # The tag exists, in each manifest type.
        *[("ghcr.io/owner/image", f"v4.15.{n}", {}, DIGEST + "\n") for n in range(4)],
        ("ghcr.io/owner/image", "v4.15.10", {}, ""),  # the registry has no such tag
        (
            "ghcr.io/owner/private",
            "v4.15.0",
            {"REGISTRY_USER": "actor", "REGISTRY_TOKEN": "secret"},
            DIGEST + "\n",
        ),
    ],
)
def test_the_script_prints_the_digest_of_a_tag_and_nothing_for_no_tag(
    registry: str, image: str, tag: str, login: dict[str, str], printed: str
) -> None:
    result = _digest(registry, image, tag, **login)
    assert result.returncode == 0, result.stderr
    assert result.stdout == printed


@pytest.mark.parametrize(
    ("image", "tag", "message"),
    [
        ("ghcr.io/owner/image", "v5.0.0", "answered HTTP 500"),
        ("ghcr.io/owner/image", "v6.0.0", "its answer has no digest"),
        ("ghcr.io/owner/private", "v4.15.0", "gives no read token"),  # no login
        ("ghcr.io/owner/denied", "v4.15.0", "answered HTTP 401"),  # the token cannot read it
    ],
)
def test_an_answer_that_is_not_a_tag_or_no_tag_fails(
    registry: str, image: str, tag: str, message: str
) -> None:
    result = _digest(registry, image, tag)
    assert result.returncode == 1
    assert result.stdout == ""
    assert message in result.stderr


def test_a_registry_that_gives_no_answer_fails() -> None:
    result = _digest(_closed_address(), "ghcr.io/owner/image", "v4.15.0")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "gives no read token" in result.stderr


def _image_steps() -> list[dict]:
    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    return workflow["jobs"]["canary-todo-image"]["steps"]


@pytest.mark.parametrize(
    ("tag", "code", "output"),
    [
        ("v4.15.0", 0, f"digest={DIGEST}\n"),  # the tag exists: the later steps do not run
        ("v4.15.10", 0, "digest=\n"),  # no such tag: the later steps build and push
        ("v5.0.0", 1, ""),  # no clear answer: the job stops
    ],
)
def test_the_image_step_records_the_digest_and_stops_the_job_on_an_unclear_answer(
    registry: str, tmp_path: Path, tag: str, code: int, output: str
) -> None:
    (step,) = [s for s in _image_steps() if s.get("id") == "tag"]
    recorded = tmp_path / "github_output"
    recorded.write_text("", encoding="utf-8")
    env = _registry_env(
        registry, IMAGE="ghcr.io/owner/image", GITHUB_REF_NAME=tag, GITHUB_OUTPUT=str(recorded)
    )
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == code, result.stderr
    assert recorded.read_text(encoding="utf-8") == output


def test_the_image_job_promotes_only_when_the_registry_has_no_such_tag(
    registry: str, tmp_path: Path
) -> None:
    steps = _image_steps()
    (index,) = [i for i, s in enumerate(steps) if s.get("id") == "tag"]
    # Nothing builds or promotes before the registry is read.
    assert all("run" not in s and "docker" not in s.get("uses", "") for s in steps[:index])
    later = steps[index + 1 :]
    (report,) = [s for s in later if s.get("if") == "steps.tag.outputs.digest != ''"]
    assert "docker" not in report["run"]
    promote_steps = [s for s in later if s is not report]
    assert all(s.get("if") == "steps.tag.outputs.digest == ''" for s in promote_steps)
    (promote,) = [s for s in promote_steps if "run" in s]
    assert "docker buildx imagetools create" in promote["run"]
    assert "docker push" not in promote["run"]
    assert not any("build-push-action" in s.get("uses", "") for s in steps)

    # Missing short-SHA image in the registry fails closed before invoking docker.
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    missing = subprocess.run(
        ["bash", "-e", "-c", promote["run"]],
        cwd=ROOT,
        env=_registry_env(
            registry,
            IMAGE="ghcr.io/owner/image",
            GITHUB_SHA="deadbeef0000",
            GITHUB_REF_NAME="v4.15.10",
            REGISTRY_USER="actor",
            REGISTRY_TOKEN="secret",
            GITHUB_STEP_SUMMARY=str(summary),
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert missing.returncode != 0
    assert "missing source short-SHA image" in missing.stderr

    # Existing short-SHA image promotes via `docker buildx imagetools create` with @digest.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls_log = tmp_path / "docker.calls"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{calls_log}"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    present = subprocess.run(
        ["bash", "-e", "-c", promote["run"]],
        cwd=ROOT,
        env=_registry_env(
            registry,
            PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            IMAGE="ghcr.io/owner/image",
            GITHUB_SHA="ABCDEF1999999",
            GITHUB_REF_NAME="v4.15.0",
            REGISTRY_USER="actor",
            REGISTRY_TOKEN="secret",
            GITHUB_STEP_SUMMARY=str(summary),
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert present.returncode == 0, present.stderr
    calls = calls_log.read_text(encoding="utf-8").splitlines()
    assert any("login ghcr.io" in c for c in calls)
    assert any(
        f"buildx imagetools create -t ghcr.io/owner/image:v4.15.0 ghcr.io/owner/image@{DIGEST}" in c
        for c in calls
    )


def test_ci_write_once_short_sha_matrix() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    matrix_versions = ci["jobs"]["test"]["strategy"]["matrix"]["python-version"]
    assert matrix_versions == ["3.11", "3.12", "3.13"]
    canary_steps = ci["jobs"]["canary-todo"]["steps"]
    (push_step,) = [s for s in canary_steps if s.get("name") == "Push short SHA Canary Todo image"]
    assert "refs/heads/release/" in push_step["if"]
    assert "scripts/registry_tag_digest.sh" in push_step["run"]
    assert push_step["env"]["REGISTRY_USER"] == "${{ github.actor }}"
    assert push_step["env"]["REGISTRY_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_auto_release_workflow_promotes_after_green_push_ci() -> None:
    wf = yaml.safe_load((WORKFLOWS / "auto-release.yml").read_text(encoding="utf-8"))
    trigger = wf[True]["workflow_run"]
    assert trigger["workflows"] == ["CI"]
    assert trigger["types"] == ["completed"]
    assert trigger["branches"] == ["main", "release/**"]
    job = wf["jobs"]["release"]
    assert job["if"] == (
        "github.event.workflow_run.event == 'push' && "
        "github.event.workflow_run.conclusion == 'success'"
    )
    assert wf["permissions"] == {"contents": "write", "packages": "write", "actions": "read"}
    runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "scripts/check_release_branch.sh" in runs
    assert "scripts/check_minor_bump.py" in runs
    assert "scripts/registry_tag_digest.sh" in runs
    assert 'if [ "$existing" != "$short_digest" ]; then' in runs
    assert 'if [ "$promoted_digest" != "$short_digest" ]; then' in runs
    assert 'if [ "$rc" -eq 2 ]; then' in runs
    assert "imagetools create --prefer-index=false" in runs
    assert "gh release create" in runs
    assert "gh release upload" in runs
    assert "X-Accepted-Github-Permissions" in runs
    assert wf["jobs"]["testkit"]["if"] == "needs.release.outputs.testkit_complete == 'false'"
    assert job["outputs"]["testkit_complete"] == "${{ steps.meta.outputs.testkit_complete }}"
    assert job["outputs"]["assets_complete"] == "${{ steps.meta.outputs.assets_complete }}"
