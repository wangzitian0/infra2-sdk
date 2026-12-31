"""`scripts/app_release_tag.py` cuts an App release tag from green post-merge push CI runs on main.

The selection runs against real git repositories (the App checkout). The registry, the GitHub
Actions API, and the tag API are replaced by recorders, so each test reads what the run would
have done to them.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "app_release_tag", ROOT / "scripts" / "app_release_tag.py"
)
assert SPEC and SPEC.loader
art = importlib.util.module_from_spec(SPEC)
sys.modules["app_release_tag"] = art
SPEC.loader.exec_module(art)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
IMAGES = ["ghcr.io/o/app-web", "ghcr.io/o/data-engine"]


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **GIT_ENV},
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.stdout.strip()


def commit(cwd: Path, name: str) -> str:
    (cwd / name).write_text(name, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


def commit_workflow(cwd: Path, content: str, name: str = "ci.yml") -> str:
    wf = cwd / ".github" / "workflows" / name
    wf.parent.mkdir(parents=True, exist_ok=True)
    wf.write_text(content, encoding="utf-8")
    git(cwd, "add", str(wf.relative_to(cwd)))
    git(cwd, "commit", "-q", "-m", f"workflow {name}")
    return git(cwd, "rev-parse", "HEAD")


def _make_workflow_app(tmp_path: Path) -> dict[str, Any]:
    """Repo where c2 and c3 differ in `.github/workflows` from origin/main (c4)."""
    repo = tmp_path / "wf-app"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    c1 = commit(repo, "c1")
    git(repo, "tag", "v0.3.1")
    c2 = commit_workflow(repo, "name: ci\n# v1\n")
    c3 = commit_workflow(repo, "name: ci\n# v2\n")
    c4 = commit_workflow(repo, "name: ci\n# v3\n")
    git(repo, "update-ref", "refs/remotes/origin/main", c4)
    return {"path": repo, "c1": c1, "c2": c2, "c3": c3, "c4": c4}


@pytest.fixture
def app(tmp_path: Path) -> dict[str, Any]:
    """An App checkout: c1 tagged v0.3.1, then c2, c3, c4 on main (origin/main = c4)."""
    repo = tmp_path / "app"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    c1 = commit(repo, "c1")
    git(repo, "tag", "v0.3.1")
    c2, c3, c4 = commit(repo, "c2"), commit(repo, "c3"), commit(repo, "c4")
    git(repo, "update-ref", "refs/remotes/origin/main", c4)
    return {"path": repo, "c1": c1, "c2": c2, "c3": c3, "c4": c4}


class World:
    """The registry and the tag API of one run, with what each one was asked to do."""

    def __init__(self, digests: dict[tuple[str, str], str] | None = None) -> None:
        self.digests = dict(digests or {})
        self.retags: list[tuple[str, str, str]] = []
        self.tags: list[tuple[str, str]] = []
        self.fail_tag = False
        self.remote_tags: set[str] = set()

    def remote_exists(self, tag: str) -> bool:
        return tag in self.remote_tags

    def digest_of(self, image: str, tag: str) -> str:
        return self.digests.get((image, tag), "")

    def retag(self, image: str, digest: str, tag: str) -> None:
        self.retags.append((image, digest, tag))
        self.digests[(image, tag)] = digest

    def create_tag(self, tag: str, sha: str) -> None:
        if self.fail_tag:
            raise art.StepError("create tag: HTTP 422")
        self.tags.append((tag, sha))


def sources(sha: str, prefix: str = "sha-") -> dict[tuple[str, str], str]:
    return {
        (image, f"{prefix}{sha[:7]}"): f"sha256:{sha[:12]}-{i}" for i, image in enumerate(IMAGES)
    }


def go(
    app: dict,
    verdicts: dict[str, tuple[str, str]],
    world: World,
    *,
    dry_run: bool = False,
    bump: str = "patch",
    source_prefix: str = "sha-",
    retag: Any = None,
) -> dict:
    return art.run(
        checkout=app["path"],
        branch="main",
        images=IMAGES,
        source_prefix=source_prefix,
        bump=bump,
        dry_run=dry_run,
        read_verdicts=lambda _commits: verdicts,
        digest_of=world.digest_of,
        retag=retag or world.retag,
        create_tag=world.create_tag,
        tag_exists_remote=world.remote_exists,
    )


def _pass(sha: str, ts: str = "2026-12-18T04:00:00Z") -> dict[str, tuple[str, str]]:
    return {sha: (ts, "pass")}


def _fail(sha: str, ts: str = "2026-12-18T04:00:00Z") -> dict[str, tuple[str, str]]:
    return {sha: (ts, "fail")}


# --- selection -----------------------------------------------------------------------------


def test_the_newest_commit_with_its_own_passing_record_is_tagged_with_the_next_patch(app) -> None:
    world = World(sources(app["c3"]))
    result = go(app, {**_pass(app["c2"]), **_pass(app["c3"])}, world)
    assert (result["action"], result["tag"], result["commit"]) == ("tagged", "v0.3.2", app["c3"])
    assert world.tags == [("v0.3.2", app["c3"])]
    assert [t for _, _, t in world.retags] == ["v0.3.2", "v0.3.2"]


def test_a_failing_record_of_the_newest_commit_leaves_the_older_green_commit_to_be_tagged(
    app,
) -> None:
    world = World(sources(app["c2"]))
    result = go(app, {**_pass(app["c2"]), **_fail(app["c4"])}, world)
    assert result["commit"] == app["c2"]


def test_no_record_means_nothing_to_tag_and_nothing_is_written(app) -> None:
    world = World(sources(app["c4"]))
    result = go(app, {}, world)
    assert result["action"] == "none"
    assert "warning" in result
    assert world.retags == [] and world.tags == []


def test_a_failing_record_alone_means_nothing_to_tag(app) -> None:
    world = World(sources(app["c4"]))
    result = go(app, _fail(app["c4"]), world)
    assert result["action"] == "none" and "warning" not in result
    assert world.tags == []


def test_a_record_of_a_descendant_does_not_cover_its_ancestor(app) -> None:
    """Only c4 has a passing verdict: the newest commit is tagged, c2 and c3 are not."""
    world = World(sources(app["c4"]))
    result = go(app, _pass(app["c4"]), world)
    assert result["commit"] == app["c4"]
    assert world.tags == [("v0.3.2", app["c4"])]


def test_a_commit_that_already_has_a_tag_is_not_a_candidate(app) -> None:
    git(app["path"], "tag", "v0.3.2", app["c4"])
    git(app["path"], "tag", "-a", "-m", "annotated", "v0.3.3", app["c3"])
    # The newest tag is v0.3.3 on c3: c4 is after it, but it carries v0.3.2 already.
    world = World(sources(app["c4"]))
    assert go(app, _pass(app["c4"]), world)["action"] == "none"


def test_a_commit_that_is_not_after_the_newest_tag_is_not_a_candidate(app) -> None:
    """c1 carries v0.3.1 and c2 is older than the newest tag v0.3.2 on c3."""
    git(app["path"], "tag", "v0.3.2", app["c3"])
    world = World(sources(app["c2"]))
    assert go(app, {**_pass(app["c2"]), **_pass(app["c1"])}, world)["action"] == "none"
    assert world.tags == []


def test_a_minor_bump_resets_the_patch(app) -> None:
    result = go(app, _pass(app["c4"]), World(sources(app["c4"])), bump="minor", dry_run=True)
    assert result["tag"] == "v0.4.0"


def test_a_higher_version_tag_off_main_raises_the_next_version_as_infra2_does(app) -> None:
    git(app["path"], "checkout", "-q", "-b", "side", app["c1"])
    off = commit(app["path"], "off")
    git(app["path"], "tag", "v0.3.7", off)  # a hotfix line: not on origin/main
    git(app["path"], "checkout", "-q", "main")
    result = go(app, _pass(app["c4"]), World(sources(app["c4"])), dry_run=True)
    assert result["tag"] == "v0.3.8" and result["base"] == "v0.3.1"


def test_a_tag_that_appeared_while_the_run_read_the_registry_stops_it_before_any_image_moves(
    app,
) -> None:
    world = World(sources(app["c4"]))
    world.remote_tags.add("v0.3.2")
    with pytest.raises(art.StepError, match="v0.3.2 exists"):
        go(app, _pass(app["c4"]), world)
    assert world.retags == [] and world.tags == []


def test_an_annotated_tag_on_a_later_commit_takes_that_commit_out_of_the_candidates(app) -> None:
    git(app["path"], "tag", "-a", "-m", "annotated", "v0.2.9", app["c4"])
    world = World({**sources(app["c3"]), **sources(app["c4"])})
    result = go(app, {**_pass(app["c3"]), **_pass(app["c4"])}, world)
    assert result["commit"] == app["c3"]


def test_a_merge_commit_is_the_candidate_and_the_commits_of_its_branch_are_not(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "merged"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, "c1")
    git(repo, "tag", "v1.0.0")
    git(repo, "checkout", "-q", "-b", "pr")
    p1 = commit(repo, "p1")
    git(repo, "checkout", "-q", "main")
    commit(repo, "c2")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge pr", "pr")
    merge = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", merge)
    box = {"path": repo}
    only_branch = go(box, _pass(p1), World(sources(p1)))
    assert only_branch["action"] == "none"  # a verdict of a branch commit tags nothing
    result = go(box, _pass(merge), World(sources(merge)))
    assert result["commit"] == merge and result["tag"] == "v1.0.1"


def test_a_commit_that_lacks_the_newest_tagged_commit_is_no_candidate(tmp_path: Path) -> None:
    """The tag v1.0.1 sits on a branch commit that main merged later: c3 does not contain it."""
    repo = tmp_path / "late-merge"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, "c1")
    git(repo, "tag", "v1.0.0")
    git(repo, "checkout", "-q", "-b", "pr")
    p1 = commit(repo, "p1")
    git(repo, "tag", "v1.0.1")  # cut by hand on the branch commit
    git(repo, "checkout", "-q", "main")
    c3 = commit(repo, "c3")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge pr", "pr")
    merge = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", merge)
    assert art.commits_after(repo, "main", p1) == [merge]
    assert c3 not in art.commits_after(repo, "main", p1)


def test_a_local_branch_named_like_a_tag_does_not_hide_the_tag(app) -> None:
    git(app["path"], "tag", "v0.2.0", app["c4"])
    git(app["path"], "branch", "v0.2.0", app["c1"])  # `%(refname:short)` would read tags/v0.2.0
    assert app["c4"] in art.tagged_commits(app["path"])


def test_the_walk_over_main_stops_at_the_newest_tag_and_does_not_read_the_whole_history(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "long"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for i in range(30):
        commit(repo, f"old{i}")
    git(repo, "tag", "v1.0.0")
    tip = commit(repo, "new")
    git(repo, "update-ref", "refs/remotes/origin/main", tip)
    calls: list[str] = []
    real = art._is_ancestor
    monkeypatch.setattr(
        art, "_is_ancestor", lambda c, sha, base: calls.append(sha) or real(c, sha, base)
    )
    assert art.commits_after(repo, "main", git(repo, "rev-parse", "v1.0.0^{commit}")) == [tip]
    assert len(calls) <= 4  # the new commit twice and the tagged commit once


def test_a_commit_with_only_a_prerelease_tag_still_waits_for_its_release_tag(app) -> None:
    git(app["path"], "tag", "v0.4.0-rc1", app["c4"])
    assert app["c4"] not in art.tagged_commits(app["path"])
    git(app["path"], "tag", "v0.2.0", app["c4"])
    assert app["c4"] in art.tagged_commits(app["path"])


def test_no_release_tag_on_main_stops_the_run(tmp_path: Path) -> None:
    repo = tmp_path / "bare-app"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    c = commit(repo, "c")
    git(repo, "update-ref", "refs/remotes/origin/main", c)
    with pytest.raises(art.StepError, match="first tag is cut by hand"):
        art.newest_tag(repo, "main")


def test_run_with_no_release_tag_skips_gracefully(tmp_path: Path) -> None:
    repo = tmp_path / "bare-app"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    c = commit(repo, "c")
    git(repo, "update-ref", "refs/remotes/origin/main", c)
    result = art.run(
        checkout=repo,
        branch="main",
        images=["ghcr.io/owner/app"],
        source_prefix="",
        bump="patch",
        dry_run=False,
        read_verdicts=lambda _commits: {},
        digest_of=lambda _img, _tag: "",
        retag=lambda _img, _src, _tag: None,
        create_tag=lambda _tag, _sha: None,
        tag_exists_remote=lambda _tag: False,
    )
    assert result["action"] == "none"
    assert result["base"] == ""
    assert "no release tag yet" in result["reason"]
    assert "v0.1.0" in result["reason"]
    assert "workflow_dispatch" not in result["reason"]
    summary = art._format_summary(result)
    assert "Action: `none`" in summary
    assert "v0.1.0" in summary


# --- the order of the promotion ---------------------------------------------------------------


def test_a_missing_source_image_stops_the_run_before_any_image_or_tag_is_written(app) -> None:
    digests = sources(app["c3"])
    del digests[(IMAGES[1], f"sha-{app['c3'][:7]}")]
    world = World(digests)
    with pytest.raises(art.StepError, match="not in the registry"):
        go(app, _pass(app["c3"]), world)
    assert world.retags == [] and world.tags == []


def test_a_tag_image_with_another_digest_stops_the_run(app) -> None:
    digests = sources(app["c3"])
    digests[(IMAGES[0], "v0.3.2")] = "sha256:other"
    world = World(digests)
    with pytest.raises(art.StepError, match="exist with digests that no commit"):
        go(app, _pass(app["c3"]), world)
    assert world.retags == [] and world.tags == []


def test_the_promotion_itself_refuses_a_tag_image_whose_digest_is_not_the_source(app) -> None:
    """The source image can change between the resume and the rename (a CI re-push)."""
    digests = sources(app["c3"])
    digests[(IMAGES[0], "v0.3.2")] = "sha256:other"
    world = World(digests)
    with pytest.raises(art.StepError, match="exists with digest"):
        art.promote(IMAGES, "sha-", app["c3"][:7], "v0.3.2", world.digest_of, world.retag)
    assert world.retags == []


def test_a_second_image_with_another_digest_stops_before_any_image_is_renamed(app) -> None:
    digests = sources(app["c3"])
    digests[(IMAGES[0], "v0.3.2")] = digests[(IMAGES[0], f"sha-{app['c3'][:7]}")]
    digests[(IMAGES[1], "v0.3.2")] = "sha256:other"  # the first image matches c3, this one not
    world = World(digests)
    with pytest.raises(art.StepError, match="exist with digests that no commit"):
        go(app, _pass(app["c3"]), world)
    assert world.retags == [] and world.tags == []


def test_a_tag_image_with_the_same_digest_is_kept_and_the_tag_is_cut(app) -> None:
    """A run that stopped after the images: the next run repeats the version and the digests."""
    digests = sources(app["c3"])
    digests[(IMAGES[0], "v0.3.2")] = digests[(IMAGES[0], f"sha-{app['c3'][:7]}")]
    world = World(digests)
    go(app, _pass(app["c3"]), world)
    assert [image for image, _, _ in world.retags] == [IMAGES[1]]
    assert world.tags == [("v0.3.2", app["c3"])]


def test_a_stopped_run_is_finished_for_its_commit_before_a_newer_commit_gets_the_version(
    app,
) -> None:
    """c3 got its images but no git tag; c4 passed since. The next run tags c3, then c4."""
    digests = {**sources(app["c3"]), **sources(app["c4"])}
    for image in IMAGES:
        digests[(image, "v0.3.2")] = digests[(image, f"sha-{app['c3'][:7]}")]
    world = World(digests)
    verdicts = {**_pass(app["c3"]), **_pass(app["c4"])}
    first = go(app, verdicts, world)
    assert (first["commit"], first["tag"]) == (app["c3"], "v0.3.2")
    assert world.retags == [] and world.tags == [("v0.3.2", app["c3"])]
    git(app["path"], "tag", "v0.3.2", app["c3"])  # the tag that the run cut
    second = go(app, verdicts, world)
    assert (second["commit"], second["tag"]) == (app["c4"], "v0.3.3")


def test_an_image_that_two_commits_share_does_not_decide_which_commit_a_stopped_run_was_for(
    app,
) -> None:
    """The first image is the same on c3 and c4; only the second tells them apart."""
    digests = {**sources(app["c3"]), **sources(app["c4"])}
    shared = digests[(IMAGES[0], f"sha-{app['c3'][:7]}")]
    digests[(IMAGES[0], f"sha-{app['c4'][:7]}")] = shared
    for image in IMAGES:
        digests[(image, "v0.3.2")] = digests[(image, f"sha-{app['c3'][:7]}")]
    result = go(app, {**_pass(app["c3"]), **_pass(app["c4"])}, World(digests))
    assert result["commit"] == app["c3"]


def test_a_stopped_run_that_renamed_only_the_second_image_is_finished(app) -> None:
    digests = {**sources(app["c3"]), **sources(app["c4"])}
    digests[(IMAGES[1], "v0.3.2")] = digests[(IMAGES[1], f"sha-{app['c3'][:7]}")]
    world = World(digests)
    result = go(app, {**_pass(app["c3"]), **_pass(app["c4"])}, world)
    assert result["commit"] == app["c3"]
    assert [image for image, _, _ in world.retags] == [IMAGES[0]]


def test_a_failed_tag_leaves_the_images_and_no_tag(app) -> None:
    world = World(sources(app["c3"]))
    world.fail_tag = True
    with pytest.raises(art.StepError):
        go(app, _pass(app["c3"]), world)
    assert len(world.retags) == 2 and world.tags == []


def test_a_rename_that_reads_back_another_digest_stops_before_the_tag(app) -> None:
    world = World(sources(app["c3"]))

    def lying_retag(image: str, digest: str, tag: str) -> None:
        world.digests[(image, tag)] = "sha256:wrong"

    with pytest.raises(art.StepError, match="after the rename"):
        go(app, _pass(app["c3"]), world, retag=lying_retag)
    assert world.tags == []


def test_a_dry_run_writes_nothing_and_reads_no_registry(app) -> None:
    world = World()  # an empty registry: a dry run must not need it
    result = go(app, _pass(app["c3"]), world, dry_run=True)
    assert result["action"] == "dry-run" and result["tag"] == "v0.3.2"
    assert result["images"] == [f"{image}:v0.3.2" for image in IMAGES]
    assert world.retags == [] and world.tags == []


def test_the_source_tag_of_an_app_with_no_prefix_is_the_seven_hex_of_the_commit(app) -> None:
    world = World(sources(app["c3"], prefix=""))
    go(app, _pass(app["c3"]), world, source_prefix="")
    assert world.tags == [("v0.3.2", app["c3"])]


# --- the effects that the tests above replace ---------------------------------------------------


def test_the_rename_keeps_the_manifest_format_so_that_the_digest_stays(monkeypatch) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(art.subprocess, "run", fake_run)
    art._registry_retag("ghcr.io/o/app-web", "sha256:" + "a" * 64, "v0.3.2")
    assert seen == [
        [
            "docker", "buildx", "imagetools", "create", "--prefer-index=false",
            "-t", "ghcr.io/o/app-web:v0.3.2", "ghcr.io/o/app-web@sha256:" + "a" * 64,
        ]
    ]  # fmt: skip


def test_the_registry_helper_runs_away_from_the_checkout_with_a_safe_python_path(
    monkeypatch, tmp_path
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "sha256:abc\n", "")

    monkeypatch.setattr(art.subprocess, "run", fake_run)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REGISTRY_TOKEN", "tok")
    digest = art._registry_digest(ROOT / "scripts" / "registry_tag_digest.sh")("ghcr.io/o/a", "t")
    assert digest == "sha256:abc"
    assert seen["cwd"] != str(tmp_path) and seen["env"]["PYTHONSAFEPATH"] == "1"
    assert seen["env"]["REGISTRY_TOKEN"] == "tok"  # the helper reads the login from the env


class _Answer:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _http_error(code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", code, "m", headers or {}, io.BytesIO(b"{}"))  # type: ignore[arg-type]


def test_the_tag_is_created_with_the_ref_and_the_commit_and_a_refusal_is_a_step_error(
    monkeypatch,
) -> None:
    sent: list[Any] = []

    def ok(request, timeout):
        sent.append(request)
        return _Answer(201)

    monkeypatch.setattr(art.urllib.request, "urlopen", ok)
    art._api_create_tag("o/app", "tok")("v0.3.2", "a" * 40)
    request = sent[0]
    assert request.full_url == "https://api.github.com/repos/o/app/git/refs"
    assert json.loads(request.data) == {"ref": "refs/tags/v0.3.2", "sha": "a" * 40}
    assert request.get_header("Authorization") == "Bearer tok"

    def refused(request, timeout):
        raise _http_error(422)

    monkeypatch.setattr(art.urllib.request, "urlopen", refused)
    with pytest.raises(art.StepError, match="HTTP 422"):
        art._api_create_tag("o/app", "tok")("v0.3.2", "a" * 40)


def test_a_403_on_tag_creation_names_the_permission_the_commit_the_version_and_the_recovery(
    monkeypatch,
) -> None:
    def refused(request, timeout):
        raise _http_error(
            403, {"X-Accepted-Github-Permissions": "contents=write; contents=write,workflows=write"}
        )

    monkeypatch.setattr(art.urllib.request, "urlopen", refused)
    with pytest.raises(art.StepError) as caught:
        art._api_create_tag("o/app", "tok")("v0.3.68", "1" * 40)
    message = str(caught.value)
    for part in (
        "create tag v0.3.68 at " + "1" * 40,
        "HTTP 403",
        "`workflows` permission",
        "git tag v0.3.68 " + "1" * 40,
        "the next run continues from it",
    ):
        assert part in message
    assert "\n" not in message


def test_a_403_without_the_workflows_permission_keeps_the_generic_message(monkeypatch) -> None:
    def refused(request, timeout):
        raise _http_error(403, {"X-Accepted-Github-Permissions": "contents=write"})

    monkeypatch.setattr(art.urllib.request, "urlopen", refused)
    with pytest.raises(art.StepError, match="HTTP 403") as caught:
        art._api_create_tag("o/app", "tok")("v0.3.68", "1" * 40)
    assert not isinstance(caught.value, art.WorkflowPermissionTagError)
    assert "workflows" not in str(caught.value)


def test_a_workflows_403_raises_workflow_permission_tag_error(monkeypatch) -> None:
    def refused(request, timeout):
        raise _http_error(403, {"X-Accepted-Github-Permissions": "workflows=write"})

    monkeypatch.setattr(art.urllib.request, "urlopen", refused)
    with pytest.raises(art.WorkflowPermissionTagError):
        art._api_create_tag("o/app", "tok")("v0.3.2", "1" * 40)


def test_older_commit_with_workflows_403_is_skipped_and_newer_commit_is_tagged(
    tmp_path, monkeypatch, capsys
) -> None:
    app = _make_workflow_app(tmp_path)
    digests = {**sources(app["c2"]), **sources(app["c4"])}
    for image in IMAGES:
        digests[(image, "v0.3.2")] = digests[(image, f"sha-{app['c2'][:7]}")]
    world = World(digests)

    def fake_urlopen(request, timeout=30):
        if request.get_method() == "POST":
            body = json.loads(request.data)
            if body["sha"] == app["c2"]:
                raise _http_error(
                    403,
                    {
                        "X-Accepted-Github-Permissions": (
                            "contents=write; contents=write,workflows=write"
                        )
                    },
                )
            world.tags.append((body["ref"].removeprefix("refs/tags/"), body["sha"]))
            return _Answer(201)
        raise _http_error(404)

    monkeypatch.setattr(art.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(art, "_registry_digest", lambda script: world.digest_of)
    monkeypatch.setattr(art, "_registry_retag", world.retag)
    monkeypatch.setattr(
        art,
        "read_ci_verdicts_from_api",
        lambda *args, **kwargs: {
            app["c2"]: ("2026-12-18T03:00:00Z", "pass"),
            app["c4"]: ("2026-12-18T04:00:00Z", "pass"),
        },
    )
    summary = tmp_path / "summary.md"
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    code = art.main(
        [
            "--image",
            IMAGES[0],
            "--image",
            IMAGES[1],
            "--source-prefix",
            "sha-",
            "--checkout",
            str(app["path"]),
        ]
    )
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert code == 0
    assert (out["action"], out["tag"], out["commit"]) == ("tagged", "v0.3.3", app["c4"])
    assert out["skipped"] == [
        {
            "tag": "v0.3.2",
            "commit": app["c2"],
            "reason": "HTTP 403 requiring `workflows` permission; images already carry v0.3.2",
        }
    ]
    # Existing v0.3.2 image digests for c2 must never be overwritten with c4.
    for image in IMAGES:
        assert world.digests[(image, "v0.3.2")] == world.digests[(image, f"sha-{app['c2'][:7]}")]
        assert world.digests[(image, "v0.3.3")] == world.digests[(image, f"sha-{app['c4'][:7]}")]
    assert world.tags == [("v0.3.3", app["c4"])]
    assert output.read_text() == f"action=tagged\ntag=v0.3.3\ncommit={app['c4']}\n"
    assert "v0.3.2" in captured.err and app["c2"] in captured.err
    summary_text = summary.read_text()
    assert "v0.3.2" in summary_text and app["c2"] in summary_text
    assert "v0.3.3" in summary_text and app["c4"] in summary_text


def test_resumed_images_for_blocked_commit_advance_to_next_free_patch_on_next_run(
    tmp_path, monkeypatch, capsys
) -> None:
    """c2 already carries v0.3.2 images and c3 carries v0.3.3; both hit workflows 403.

    On the run after c4 becomes eligible, v0.3.2 and v0.3.3 are skipped and c4 gets v0.3.4.
    """
    app = _make_workflow_app(tmp_path)
    digests = {**sources(app["c2"]), **sources(app["c3"]), **sources(app["c4"])}
    for image in IMAGES:
        digests[(image, "v0.3.2")] = digests[(image, f"sha-{app['c2'][:7]}")]
        digests[(image, "v0.3.3")] = digests[(image, f"sha-{app['c3'][:7]}")]
    world = World(digests)

    def create_tag(tag: str, sha: str) -> None:
        if sha in (app["c2"], app["c3"]):
            raise art.WorkflowPermissionTagError(art._forbidden_tag_message(tag, sha))
        world.tags.append((tag, sha))

    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(art, "_registry_digest", lambda script: world.digest_of)
    monkeypatch.setattr(art, "_registry_retag", world.retag)
    monkeypatch.setattr(art, "_api_create_tag", lambda repo, token: create_tag)
    monkeypatch.setattr(art, "_api_tag_exists", lambda repo, token: world.remote_exists)
    monkeypatch.setattr(
        art,
        "read_ci_verdicts_from_api",
        lambda *args, **kwargs: {
            app["c2"]: ("2026-12-18T02:00:00Z", "pass"),
            app["c3"]: ("2026-12-18T03:00:00Z", "pass"),
            app["c4"]: ("2026-12-18T04:00:00Z", "pass"),
        },
    )

    code = art.main(
        [
            "--image",
            IMAGES[0],
            "--image",
            IMAGES[1],
            "--source-prefix",
            "sha-",
            "--checkout",
            str(app["path"]),
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert (out["action"], out["tag"], out["commit"]) == ("tagged", "v0.3.4", app["c4"])
    assert [(s["tag"], s["commit"]) for s in out["skipped"]] == [
        ("v0.3.2", app["c2"]),
        ("v0.3.3", app["c3"]),
    ]
    assert [t for _, _, t in world.retags] == ["v0.3.4", "v0.3.4"]
    summary_text = summary.read_text()
    for token in ("v0.3.2", app["c2"], "v0.3.3", app["c3"], "v0.3.4", app["c4"]):
        assert token in summary_text


def test_non_resumed_commits_with_differing_workflows_skip_before_retag(
    tmp_path, monkeypatch, capsys
) -> None:
    """When origin/main tip has no passing CI yet, older commits whose `.github/workflows`
    differ from origin/main are skipped before promote/retag so no orphan image tags are created.
    """
    app = _make_workflow_app(tmp_path)
    digests = {**sources(app["c2"]), **sources(app["c3"])}
    world = World(digests)

    def fail_if_called(request, timeout=30):
        raise AssertionError(f"unexpected HTTP call: {request.get_method()} {request.full_url}")

    summary = tmp_path / "summary.md"
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(art.urllib.request, "urlopen", fail_if_called)
    monkeypatch.setattr(art, "_registry_digest", lambda script: world.digest_of)
    monkeypatch.setattr(art, "_registry_retag", world.retag)
    monkeypatch.setattr(
        art,
        "read_ci_verdicts_from_api",
        lambda *args, **kwargs: {
            app["c2"]: ("2026-12-18T02:00:00Z", "pass"),
            app["c3"]: ("2026-12-18T03:00:00Z", "pass"),
        },
    )

    code = art.main(
        [
            "--image",
            IMAGES[0],
            "--image",
            IMAGES[1],
            "--source-prefix",
            "sha-",
            "--checkout",
            str(app["path"]),
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["action"] == "none"
    assert ".github/workflows" in out["reason"]
    assert out["skipped"] == [
        {
            "tag": "(not promoted)",
            "commit": app["c3"],
            "reason": ".github/workflows differs from origin/main",
        },
        {
            "tag": "(not promoted)",
            "commit": app["c2"],
            "reason": ".github/workflows differs from origin/main",
        },
    ]
    assert world.retags == []
    assert world.tags == []
    assert output.read_text() == "action=none\ntag=\ncommit=\n"
    summary_text = summary.read_text()
    for token in ("none", ".github/workflows", "(not promoted)", app["c3"], app["c2"]):
        assert token in summary_text


def test_ambiguous_workflows_403_without_workflow_diff_fails_immediately(app, monkeypatch) -> None:
    """PR #551 counter-example: GitHub sends `contents=write; contents=write,workflows=write`
    on every git-refs 403. When `.github/workflows` matches origin/main, the run must fail
    with exit code 1 and must not advance to another commit or version.
    """
    digests = {**sources(app["c2"]), **sources(app["c4"])}
    world = World(digests)
    attempted: list[str] = []

    def fake_urlopen(request, timeout=30):
        if request.get_method() == "POST":
            body = json.loads(request.data)
            attempted.append(body["sha"])
            raise _http_error(
                403,
                {
                    "X-Accepted-Github-Permissions": (
                        "contents=write; contents=write,workflows=write"
                    )
                },
            )
        raise _http_error(404)

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    monkeypatch.setattr(art.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(art, "_registry_digest", lambda script: world.digest_of)
    monkeypatch.setattr(art, "_registry_retag", world.retag)
    monkeypatch.setattr(
        art,
        "read_ci_verdicts_from_api",
        lambda *args, **kwargs: {
            app["c2"]: ("2026-12-18T02:00:00Z", "pass"),
            app["c4"]: ("2026-12-18T04:00:00Z", "pass"),
        },
    )

    code = art.main(
        [
            "--image",
            IMAGES[0],
            "--image",
            IMAGES[1],
            "--source-prefix",
            "sha-",
            "--checkout",
            str(app["path"]),
        ]
    )
    assert code == art.EXIT_STEP == 1
    assert attempted == [app["c4"]]
    assert world.tags == []


def test_workflows_diff_error_or_timeout_raises_step_error(tmp_path, monkeypatch) -> None:
    with pytest.raises(art.StepError, match="git diff --quiet"):
        art._workflows_differ_from_branch_tip(tmp_path, "a" * 40, "main")

    def hang(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(art.subprocess, "run", hang)
    with pytest.raises(art.StepError, match="timed out"):
        art._workflows_differ_from_branch_tip(tmp_path, "a" * 40, "main")


def test_non_workflows_403_still_fails_immediately_without_skipping(
    app, tmp_path, monkeypatch
) -> None:
    digests = {**sources(app["c2"]), **sources(app["c4"])}
    world = World(digests)
    attempted: list[str] = []

    def fake_urlopen(request, timeout=30):
        if request.get_method() == "POST":
            body = json.loads(request.data)
            attempted.append(body["sha"])
            raise _http_error(403, {"X-Accepted-Github-Permissions": "contents=write"})
        raise _http_error(404)

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    monkeypatch.setattr(art.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(art, "_registry_digest", lambda script: world.digest_of)
    monkeypatch.setattr(art, "_registry_retag", world.retag)
    monkeypatch.setattr(
        art,
        "read_ci_verdicts_from_api",
        lambda *args, **kwargs: {
            app["c2"]: ("2026-12-18T02:00:00Z", "pass"),
            app["c4"]: ("2026-12-18T04:00:00Z", "pass"),
        },
    )

    code = art.main(
        [
            "--image",
            IMAGES[0],
            "--image",
            IMAGES[1],
            "--source-prefix",
            "sha-",
            "--checkout",
            str(app["path"]),
        ]
    )
    assert code == art.EXIT_STEP == 1
    assert attempted == [app["c4"]]
    assert world.tags == []


def test_the_tag_lookup_reads_200_as_taken_404_as_free_and_any_other_answer_as_an_error(
    monkeypatch,
) -> None:
    monkeypatch.setattr(art.urllib.request, "urlopen", lambda request, timeout: _Answer(200))
    assert art._api_tag_exists("o/app", "tok")("v0.3.2") is True

    def answer(code: int):
        def fail(request, timeout):
            raise _http_error(code)

        return fail

    monkeypatch.setattr(art.urllib.request, "urlopen", answer(404))
    assert art._api_tag_exists("o/app", "tok")("v0.3.2") is False
    monkeypatch.setattr(art.urllib.request, "urlopen", answer(500))
    with pytest.raises(art.StepError, match="HTTP 500"):
        art._api_tag_exists("o/app", "tok")("v0.3.2")


# --- the command line -----------------------------------------------------------------------


def test_a_dry_run_from_the_command_line_prints_the_choice_and_exits_zero(
    app, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(art, "read_ci_verdicts_from_api", lambda *args, **kwargs: _pass(app["c3"]))
    code = art.main(
        [
            "--image",
            IMAGES[0],
            "--checkout",
            str(app["path"]),
            "--dry-run",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["commit"] == app["c3"] and out["action"] == "dry-run"


def test_exit_codes_tell_the_evidence_a_failed_step_and_a_wrong_argument_apart(
    app, monkeypatch
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    base = [
        "--image",
        IMAGES[0],
        "--checkout",
        str(app["path"]),
    ]
    assert art.main([*base, "--dry-run"]) == art.EXIT_EVIDENCE == 3
    assert art.main(base) == art.EXIT_STEP == 1  # no token outside a dry run
    with pytest.raises(SystemExit) as wrong:
        art.main(["--image", "docker.io/x/y", "--dry-run"])
    assert wrong.value.code == 2
    with pytest.raises(SystemExit) as removed_flag:
        art.main(["--evidence", "ledger", "--image", IMAGES[0], "--dry-run"])
    assert removed_flag.value.code == 2


def test_a_timeout_of_a_command_is_a_failed_step_and_not_a_traceback(app, monkeypatch) -> None:
    def hang(**kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(art, "run", hang)
    assert art.main(["--image", IMAGES[0], "--dry-run"]) == 1


def test_a_tagged_run_exports_the_action_the_tag_and_the_commit(tmp_path, monkeypatch) -> None:
    done = {"action": "tagged", "tag": "v0.3.2", "commit": "a" * 40, "images": []}
    monkeypatch.setattr(art, "run", lambda **kwargs: done)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert art.main(["--image", IMAGES[0]]) == 0
    assert output.read_text() == f"action=tagged\ntag=v0.3.2\ncommit={'a' * 40}\n"


def test_git_that_cannot_answer_is_a_step_error(tmp_path, monkeypatch) -> None:
    with pytest.raises(art.StepError, match="is-ancestor"):
        art._is_ancestor(tmp_path, "a" * 40, "b" * 40)  # not a repository: git exits 128

    def hang(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(art.subprocess, "run", hang)
    with pytest.raises(art.StepError, match="timed out"):
        art._git(tmp_path, "status")


def test_a_dry_run_exports_the_action_and_no_tag_to_the_workflow_output(
    app, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/app")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(art, "read_ci_verdicts_from_api", lambda *args, **kwargs: _pass(app["c3"]))
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    argv = [
        "--image",
        IMAGES[0],
        "--checkout",
        str(app["path"]),
    ]
    assert art.main([*argv, "--dry-run"]) == 0
    assert output.read_text() == "action=dry-run\ntag=\ncommit=\n"


# --- CI evidence mode --------------------------------------------------------------------------


def _ci_run(
    sha: str,
    *,
    workflow_id: int = 1,
    run_id: int = 10,
    name: str = "CI",
    path: str = ".github/workflows/ci.yml",
    branch: str = "main",
    status: str = "completed",
    conclusion: str | None = "success",
    updated_at: str = "2026-12-24T12:00:00Z",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "workflow_id": workflow_id,
        "name": name,
        "path": path,
        "head_sha": sha,
        "head_branch": branch,
        "status": status,
        "conclusion": conclusion,
        "updated_at": updated_at,
    }


def _mock_runs_api(monkeypatch, pages: dict[str, dict[str, Any]]) -> None:
    class _JsonResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self.status = 200
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> _JsonResp:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    def fake_open(request, timeout=30):
        url = request.full_url
        if "head_sha=" in url:
            sha = url.split("head_sha=", 1)[1].split("&", 1)[0]
            page = int(url.split("&page=", 1)[1].split("&", 1)[0]) if "&page=" in url else 1
            entry = pages.get(f"{sha}:{page}", pages.get(sha, {"workflow_runs": []}))
            return _JsonResp(entry)
        return _JsonResp(pages.get("default", {"workflow_runs": []}))

    monkeypatch.setattr(art.urllib.request, "urlopen", fake_open)


def test_ci_evidence_picks_newest_green_commit_and_ignores_self_workflow(app, monkeypatch) -> None:
    _mock_runs_api(
        monkeypatch,
        {
            app["c2"]: {
                "workflow_runs": [
                    _ci_run(app["c2"], workflow_id=1, run_id=1, conclusion="success"),
                    # Release-tag workflow failure must not poison the commit verdict.
                    _ci_run(
                        app["c2"],
                        workflow_id=99,
                        run_id=2,
                        name="Release tag",
                        path=".github/workflows/release-tag.yml",
                        conclusion="failure",
                    ),
                ]
            },
            # c3 is still running -> omitted until completed.
            app["c3"]: {
                "workflow_runs": [
                    _ci_run(
                        app["c3"], workflow_id=1, run_id=3, status="in_progress", conclusion=None
                    )
                ]
            },
            # c4 has a failing CI run.
            app["c4"]: {
                "workflow_runs": [_ci_run(app["c4"], workflow_id=1, run_id=4, conclusion="failure")]
            },
        },
    )
    verdict_of = art.read_ci_verdicts_from_api(
        "o/app",
        "main",
        "tok",
        [app["c4"], app["c3"], app["c2"]],
        self_workflow=".github/workflows/release-tag.yml",
    )
    assert verdict_of[app["c2"]][1] == "pass"
    assert app["c3"] not in verdict_of
    assert verdict_of[app["c4"]][1] == "fail"

    world = World(sources(app["c2"], prefix=""))
    result = art.run(
        checkout=app["path"],
        branch="main",
        images=IMAGES,
        source_prefix="",
        bump="patch",
        dry_run=False,
        read_verdicts=lambda commits: verdict_of,
        digest_of=world.digest_of,
        retag=world.retag,
        create_tag=world.create_tag,
        tag_exists_remote=world.remote_exists,
    )
    assert (result["action"], result["tag"], result["commit"]) == ("tagged", "v0.3.2", app["c2"])


def test_ci_evidence_ignores_a_run_of_another_branch(app, monkeypatch) -> None:
    _mock_runs_api(
        monkeypatch, {app["c2"]: {"workflow_runs": [_ci_run(app["c2"], branch="feat/x")]}}
    )
    assert art.read_ci_verdicts_from_api("o/app", "main", "tok", [app["c2"]]) == {}


def test_ci_evidence_fails_closed_on_http_or_malformed_payload(monkeypatch) -> None:
    def http_500(request, timeout=30):
        raise _http_error(500)

    monkeypatch.setattr(art.urllib.request, "urlopen", http_500)
    with pytest.raises(art.EvidenceError, match="HTTP 500"):
        art.read_ci_verdicts_from_api("o/app", "main", "tok", ["a" * 40])

    _mock_runs_api(monkeypatch, {"a" * 40: {"not_runs": []}})
    with pytest.raises(art.EvidenceError, match="workflow_runs"):
        art.read_ci_verdicts_from_api("o/app", "main", "tok", ["a" * 40])


def test_ci_evidence_paginates_past_first_hundred_runs(app, monkeypatch) -> None:
    page1 = [
        _ci_run(
            app["c2"],
            workflow_id=i,
            run_id=i,
            name=f"wf-{i}",
            path=f".github/workflows/wf-{i}.yml",
            conclusion="success",
        )
        for i in range(1, 101)
    ]
    page2 = [
        _ci_run(
            app["c2"],
            workflow_id=101,
            run_id=101,
            name="late-failure",
            path=".github/workflows/late.yml",
            conclusion="failure",
        )
    ]
    _mock_runs_api(
        monkeypatch,
        {
            f"{app['c2']}:1": {"workflow_runs": page1},
            f"{app['c2']}:2": {"workflow_runs": page2},
        },
    )
    verdict_of = art.read_ci_verdicts_from_api("o/app", "main", "tok", [app["c2"]])
    assert verdict_of[app["c2"]][1] == "fail"


def test_ci_evidence_filters_by_ci_workflow_and_uses_head_sha_fallback(app, monkeypatch) -> None:
    _mock_runs_api(
        monkeypatch,
        {
            "default": {"workflow_runs": []},
            app["c2"]: {
                "workflow_runs": [
                    _ci_run(app["c2"], workflow_id=1, name="CI", path=".github/workflows/ci.yml"),
                    _ci_run(
                        app["c2"],
                        workflow_id=2,
                        name="Docs",
                        path=".github/workflows/docs.yml",
                        conclusion="failure",
                    ),
                ]
            },
        },
    )
    verdict_of = art.read_ci_verdicts_from_api(
        "o/app", "main", "tok", [app["c2"]], ci_workflow="ci.yml"
    )
    assert verdict_of[app["c2"]][1] == "pass"


def _mock_runs_and_jobs_api(
    monkeypatch,
    runs_by_sha: dict[str, dict[str, Any]],
    jobs_by_run: dict[int, dict[str, Any]],
) -> None:
    class _JsonResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self.status = 200
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> _JsonResp:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    def fake_open(request, timeout=30):
        url = request.full_url
        if "/jobs?" in url:
            run_id = int(url.split("/actions/runs/", 1)[1].split("/jobs?", 1)[0])
            page = int(url.split("&page=", 1)[1].split("&", 1)[0]) if "&page=" in url else 1
            key = f"{run_id}:{page}"
            if key in jobs_by_run:
                return _JsonResp(jobs_by_run[key])  # type: ignore[index]
            return _JsonResp(jobs_by_run.get(run_id, {"jobs": []}))
        if "head_sha=" in url:
            sha = url.split("head_sha=", 1)[1].split("&", 1)[0]
            return _JsonResp(runs_by_sha.get(sha, {"workflow_runs": []}))
        return _JsonResp({"workflow_runs": []})

    monkeypatch.setattr(art.urllib.request, "urlopen", fake_open)


def test_ci_evidence_evaluates_in_progress_caller_run_via_sibling_jobs(app, monkeypatch) -> None:
    # c3 is the current in-progress CI run (run_id=300); c2 is an earlier green run.
    runs_by_sha = {
        app["c2"]: {
            "workflow_runs": [
                _ci_run(
                    app["c2"], workflow_id=1, run_id=200, status="completed", conclusion="success"
                )
            ]
        },
        app["c3"]: {
            "workflow_runs": [
                _ci_run(app["c3"], workflow_id=1, run_id=300, status="in_progress", conclusion=None)
            ]
        },
    }
    green_jobs = [
        {"name": "checks", "status": "completed", "conclusion": "success"},
        {"name": "images / journey", "status": "completed", "conclusion": "success"},
        {
            "name": "images / write the image build cache",
            "status": "completed",
            "conclusion": "failure",
        },
        {"name": "verdict", "status": "completed", "conclusion": "success"},
        {"name": "publish", "status": "completed", "conclusion": "success"},
        {
            "name": "release-tag / tag (newest commit with passing CI)",
            "status": "in_progress",
            "conclusion": None,
            "steps": [{"name": "Cut the tag"}],
        },
    ]
    _mock_runs_and_jobs_api(monkeypatch, runs_by_sha, {300: {"jobs": green_jobs}})
    verdict_of = art.read_ci_verdicts_from_api(
        "o/app",
        "main",
        "tok",
        [app["c3"], app["c2"]],
        ci_workflow="ci.yml",
        self_workflow=".github/workflows/ci.yml",
        current_run_id=300,
    )
    assert verdict_of[app["c3"]][1] == "pass"
    world = World({**sources(app["c2"], prefix=""), **sources(app["c3"], prefix="")})
    result = art.run(
        checkout=app["path"],
        branch="main",
        images=IMAGES,
        source_prefix="",
        bump="patch",
        dry_run=False,
        read_verdicts=lambda _commits: verdict_of,
        digest_of=world.digest_of,
        retag=world.retag,
        create_tag=world.create_tag,
        tag_exists_remote=world.remote_exists,
    )
    assert (result["action"], result["tag"], result["commit"]) == ("tagged", "v0.3.2", app["c3"])

    # Negative control 1: sibling check job still in_progress -> falls back to c2.
    pending_jobs = [
        {"name": "checks", "status": "in_progress", "conclusion": None},
        {"name": "release-tag / tag", "status": "in_progress", "conclusion": None},
    ]
    _mock_runs_and_jobs_api(monkeypatch, runs_by_sha, {300: {"jobs": pending_jobs}})
    verdict_pending = art.read_ci_verdicts_from_api(
        "o/app", "main", "tok", [app["c3"], app["c2"]], ci_workflow="ci.yml", current_run_id=300
    )
    assert app["c3"] not in verdict_pending
    assert verdict_pending[app["c2"]][1] == "pass"

    # Negative control 2: sibling check job failed -> c3 marked fail, falls back to c2.
    failed_jobs = [
        {"name": "checks", "status": "completed", "conclusion": "failure"},
        {"name": "release-tag / tag", "status": "in_progress", "conclusion": None},
    ]
    _mock_runs_and_jobs_api(monkeypatch, runs_by_sha, {300: {"jobs": failed_jobs}})
    verdict_failed = art.read_ci_verdicts_from_api(
        "o/app", "main", "tok", [app["c3"], app["c2"]], ci_workflow="ci.yml", current_run_id=300
    )
    assert verdict_failed[app["c3"]][1] == "fail"
    assert verdict_failed[app["c2"]][1] == "pass"

    # Negative control 3: mismatched current_run_id does not inspect jobs.
    verdict_other = art.read_ci_verdicts_from_api(
        "o/app", "main", "tok", [app["c3"], app["c2"]], ci_workflow="ci.yml", current_run_id=999
    )
    assert app["c3"] not in verdict_other
    assert verdict_other[app["c2"]][1] == "pass"

    # Negative control 4: ambiguous multiple self tagger jobs fail closed.
    ambig_jobs = [
        {"name": "checks", "status": "completed", "conclusion": "success"},
        {"name": "release-tag-a", "status": "in_progress", "conclusion": None},
        {"name": "release-tag-b", "status": "in_progress", "conclusion": None},
    ]
    _mock_runs_and_jobs_api(monkeypatch, runs_by_sha, {300: {"jobs": ambig_jobs}})
    with pytest.raises(art.EvidenceError, match="ambiguous"):
        art.read_ci_verdicts_from_api(
            "o/app", "main", "tok", [app["c3"]], ci_workflow="ci.yml", current_run_id=300
        )


def test_ci_evidence_does_not_skip_caller_ci_workflow_when_ci_workflow_empty(
    app, monkeypatch
) -> None:
    _mock_runs_and_jobs_api(
        monkeypatch,
        {
            app["c2"]: {
                "workflow_runs": [
                    _ci_run(
                        app["c2"],
                        workflow_id=1,
                        run_id=10,
                        name="CI",
                        path=".github/workflows/ci.yml",
                        status="completed",
                        conclusion="failure",
                    )
                ]
            }
        },
        {},
    )
    # self_workflow is ci.yml (does NOT end with release-tag suffix), so it must NOT be skipped.
    verdict_of = art.read_ci_verdicts_from_api(
        "o/app", "main", "tok", [app["c2"]], self_workflow=".github/workflows/ci.yml"
    )
    assert verdict_of[app["c2"]][1] == "fail"


def test_ci_evidence_waits_for_declared_job_still_waiting_on_needs(app, monkeypatch) -> None:
    """664-12: a caller run must not be tagged while a declared job has no API entry yet."""
    wf_yaml = """name: CI
on: [push]
jobs:
  checks:
    runs-on: ubuntu-latest
    steps: [{run: "echo ok"}]
  images:
    needs: checks
    uses: org/repo/.github/workflows/app-images-verify.yml@v4.19.9
  verdict:
    name: Final Verdict
    needs: [checks, images]
    runs-on: ubuntu-latest
    steps: [{run: "echo ok"}]
  release-tag:
    needs: [checks, verdict]
    uses: wangzitian0/infra2-sdk/.github/workflows/app-release-tag.yml@v4.19.9
"""
    sha = commit_workflow(app["path"], wf_yaml, name="ci.yml")
    git(app["path"], "update-ref", "refs/remotes/origin/main", sha)

    runs_by_sha = {
        sha: {
            "workflow_runs": [
                _ci_run(
                    sha,
                    workflow_id=1,
                    run_id=400,
                    path=".github/workflows/ci.yml",
                    status="in_progress",
                    conclusion=None,
                )
            ]
        }
    }
    # `verdict` ("Final Verdict") has not been listed by GitHub Actions yet.
    jobs_missing_verdict = [
        {"name": "checks", "status": "completed", "conclusion": "success"},
        {"name": "images / journeys", "status": "completed", "conclusion": "success"},
        {
            "name": "release-tag / tag (newest commit with passing CI)",
            "status": "in_progress",
            "conclusion": None,
        },
    ]
    _mock_runs_and_jobs_api(monkeypatch, runs_by_sha, {400: {"jobs": jobs_missing_verdict}})
    verdict_waiting = art.read_ci_verdicts_from_api(
        "o/app",
        "main",
        "tok",
        [sha],
        ci_workflow="ci.yml",
        self_workflow=".github/workflows/ci.yml",
        current_run_id=400,
        checkout=app["path"],
    )
    assert sha not in verdict_waiting

    # Once every declared job (including custom name + matrix + reusable prefix) is listed:
    jobs_all_present = [
        {"name": "checks (3.12)", "status": "completed", "conclusion": "success"},
        {"name": "images / journeys", "status": "completed", "conclusion": "success"},
        {"name": "Final Verdict", "status": "completed", "conclusion": "success"},
        {
            "name": "release-tag / tag (newest commit with passing CI)",
            "status": "in_progress",
            "conclusion": None,
        },
    ]
    _mock_runs_and_jobs_api(monkeypatch, runs_by_sha, {400: {"jobs": jobs_all_present}})
    verdict_ready = art.read_ci_verdicts_from_api(
        "o/app",
        "main",
        "tok",
        [sha],
        ci_workflow="ci.yml",
        self_workflow=".github/workflows/ci.yml",
        current_run_id=400,
        checkout=app["path"],
    )
    assert verdict_ready[sha][1] == "pass"


def test_stdlib_workflow_job_parser_ignores_nested_keys_and_keeps_commented_headers() -> None:
    wf_yaml = """name: CI
on: [push]
jobs:
  checks:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/upload-artifact@v4
        with:
          name: test-results
      - id: s1
        name: Run checks
        run: echo ok
  verdict: # trailing comment must not drop job
    name: Final Verdict # comment
    needs: [checks]
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
  test-release-tag:
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests/test_app_release_tag.py
  release-tag:
    uses: wangzitian0/infra2-sdk/.github/workflows/app-release-tag.yml@v4.19.9
"""
    parsed = art._parse_workflow_jobs_stdlib(wf_yaml, "ci.yml")
    assert set(parsed) == {"checks", "verdict", "test-release-tag", "release-tag"}
    assert parsed["checks"]["name"] == ""
    assert parsed["checks"]["uses"] == ""
    assert parsed["verdict"]["name"] == "Final Verdict"
    assert not art._is_declared_self_tagger("test-release-tag", parsed["test-release-tag"])
    assert art._is_declared_self_tagger("release-tag", parsed["release-tag"])


# --- the reusable workflow ---------------------------------------------------------------------


def test_the_reusable_workflow_runs_the_script_of_the_version_that_the_caller_pinned() -> None:
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "app-release-tag.yml").read_text())
    assert set(doc["on"]) == {"workflow_call"}
    inputs = doc["on"]["workflow_call"]["inputs"]
    assert set(inputs) == {
        "images",
        "source_tag_prefix",
        "ci_workflow",
        "bump",
        "dry_run",
    }
    assert inputs["images"]["required"]
    assert inputs["ci_workflow"]["default"] == ""
    job = doc["jobs"]["tag"]
    assert job["permissions"] == {"contents": "write", "packages": "write", "actions": "read"}
    assert job["if"] == (
        "(github.ref == 'refs/heads/main' && "
        'contains(fromJSON(\'["schedule","workflow_dispatch","push"]\'), github.event_name)) '
        "|| (github.event_name == 'workflow_run' && github.event.workflow_run.event == 'push' "
        "&& github.event.workflow_run.head_repository.full_name == github.repository "
        "&& github.event.workflow_run.head_branch == 'main' "
        "&& github.event.workflow_run.conclusion == 'success')"
    )
    assert set(doc["on"]["workflow_call"]["outputs"]) == {"action", "tag", "commit"}
    assert job["concurrency"] == {
        "group": "app-release-tag-${{ github.repository }}",
        "cancel-in-progress": False,
    }
    checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    app_checkout, sdk_checkout = checkouts
    assert app_checkout["with"]["fetch-depth"] == 0
    assert app_checkout["with"]["persist-credentials"] is False  # the API needs no git login
    # The script comes from the SDK at the commit of this workflow file, not from the App.
    assert sdk_checkout["with"]["repository"] == "${{ job.workflow_repository }}"
    assert sdk_checkout["with"]["ref"] == "${{ job.workflow_sha }}"
    assert sdk_checkout["with"]["persist-credentials"] is False
    runs = [s["run"] for s in job["steps"] if "run" in s]
    assert any("app_release_tag.py" in r for r in runs)
    # The caller's inputs reach the script through the environment, never through the shell text.
    for step in job["steps"]:
        assert "${{ inputs." not in step.get("run", ""), step
