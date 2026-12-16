"""Where Canary Todo & platform consumers use each SDK public name (wangzitian0/infra2-sdk#338).

The script reads source only: the ``__all__`` of each public module, the imports of
``canary/todo`` (or ``--consumer-repo`` trees) and the SDK commands in scripts, manifests,
and workflows. It needs no installed package, so CI can run it before any install.

    python scripts/public_name_census.py               # the Markdown section
    python scripts/public_name_census.py --json        # the same data as JSON
    python scripts/public_name_census.py --replace-in body.md
    python scripts/public_name_census.py --check body.md
    python scripts/public_name_census.py --consumer-repo ../infra2-sdk-dev --require-zero-unused

``--replace-in`` writes the section between the markers of an issue body. ``--check`` exits
1 when the section in a body differs from the measured one.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = (
    "config",
    "telemetry",
    "analytics",
    "http",
    "service",
    "storage",
    "llm",
    "delivery",
)
START = "<!-- public-name-census:start -->"
END = "<!-- public-name-census:end -->"
# An SDK command runs as "python -m infra2_sdk.delivery run" in a shell line, or as
# "-m", "infra2_sdk.delivery", "run" in a Python argv. An import statement has no "-m".
_COMMAND_RE = re.compile(
    r"-m[\"']?[\s,]+[\"']?infra2_sdk\.(config|delivery)[\"']?[\s,]+[\"']?([a-z][a-z-]+)"
)
_COMMAND_FILES = (
    "canary/todo/stack_check.py",
    "canary/todo/runtime-hooks.manifest.json",
    ".github/workflows/ci.yml",
)
_SKIP_DIR_PARTS = frozenset(
    {
        ".git",
        ".venv",
        ".infra2-hook-venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        "dist",
        "build",
    }
)


def public_names(root: Path = ROOT) -> dict[str, list[str]]:
    """The ``__all__`` of each public module, read from its source."""
    names: dict[str, list[str]] = {}
    for module in MODULES:
        tree = ast.parse((root / "src" / "infra2_sdk" / f"{module}.py").read_text("utf-8"))
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else []
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                names[module] = sorted(ast.literal_eval(node.value))
        if module not in names:
            raise SystemExit(f"src/infra2_sdk/{module}.py has no literal __all__")
    return names


def imported_names(files: list[Path]) -> set[tuple[str, str]]:
    """Each ``(module, name)`` that ``from infra2_sdk.<module> import <name>`` or
    ``infra2_sdk.<module>.<name>`` / aliased attribute access brings in."""
    found: set[tuple[str, str]] = set()
    for path in files:
        tree = ast.parse(path.read_text("utf-8"))
        module_aliases: dict[str, str] = {}
        sdk_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("infra2_sdk."):
                module = node.module.split(".")[1]
                found.update((module, alias.name) for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module == "infra2_sdk":
                for alias in node.names:
                    module_aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "infra2_sdk":
                        sdk_aliases.add(alias.asname or "infra2_sdk")
                    elif alias.name.startswith("infra2_sdk."):
                        mod_part = alias.name.split(".")[1]
                        module_aliases[alias.asname or alias.name] = mod_part
                        if alias.asname is None:
                            sdk_aliases.add("infra2_sdk")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            if isinstance(node.value, ast.Name) and node.value.id in module_aliases:
                found.add((module_aliases[node.value.id], node.attr))
            elif (
                isinstance(node.value, ast.Attribute)
                and isinstance(node.value.value, ast.Name)
                and node.value.value.id in sdk_aliases
                and node.value.attr in MODULES
            ):
                found.add((node.value.attr, node.attr))
    return found


def commands(root: Path = ROOT) -> list[str]:
    """The SDK commands that the Canary runs: its stack check, its hooks manifest and its CI."""
    found: set[str] = set()
    for name in _COMMAND_FILES:
        path = root / name
        if path.exists():
            found.update(f"{m} {c}" for m, c in _COMMAND_RE.findall(path.read_text("utf-8")))
    return sorted(found)


PLATFORM_MARK = "An App does not import it."


def platform_names(root: Path = ROOT) -> set[tuple[str, str]]:
    """The names whose row in `docs/<module>.md` says that an App does not import them.

    They are for the platform (infra2), not for an App, so the Canary does not import them.
    """
    found: set[tuple[str, str]] = set()
    for module in MODULES:
        doc = root / "docs" / f"{module}.md"
        if not doc.exists():
            continue
        for line in doc.read_text("utf-8").splitlines():
            name = re.match(r"\| `([A-Za-z_][A-Za-z0-9_]*)", line)
            if name and PLATFORM_MARK in line:
                found.add((module, name.group(1)))
    return found


def _iter_repo_python_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*.py"):
        if any(part in _SKIP_DIR_PARTS for part in path.relative_to(root).parts):
            continue
        files.append(path)
    return sorted(files)


def measure(root: Path = ROOT) -> dict[str, object]:
    canary = root / "canary" / "todo"
    runtime = [p for p in canary.rglob("*.py") if "tests" not in p.relative_to(canary).parts]
    tests = sorted((canary / "tests").glob("*.py"))
    names = public_names(root)
    in_runtime = imported_names(runtime)
    in_tests = imported_names(tests)
    platform = platform_names(root)
    rows: dict[str, list[str]] = {
        "runtime code": [],
        "tests only": [],
        "for the platform": [],
        "not used": [],
    }
    if both := sorted(f"{m}.{n}" for m, n in platform & (in_runtime | in_tests)):
        raise SystemExit(f"the docs say that an App does not import {both}; the Canary does")
    for module, module_names in names.items():
        for name in module_names:
            key = (module, name)
            row = (
                "runtime code"
                if key in in_runtime
                else "tests only"
                if key in in_tests
                else "for the platform"
                if key in platform
                else "not used"
            )
            rows[row].append(f"{module}.{name}")
    return {
        "total": sum(len(v) for v in names.values()),
        "modules": len(names),
        "rows": rows,
        "commands": commands(root),
    }


def measure_consumers(root: Path, consumer_repos: list[Path]) -> dict[str, object]:
    """Measure real AST usage across ``canary/todo``, ``starter``, and ``consumer_repos``.

    Performs zero doc exemptions: every public symbol must be used by at least one real
    consumer (or SDK starter/canary) to avoid ``unused`` status.
    """
    names = public_names(root)
    repo_trees: list[tuple[str, list[Path]]] = [
        ("canary/todo", _iter_repo_python_files(root / "canary" / "todo")),
        ("starter", _iter_repo_python_files(root / "starter")),
    ]
    for repo in consumer_repos:
        resolved = repo.resolve()
        if not resolved.is_dir():
            raise SystemExit(f"consumer repo directory does not exist: {repo}")
        repo_trees.append((resolved.name, _iter_repo_python_files(resolved)))

    by_repo = {label: imported_names(files) for label, files in repo_trees}
    symbols: dict[str, list[str]] = {}
    unused: list[str] = []
    for module, module_names in names.items():
        for name in module_names:
            fqn = f"{module}.{name}"
            consumers = [label for label, used in by_repo.items() if (module, name) in used]
            symbols[fqn] = consumers
            if not consumers:
                unused.append(fqn)
    return {
        "total": sum(len(v) for v in names.values()),
        "modules": len(names),
        "repos": [label for label, _ in repo_trees],
        "symbols": symbols,
        "unused": unused,
    }


def section(data: dict[str, object], commit: str = "", when: str = "") -> str:
    rows = data["rows"]
    assert isinstance(rows, dict)
    lines = [
        START,
        f"Measured by `scripts/public_name_census.py` at `{commit or 'the working tree'}`"
        + (f" on {when}" if when else "")
        + f". {data['total']} public names in {data['modules']} modules.",
        "",
        "| Use by the Canary Todo | Count | Names |",
        "|---|---|---|",
    ]
    for row, names in rows.items():
        listed = ", ".join(f"`{n}`" for n in names)
        lines.append(f"| {row} | {len(names)} | {listed or '—'} |")
    used = ", ".join(f"`{c}`" for c in data["commands"]) or "none"  # type: ignore[union-attr]
    lines += ["", f"SDK commands that the Canary runs (stack check, manifest, CI): {used}.", END]
    return "\n".join(lines)


def replace(body: str, new_section: str) -> str:
    start, end = body.find(START), body.find(END)
    if start < 0 or end < start:
        raise SystemExit("the body has no census markers")
    return body[:start] + new_section + body[end + len(END) :]


def _measured_part(text: str) -> str:
    """The section without its first line, which names the commit and the date."""
    start, end = text.find(START), text.find(END)
    if start < 0 or end < start:
        raise SystemExit("the body has no census markers")
    lines = text[start:end].splitlines()
    return "\n".join(lines[2:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the data as JSON")
    parser.add_argument("--commit", default="", help="the commit to name in the section")
    parser.add_argument("--date", default="", help="the date to name in the section")
    parser.add_argument("--replace-in", type=Path, help="write the section into this body file")
    parser.add_argument("--check", type=Path, help="exit 1 when this body has another table")
    parser.add_argument(
        "--consumer-repo",
        action="append",
        type=Path,
        default=[],
        help="Additional downstream repo root to include in zero-exemption AST scan (repeatable)",
    )
    parser.add_argument(
        "--require-zero-unused",
        action="store_true",
        help="Exit 1 when any public symbol has zero consumers",
    )
    args = parser.parse_args(argv)
    if args.consumer_repo:
        cdata = measure_consumers(ROOT, args.consumer_repo)
        if args.json:
            print(json.dumps(cdata, indent=2))
        else:
            for fqn, repos in cdata["symbols"].items():  # type: ignore[union-attr]
                print(f"{fqn}: {', '.join(repos) or 'UNUSED'}")
            print(
                f"total={cdata['total']} unused={len(cdata['unused'])} "  # type: ignore[arg-type]
                f"({', '.join(cdata['unused']) or 'none'})"  # type: ignore[arg-type]
            )
        if args.require_zero_unused and cdata["unused"]:
            return 1
        return 0

    data = measure()
    if args.json:
        print(json.dumps(data, indent=2))
        if args.require_zero_unused and data["rows"]["not used"]:  # type: ignore[index]
            return 1
        return 0
    new = section(data, args.commit, args.date)
    if args.check:
        same = _measured_part(args.check.read_text("utf-8")) == _measured_part(new)
        print("census: the issue is up to date" if same else "census: the issue is stale")
        return 0 if same else 1
    if args.replace_in:
        args.replace_in.write_text(replace(args.replace_in.read_text("utf-8"), new), "utf-8")
        return 0
    print(new)
    if args.require_zero_unused and data["rows"]["not used"]:  # type: ignore[index]
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
