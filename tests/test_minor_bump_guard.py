"""`scripts/check_minor_bump.py` refuses a new minor line without an incompatible change of the
public API (README "Versions"; infra2-sdk#413).

The tests read the real script. The snapshot test reads this repository, so a reader that finds
nothing (a green that proves nothing) fails. The replay tests need the release tags and skip in
a shallow clone; the `package` job runs the script on a full clone.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_minor_bump.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_minor_bump", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_minor_bump"] = module
    spec.loader.exec_module(module)
    return module


guard = _load()

INIT = '__all__ = ("mod",)\n'
MODULE_V1 = """
from enum import Enum
from typing import Literal

from infra2_sdk._core import Hidden

_Kind = Literal["code", "real_llm"]

__all__ = ("run", "Row", "Hidden", "Color")


def run(app, *, retries=3, strict=True):
    return None


class Row:
    needs: tuple[_Kind, ...] = ()
    name: str = "x"

    def render(self, width=80):
        return ""


class Color(Enum):
    RED = "red"
    BLUE = "blue"
"""
CORE = "class Hidden:\n    value: int = 0\n    def get(self, key):\n        return key\n"
CLI = (
    "import argparse\n"
    "def build():\n"
    "    p = argparse.ArgumentParser()\n"
    "    s = p.add_subparsers()\n"
    "    s.add_parser('check')\n"
    "    p.add_argument('--against')\n"
    "    p.add_argument('--json', action='store_true')\n"
)
STAGES = "cells:\n  ci.pre:\n    capabilities: [code, real_llm]\n"
WORKFLOW = """
name: tag
"on":
  workflow_call:
    inputs:
      app: {type: string, required: true}
      dry_run: {type: boolean, default: false}
    outputs:
      tag: {value: x}
"""


def _tree(module: str = MODULE_V1, **extra: str) -> dict[str, str]:
    files = {
        "src/infra2_sdk/__init__.py": INIT,
        "src/infra2_sdk/mod.py": module,
        "src/infra2_sdk/_core.py": CORE,
        "src/infra2_sdk/cli.py": CLI,
        "src/infra2_sdk/data/stages.yaml": STAGES,
        ".github/workflows/tag.yml": WORKFLOW,
    }
    files.update(extra)
    return files


def _breaks(old: Mapping[str, str], new: Mapping[str, str]) -> list[str]:
    return guard.compare(guard.snapshot(old), guard.snapshot(new))


def _joined(old: Mapping[str, str], new: Mapping[str, str]) -> str:
    return "\n".join(_breaks(old, new))


def test_the_same_tree_has_no_break() -> None:
    assert _breaks(_tree(), _tree()) == []


def test_an_addition_is_not_a_break() -> None:
    module = (
        MODULE_V1.replace('"Color")', '"Color", "extra")').replace(
            "def run(app, *, retries=3, strict=True):",
            "def run(app, *, retries=3, strict=True, verbose=False):",
        )
        + "\n\ndef extra():\n    return 1\n"
    )
    module = module.replace('name: str = "x"', 'name: str = "x"\n    other: int = 1')
    module = module.replace('RED = "red"', 'RED = "red"\n    GREEN = "green"')
    module = module.replace(
        '_Kind = Literal["code", "real_llm"]', '_Kind = Literal["code", "real_llm", "new"]'
    )
    new = _tree(
        module,
        **{
            "src/infra2_sdk/cli.py": CLI
            + "    p.add_argument('--new')\n    s.add_parser('more')\n",
            "src/infra2_sdk/data/stages.yaml": STAGES.replace("real_llm]", "real_llm, extra]")
            + "  ci.post:\n    capabilities: [code]\n",
            ".github/workflows/tag.yml": WORKFLOW.replace(
                "    outputs:", "      more: {type: string}\n    outputs:\n      other: {value: y}"
            ),
        },
    )
    assert _breaks(_tree(), new) == []


_RUN = "def run(app, *, retries=3, strict=True):"


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (
            '__all__ = ("run", "Row", "Hidden", "Color")',
            '__all__ = ("run", "Row", "Color")',
            "Hidden: public name is removed",
        ),
        (_RUN, "def run(application, *, retries=3, strict=True):", "parameter `app` is removed"),
        (_RUN, "def run(app, *, retries=3):", "parameter `strict` is removed"),
        (_RUN, "def run(app, *, retries, strict=True):", "parameter `retries` lost its default"),
        (_RUN, "def run(app, *, retries=3, strict=True, mode):", "new required parameter `mode`"),
        (_RUN, "def run(retries, app, *, strict=True):", "positional parameter `app` moved"),
        (
            '_Kind = Literal["code", "real_llm"]',
            '_Kind = Literal["code"]',
            "no longer accepts `real_llm`",
        ),
        ('    name: str = "x"\n', "", "field `name` is removed"),
        ('name: str = "x"', "name: str", "field `name` lost its default"),
        (
            "def render(self, width=80):",
            "def draw(self, width=80):",
            "Row.render: method is removed",
        ),
        ("def render(self, width=80):", "def render(self):", "parameter `width` is removed"),
        ('RED = "red"', 'RED2 = "red"', "member `RED` is removed"),
    ],
)
def test_an_incompatible_change_is_a_break(old: str, new: str, expected: str) -> None:
    assert old in MODULE_V1
    assert expected in _joined(_tree(), _tree(MODULE_V1.replace(old, new)))


def test_a_coroutine_or_a_binding_change_is_a_break() -> None:
    coroutine = MODULE_V1.replace(_RUN, "async def run(app, *, retries=3, strict=True):")
    assert "coroutine function" in _joined(_tree(), _tree(coroutine))
    render = "    def render(self, width=80):"
    static = MODULE_V1.replace(render, "    @staticmethod\n    def render(width=80):")
    assert "changed between instance and static method" in _joined(_tree(), _tree(static))
    klass = MODULE_V1.replace(render, "    @classmethod\n    def render(cls, width=80):")
    assert "changed between instance and class method" in _joined(_tree(), _tree(klass))


def test_a_widening_is_not_a_break() -> None:
    wide = MODULE_V1.replace(
        "def run(app, *, retries=3, strict=True):", "def run(app, retries=3, strict=True):"
    )
    assert _breaks(_tree(), _tree(wide)) == []
    as_str = MODULE_V1.replace("needs: tuple[_Kind, ...] = ()", "needs: tuple[str, ...] = ()")
    assert _breaks(_tree(), _tree(as_str)) == []
    cached = MODULE_V1 + "\n    @property\n    def size(self):\n        return 1\n"
    cached2 = cached.replace("@property", "@cached_property")
    assert _breaks(_tree(cached), _tree(cached2)) == []


def test_a_positional_parameter_that_becomes_keyword_only_is_a_break() -> None:
    narrow = MODULE_V1.replace(
        "def run(app, *, retries=3, strict=True):", "def run(*, app, retries=3, strict=True):"
    )
    assert "parameter `app` is kwonly now" in _joined(_tree(), _tree(narrow))


@pytest.mark.parametrize(
    "all_line",
    [
        '__all__ = ("a", *OTHER)',
        "__all__ = list(OTHER)",
        "__all__ += ['x']",
        '__all__ = ["a"]\n__all__ += ["x"]',
    ],
)
def test_an_all_that_is_not_a_literal_gives_no_answer(all_line: str) -> None:
    with pytest.raises(guard.NoAnswer):
        guard.snapshot(_tree(f"OTHER = ()\n{all_line}\n"))


def test_a_private_module_name_is_followed() -> None:
    new = _tree(
        **{
            "src/infra2_sdk/_core.py": (
                "class Hidden:\n    def get(self, key, *, extra):\n        return key\n"
            )
        }
    )
    assert "Hidden.get: new required parameter `extra`" in _joined(_tree(), new)
    gone = _tree(**{"src/infra2_sdk/_core.py": "class Hidden:\n    value: int = 0\n"})
    assert "Hidden.get: method is removed" in _joined(_tree(), gone)


def test_a_cli_option_a_subcommand_a_cell_and_a_capability_are_each_a_break() -> None:
    cli = CLI.replace("    p.add_argument('--against')\n", "").replace(
        "    s.add_parser('check')\n", ""
    )
    stages = "cells:\n  ci.pre:\n    capabilities: [code]\n"
    out = _joined(
        _tree(), _tree(**{"src/infra2_sdk/cli.py": cli, "src/infra2_sdk/data/stages.yaml": stages})
    )
    assert "option `--against` is removed" in out
    assert "command `check` is removed" in out
    assert "no longer has capability `real_llm`" in out
    assert "cell `ci.pre` is removed" in _joined(
        _tree(),
        _tree(**{"src/infra2_sdk/data/stages.yaml": "cells:\n  other:\n    capabilities: []\n"}),
    )


def test_a_workflow_input_output_or_file_that_goes_or_becomes_required_is_a_break() -> None:
    removed = WORKFLOW.replace("      app: {type: string, required: true}\n", "")
    assert "input `app` is removed" in _joined(
        _tree(), _tree(**{".github/workflows/tag.yml": removed})
    )
    required = WORKFLOW.replace("default: false", "required: true")
    assert "input `dry_run` became required" in _joined(
        _tree(), _tree(**{".github/workflows/tag.yml": required})
    )
    added = WORKFLOW.replace(
        "    outputs:", "      mode: {type: string, required: true}\n    outputs:"
    )
    assert "new required input `mode`" in _joined(
        _tree(), _tree(**{".github/workflows/tag.yml": added})
    )
    no_output = WORKFLOW.replace("    outputs:\n      tag: {value: x}\n", "")
    assert "output `tag` is removed" in _joined(
        _tree(), _tree(**{".github/workflows/tag.yml": no_output})
    )
    gone = _tree()
    del gone[".github/workflows/tag.yml"]
    assert "reusable workflow is removed" in _joined(_tree(), gone)


def test_a_workflow_that_is_not_reusable_is_not_public() -> None:
    plain = "name: ci\n'on':\n  push:\n"
    assert guard.snapshot(_tree(**{".github/workflows/ci.yml": plain}))["workflows"].keys() == {
        "tag.yml"
    }


def test_a_minor_without_a_break_is_refused_and_names_the_patch() -> None:
    allowed, message = guard.decide((4, 17, 3), (4, 18, 0), [], [])
    assert not allowed
    assert "Use the patch version 4.17.4" in message
    allowed, message = guard.decide((4, 17, 3), (5, 0, 0), [], [])
    assert not allowed
    assert "new major line" in message and "4.17.4" in message


def test_a_minor_with_a_break_or_a_declared_change_is_allowed() -> None:
    assert guard.decide((4, 17, 3), (4, 18, 0), ["x: public name is removed or renamed"], [])[0]
    allowed, message = guard.decide((4, 17, 3), (4, 18, 0), [], ["- **Incompatible**: stricter"])
    assert allowed and "declared" in message


def test_a_patch_is_allowed_and_a_break_in_it_is_a_warning() -> None:
    assert guard.decide((4, 17, 3), (4, 17, 4), [], []) == (
        True,
        "ok: 4.17.4 is a patch of 4.17.3; the public API is compatible.",
    )
    allowed, message = guard.decide((4, 17, 3), (4, 17, 4), ["x: removed"], [])
    assert allowed and message.startswith("warning:")


def test_the_declared_line_is_read_from_the_section_of_the_new_version() -> None:
    changelog = (
        "## [4.19.0] - 2026-12-30\n\n- **Incompatible**: `from_env` rejects a blank URL.\n\n"
        "## [4.18.0] - 2026-12-18\n\n- **Incompatible** without a colon is no line\n"
        "- **Incompatible**:\n"
    )
    assert guard.declared_incompatible(changelog, "4.19.0") == [
        "- **Incompatible**: `from_env` rejects a blank URL."
    ]
    assert guard.declared_incompatible(changelog, "4.18.0") == []
    assert guard.declared_incompatible(changelog, "4.20.0") == []


def test_the_snapshot_of_this_repository_is_not_empty() -> None:
    files = {
        str(p.relative_to(ROOT)): p.read_text(encoding="utf-8")
        for pattern in (
            "src/infra2_sdk/**/*.py",
            "src/infra2_sdk/data/*.yaml",
            ".github/workflows/*.yml",
        )
        for p in ROOT.glob(pattern)
    }
    snap = guard.snapshot(files)
    assert len(snap["names"]) >= 30
    init = snap["names"]["service.init_service"]
    assert init["kind"] == "function" and "manifest" in init["params"]
    assert snap["names"]["delivery.run_checks"]["kind"] == "function"
    assert snap["names"]["delivery.CheckRow"]["fields"]["needs"]["literals"]
    assert snap["names"]["config.EnvironmentTier"]["members"]
    assert snap["names"]["storage.Postgres"]["methods"]
    assert "--against" in snap["cli"]["options"] and "check-schema" in snap["cli"]["commands"]
    assert len(snap["cells"]) == 10
    assert "app-release-tag.yml" in snap["workflows"]


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True, timeout=30
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str], version: str, changelog: str = "") -> None:
    for path, text in {
        **files,
        "pyproject.toml": f'[project]\nname = "infra2-sdk"\nversion = "{version}"\n',
        "CHANGELOG.md": changelog or f"## [{version}] - 2026-12-21\n",
    }.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"release {version}")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    _commit(tmp_path, _tree(), "1.0.0")
    _git(tmp_path, "tag", "v1.0.0")
    return tmp_path


def test_a_new_minor_with_only_an_addition_is_refused(repo: Path) -> None:
    _commit(repo, _tree(MODULE_V1 + "\n\ndef more():\n    return 1\n"), "1.1.0")
    code, message = guard.run(None, "HEAD")
    assert code == 1
    assert "Use the patch version 1.0.1" in message


def test_a_new_minor_that_removes_a_parameter_is_allowed(repo: Path) -> None:
    _commit(repo, _tree(MODULE_V1.replace(", strict=True", "")), "1.1.0")
    code, message = guard.run(None, "HEAD")
    assert code == 0
    assert "run: parameter `strict` is removed" in message


def test_a_declared_incompatible_change_allows_the_minor(repo: Path) -> None:
    _commit(
        repo,
        _tree(MODULE_V1 + "\n\ndef more():\n    return 1\n"),
        "1.1.0",
        "## [1.1.0] - 2026-12-21\n\n- **Incompatible**: `run` rejects an empty app.\n",
    )
    assert guard.run(None, "HEAD")[0] == 0


def test_a_patch_and_an_unchanged_version_are_allowed(repo: Path) -> None:
    _commit(repo, _tree(MODULE_V1 + "\n\ndef more():\n    return 1\n"), "1.0.1")
    assert guard.run(None, "HEAD")[0] == 0
    _git(repo, "tag", "v1.0.1")
    _commit(repo, _tree(MODULE_V1), "1.0.1")
    code, message = guard.run(None, "HEAD")
    assert code == 0 and "already released" in message


def test_the_tagged_commit_of_a_minor_without_a_break_is_refused(repo: Path) -> None:
    _commit(repo, _tree(MODULE_V1 + "\n\ndef more():\n    return 1\n"), "1.1.0")
    _git(repo, "tag", "v1.1.0")
    assert guard.run(None, "HEAD")[0] == 1


def test_a_missing_ref_gives_no_answer_and_exit_2(repo: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--base", "v9.9.9", "--head", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 2
    assert "no answer" in result.stderr


def _tags_present(*tags: str) -> bool:
    done = subprocess.run(
        ["git", "tag", "--list"], cwd=ROOT, capture_output=True, text=True, timeout=30, check=False
    )
    return set(tags) <= set(done.stdout.split())


@pytest.mark.skipif(
    not _tags_present("v4.16.10", "v4.17.0", "v4.17.3", "v4.18.0"),
    reason="the release tags are not in this clone",
)
@pytest.mark.parametrize(
    ("base", "head", "expected"),
    [
        ("v4.16.10", "v4.17.0", "option `--sha-field` is removed"),
        ("v4.17.3", "v4.18.0", "parameter `include_api_health` is removed"),
    ],
)
def test_the_two_real_minor_lines_of_december_2026_had_a_break(
    base: str, head: str, expected: str
) -> None:
    code, message = guard.run(base, head)
    assert code == 0
    assert expected in message


@pytest.mark.skipif(
    not _tags_present("v4.12.0", "v4.13.0"), reason="the release tags are not in this clone"
)
def test_4_13_0_added_names_only_and_would_have_been_a_patch() -> None:
    code, message = guard.run("v4.12.0", "v4.13.0")
    assert code == 1
    assert "Use the patch version 4.12.1" in message
