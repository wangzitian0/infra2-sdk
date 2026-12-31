"""Tests for `scripts/starter_pinned_check.sh` (#560)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "starter_pinned_check.sh"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _pinned_tag() -> str:
    text = (ROOT / "starter" / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r"download/(v[0-9]+\.[0-9]+\.[0-9]+)/infra2_sdk-", text)
    assert match is not None
    return match.group(1)


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    dst_script = repo / "scripts" / "starter_pinned_check.sh"
    shutil.copy2(SCRIPT, dst_script)
    shutil.copytree(ROOT / "starter", repo / "starter")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(remote))
    return repo, remote


def _publish_tag(tmp_path: Path, remote: Path, tag: str, app_images_py: str | None) -> None:
    seed = tmp_path / f"seed-{tag}"
    seed.mkdir()
    if app_images_py is not None:
        (seed / "scripts").mkdir()
        (seed / "scripts" / "app_images.py").write_text(app_images_py, encoding="utf-8")
    else:
        (seed / "README.md").write_text("no app_images.py\n", encoding="utf-8")
    _git(seed, "init", "-b", "main")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", f"tag {tag}")
    _git(seed, "tag", tag)
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "origin", f"refs/tags/{tag}")


def _run_check(
    repo: Path, remote: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "STARTER_PINNED_REMOTE": str(remote)}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(repo / "scripts" / "starter_pinned_check.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_release_pr_passes_when_pinned_tag_absent(tmp_path: Path) -> None:
    repo, remote = _make_repo(tmp_path)
    tag = _pinned_tag()

    proc = _run_check(repo, remote)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"starter-pinned: {tag} is not tagged yet" in proc.stdout
    assert "release PR" in proc.stdout


def test_pin_mismatch_in_compose_fails(tmp_path: Path) -> None:
    repo, remote = _make_repo(tmp_path)
    tag = _pinned_tag()
    compose = repo / "starter" / "compose.yaml"
    compose.write_text(
        compose.read_text(encoding="utf-8").replace(tag, "v0.0.1"),
        encoding="utf-8",
    )

    proc = _run_check(repo, remote)

    assert proc.returncode != 0
    assert "starter/compose.yaml" in proc.stderr
    assert "v0.0.1" in proc.stderr
    assert tag in proc.stderr


def test_missing_app_images_in_tagged_release_fails(tmp_path: Path) -> None:
    repo, remote = _make_repo(tmp_path)
    tag = _pinned_tag()
    _publish_tag(tmp_path, remote, tag, app_images_py=None)

    proc = _run_check(repo, remote)

    assert proc.returncode != 0
    assert "scripts/app_images.py" in proc.stderr
    assert tag in proc.stderr


def test_failing_app_images_in_tagged_release_fails(tmp_path: Path) -> None:
    repo, remote = _make_repo(tmp_path)
    tag = _pinned_tag()
    _publish_tag(
        tmp_path,
        remote,
        tag,
        app_images_py='raise SystemExit("simulated app_images failure")\n',
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_uv.chmod(fake_uv.stat().st_mode | stat.S_IXUSR)
    fake_npm = bin_dir / "npm"
    fake_npm.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_npm.chmod(fake_npm.stat().st_mode | stat.S_IXUSR)

    proc = _run_check(
        repo,
        remote,
        extra_env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )

    assert proc.returncode != 0
    assert "simulated app_images failure" in proc.stderr


def test_ls_remote_error_fails_closed(tmp_path: Path) -> None:
    repo, _remote = _make_repo(tmp_path)
    missing_remote = tmp_path / "does-not-exist.git"

    proc = _run_check(repo, missing_remote)

    assert proc.returncode != 0
    assert "git ls-remote failed" in proc.stderr
    assert "release PR" not in proc.stdout


def test_checks_step_unsupported_by_pinned_release_fails(tmp_path: Path) -> None:
    repo, remote = _make_repo(tmp_path)
    tag = _pinned_tag()
    _publish_tag(tmp_path, remote, tag, app_images_py="raise SystemExit(0)\n")

    ci_path = repo / "starter" / "ci.yml"
    ci_path.write_text(
        ci_path.read_text(encoding="utf-8").replace(
            "      - run: uv run --no-sync python -m infra2_sdk.delivery check-tasks tasks.json\n",
            "      - run: uv run --no-sync python -m infra2_sdk.nonexistent_subcommand\n",
        ),
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "lock" ]; then exit 0; fi\n'
        'if [[ "$*" == *"nonexistent_subcommand"* ]]; then\n'
        '  echo "No module named infra2_sdk.nonexistent_subcommand" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_uv.chmod(fake_uv.stat().st_mode | stat.S_IXUSR)

    proc = _run_check(
        repo,
        remote,
        extra_env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )

    assert proc.returncode != 0
    assert "checks step" in proc.stderr
    assert "failed" in proc.stderr


def test_reexports_manifest_only_when_shared_env_differs_from_pinned_tag(tmp_path: Path) -> None:
    def _seed_shared_env(seed_dir: Path, remote: Path, tag: str, content: str) -> None:
        seed_dir.mkdir()
        (seed_dir / "scripts").mkdir()
        (seed_dir / "scripts" / "app_images.py").write_text(
            "raise SystemExit(0)\n", encoding="utf-8"
        )
        data_dir = seed_dir / "src" / "infra2_sdk" / "data"
        data_dir.mkdir(parents=True)
        (data_dir / "shared_env.yaml").write_text(content, encoding="utf-8")
        _git(seed_dir, "init", "-b", "main")
        _git(seed_dir, "add", ".")
        _git(seed_dir, "commit", "-m", f"tag {tag}")
        _git(seed_dir, "tag", tag)
        _git(seed_dir, "remote", "add", "origin", str(remote))
        _git(seed_dir, "push", "origin", f"refs/tags/{tag}")

    log_file = tmp_path / "uv.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(f'#!/usr/bin/env bash\necho "$*" >> {log_file}\nexit 0\n', encoding="utf-8")
    fake_uv.chmod(fake_uv.stat().st_mode | stat.S_IXUSR)
    fake_npm = bin_dir / "npm"
    fake_npm.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_npm.chmod(fake_npm.stat().st_mode | stat.S_IXUSR)
    extra_env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    # Case 1: shared_env.yaml differs from pinned tag -> re-export runs before jobs.checks.
    repo1, remote1 = _make_repo(tmp_path / "c1")
    tag = _pinned_tag()
    data1 = repo1 / "src" / "infra2_sdk" / "data"
    data1.mkdir(parents=True)
    (data1 / "shared_env.yaml").write_text(
        "groups:\n  analytics:\n    - name: NEW_VAR\n", encoding="utf-8"
    )
    _git(repo1, "add", ".")
    _git(repo1, "commit", "-m", "add shared_env")
    _seed_shared_env(tmp_path / "seed1", remote1, tag, "groups:\n  analytics: []\n")

    proc1 = _run_check(repo1, remote1, extra_env=extra_env)
    assert "re-export env.manifest.json" in proc1.stdout
    logged1 = log_file.read_text(encoding="utf-8")
    assert "config export settings:Settings --json env.manifest.json" in logged1

    # Case 2: shared_env.yaml matches pinned tag -> re-export is skipped.
    log_file.write_text("", encoding="utf-8")
    repo2, remote2 = _make_repo(tmp_path / "c2")
    data2 = repo2 / "src" / "infra2_sdk" / "data"
    data2.mkdir(parents=True)
    same = "groups:\n  analytics: []\n"
    (data2 / "shared_env.yaml").write_text(same, encoding="utf-8")
    _git(repo2, "add", ".")
    _git(repo2, "commit", "-m", "add shared_env")
    _seed_shared_env(tmp_path / "seed2", remote2, tag, same)

    proc2 = _run_check(repo2, remote2, extra_env=extra_env)
    assert "re-export env.manifest.json" not in proc2.stdout
    logged2 = log_file.read_text(encoding="utf-8")
    assert "config export settings:Settings --json env.manifest.json" not in logged2
