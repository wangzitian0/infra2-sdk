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


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, str]]:
    """An origin with main (line 4.15) and release/4.14, and a clone of it.

    Commits: base (on both branches), on_main, on_release, and stray (on no branch of origin).
    """
    root = tmp_path_factory.mktemp("release")
    origin = root / "origin.git"
    work = root / "work"
    _git(root, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(root, "clone", "-q", str(origin), str(work))
    shas = {"base": _commit(work, "base")}
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/release/4.14")
    shas["on_main"] = _commit(work, "on_main")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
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
        ("v4.15.6", "on_main", "main"),
        ("v4.14.5", "on_release", "release/4.14"),
        ("v4.14.5", "base", "main"),
    ],
)
def test_a_tag_on_main_or_on_the_branch_of_its_line_passes(
    repo: tuple[Path, dict[str, str]], tag: str, commit: str, branch: str
) -> None:
    work, shas = repo
    result = _check(work, tag, shas[commit])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == branch


@pytest.mark.parametrize(
    ("tag", "commit"),
    [
        ("v4.15.6", "on_release"),  # a release/4.14 commit with a tag of line 4.15
        ("v4.13.9", "on_release"),  # a release/4.14 commit with a tag of line 4.13
        ("v4.14.5", "stray"),  # a commit on no branch of origin
    ],
)
def test_a_tag_outside_main_and_the_branch_of_its_line_fails(
    repo: tuple[Path, dict[str, str]], tag: str, commit: str
) -> None:
    work, shas = repo
    result = _check(work, tag, shas[commit])
    assert result.returncode == 1
    assert "is on neither main nor release/" in result.stderr


@pytest.mark.parametrize("tag", ["v4.14", "4.14.5", "v4.14.5rc1", "release/4.14"])
def test_a_tag_that_is_not_vxyz_fails(repo: tuple[Path, dict[str, str]], tag: str) -> None:
    work, shas = repo
    result = _check(work, tag, shas["on_release"])
    assert result.returncode == 1
    assert "is not a release tag vX.Y.Z" in result.stderr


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
    # The default shell of a GitHub Actions run step on Linux.
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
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
    # PyYAML reads the key `on` as True.
    assert ci[True]["push"]["branches"] == ["main", "release/*"]
    # A new push to main or to a release branch never cancels the run of an older commit:
    # the release of that commit needs its green push run.
    assert ci["concurrency"]["cancel-in-progress"] == (
        "${{ github.ref != 'refs/heads/main' && !startsWith(github.ref, 'refs/heads/release/') }}"
    )
