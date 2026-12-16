"""The census script of #338: its table, the issue markers and the stale check."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _census():
    spec = importlib.util.spec_from_file_location(
        "public_name_census", ROOT / "scripts" / "public_name_census.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["public_name_census"] = module
    spec.loader.exec_module(module)
    return module


def test_each_public_name_is_in_one_row() -> None:
    census = _census()
    data = census.measure()
    imported = {
        f"{module}.{name}"
        for module in census.MODULES
        for name in importlib.import_module(f"infra2_sdk.{module}").__all__
    }
    rows = [name for names in data["rows"].values() for name in names]
    assert sorted(rows) == sorted(imported)
    assert data["total"] == len(imported) and data["modules"] == len(census.MODULES)


def test_the_section_replaces_only_the_part_between_the_markers(tmp_path: Path) -> None:
    census = _census()
    body = tmp_path / "body.md"
    body.write_text(
        f"### Outcome\nkeep\n\n{census.START}\nold table\n{census.END}\n\n### Priority\nkeep\n"
    )
    assert census.main(["--replace-in", str(body), "--commit", "abc1234"]) == 0
    text = body.read_text()
    assert text.startswith("### Outcome\nkeep\n") and text.endswith("### Priority\nkeep\n")
    assert "old table" not in text and "at `abc1234`" in text
    assert census.main(["--check", str(body)]) == 0


def test_a_stale_table_fails_the_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    census = _census()
    body = tmp_path / "body.md"
    body.write_text(census.section(census.measure(), "abc1234"))
    body.write_text(body.read_text().replace("| not used |", "| unused |"))
    assert census.main(["--check", str(body)]) == 1
    assert "stale" in capsys.readouterr().out
    body.write_text("no markers")
    with pytest.raises(SystemExit, match="no census markers"):
        census.main(["--check", str(body)])


def test_the_rows_follow_the_imports_of_the_canary(tmp_path: Path) -> None:
    """A tree of its own: one name in runtime code, one in tests only, one in neither."""
    census = _census()
    src = tmp_path / "src" / "infra2_sdk"
    src.mkdir(parents=True)
    for module in census.MODULES:
        (src / f"{module}.py").write_text(f"__all__ = ('{module}_a', '{module}_b', '{module}_c')\n")
    canary = tmp_path / "canary" / "todo"
    (canary / "tests").mkdir(parents=True)
    (canary / "app.py").write_text("from infra2_sdk.service import service_a\n")
    (canary / "tests" / "test_app.py").write_text(
        "from infra2_sdk.service import service_a, service_b\n"
    )
    # A Python argv in the stack check and a shell line in the CI workflow.
    # The import lines are not commands: only a "-m" line is.
    (canary / "stack_check.py").write_text(
        "from infra2_sdk.delivery import CELL_POLICIES\n"
        "import infra2_sdk.delivery as d\n"
        "import infra2_sdk.config\n"
        "from os import path\n"
        'ARGV = ["python", "-m", "infra2_sdk.delivery", "poll", "--url", "x"]\n'
    )
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
        "run: uv run python -m infra2_sdk.delivery run ci.pre\n"
    )
    # A document row that says so: for the platform, not imported by an App.
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "service.md").write_text(
        f"| `service_c` | A number of the board. {census.PLATFORM_MARK} |\n"
        "| `service_b` | An App does import it. |\n"
    )
    data = census.measure(tmp_path)
    assert data["rows"]["for the platform"] == ["service.service_c"]
    assert data["rows"]["runtime code"] == ["service.service_a"]
    assert data["rows"]["tests only"] == ["service.service_b"]
    assert "service.service_c" not in data["rows"]["not used"]
    assert len(data["rows"]["not used"]) == 3 * len(census.MODULES) - 3
    assert data["commands"] == ["delivery poll", "delivery run"]


def test_a_platform_name_that_the_canary_imports_fails(tmp_path: Path) -> None:
    """The doc mark and the imports of the Canary must agree."""
    census = _census()
    src = tmp_path / "src" / "infra2_sdk"
    src.mkdir(parents=True)
    for module in census.MODULES:
        (src / f"{module}.py").write_text(f"__all__ = ('{module}_a',)\n")
    (tmp_path / "canary" / "todo" / "tests").mkdir(parents=True)
    (tmp_path / "canary" / "todo" / "app.py").write_text(
        "from infra2_sdk.service import service_a\n"
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "service.md").write_text(f"| `service_a` | x. {census.PLATFORM_MARK} |\n")
    with pytest.raises(
        SystemExit, match=r"does not import \['service.service_a'\]; the Canary does"
    ):
        census.measure(tmp_path)


def test_consumer_repo_scan_counts_real_usage_without_doc_exemptions(tmp_path: Path) -> None:
    census = _census()
    (tmp_path / "app_repo").mkdir()
    (tmp_path / "app_repo" / "main.py").write_text(
        "import infra2_sdk.analytics as a\nfrom infra2_sdk.config import assert_env\n"
    )
    data = census.measure_consumers(ROOT, [tmp_path / "app_repo"])
    assert "app_repo" in data["symbols"]["config.assert_env"]
    assert "canary/todo" in data["symbols"]["analytics.track_event"]
    assert (
        census.main(["--consumer-repo", str(tmp_path / "app_repo"), "--require-zero-unused"]) == 1
    )
