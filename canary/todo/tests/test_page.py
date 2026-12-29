"""The scripts that the page sends to a browser parse: a browser reports nothing to the App."""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest
from ui import render_browser_otel_script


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
