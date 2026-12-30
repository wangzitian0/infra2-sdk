"""The reusable workflows `app-images-verify.yml` and `app-images-publish.yml` and their script.

The tests run the real script and the real journey step against a local registry and a fake
`docker` on PATH that records each call.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "app_images.py"
WORKFLOWS = ROOT / ".github" / "workflows"
SHA = "abcdef1234567890abcdef1234567890abcdef12"
IMAGES = {"backend": "ghcr.io/owner/app-backend", "frontend": "ghcr.io/owner/app-frontend"}
REFS = {service: f"{repo}:abcdef1" for service, repo in IMAGES.items()}
DIGEST = "sha256:" + "a" * 64
BUILT = {ref: f"sha256:{service}" for service, ref in REFS.items()}

# `docker` as the script calls it: `buildx bake`, `compose config`, `image inspect`, `compose ps`,
# `inspect` and `push`.
FAKE_DOCKER = """#!/usr/bin/env python3
import json, os, sys, urllib.request
args = sys.argv[1:]
state = os.environ["FAKE_DOCKER"]
with open(os.path.join(state, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps({"args": args, "cwd": os.getcwd()}) + "\\n")
with open(os.path.join(state, "images.json")) as fh:
    images = json.load(fh)
if args[:2] == ["image", "inspect"]:
    if args[-1] not in images:
        sys.exit(1)
    print(images[args[-1]])
elif args[0] == "compose" and "config" in args:
    if os.environ.get("COMPOSE_PROFILES") != "*":
        sys.exit("profiled services are not included")
    if os.path.exists(os.path.join(state, "config_fail")):
        sys.exit("manifest unknown")
    print("services:\\n  backend: {}\\n  frontend: {}")
elif args[:3] == ["compose", "ps", "-a"]:
    if os.environ.get("COMPOSE_PROFILES") != "*":
        sys.exit("a service of a profile is not seen")
    with open(os.path.join(state, "containers.json")) as fh:
        for index in range(len(json.load(fh).get(args[-1], []))):
            print(f"{args[-1]}/{index}")
elif args[0] == "inspect":
    with open(os.path.join(state, "containers.json")) as fh:
        containers = json.load(fh)
    for name in args[3:]:
        service, index = name.split("/")
        print(*containers[service][int(index)])
elif args[0] == "push":
    failures = os.path.join(state, "push_failures")
    if os.path.exists(failures):
        with open(failures) as fh:
            left = int(fh.read())
        if left:
            with open(failures, "w") as fh:
                fh.write(str(left - 1))
            if not os.path.exists(os.path.join(state, "tag_appears")):
                sys.exit("unknown blob")
            repository, tag = args[1].split("/", 1)[1].rsplit(":", 1)
            url = f'{os.environ["REGISTRY_URL"]}/pushed/{repository}/{tag}'
            urllib.request.urlopen(urllib.request.Request(url, method="PUT"))
            sys.exit("unknown blob")
    repository, tag = args[1].split("/", 1)[1].rsplit(":", 1)
    url = f'{os.environ["REGISTRY_URL"]}/pushed/{repository}/{tag}'
    urllib.request.urlopen(urllib.request.Request(url, method="PUT"))
"""


class _Registry(http.server.BaseHTTPRequestHandler):
    """ghcr.io as `registry_tag_digest.sh` reads it, with the tags of `server.tags`."""

    def log_message(self, format: str, *args: object) -> None:
        return

    def _answer(self, status: int, headers: dict[str, str], body: bytes = b"") -> None:
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._answer(200, {}, b'{"token": "pull"}')

    def do_HEAD(self) -> None:
        repository, tag = self.path.removeprefix("/v2/").split("/manifests/")
        state = self.server.tags.get(f"{repository}:{tag}")  # type: ignore[attr-defined]
        if state == "broken":
            self._answer(500, {})
        elif state is None:
            self._answer(404, {})
        else:
            self._answer(200, {"Docker-Content-Digest": state})

    def do_PUT(self) -> None:
        repository, tag = self.path.removeprefix("/pushed/").rsplit("/", 1)
        self.server.tags[f"{repository}:{tag}"] = DIGEST  # type: ignore[attr-defined]
        self._answer(201, {})


class App:
    """A directory with a compose file, a fake docker and a registry."""

    def __init__(self, path: Path, tags: dict[str, str], url: str) -> None:
        self.path = path
        self.tags = tags
        self.url = url
        self.state = path / "docker"
        (path / "bin").mkdir()
        self.state.mkdir()
        fake = path / "bin" / "docker"
        fake.write_text(FAKE_DOCKER, encoding="utf-8")
        fake.chmod(0o755)
        self.images(dict(BUILT))
        self.containers({service: [(BUILT[ref], "running", 0)] for service, ref in REFS.items()})
        (path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (path / "override.yml").write_text("services: {}\n", encoding="utf-8")

    def images(self, images: dict[str, str]) -> None:
        (self.state / "images.json").write_text(json.dumps(images), encoding="utf-8")

    def fail_pushes(self, times: int, *, tag_appears: bool = False) -> None:
        if tag_appears:
            (self.state / "tag_appears").touch()
        (self.state / "push_failures").write_text(str(times), encoding="utf-8")

    def containers(self, containers: dict[str, list[tuple[str, str, int]]]) -> None:
        (self.state / "containers.json").write_text(json.dumps(containers), encoding="utf-8")

    def outputs(self) -> dict[str, str]:
        path = self.path / "github_output"
        lines = path.read_text("utf-8").splitlines() if path.is_file() else []
        return dict(line.split("=", 1) for line in lines)

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "REGISTRY_"))}
        return {
            **env,
            "PATH": f"{self.path / 'bin'}{os.pathsep}{env['PATH']}",
            "FAKE_DOCKER": str(self.state),
            "REGISTRY_URL": self.url,
            "GITHUB_ENV": str(self.path / "github_env"),
            "GITHUB_OUTPUT": str(self.path / "github_output"),
            "GITHUB_STEP_SUMMARY": str(self.path / "summary.md"),
        }

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            cwd=self.path,
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def calls(self) -> list[dict[str, Any]]:
        log = self.state / "calls.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def pushes(self) -> list[str]:
        return [c["args"][1] for c in self.calls() if c["args"][0] == "push"]

    def junit(self, cases: str) -> Path:
        path = self.path / "junit.xml"
        path.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", "utf-8")
        return path

    def verify(self, cases: str = '<testcase name="a"/>', built: Any = None) -> Any:
        return self.run(
            "verify",
            "--images",
            json.dumps(IMAGES),
            "--sha",
            SHA,
            "--junit",
            str(self.junit(cases)),
            "--built",
            json.dumps(BUILT if built is None else built),
        )

    def verified(self) -> str:
        return self.outputs().get("verified", "")

    def publish(self, verified: str | None = None) -> subprocess.CompletedProcess[str]:
        return self.run(
            "publish",
            "--images",
            json.dumps(IMAGES),
            "--sha",
            SHA,
            "--verified",
            self.verified() if verified is None else verified,
            "--out",
            "report/publication.json",
        )

    def report(self) -> str:
        result = self.run(
            "report",
            "--sha",
            SHA,
            "--verified",
            self.verified(),
            "--publication",
            "report/publication.json",
            "--unpublished-reason",
            "the verdict is 'failure'",
            "--out",
            "report/report.md",
        )
        assert result.returncode == 0, result.stderr
        text = (self.path / "report" / "report.md").read_text("utf-8")
        assert (self.path / "summary.md").read_text("utf-8").endswith(text)
        return text


@pytest.fixture
def app(tmp_path: Path) -> Iterator[App]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Registry)
    server.tags = {}  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield App(tmp_path, server.tags, f"http://127.0.0.1:{server.server_address[1]}")  # type: ignore[attr-defined]
    server.shutdown()
    server.server_close()


# --- plan and build ----------------------------------------------------------------------------


def _plan(app: App, images: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return app.run(
        "plan", "--images", images, "--sha", SHA, "--compose-file", "docker-compose.yml", *extra
    )


def test_plan_pins_each_image_to_the_commit_for_every_later_compose_command(app: App) -> None:
    result = _plan(app, json.dumps(IMAGES), "--override-file", "override.yml", "--dir", "state")

    assert result.returncode == 0, result.stderr
    pin = app.path / "state" / "compose.images.json"
    assert json.loads(pin.read_text()) == {
        "services": {service: {"image": ref} for service, ref in REFS.items()}
    }
    # The pin file is last, so it wins over the compose file and the override of the App.
    assert (app.path / "github_env").read_text().splitlines() == [
        f"COMPOSE_FILE={app.path / 'docker-compose.yml'}:{app.path / 'override.yml'}:{pin}",
        "SERVICE_VERSION=abcdef1",
        f"GIT_COMMIT_SHA={SHA}",
    ]


@pytest.mark.parametrize(
    ("images", "message"),
    [
        ("{}", "non-empty JSON object"),
        ('["ghcr.io/owner/app"]', "non-empty JSON object"),
        ("not json", "non-empty JSON object"),
        ('{"web": "docker.io/owner/app"}', "ghcr.io"),
        ('{"web": "ghcr.io/Owner/app"}', "ghcr.io"),
        ('{"web": "ghcr.io/owner/app:latest"}', "ghcr.io"),
        ('{"web=x": "ghcr.io/owner/app"}', "service name"),
        ('{"a": "ghcr.io/owner/app", "b": "ghcr.io/owner/app"}', "two services"),
    ],
)
def test_plan_refuses_images_that_it_cannot_tag_or_publish(
    app: App, images: str, message: str
) -> None:
    result = _plan(app, images, "--dir", "state")

    assert result.returncode == 1
    assert message in result.stderr
    assert not (app.path / "github_env").exists()


def test_plan_refuses_a_compose_file_that_does_not_exist(app: App) -> None:
    result = _plan(app, json.dumps(IMAGES), "--override-file", "gone.yml", "--dir", "state")

    assert result.returncode == 1
    assert "no compose file gone.yml" in result.stderr


def test_plan_auto_includes_compose_override_yaml_when_present(app: App) -> None:
    (app.path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    result = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "compose.yaml",
        "--dir",
        "state",
    )
    assert result.returncode == 0, result.stderr
    pin = app.path / "state" / "compose.images.json"
    assert (app.path / "github_env").read_text().splitlines() == [
        f"COMPOSE_FILE={app.path / 'compose.yaml'}:{pin}",
        "SERVICE_VERSION=abcdef1",
        f"GIT_COMMIT_SHA={SHA}",
    ]

    # When compose.override.yaml exists and no explicit --override-file is given, include it.
    override = app.path / "compose.override.yaml"
    override.write_text("services: {backend: {environment: {FOO: bar}}}\n", encoding="utf-8")
    (app.path / "github_env").unlink()
    result = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "compose.yaml",
        "--dir",
        "state",
    )
    assert result.returncode == 0, result.stderr
    assert (app.path / "github_env").read_text().splitlines() == [
        f"COMPOSE_FILE={app.path / 'compose.yaml'}:{override}:{pin}",
        "SERVICE_VERSION=abcdef1",
        f"GIT_COMMIT_SHA={SHA}",
    ]

    # Explicit --override-file disables automatic compose.override.yaml inclusion.
    (app.path / "github_env").unlink()
    result = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "compose.yaml",
        "--override-file",
        "override.yml",
        "--dir",
        "state",
    )
    assert result.returncode == 0, result.stderr
    assert (app.path / "github_env").read_text().splitlines() == [
        f"COMPOSE_FILE={app.path / 'compose.yaml'}:{app.path / 'override.yml'}:{pin}",
        "SERVICE_VERSION=abcdef1",
        f"GIT_COMMIT_SHA={SHA}",
    ]


def _build(app: App, *extra: str) -> dict[str, Any]:
    (app.path / "deploy").mkdir(exist_ok=True)
    (app.path / "deploy" / "compose.yaml").write_text("services: {}\n", "utf-8")
    result = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "deploy/compose.yaml",
        *extra,
    )
    assert result.returncode == 0, result.stderr
    (bake,) = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]]
    return bake


def _sets(args: list[str]) -> list[str]:
    return [args[i + 1] for i, arg in enumerate(args) if arg == "--set"]


def test_build_loads_the_tagged_images_and_writes_no_cache(app: App) -> None:
    call = _build(app)

    args = call["args"]
    assert args[:4] == ["buildx", "bake", "-f", "compose.yaml"]
    # bake resolves a relative build context against the working directory.
    assert call["cwd"] == str(app.path / "deploy")
    # A context such as `..` is outside that directory: bake may read the checkout, no more.
    assert f"--allow=fs.read={app.path}" in args
    assert args[-2:] == ["backend", "frontend"]
    assert _sets(args) == [
        item
        for service, ref in REFS.items()
        for item in (f"{service}.tags={ref}", f"{service}.args.GIT_COMMIT_SHA={SHA}")
    ]
    assert {"--load", "--provenance=false", "--sbom=false"} <= set(args)


def test_build_records_the_id_of_each_image_it_built(app: App) -> None:
    _build(app)

    assert json.loads(app.outputs()["images"]) == BUILT


def test_a_build_that_left_no_image_fails_and_one_for_the_cache_records_none(app: App) -> None:
    app.images({})
    _build(app, "--cache-write")
    assert app.outputs() == {}

    args = ["--images", json.dumps(IMAGES), "--sha", SHA]
    result = app.run("build", *args, "--compose-file", "docker-compose.yml")

    assert result.returncode == 1
    assert f"no local image {REFS['backend']}" in result.stderr


def test_build_reads_the_cache_only_when_asked(app: App) -> None:
    args = _build(app, "--cache-read")["args"]

    assert "--load" in args
    assert [s for s in _sets(args) if "cache" in s] == [
        f"{service}.cache-from=type=registry,ref={repo}:buildcache"
        for service, repo in IMAGES.items()
    ]


def test_build_writes_the_cache_and_loads_nothing(app: App) -> None:
    args = _build(app, "--cache-write")["args"]

    assert "--load" not in args
    assert "*.output=type=cacheonly" in _sets(args)
    for service, repo in IMAGES.items():
        cache = f"type=registry,ref={repo}:buildcache"
        assert f"{service}.cache-from={cache}" in _sets(args)
        assert f"{service}.cache-to={cache},mode=max" in _sets(args)


def test_build_resolves_oci_include_without_rewriting_compose_file(app: App) -> None:
    (app.path / "deploy").mkdir(exist_ok=True)
    compose = app.path / "deploy" / "compose.yaml"
    original = (
        "include:\n"
        "  - path: oci://ghcr.io/wangzitian0/infra2-testkit-app:v4.19.0\n"
        "    project_directory: .\n"
    )
    compose.write_text(original, encoding="utf-8")

    result = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "deploy/compose.yaml",
    )

    assert result.returncode == 0, result.stderr
    assert compose.read_text(encoding="utf-8") == original
    (cfg,) = [c for c in app.calls() if c["args"][0] == "compose" and "config" in c["args"]]
    assert cfg["args"] == [
        "compose",
        "-f",
        "compose.yaml",
        "config",
        "--no-interpolate",
        "--no-normalize",
    ]
    assert cfg["cwd"] == str(app.path / "deploy")
    (bake,) = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]]
    assert bake["args"][:3] == ["buildx", "bake", "-f"]
    resolved_path = Path(bake["args"][3])
    assert resolved_path.name == "compose.resolved.yaml"
    assert not resolved_path.exists()
    assert bake["cwd"] == str(app.path / "deploy")
    assert f"--allow=fs.read={app.path}" in bake["args"]
    assert json.loads(app.outputs()["images"]) == BUILT


def test_build_ignores_oci_in_comments_and_skips_compose_config(app: App) -> None:
    (app.path / "deploy").mkdir(exist_ok=True)
    (app.path / "deploy" / "compose.yaml").write_text(
        "# include oci://ghcr.io/wangzitian0/infra2-testkit-app:v4.19.0\nservices: {}\n",
        encoding="utf-8",
    )

    result = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "deploy/compose.yaml",
    )

    assert result.returncode == 0, result.stderr
    assert not [c for c in app.calls() if c["args"][0] == "compose" and "config" in c["args"]]
    (bake,) = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]]
    assert bake["args"][:4] == ["buildx", "bake", "-f", "compose.yaml"]


def test_build_fails_when_compose_config_fails_for_oci_include(app: App) -> None:
    (app.path / "deploy").mkdir(exist_ok=True)
    (app.path / "deploy" / "compose.yaml").write_text(
        "include:\n  - path: oci://ghcr.io/wangzitian0/infra2-testkit-app:v4.19.0\n",
        encoding="utf-8",
    )
    (app.state / "config_fail").touch()

    result = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "deploy/compose.yaml",
    )

    assert result.returncode == 1
    assert "docker compose config failed" in result.stderr
    assert not [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]]


def test_build_includes_compose_override_yaml_when_present(app: App) -> None:
    deploy = app.path / "deploy"
    deploy.mkdir(exist_ok=True)
    (deploy / "compose.yaml").write_text(
        "include:\n  - path: oci://ghcr.io/wangzitian0/infra2-testkit-app:v4.19.0\n",
        encoding="utf-8",
    )
    (deploy / "compose.override.yaml").write_text("services: {}\n", encoding="utf-8")

    result = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "deploy/compose.yaml",
    )

    assert result.returncode == 0, result.stderr
    (cfg,) = [c for c in app.calls() if c["args"][0] == "compose" and "config" in c["args"]]
    assert cfg["args"] == [
        "compose",
        "-f",
        "compose.yaml",
        "-f",
        "compose.override.yaml",
        "config",
        "--no-interpolate",
        "--no-normalize",
    ]

    plain = app.path / "plain"
    plain.mkdir()
    (plain / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (plain / "compose.override.yaml").write_text("services: {}\n", encoding="utf-8")
    result = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "plain/compose.yaml",
    )
    assert result.returncode == 0, result.stderr
    bake = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]][-1]
    assert bake["args"][:6] == [
        "buildx",
        "bake",
        "-f",
        "compose.yaml",
        "-f",
        "compose.override.yaml",
    ]

    # Explicit --override-file disables automatic compose.override.yaml inclusion in build().
    result = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "plain/compose.yaml",
        "--override-file",
        "override.yml",
    )
    assert result.returncode == 0, result.stderr
    bake = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]][-1]
    assert bake["args"][:4] == ["buildx", "bake", "-f", "compose.yaml"]
    assert "compose.override.yaml" not in bake["args"]


@pytest.mark.parametrize(
    "default_name",
    ["compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"],
)
def test_default_compose_names_auto_include_override(app: App, default_name: str) -> None:
    base_dir = app.path / f"default-{default_name.replace('.', '-')}"
    base_dir.mkdir()
    compose = base_dir / default_name
    override = base_dir / "compose.override.yaml"
    compose.write_text("services:\n  backend:\n    build:\n      target: prod\n", "utf-8")
    override.write_text("services:\n  backend:\n    build:\n      target: dev\n", "utf-8")

    plan_res = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        f"{base_dir.name}/{default_name}",
        "--dir",
        "state",
    )
    assert plan_res.returncode == 0, plan_res.stderr
    pin = app.path / "state" / "compose.images.json"
    assert (app.path / "github_env").read_text().splitlines()[0] == (
        f"COMPOSE_FILE={compose}:{override}:{pin}"
    )

    build_res = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        f"{base_dir.name}/{default_name}",
    )
    assert build_res.returncode == 0, build_res.stderr
    bake = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]][-1]
    assert bake["args"][:6] == [
        "buildx",
        "bake",
        "-f",
        default_name,
        "-f",
        "compose.override.yaml",
    ]


def test_non_default_compose_file_excludes_compose_override_yaml(app: App) -> None:
    prod_dir = app.path / "prod"
    prod_dir.mkdir()
    prod_compose = prod_dir / "compose.prod.yaml"
    prod_compose.write_text(
        "services:\n  backend:\n    build:\n      target: prod\n",
        encoding="utf-8",
    )
    (prod_dir / "compose.override.yaml").write_text(
        "services:\n  backend:\n    build:\n      target: dev\n",
        encoding="utf-8",
    )

    plan_res = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "prod/compose.prod.yaml",
        "--dir",
        "state",
    )
    assert plan_res.returncode == 0, plan_res.stderr
    pin = app.path / "state" / "compose.images.json"
    compose_env = (app.path / "github_env").read_text().splitlines()[0]
    assert compose_env == f"COMPOSE_FILE={prod_compose}:{pin}"
    assert "compose.override.yaml" not in compose_env

    build_res = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "prod/compose.prod.yaml",
    )
    assert build_res.returncode == 0, build_res.stderr
    bake = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]][-1]
    assert bake["args"][:4] == ["buildx", "bake", "-f", "compose.prod.yaml"]
    assert "compose.override.yaml" not in bake["args"]

    # OCI-include resolution also excludes compose.override.yaml for non-default compose files.
    oci_dir = app.path / "prod-oci"
    oci_dir.mkdir()
    (oci_dir / "compose.prod.yaml").write_text(
        "include:\n  - path: oci://ghcr.io/wangzitian0/infra2-testkit-app:v4.19.0\n",
        encoding="utf-8",
    )
    (oci_dir / "compose.override.yaml").write_text(
        "services:\n  backend:\n    build:\n      target: dev\n",
        encoding="utf-8",
    )
    oci_res = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "prod-oci/compose.prod.yaml",
    )
    assert oci_res.returncode == 0, oci_res.stderr
    cfg = [c for c in app.calls() if c["args"][0] == "compose" and "config" in c["args"]][-1]
    assert cfg["args"] == [
        "compose",
        "-f",
        "compose.prod.yaml",
        "config",
        "--no-interpolate",
        "--no-normalize",
    ]

    # Explicit --override-file still works on non-default compose files in plan().
    (app.path / "github_env").unlink()
    explicit_res = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "prod/compose.prod.yaml",
        "--override-file",
        "override.yml",
        "--dir",
        "state",
    )
    assert explicit_res.returncode == 0, explicit_res.stderr
    assert (app.path / "github_env").read_text().splitlines()[0] == (
        f"COMPOSE_FILE={prod_compose}:{app.path / 'override.yml'}:{pin}"
    )


# --- verify ------------------------------------------------------------------------------------


def test_verify_records_the_ids_of_the_images_the_journeys_passed_against(app: App) -> None:
    result = app.verify('<testcase name="a"/><testcase name="b"><skipped/></testcase>')

    assert result.returncode == 0, result.stderr
    assert json.loads(app.verified()) == {
        "sha": SHA,
        "tests": {"passed": 1, "failed": 0, "skipped": 1},
        "images": BUILT,
    }


@pytest.mark.parametrize(
    "cases",
    [
        "",
        '<testcase name="a"><skipped/></testcase>',
        '<testcase name="a"/><testcase name="b"><failure/></testcase>',
        '<testcase name="a"/><testcase name="b"><error/></testcase>',
    ],
    ids=["zero", "skipped-only", "failure", "error"],
)
def test_journeys_that_did_not_run_and_pass_verify_nothing(app: App, cases: str) -> None:
    result = app.verify(cases)

    assert result.returncode == 1
    assert "not verified" in result.stderr
    assert app.verified() == ""


def test_a_junit_report_that_is_absent_or_broken_verifies_nothing(app: App) -> None:
    base = ["verify", "--images", json.dumps(IMAGES), "--sha", SHA]
    base += ["--built", json.dumps(BUILT), "--junit"]
    absent = app.run(*base, "gone.xml")
    (app.path / "broken.xml").write_text("<testsuites>", "utf-8")
    broken = app.run(*base, "broken.xml")

    assert (absent.returncode, broken.returncode) == (1, 1)
    assert "no JUnit report" in absent.stderr
    assert app.verified() == ""


def test_an_image_that_is_not_local_verifies_nothing(app: App) -> None:
    app.images({REFS["backend"]: "sha256:backend"})

    result = app.verify()

    assert result.returncode == 1
    assert f"no local image {REFS['frontend']}" in result.stderr


def test_a_tag_that_moved_after_the_build_verifies_nothing(app: App) -> None:
    app.images({**BUILT, REFS["backend"]: "sha256:rebuilt"})

    result = app.verify()

    assert result.returncode == 1
    assert f"{REFS['backend']} is not the image that was built" in result.stderr
    assert app.verified() == ""


@pytest.mark.parametrize("built", ["", "{}", '{"ghcr.io/owner/other:abcdef1": "sha256:x"}'])
def test_verify_needs_the_ids_of_the_build(app: App, built: str) -> None:
    base = ["verify", "--images", json.dumps(IMAGES), "--sha", SHA, "--built", built]

    result = app.run(*base, "--junit", str(app.junit('<testcase name="a"/>')))

    assert result.returncode == 1
    assert "the build recorded no image" in result.stderr
    assert app.verified() == ""


@pytest.mark.parametrize(
    "frontend",
    [
        [],
        [("sha256:frontend", "created", 0)],
        [("sha256:frontend", "exited", 1)],
        [("sha256:older", "running", 0)],
    ],
    ids=["no container", "never started", "failed", "another image"],
)
def test_an_image_that_no_container_of_its_service_ran_verifies_nothing(
    app: App, frontend: list[tuple[str, str, int]]
) -> None:
    # Another service that runs the same image does not stand in for it.
    app.containers(
        {
            "backend": [(BUILT[REFS["backend"]], "running", 0)],
            "frontend": frontend,
            "stub": [(BUILT[REFS["frontend"]], "running", 0)],
        }
    )

    result = app.verify()

    assert result.returncode == 1
    assert "no container of the service frontend ran" in result.stderr
    assert app.verified() == ""


def test_a_job_that_exited_0_ran_its_image(app: App) -> None:
    app.containers(
        {
            "backend": [("sha256:backend", "exited", 0)],
            "frontend": [("sha256:older", "exited", 1), ("sha256:frontend", "running", 0)],
        }
    )

    result = app.verify()

    assert result.returncode == 0, result.stderr


# --- publish -----------------------------------------------------------------------------------


def test_publish_pushes_the_verified_images(app: App) -> None:
    app.verify()

    result = app.publish()

    assert result.returncode == 0, result.stderr
    assert app.pushes() == list(REFS.values())
    assert json.loads((app.path / "report" / "publication.json").read_text()) == {
        "images": [{"ref": r, "state": "published", "digest": DIGEST} for r in REFS.values()]
    }


def test_publish_never_overwrites_a_tag(app: App) -> None:
    app.verify()
    app.tags["owner/app-backend:abcdef1"] = "sha256:" + "b" * 64

    result = app.publish()

    assert result.returncode == 0, result.stderr
    assert app.pushes() == [REFS["frontend"]]
    assert app.tags["owner/app-backend:abcdef1"] == "sha256:" + "b" * 64
    assert "tag already present, not overwritten" in app.report()


def test_a_tag_that_cannot_be_read_is_not_an_absent_tag(app: App) -> None:
    app.verify()
    app.tags["owner/app-backend:abcdef1"] = "broken"

    result = app.publish()

    assert result.returncode == 1
    assert "HTTP 500" in result.stderr
    assert app.pushes() == []


def test_publish_pushes_again_after_a_push_that_fails(app: App) -> None:
    """GHCR answers `unknown blob` to the first push of a package that does not exist yet."""
    app.verify()
    app.fail_pushes(1)

    result = app.publish()

    assert result.returncode == 0, result.stderr
    assert app.pushes() == [REFS["backend"], REFS["backend"], REFS["frontend"]]


def test_publish_does_not_push_again_over_a_tag_that_appeared(app: App) -> None:
    """A tag is written once: whoever holds it after a failed push keeps it."""
    app.verify()
    app.fail_pushes(1, tag_appears=True)

    result = app.publish()

    assert result.returncode == 0, result.stderr
    assert app.pushes() == [REFS["backend"], REFS["frontend"]]
    record = json.loads((app.path / "report" / "publication.json").read_text("utf-8"))
    assert [image["state"] for image in record["images"]] == ["already-present", "published"]


def test_publish_stops_after_three_failed_pushes(app: App) -> None:
    app.verify()
    app.fail_pushes(99)

    result = app.publish()

    assert result.returncode == 1
    assert f"push of {REFS['backend']} failed" in result.stderr
    assert app.pushes() == [REFS["backend"]] * 3


def test_publish_checks_every_image_before_the_first_push(app: App) -> None:
    app.verify()
    app.images({REFS["backend"]: "sha256:backend", REFS["frontend"]: "sha256:other"})

    result = app.publish()

    assert result.returncode == 1
    assert "is not the verified image" in result.stderr
    assert app.pushes() == []


def test_publish_refuses_a_run_without_a_verification(app: App) -> None:
    result = app.publish()

    assert result.returncode == 1
    assert "no verification" in result.stderr
    assert app.pushes() == []


def test_publish_reads_no_record_from_the_disk_of_the_run(app: App) -> None:
    """An artifact of the run can hold anything: only the output of the verify job counts."""
    app.verify()
    record = app.verified()
    forged = json.loads(record)
    forged["images"] = {ref: "sha256:forged" for ref in REFS.values()}
    (app.path / "report").mkdir()
    (app.path / "report" / "verification.json").write_text(json.dumps(forged))
    app.images(forged["images"])  # the images tarball was overwritten too

    result = app.publish(record)

    assert result.returncode == 1
    assert "is not the verified image" in result.stderr
    assert app.pushes() == []


@pytest.mark.parametrize("change", ["sha", "extra image", "other image"])
def test_publish_pushes_only_the_images_the_caller_names_for_this_commit(
    app: App, change: str
) -> None:
    """The record comes from the job that ran the code of the App."""
    app.verify()
    record = json.loads(app.verified())
    if change == "sha":
        record["sha"] = "1" * 40
    elif change == "extra image":
        record["images"]["ghcr.io/owner/other:latest"] = "sha256:backend"
    else:
        record["images"] = {"ghcr.io/owner/other:abcdef1": "sha256:backend"}
    app.images({**record["images"]})

    result = app.publish(json.dumps(record))

    assert result.returncode == 1
    assert app.pushes() == []


# --- report ------------------------------------------------------------------------------------


def test_the_report_of_a_run_without_a_verification(app: App) -> None:
    text = app.report()

    assert "## Image report `abcdef1`" in text
    assert "Not verified" in text
    assert "Published: none (the verdict is 'failure')." in text


def test_the_report_names_the_verified_and_the_published_images(app: App) -> None:
    app.verify()
    app.publish()

    text = app.report()

    assert "Verified: 1 journeys passed, 0 skipped" in text
    assert f"`{REFS['backend']}` = `sha256:backend`" in text
    assert f"- `{REFS['frontend']}` `{DIGEST}`\n" in text
    assert "Not published" not in text
    assert json.loads((app.path / "report" / "verification.json").read_text())["images"] == BUILT


def test_the_report_names_the_image_that_a_partial_push_left_out(app: App) -> None:
    app.verify()
    app.tags["owner/app-frontend:abcdef1"] = "broken"
    assert app.publish().returncode == 1

    text = app.report()

    assert f"- `{REFS['backend']}` `{DIGEST}`" in text
    assert (
        f"Not published, or not confirmed: `{REFS['frontend']}` (the verdict is 'failure')." in text
    )


# --- the reusable workflows --------------------------------------------------------------------


def _workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _call(name: str) -> dict[str, Any]:
    triggers = _workflow(name)["on"]
    assert set(triggers) == {"workflow_call"}
    return triggers["workflow_call"]


def _required(inputs: dict[str, Any]) -> set[str]:
    return {name for name, spec in inputs.items() if spec.get("required")}


def test_the_inputs_of_the_two_workflows() -> None:
    verify = _call("app-images-verify.yml")["inputs"]
    publish = _call("app-images-publish.yml")["inputs"]

    assert set(verify) == {
        "images",
        "compose_file",
        "override_file",
        "start_command",
        "journey_command",
        "publish",
        "write_cache",
    }
    assert _required(verify) == {"images", "start_command", "journey_command"}
    assert verify["publish"]["default"] is False and verify["write_cache"]["default"] is False
    # A caller cannot publish without saying what its verdict was.
    assert set(publish) == _required(publish) == {"images", "verdict", "verified"}


def test_the_verified_ids_travel_as_an_output_and_not_as_an_artifact() -> None:
    verify = _workflow("app-images-verify.yml")
    assert verify["on"]["workflow_call"]["outputs"]["verified"]["value"] == (
        "${{ jobs.journeys.outputs.verified }}"
    )
    journeys = verify["jobs"]["journeys"]
    assert journeys["outputs"] == {"verified": "${{ steps.record.outputs.verified }}"}
    # The IDs that verify compares are those of the build step: no later step can change them.
    assert _step("Build the images")["id"] == "build"
    record = _step("Record what was verified")
    assert record["id"] == "record"
    assert record["env"]["BUILT_IMAGES"] == "${{ steps.build.outputs.images }}"
    for name in ("app-images-verify.yml", "app-images-publish.yml"):
        assert "image-verification" not in (WORKFLOWS / name).read_text()
    (job,) = _workflow("app-images-publish.yml")["jobs"].values()
    (push,) = [s for s in job["steps"] if " publish " in s.get("run", "")]
    assert push["env"]["VERIFIED"] == "${{ inputs.verified }}"
    # An artifact cannot put a file beside what the job itself writes.
    (download,) = [
        s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/download-artifact@")
    ]
    assert download["with"]["path"] == "${{ runner.temp }}/verified-images"


def test_no_input_reaches_the_text_of_a_shell_command() -> None:
    for name in ("app-images-verify.yml", "app-images-publish.yml"):
        for job in _workflow(name)["jobs"].values():
            for step in job["steps"]:
                assert "${{" not in step.get("run", ""), step


def test_the_job_that_runs_the_code_of_the_app_can_write_nothing() -> None:
    jobs = _workflow("app-images-verify.yml")["jobs"]
    journeys, cache = jobs["journeys"], jobs["cache"]

    assert journeys["permissions"] == {"contents": "read", "packages": "read"}
    steps = journeys["steps"]
    position = {step["name"]: index for index, step in enumerate(steps) if "name" in step}
    # The App's setup runs before the login, its stack and journeys after the logout.
    order = [
        "Set up the toolchain of the App",
        "Log in to GHCR",
        "Build the images",
        "Drop registry credentials",
        "Start the stack",
        "Run the journeys",
        "Record what was verified",
    ]
    assert sorted(position[name] for name in order) == [position[name] for name in order]
    # The job that can write packages builds, and runs no command of the App.
    assert cache["permissions"] == {"contents": "read", "packages": "write"}
    assert cache["continue-on-error"] is True
    assert cache["if"] == "${{ inputs.write_cache }}"
    for step in cache["steps"]:
        assert not str(step.get("uses", "")).startswith("./"), step
        assert not {"START_COMMAND", "JOURNEY_COMMAND"} & set(step.get("env", {})), step
    (write,) = [s for s in cache["steps"] if "--cache-write" in s.get("run", "")]
    assert write["timeout-minutes"] < cache["timeout-minutes"]


def test_the_checkouts_keep_no_credential_and_the_script_is_of_the_pinned_version() -> None:
    for name in ("app-images-verify.yml", "app-images-publish.yml"):
        for job in _workflow(name)["jobs"].values():
            checkouts = [
                s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
            ]
            assert all(s["with"]["persist-credentials"] is False for s in checkouts)
            (sdk,) = [s for s in checkouts if "repository" in s["with"]]
            assert sdk["with"]["repository"] == "${{ job.workflow_repository }}"
            assert sdk["with"]["ref"] == "${{ job.workflow_sha }}"


def test_publish_runs_no_code_of_the_app_and_pushes_only_after_a_passed_verdict() -> None:
    (job,) = _workflow("app-images-publish.yml")["jobs"].values()

    assert job["permissions"] == {"contents": "read", "packages": "write"}
    assert job["concurrency"]["cancel-in-progress"] is False
    steps = job["steps"]
    checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1 and "repository" in checkouts[0]["with"]
    assert not any(str(s.get("uses", "")).startswith("./") for s in steps)
    gated = [
        s
        for s in steps
        if " publish " in s.get("run", "")
        or str(s.get("uses", "")).startswith("docker/login-action@")
    ]
    assert len(gated) == 2
    assert all(s["if"] == "inputs.verdict == 'success'" for s in gated)


def _step(name: str) -> dict[str, Any]:
    steps = _workflow("app-images-verify.yml")["jobs"]["journeys"]["steps"]
    (step,) = [s for s in steps if s.get("name") == name]
    return step


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ('echo "$JOURNEY_ARTIFACTS" >"$JOURNEY_JUNIT"', 0),
        ("true", 0),  # it writes no report: the stale one must be gone
        ("false; true", 1),
    ],
)
def test_the_journey_step_removes_an_old_report_and_fails_with_the_command(
    tmp_path: Path, command: str, code: int
) -> None:
    junit = tmp_path / "artifacts" / "junit.xml"
    junit.parent.mkdir()
    junit.write_text("an old report")
    env = {
        **os.environ,
        "JOURNEY_COMMAND": command,
        "JOURNEY_JUNIT": str(junit),
        "JOURNEY_ARTIFACTS": str(junit.parent),
    }

    result = subprocess.run(
        ["bash", "-e", "-c", _step("Run the journeys")["run"]], env=env, timeout=60, check=False
    )

    assert result.returncode == code
    if "JOURNEY_JUNIT" in command:
        assert junit.read_text() == f"{junit.parent}\n"
    else:
        assert not junit.exists()


def test_the_canary_calls_both_workflows() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    calls = {job["uses"]: job for job in jobs.values() if "uses" in job}
    verify = calls["./.github/workflows/app-images-verify.yml"]
    publish = calls["./.github/workflows/app-images-publish.yml"]

    assert verify["with"]["images"] == publish["with"]["images"]
    for key in ("compose_file", "override_file"):
        assert (ROOT / verify["with"][key]).is_file()
    # No merge pushes a package: the SDK publishes the journey image on a manual run only.
    assert "workflow_dispatch" in publish["with"]["verdict"]
    assert (ROOT / ".github" / "actions" / "app-images-setup" / "action.yml").is_file()
    assert publish["with"]["verified"] == "${{ needs.app-images.outputs.verified }}"


def test_the_canary_publishes_only_when_each_test_job_passed() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    (publish,) = [j for j in jobs.values() if j.get("uses", "").endswith("app-images-publish.yml")]
    tests = {"test", "package", "extras-smoke", "canary-todo", "starter-copy", "app-images"}
    assert tests <= set(publish["needs"])
    verdict = publish["with"]["verdict"]
    for result in ("failure", "cancelled", "skipped"):
        assert f"contains(needs.*.result, '{result}')" in verdict


def test_the_verdict_of_the_documented_caller_fails_with_a_needed_job() -> None:
    text = (ROOT / "docs" / "app-images.md").read_text(encoding="utf-8")
    caller = yaml.safe_load(text.split("```yaml\n", 1)[1].split("```", 1)[0])["jobs"]
    verdict = caller["verdict"]
    assert verdict["if"] == "${{ always() }}"
    (step,) = verdict["steps"]
    assert step["run"] == "exit 1"
    for result in ("failure", "cancelled", "skipped"):
        assert f"contains(needs.*.result, '{result}')" in step["if"]
    assert caller["publish"]["with"]["verified"] == "${{ needs.images.outputs.verified }}"
    assert "images" in caller["publish"]["needs"]


def test_colon_separated_compose_files_preserve_relpaths_skip_default_override_and_resolve_oci(
    app: App,
) -> None:
    root_compose = app.path / "compose.yaml"
    web_dir = app.path / "web"
    web_dir.mkdir()
    web_compose = web_dir / "compose.yaml"
    root_compose.write_text("services: {}\n", encoding="utf-8")
    web_compose.write_text("services: {}\n", encoding="utf-8")
    # Sibling compose.override.yaml must NOT be auto-included when multiple files are supplied.
    (app.path / "compose.override.yaml").write_text("services: {}\n", encoding="utf-8")

    plan_res = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "compose.yaml:web/compose.yaml",
        "--dir",
        "state",
    )
    assert plan_res.returncode == 0, plan_res.stderr
    pin = app.path / "state" / "compose.images.json"
    assert (app.path / "github_env").read_text().splitlines()[0] == (
        f"COMPOSE_FILE={root_compose}:{web_compose}:{pin}"
    )

    build_res = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "compose.yaml:web/compose.yaml",
    )
    assert build_res.returncode == 0, build_res.stderr
    bake = [c for c in app.calls() if c["args"][:2] == ["buildx", "bake"]][-1]
    assert bake["cwd"] == str(app.path)
    assert bake["args"][:6] == ["buildx", "bake", "-f", "compose.yaml", "-f", "web/compose.yaml"]
    assert "compose.override.yaml" not in bake["args"]

    # OCI include in the second compose file triggers `docker compose -f ... config`.
    web_compose.write_text(
        "include:\n  - path: oci://ghcr.io/wangzitian0/infra2-testkit-app:v4.19.0\n",
        encoding="utf-8",
    )
    oci_res = app.run(
        "build",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        "compose.yaml:web/compose.yaml",
    )
    assert oci_res.returncode == 0, oci_res.stderr
    cfg = [c for c in app.calls() if c["args"][0] == "compose" and "config" in c["args"]][-1]
    assert cfg["cwd"] == str(app.path)
    assert cfg["args"] == [
        "compose",
        "-f",
        "compose.yaml",
        "-f",
        "web/compose.yaml",
        "config",
        "--no-interpolate",
        "--no-normalize",
    ]


def test_empty_compose_file_argument_is_rejected(app: App) -> None:
    res = app.run(
        "plan",
        "--images",
        json.dumps(IMAGES),
        "--sha",
        SHA,
        "--compose-file",
        " : ",
        "--dir",
        "state",
    )
    assert res.returncode == 1
    assert "compose-file must not be empty" in res.stderr
