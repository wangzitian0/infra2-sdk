"""The scripts that the page sends to a browser: a browser reports nothing to the App."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest
from ui import HTML_TEMPLATE, render_browser_otel_script


def test_the_page_load_script_parses() -> None:
    if (node := shutil.which("node")) is None:
        pytest.skip("node is not installed: the script is not parsed")
    tag = render_browser_otel_script(
        endpoint="https://otel.example.com/v1/traces",
        service="platform-todo",
        environment="staging",
        git_sha="abc1234",
    )
    (body,) = re.findall(r"<script[^>]*>(.*?)</script>", tag, re.S)
    checked = subprocess.run(
        [node, "--check", "-"], input=body, capture_output=True, text=True, check=False
    )
    assert checked.returncode == 0, checked.stderr


# A browser of a few lines: what the page sends and says, for one answer of the App.
_BROWSER = """
const sent = [], said = [];
const element = () => ({value: '', style: {}, classList: {toggle() {}}, addEventListener() {},
  appendChild(child) { said.push(child.textContent); }, remove() {}});
const elements = {};
globalThis.document = {getElementById: (id) => elements[id] ??= element(), createElement: element};
globalThis.window = {};
globalThis.setTimeout = () => 0;
globalThis.fetch = async (path, options = {}) => {
  sent.push(path);
  return {ok: false, status: STATUS, json: async () => ({error: 'Account store unavailable'})};
};
"""
_SUBMIT = """
elements.emailInput.value = 'jane.doe@example.com';
elements.passwordInput.value = 'correct horse';
elements.nameInput.value = '  ';
sent.length = said.length = 0;
submitAccount({preventDefault() {}, submitter: {name: 'BUTTON'}})
  .then(() => console.log(JSON.stringify({sent, said})));
"""


def _submit(button: str, status: int) -> dict[str, list[str]]:
    if (node := shutil.which("node")) is None:
        pytest.skip("node is not installed: the page script does not run")
    page = HTML_TEMPLATE.split("<script>")[-1].split("</script>")[0]
    script = (
        _BROWSER.replace("STATUS", str(status))
        + page.replace("loadSession().finally(loadAccount); runInfraProbe();", "")
        + "$('emailInput'); $('passwordInput'); $('nameInput');"
        + _SUBMIT.replace("BUTTON", button)
    )
    done = subprocess.run([node, "-"], input=script, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_registering_without_a_name_sends_nothing() -> None:
    """The name is public: the page never makes one from the email address."""
    did = _submit("register", 201)
    assert did["sent"] == [] and "name" in did["said"][0]


@pytest.mark.parametrize(("status", "wrong_password"), [(400, True), (503, False)])
def test_only_a_refused_password_is_called_wrong(status: int, wrong_password: bool) -> None:
    did = _submit("signIn", status)
    assert did["sent"] == ["/api/users/login"]
    assert (did["said"] == ["Wrong email or password"]) is wrong_password
