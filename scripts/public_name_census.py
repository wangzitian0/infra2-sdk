"""Where the Canary Todo uses each public name of the SDK (wangzitian0/infra2-sdk#338).

The script reads source only: the ``__all__`` of each public module, the imports of
``canary/todo`` and the SDK commands in its scripts and manifests. It needs no installed
package, so CI can run it before any install.

    python scripts/public_name_census.py               # the Markdown section
    python scripts/public_name_census.py --json        # the same data as JSON
    python scripts/public_name_census.py --replace-in body.md
    python scripts/public_name_census.py --check body.md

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
MODULES = ("config", "telemetry", "http", "service", "storage", "llm", "delivery")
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
    """Each ``(module, name)`` that ``from infra2_sdk.<module> import <name>`` brings in."""
    found: set[tuple[str, str]] = set()
    for path in files:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("infra2_sdk."):
                module = node.module.split(".")[1]
                found.update((module, alias.name) for alias in node.names)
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
    args = parser.parse_args(argv)
    data = measure()
    if args.json:
        print(json.dumps(data, indent=2))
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
