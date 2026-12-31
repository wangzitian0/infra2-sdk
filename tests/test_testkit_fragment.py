"""`testkit fragment` and `fragment-env`: the stand-ins and their variables for a platform that has
only the image of an App. `canary/todo/stack_check.py` starts the Canary from both."""

from __future__ import annotations

import io
import re
import runpy
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from importlib import resources
from pathlib import Path

import pytest
import yaml


def _data(name: str) -> dict:
    return yaml.safe_load(resources.files("infra2_sdk").joinpath("data", name).read_text("utf-8"))


SERVICES = _data("testkit.yaml")["services"]
TEMPLATE = _data("testkit_app.yaml")
ALL = [name for name in SERVICES if name != "otlp-signals"]  # `otlp` brings its reader
# The stand-ins that a platform does not bring itself.
OTHERS = ("otlp", "openpanel", "llm", "mail", "oauth")
MAIL = "mailto://mail:1025?from=testkit@example.test&to=check@example.test"


def command(*argv: str) -> subprocess.CompletedProcess[str]:
    """`python -m infra2_sdk.testkit` in this process, so that coverage sees what it runs."""
    out, err = io.StringIO(), io.StringIO()
    before, code = sys.argv, 0
    sys.argv = ["infra2_sdk.testkit", *argv]
    try:
        with redirect_stdout(out), redirect_stderr(err):
            runpy.run_module("infra2_sdk.testkit", run_name="__main__")
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else int(bool(exc.code))
    finally:
        sys.argv = before
    return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())


def printed(tmp_path: Path, env: str, *argv: str) -> str:
    file = tmp_path / "testkit.env"
    file.write_text(env, encoding="utf-8")
    done = command(argv[0], "--env-file", str(file), *argv[1:])
    assert done.returncode == 0, done.stderr
    return done.stdout


def fragment(tmp_path: Path, *names: str, env: str = "") -> dict:
    return yaml.safe_load(printed(tmp_path, env, "fragment", "--network", "shop-net", *names))


def variables(tmp_path: Path, *names: str, env: str = "") -> dict[str, str]:
    """The variables as a shell gets them from the export lines."""
    lines = printed(tmp_path, env, "fragment-env", *names)
    found = re.findall(r"^export ([A-Z0-9_]+)=", lines, re.M)
    shell = lines + "".join(f'printf "%s\\0" "${{{name}}}"\n' for name in found)
    read = subprocess.run(["sh", "-c", shell], capture_output=True, text=True, check=True, env={})
    return dict(zip(found, read.stdout.split("\0")[:-1], strict=True))


def test_the_fragment_is_the_named_stand_ins_on_the_network_of_the_caller(tmp_path: Path) -> None:
    made = fragment(tmp_path, *OTHERS)

    services = made["services"]
    assert list(services) == ["otlp", "otlp-signals", "openpanel", "llm", "mail", "oauth"]
    assert made["networks"] == {"standins": {"name": "shop-net", "external": True}}
    assert made["volumes"] == {"otlp-data": {}}
    for name, service in services.items():
        source = SERVICES[name]
        assert "ports" not in service and "profiles" not in service, name
        assert service["networks"] == ["standins"], name
        # The definition of testkit.yaml: its image, which TESTKIT_IMAGE still names, and command.
        assert service["image"] == source["image"], name
        assert service.get("command") == source.get("command"), name
        assert service.get("healthcheck") == source.get("healthcheck"), name


def test_each_stand_in_can_be_named_and_brings_its_volume(tmp_path: Path) -> None:
    made = fragment(tmp_path, *ALL)

    assert set(made["services"]) == set(SERVICES)
    assert set(made["volumes"]) == {"postgres-data", "redis-data", "s3-data", "otlp-data"}
    assert "volumes" not in fragment(tmp_path, "llm")


def test_the_env_file_of_the_app_answers_for_the_stand_ins(tmp_path: Path) -> None:
    env = "# what only this App knows\n\nTESTKIT_LLM_ANSWER='costs $5 {\"ok\": true}'\n"
    env += '  TESTKIT_LLM_API_KEY="shop-key"\n'

    llm = fragment(tmp_path, "llm", env=env)["services"]["llm"]["environment"]

    # `$$` is one `$` for Compose, which reads the printed file.
    assert llm["TESTKIT_LLM_ANSWER"] == 'costs $$5 {"ok": true}'
    assert llm["TESTKIT_LLM_API_KEY"] == "shop-key"
    assert llm["TESTKIT_LLM_RECORDINGS"] == ""
    assert variables(tmp_path, "llm", env=env)["LLM_API_KEY"] == "shop-key"


def test_each_setting_of_the_app_template_goes_with_a_stand_in(tmp_path: Path) -> None:
    """A new setting that names no stand-in would be left out without a word."""
    found = variables(tmp_path, *ALL)

    reads = {
        "TESTKIT_OTLP_SIGNALS_URL",
        "TESTKIT_MAIL_URL",
        "TESTKIT_OAUTH_URL",
        "TESTKIT_OPENPANEL_URL",
    }
    assert set(found) == set(TEMPLATE["x-settings"]) - {"ENVIRONMENT"} | reads
    assert not any("${" in value or "127.0.0.1" in value for value in found.values())
    # For a process on the network, also where the template names a port of the host.
    assert found["S3_PUBLIC_ENDPOINT"] == "http://s3:9000"


def test_the_variables_are_those_of_the_named_stand_ins(tmp_path: Path) -> None:
    assert variables(tmp_path, "llm") == {
        "LLM_PROVIDER": "openai-compatible",
        "LLM_BASE_URL": "http://llm:8081/v1",
        "LLM_API_KEY": "testkit-llm-key",
        "LLM_LARGE_MODEL": "testkit",
        "LLM_SMALL_MODEL": "testkit",
    }
    assert variables(tmp_path, "otlp") == {
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://otlp:4318",
        "TESTKIT_OTLP_SIGNALS_URL": "http://otlp-signals:4319",
    }
    others = set(variables(tmp_path, *OTHERS))
    assert not others & {"DATABASE_URL", "REDIS_URL", "S3_BUCKET", "PREFECT_API_URL"}


def test_each_channel_tag_of_the_app_gets_the_mail_stand_in(tmp_path: Path) -> None:
    env = "TESTKIT_NOTIFY_TAGS=reminder, billing\n"

    lines = variables(tmp_path, "mail", env=env)["NOTIFY_URLS"].splitlines()

    assert lines == [
        f"mail={MAIL}",
        "webhook=json://mail:8025/received",
        f"reminder={MAIL}",
        f"billing={MAIL}",
    ]
    assert "NOTIFY_URLS" not in variables(tmp_path, "llm", env=env)


def test_the_app_adds_its_own_variables_and_they_follow_their_stand_in(tmp_path: Path) -> None:
    env = "OAUTH_ENDPOINT=http://oauth:8085\nGOOGLE_OAUTH_CLIENT_ID=shop-client\n"
    env += "SHOP_NOTE=it's $HOME `x`\nLLM_PROVIDER=zai\nTESTKIT_LLM_API_KEY=shop-key\n"

    named = variables(tmp_path, "oauth", "llm", env=env)
    assert named["OAUTH_ENDPOINT"] == "http://oauth:8085"
    assert named["GOOGLE_OAUTH_CLIENT_ID"] == "shop-client"
    assert named["LLM_PROVIDER"] == "zai" and named["SHOP_NOTE"] == "it's $HOME `x`"
    assert "TESTKIT_LLM_API_KEY" not in named
    # A platform that did not name the stand-in keeps its own sign-in.
    unnamed = variables(tmp_path, "mail", env=env)
    assert not {"OAUTH_ENDPOINT", "GOOGLE_OAUTH_CLIENT_ID", "LLM_PROVIDER"} & set(unnamed)
    assert unnamed["SHOP_NOTE"] == "it's $HOME `x`"


def test_without_an_env_file_the_stand_ins_have_their_defaults() -> None:
    # A new interpreter, as a platform starts it. No `/app/testkit.env` is on this machine.
    argv = [sys.executable, "-m", "infra2_sdk.testkit", "fragment-env", "llm"]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60)

    assert done.returncode == 0, done.stderr
    assert "export LLM_API_KEY='testkit-llm-key'\n" in done.stdout
    assert "defaults" in done.stderr


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["fragment", "llm"], ""),  # no network
        (["fragment-env", "nothing"], ""),
        (["fragment-env", "--env-file", "/no/such/file", "llm"], ""),
        (["fragment-env", "mail"], "TESTKIT_NOTIFY_TAGS=a=b\n"),
    ],
)
def test_a_command_that_cannot_answer_ends_with_2(
    tmp_path: Path, argv: list[str], env: str
) -> None:
    if env:
        file = tmp_path / "testkit.env"
        file.write_text(env, encoding="utf-8")
        argv = [argv[0], "--env-file", str(file), *argv[1:]]

    done = command(*argv)

    assert done.returncode == 2 and done.stdout == "", done.stderr
