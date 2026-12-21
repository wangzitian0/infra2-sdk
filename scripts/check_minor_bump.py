#!/usr/bin/env python3
"""Refuses a new minor (or major) line when the public API has no incompatible change.

README "Versions": a release that removes, renames or narrows a public name, a parameter, a CLI
option or a manifest key starts the next minor line `X.Y+1.0`. Every other release is a patch.
Each new minor line needs its own Canary line in infra2 before an App may pin it to production,
so a minor that is not needed stalls production (infra2-sdk#413, infra2#2517).

The public API is read from source with `ast`, so no checkout is built or imported:

- the names in `__all__` of each public module, resolved through the private modules that
  define them: function parameters, class fields (and the members of a `Literal`), methods and
  enum members;
- each option string of `add_argument` and each `add_parser` name, in any SDK module (the
  `delivery`, `config` and `check-schema` command lines);
- each cell of `data/stages.yaml` with its capabilities (the manifest vocabulary);
- each input, output and secret of a reusable workflow (`on.workflow_call`) that an App calls.

An addition is compatible. A removal, a rename, a parameter that moved or became required, a new
required parameter, field or workflow input, a `Literal` member that is gone: each is a break.

What it cannot see: a narrower type, a stricter validator, a changed default, a message, an enum
value, a removed base class, a field that moved to a base class, an option removed from one
sub-command that another still has, a new required secret, the arguments of a name that is
defined under `if`/`try` or imported through a package. A `__all__` that is not a literal gives
no answer (exit 2). Such a change is declared in the CHANGELOG section of the new version as a
line that starts with `- **Incompatible**:` and says what an App must change.

    check_minor_bump.py --head v4.18.0            # base: the newest tag below the head version
    check_minor_bump.py --base v4.17.3 --head HEAD

Exit 0: the bump is allowed (or the version is not a bump). Exit 1: refused. Exit 2: no answer.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from typing import Any

SRC = "src/infra2_sdk/"
WORKFLOWS = ".github/workflows/"
STAGES = "src/infra2_sdk/data/stages.yaml"
_VERSION_RE = re.compile(r"\A(\d+)\.(\d+)\.(\d+)\Z")
_TAG_RE = re.compile(r"\Av(\d+)\.(\d+)\.(\d+)\Z")

Version = tuple[int, int, int]
Files = Mapping[str, str]


class NoAnswer(Exception):
    """The input cannot be read: a missing ref, a missing file, an unparsable file."""


# --- snapshot of the public API -------------------------------------------------------------


def _public_modules(files: Files) -> list[str]:
    """The public modules: the names in `__all__` of `__init__.py`."""
    names = _all_names(ast.parse(files[SRC + "__init__.py"]))
    return sorted(names)


def _all_names(tree: ast.Module) -> list[str]:
    """The names of a literal `__all__`; anything else cannot be read and gives no answer."""
    found = _literal_all(tree)
    if found is None:
        raise NoAnswer("`__all__` is not a literal tuple or list of strings")
    return found


def _literal_all(tree: ast.Module) -> list[str] | None:
    if any(
        isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and n.target.id == "__all__"
        for n in ast.walk(tree)
    ):
        return None
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets) and isinstance(
            value, (ast.Tuple, ast.List)
        ):
            if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in value.elts):
                return [e.value for e in value.elts]
            return None
    return None


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef, *, drop_self: bool) -> dict[str, Any]:
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    params: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, (arg, default) in enumerate(zip(positional, defaults, strict=True)):
        if drop_self and index == 0 and arg.arg in ("self", "cls"):
            continue
        kind = "posonly" if arg in args.posonlyargs else "pos"
        params[arg.arg] = {"kind": kind, "required": default is None}
        order.append(arg.arg)
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        params[arg.arg] = {"kind": "kwonly", "required": default is None}
    return {
        "is_async": isinstance(node, ast.AsyncFunctionDef),
        "params": params,
        "order": order,
        "var_positional": args.vararg is not None,
        "var_keyword": args.kwarg is not None,
    }


def _literal_members(annotation: ast.expr | None, aliases: Mapping[str, ast.expr]) -> list[str]:
    """String members of each `Literal[...]` in an annotation; a private alias is expanded."""
    found: set[str] = set()

    def walk(node: ast.AST | None, seen: frozenset[str]) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name) and node.id in aliases and node.id not in seen:
            walk(aliases[node.id], seen | {node.id})
            return
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, (ast.Name, ast.Attribute))
            and (node.value.id if isinstance(node.value, ast.Name) else node.value.attr)
            == "Literal"
        ):
            for part in ast.walk(node.slice):
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    found.add(part.value)
            return
        for child in ast.iter_child_nodes(node):
            walk(child, seen)

    walk(annotation, frozenset())
    return sorted(found)


def _field_required(value: ast.expr | None) -> bool:
    if value is None:
        return True
    if isinstance(value, ast.Call) and (
        (isinstance(value.func, ast.Name) and value.func.id == "Field")
        or (isinstance(value.func, ast.Attribute) and value.func.attr == "Field")
    ):
        keywords = {k.arg for k in value.keywords}
        if keywords & {"default", "default_factory"}:
            return False
        if value.args:
            first = value.args[0]
            return isinstance(first, ast.Constant) and first.value is Ellipsis
        return True
    return False


def _class_snapshot(node: ast.ClassDef, aliases: Mapping[str, ast.expr]) -> dict[str, Any]:
    is_enum = any("Enum" in ast.unparse(base) for base in node.bases)
    fields: dict[str, dict[str, Any]] = {}
    members: list[str] = []
    methods: dict[str, dict[str, Any]] = {}
    for item in node.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            name = item.target.id
            if name.startswith("_") or "ClassVar" in ast.unparse(item.annotation):
                continue
            fields[name] = {
                "required": _field_required(item.value),
                "literals": _literal_members(item.annotation, aliases),
            }
        elif isinstance(item, ast.Assign) and is_enum:
            members.extend(
                t.id for t in item.targets if isinstance(t, ast.Name) and not t.id.startswith("_")
            )
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if item.name.startswith("_") and item.name != "__init__":
                continue
            decorators = {ast.unparse(d).split(".")[-1] for d in item.decorator_list}
            if decorators & {"validator", "field_validator", "model_validator", "computed_field"}:
                continue
            if decorators & {"property", "cached_property"}:
                methods[item.name] = {"property": True}
                continue
            drop_self = "staticmethod" not in decorators
            methods[item.name] = {
                **_signature(item, drop_self=drop_self),
                "binding": (
                    "static"
                    if "staticmethod" in decorators
                    else "class"
                    if "classmethod" in decorators
                    else "instance"
                ),
            }
    return {"kind": "class", "fields": fields, "members": sorted(members), "methods": methods}


def _resolve(
    files: Files, module: str, name: str, trees: dict[str, ast.Module], depth: int = 0
) -> dict[str, Any]:
    """What `name` of `infra2_sdk.<module>` is, following an import from a private module."""
    path = f"{SRC}{module}.py"
    if path not in files or depth > 4:
        return {"kind": "opaque"}
    tree = trees.setdefault(path, ast.parse(files[path]))
    aliases = {
        t.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name) and t.id.startswith("_") and "Literal" in ast.unparse(node.value)
    }
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return {"kind": "function", **_signature(node, drop_self=False)}
        if isinstance(node, ast.ClassDef) and node.name == name:
            return _class_snapshot(node, aliases)
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return {"kind": "value"}
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
        ):
            return {"kind": "value"}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.asname or alias.name) != name:
                    continue
                module_name = node.module or ""
                if node.level == 0 and module_name.startswith("infra2_sdk."):
                    module_name = module_name.removeprefix("infra2_sdk.")
                elif node.level != 1:
                    return {"kind": "opaque"}
                return _resolve(files, module_name, alias.name, trees, depth + 1)
    return {"kind": "opaque"}


def _cli(files: Files) -> dict[str, list[str]]:
    options: set[str] = set()
    commands: set[str] = set()
    for path, text in files.items():
        if not (path.startswith(SRC) and path.endswith(".py")):
            continue
        for node in ast.walk(ast.parse(text)):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            strings = [a.value for a in node.args if isinstance(a, ast.Constant)]
            strings = [s for s in strings if isinstance(s, str)]
            if node.func.attr == "add_argument":
                options.update(s for s in strings if s.startswith("-"))
            elif node.func.attr == "add_parser" and strings:
                commands.add(strings[0])
    return {"options": sorted(options), "commands": sorted(commands)}


def _stages(files: Files) -> dict[str, list[str]]:
    import yaml

    if STAGES not in files:
        return {}
    doc = yaml.safe_load(files[STAGES]) or {}
    return {
        str(name): sorted(str(c) for c in (spec or {}).get("capabilities") or [])
        for name, spec in (doc.get("cells") or {}).items()
    }


def _workflows(files: Files) -> dict[str, dict[str, Any]]:
    import yaml

    found: dict[str, dict[str, Any]] = {}
    for path, text in files.items():
        if not (path.startswith(WORKFLOWS) and path.endswith((".yml", ".yaml"))):
            continue
        doc = yaml.safe_load(text) or {}
        trigger = doc.get("on", doc.get(True)) or {}
        call = trigger.get("workflow_call") if isinstance(trigger, dict) else None
        if call is None and not (isinstance(trigger, dict) and "workflow_call" in trigger):
            continue
        call = call or {}
        inputs = {
            str(k): {"required": bool((v or {}).get("required")) and "default" not in (v or {})}
            for k, v in (call.get("inputs") or {}).items()
        }
        found[path.removeprefix(WORKFLOWS)] = {
            "inputs": inputs,
            "outputs": sorted(str(k) for k in (call.get("outputs") or {})),
            "secrets": sorted(str(k) for k in (call.get("secrets") or {})),
        }
    return found


def snapshot(files: Files) -> dict[str, Any]:
    trees: dict[str, ast.Module] = {}
    names: dict[str, Any] = {}
    for module in _public_modules(files):
        path = f"{SRC}{module}.py"
        if path not in files:
            raise NoAnswer(f"public module {module} has no file {path}")
        tree = trees.setdefault(path, ast.parse(files[path]))
        for name in _all_names(tree):
            names[f"{module}.{name}"] = _resolve(files, module, name, trees)
    return {
        "names": names,
        "cli": _cli(files),
        "cells": _stages(files),
        "workflows": _workflows(files),
    }


# --- comparison --------------------------------------------------------------------------


def _compare_signature(label: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    breaks: list[str] = []
    if old["is_async"] != new["is_async"]:
        breaks.append(f"{label}: changed between a coroutine function and a plain function")
    if old.get("binding") != new.get("binding"):
        breaks.append(
            f"{label}: changed between {old.get('binding')} and {new.get('binding')} method"
        )
    old_params, new_params = old["params"], new["params"]
    for name, spec in old_params.items():
        if name not in new_params:
            breaks.append(f"{label}: parameter `{name}` is removed or renamed")
            continue
        was, now = spec["kind"], new_params[name]["kind"]
        # A caller may pass it by position (`pos`, `posonly`) or by keyword (`pos`, `kwonly`).
        if was != now and now != "pos":
            breaks.append(f"{label}: parameter `{name}` is {now} now (was {was})")
        if not spec["required"] and new_params[name]["required"]:
            breaks.append(f"{label}: parameter `{name}` lost its default")
    for index, name in enumerate(old["order"]):
        if name in new["order"] and new["order"].index(name) != index:
            breaks.append(f"{label}: positional parameter `{name}` moved")
    for name, spec in new_params.items():
        if name not in old_params and spec["required"]:
            breaks.append(f"{label}: new required parameter `{name}`")
    if old["var_positional"] and not new["var_positional"]:
        breaks.append(f"{label}: `*args` is removed")
    if old["var_keyword"] and not new["var_keyword"]:
        breaks.append(f"{label}: `**kwargs` is removed")
    return breaks


def _compare_class(label: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    breaks: list[str] = []
    for name, spec in old["fields"].items():
        if name not in new["fields"]:
            breaks.append(f"{label}: field `{name}` is removed or renamed")
            continue
        now = new["fields"][name]
        if not spec["required"] and now["required"]:
            breaks.append(f"{label}: field `{name}` lost its default")
        for member in sorted(
            set(spec["literals"]) - set(now["literals"]) if now["literals"] else ()
        ):
            breaks.append(f"{label}: field `{name}` no longer accepts `{member}`")
    for name, spec in new["fields"].items():
        if name not in old["fields"] and spec["required"]:
            breaks.append(f"{label}: new required field `{name}`")
    for member in sorted(set(old["members"]) - set(new["members"])):
        breaks.append(f"{label}: member `{member}` is removed")
    for name, spec in old["methods"].items():
        if name not in new["methods"]:
            breaks.append(f"{label}.{name}: method is removed or renamed")
        elif "params" in spec and "params" in new["methods"][name]:
            breaks.extend(_compare_signature(f"{label}.{name}", spec, new["methods"][name]))
        elif ("params" in spec) != ("params" in new["methods"][name]):
            breaks.append(f"{label}.{name}: changed between property and method")
    return breaks


def compare(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    """Each incompatible change from `old` to `new`; an addition is not one."""
    breaks: list[str] = []
    for name, spec in old["names"].items():
        if name not in new["names"]:
            breaks.append(f"{name}: public name is removed or renamed")
            continue
        now = new["names"][name]
        if spec["kind"] != now["kind"] and "opaque" not in (spec["kind"], now["kind"]):
            breaks.append(f"{name}: changed from a {spec['kind']} to a {now['kind']}")
        elif spec["kind"] == "function" and now["kind"] == "function":
            breaks.extend(_compare_signature(name, spec, now))
        elif spec["kind"] == "class" and now["kind"] == "class":
            breaks.extend(_compare_class(name, spec, now))
    for kind in ("options", "commands"):
        for item in sorted(set(old["cli"][kind]) - set(new["cli"][kind])):
            breaks.append(f"command line: {kind[:-1]} `{item}` is removed")
    for cell, capabilities in old["cells"].items():
        if cell not in new["cells"]:
            breaks.append(f"stages.yaml: cell `{cell}` is removed")
            continue
        for capability in sorted(set(capabilities) - set(new["cells"][cell])):
            breaks.append(f"stages.yaml: cell `{cell}` no longer has capability `{capability}`")
    for name, spec in old["workflows"].items():
        if name not in new["workflows"]:
            breaks.append(f"workflow {name}: reusable workflow is removed")
            continue
        now = new["workflows"][name]
        for kind in ("outputs", "secrets"):
            for item in sorted(set(spec[kind]) - set(now[kind])):
                breaks.append(f"workflow {name}: {kind[:-1]} `{item}` is removed")
        for item, detail in spec["inputs"].items():
            if item not in now["inputs"]:
                breaks.append(f"workflow {name}: input `{item}` is removed")
            elif not detail["required"] and now["inputs"][item]["required"]:
                breaks.append(f"workflow {name}: input `{item}` became required")
        for item, detail in now["inputs"].items():
            if item not in spec["inputs"] and detail["required"]:
                breaks.append(f"workflow {name}: new required input `{item}`")
    return breaks


# --- the decision ---------------------------------------------------------------------------


def parse_version(text: str) -> Version:
    match = _VERSION_RE.fullmatch(text.strip())
    if match is None:
        raise NoAnswer(f"unsupported version {text!r}")
    return int(match[1]), int(match[2]), int(match[3])


def declared_incompatible(changelog: str, version: str) -> list[str]:
    """Lines `- **Incompatible**: ...` in the CHANGELOG section of `version`."""
    heading = re.compile(rf"^## \[?{re.escape(version)}\]?(?:\s|$)", re.MULTILINE)
    start = heading.search(changelog)
    if start is None:
        return []
    section = changelog[start.end() :].split("\n## ", 1)[0]
    return [
        line.strip()
        for line in section.splitlines()
        if re.match(r"^\s*- \*\*Incompatible\*\*:\s*\S", line)
    ]


def decide(
    base: Version, head: Version, breaks: list[str], declared: list[str]
) -> tuple[bool, str]:
    """(allowed, message) for the step from the release `base` to the version `head`."""
    base_text, head_text = ".".join(map(str, base)), ".".join(map(str, head))
    patch_text = f"{base[0]}.{base[1]}.{base[2] + 1}"
    if head[:2] == base[:2]:
        if breaks:
            detail = "\n".join(f"  - {b}" for b in breaks)
            return True, (
                f"warning: {head_text} is a patch of {base_text}, but the public API has "
                f"incompatible changes (README Versions: a patch is compatible):\n{detail}"
            )
        return True, f"ok: {head_text} is a patch of {base_text}; the public API is compatible."
    kind = "major" if head[0] != base[0] else "minor"
    if breaks or declared:
        shown = [*breaks, *(f"declared: {d}" for d in declared)]
        detail = "\n".join(f"  - {b}" for b in shown)
        return True, (
            f"ok: {head_text} starts a new {kind} line; the public API has incompatible changes "
            f"since {base_text}:\n{detail}"
        )
    return False, (
        f"refused: {head_text} is a new {kind} line, but the public API has no removal, rename or "
        f"incompatible signature change since v{base_text}. Use the patch version {patch_text}. "
        f"A new minor line needs its own Canary line in infra2 before an App may go to production "
        f"with it. If an App must change for a reason that this check cannot see (a stricter "
        f"validator, a narrower type), add a line `- **Incompatible**: <what an App changes>` to "
        f"the `## [{head_text}]` section of CHANGELOG.md."
    )


# --- git ----------------------------------------------------------------------------------


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise NoAnswer(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def read_tree(ref: str) -> dict[str, str]:
    wanted = [SRC, WORKFLOWS]
    paths = [
        p
        for p in _git("ls-tree", "-r", "--name-only", ref, "--", *wanted).splitlines()
        if p.endswith((".py", ".yml", ".yaml"))
    ]
    files = {p: _git("show", f"{ref}:{p}") for p in paths}
    for extra in ("pyproject.toml", "CHANGELOG.md"):
        files[extra] = _git("show", f"{ref}:{extra}")
    return files


def version_of(files: Files) -> Version:
    match = re.search(r'^version = "([^"]+)"', files["pyproject.toml"], re.MULTILINE)
    if match is None:
        raise NoAnswer("pyproject.toml has no version")
    return parse_version(match[1])


def release_tags(lister: Callable[[], str]) -> list[Version]:
    tags = []
    for line in lister().splitlines():
        match = _TAG_RE.fullmatch(line.strip())
        if match:
            tags.append((int(match[1]), int(match[2]), int(match[3])))
    return sorted(tags)


def previous_release(tags: list[Version], head: Version) -> Version | None:
    older = [t for t in tags if t < head]
    return older[-1] if older else None


def run(base_ref: str | None, head_ref: str) -> tuple[int, str]:
    head_files = read_tree(head_ref)
    head = version_of(head_files)
    head_text = ".".join(map(str, head))
    tags = release_tags(lambda: _git("tag", "--list", "v[0-9]*.[0-9]*.[0-9]*"))
    if base_ref is None:
        if head in tags:
            tagged = _git("rev-parse", f"v{head_text}^{{commit}}").strip()
            if tagged != _git("rev-parse", f"{head_ref}^{{commit}}").strip():
                return 0, f"ok: v{head_text} is already released; this is not a version bump."
        previous = previous_release(tags, head)
        if previous is None:
            return 0, f"ok: no release tag below {head_text}."
        base_ref = "v" + ".".join(map(str, previous))
    base_files = read_tree(base_ref)
    base = version_of(base_files)
    if head <= base:
        return 0, f"ok: {head_text} is not above {base_ref}; this is not a version bump."
    breaks = compare(snapshot(base_files), snapshot(head_files))
    declared = declared_incompatible(head_files["CHANGELOG.md"], head_text)
    allowed, message = decide(base, head, breaks, declared)
    return (0 if allowed else 1), message


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--base", help="the previous release (default: newest tag below the head)")
    parser.add_argument("--head", default="HEAD", help="the ref that holds the new version")
    parser.add_argument("--json", action="store_true", help="print the snapshot of --head and stop")
    args = parser.parse_args(argv)
    try:
        if args.json:
            print(json.dumps(snapshot(read_tree(args.head)), indent=2, sort_keys=True))
            return 0
        code, message = run(args.base, args.head)
    except NoAnswer as exc:
        print(f"no answer: {exc}", file=sys.stderr)
        return 2
    print(message)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
