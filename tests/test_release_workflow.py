"""The release workflow accepts a tag on main or on release/X.Y of its line (#350).

The tests run the real script and the real workflow step against a local git origin.
"""

from __future__ import annotations

import os
import shutil
import subprocess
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
