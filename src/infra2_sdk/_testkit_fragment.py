"""``python -m infra2_sdk.testkit fragment`` and ``fragment-env``: the stand-ins for a platform
that has the image of an App and no checkout (docs/testkit.md).

Nothing is defined here. The services are those of ``data/testkit.yaml``; the variables are the
settings of ``data/testkit_app.yaml`` and, to read the stand-ins, the ``TESTKIT_*_URL`` of its
check. What only the App knows comes from the env file that it ships, ``APP_ENV_FILE``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

# Where the image of an App holds its env file.
APP_ENV_FILE = Path("/app/testkit.env")
_DATA = Path(__file__).resolve().parent / "data"
_NETWORK = "standins"
# `${NAME}`, `${NAME-default}` and `${NAME:-default}`: the forms that the files of the SDK use.
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-|(?=\}))")
_TAG = re.compile(r"[A-Za-z0-9_-]+")


def read_env_file(path: Path) -> dict[str, str]:
    """``NAME=value`` lines, as Compose reads an env file; quotes around a value go."""
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and not name.startswith("#"):
            if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[name.strip()] = value
    return values


def _interpolate(text: str, values: Mapping[str, str]) -> str:
    """``text`` with each ``${NAME:-default}`` of Compose filled in: the value of ``values``,
    else the default. ``$$`` is one ``$``. Another form of ``${`` is refused."""

    def part(at: int, inside: bool) -> tuple[str, int]:
        out: list[str] = []
        while at < len(text):
            if inside and text[at] == "}":
                return "".join(out), at + 1
            if text.startswith("$$", at):
                out.append("$")
                at += 2
            elif text.startswith("${", at):
                if not (found := _VARIABLE.match(text, at)):
                    raise ValueError(f"a form of variable that this does not read in {text!r}")
                default, at = part(found.end(), True)
                out.append(values.get(found[1]) or default)
            else:
                out.append(text[at])
                at += 1
        if inside:
            raise ValueError(f"a variable of {text!r} has no end")
        return "".join(out), at

    return part(0, False)[0]


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((_DATA / name).read_text(encoding="utf-8"))


def _services(names: Sequence[str]) -> list[str]:
    """The named stand-ins: `otlp` has a reader of what it wrote, as for `up`."""
    wanted = []
    for name in names:
        wanted += ["otlp", "otlp-signals"] if name == "otlp" else [name]
    return list(dict.fromkeys(wanted))


def fragment(names: Sequence[str], network: str, env: Mapping[str, str]) -> str:
    """A Compose file of the named stand-ins, on the existing ``network``, with no port of the
    host. ``image`` stays as written, so `TESTKIT_IMAGE` still names another one."""
    testkit = _load("testkit.yaml")["services"]

    def filled(value: object) -> object:
        if isinstance(value, str):
            return _interpolate(value, env).replace("$", "$$")
        if isinstance(value, list):
            return [filled(item) for item in value]
        if isinstance(value, dict):
            return {key: filled(item) for key, item in value.items()}
        return value

    services = {}
    volumes: dict[str, dict] = {}
    for name in _services(names):
        service = {
            key: value if key == "image" else filled(value)
            for key, value in testkit[name].items()
            if key not in ("ports", "profiles")
        }
        services[name] = service | {"networks": [_NETWORK]}
        volumes |= {volume.split(":")[0]: {} for volume in service.get("volumes", [])}
    document: dict[str, Any] = {"services": services}
    if volumes:
        document["volumes"] = volumes
    document["networks"] = {_NETWORK: {"name": network, "external": True}}

    class Dumper(yaml.SafeDumper):
        def ignore_aliases(self, data: object) -> bool:  # each service reads on its own
            return True

    return yaml.dump(document, Dumper=Dumper, sort_keys=False, width=1000)


def variables(names: Sequence[str], env: Mapping[str, str]) -> dict[str, str]:
    """The variables that point at the named stand-ins, from a process on their network.

    A variable goes with a stand-in when its value names the host of the stand-in, or its name
    has the stand-in as a word. The env file of the App adds its own; one that goes with a
    stand-in that was not named stays out. ``TESTKIT_NOTIFY_TAGS`` gives each tag of the App a
    channel to the mail stand-in.
    """
    testkit = _load("testkit.yaml")["services"]
    template = _load("testkit_app.yaml")
    wanted = set(_services(names))

    def goes_with(name: str, value: str) -> set[str]:
        words = name.split("_")
        return {
            service
            for service in testkit
            if service.upper() in words
            or re.search(rf"(//|@){service}(?=[:/?]|$)", value, re.MULTILINE)
        }

    # `127.0.0.1:<port of the host>` is `<service>:<port>` on the network.
    addresses = {
        f"127.0.0.1:{_interpolate(str(port['published']), env)}": f"{name}:{port['target']}"
        for name, service in testkit.items()
        for port in service.get("ports", [])
    }
    reads = {
        name: value
        for name, value in template["services"]["check"]["environment"].items()
        if name.startswith("TESTKIT_") and name.endswith("_URL")
    }
    found = {}
    for name, raw in (template["x-settings"] | reads).items():
        value = _interpolate(str(raw), env).strip()
        for outside, inside in addresses.items():
            value = re.sub(rf"{re.escape(outside)}(?!\d)", inside, value)
        if goes_with(name, value) & wanted:
            found[name] = value

    tags = [tag for tag in re.split(r"[,\s]+", env.get("TESTKIT_NOTIFY_TAGS", "")) if tag]
    if bad := [tag for tag in tags if not _TAG.fullmatch(tag)]:
        raise ValueError(
            f"TESTKIT_NOTIFY_TAGS holds {bad[0]!r}: a tag has letters, digits, - and _"
        )
    if tags and "NOTIFY_URLS" in found:
        lines = found["NOTIFY_URLS"].splitlines()
        mail = next(line.partition("=")[2] for line in lines if line.startswith("mail="))
        found["NOTIFY_URLS"] = "\n".join([*lines, *(f"{tag}={mail}" for tag in tags)])

    for name, value in env.items():
        named = goes_with(name, value)
        if not name.startswith("TESTKIT_") and (not named or named & wanted):
            found[name] = value
    return found


def export_lines(values: Mapping[str, str]) -> str:
    """``export NAME='value'`` for a shell that reads the variables of an App from a file."""
    quoted = {name: value.replace("'", "'\\''") for name, value in values.items()}
    return "".join(f"export {name}='{quoted[name]}'\n" for name in sorted(quoted))
