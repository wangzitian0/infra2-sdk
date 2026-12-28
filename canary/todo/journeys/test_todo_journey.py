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
