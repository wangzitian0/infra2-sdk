"""A user journey against the running image: the job `app-images` of CI (docs/app-images.md).

The journey is `journey.py`. Not part of `pytest` by default (`testpaths`): it needs the stack of
`compose.yaml`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

JOURNEY = Path(__file__).resolve().parents[1] / "journey.py"
APP = "http://127.0.0.1:8000"


def test_a_todo_is_created_summarised_by_the_stubbed_model_and_deleted() -> None:
    done = subprocess.run(
        [sys.executable, str(JOURNEY), APP, "--summary"],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    report = json.loads(done.stdout)
    details = {step["name"]: step["detail"] for step in report["steps"]}
    assert report["ok"] is True and details["summary"] == "Stub summary ok", report
    # This stack has a stand-in for each part: no step is left unchecked.
    assert [step["name"] for step in report["steps"] if "not_checked" in step] == [], report


def test_oauth_provider_browser_sign_in() -> None:
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(APP, wait_until="networkidle")
            page.get_by_role("button", name="Sign in with Google").click()
            page.wait_for_url(f"{APP}/**", timeout=15_000)
            account = page.locator("#account")
            expect(account).to_be_visible()
            expect(account).to_contain_text("ada@oauth.example.com")
            assert errors == [], errors
            account.get_by_role("button", name="Sign out", exact=True).click()
            expect(page.locator("#guest")).to_be_visible()
        finally:
            browser.close()
