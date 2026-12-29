"""Export the FastAPI App's OpenAPI schema as JSON without starting a server or connecting to DB."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Export FastAPI OpenAPI JSON.")
    parser.add_argument("--app-dir", required=True, help="Directory containing app.py")
    parser.add_argument("--module", default="app", help="Python module name (default: app)")
    parser.add_argument("--attr", default="app", help="FastAPI instance attribute (default: app)")
    parser.add_argument("--out", default="-", help="Output JSON path or '-' for stdout")
    args = parser.parse_args()

    app_dir = str(Path(args.app_dir).resolve())
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    os.environ.setdefault("ENVIRONMENT", "local_dev")

    mod = importlib.import_module(args.module)
    fastapi_app = getattr(mod, args.attr)
    payload = json.dumps(fastapi_app.openapi(), indent=2, sort_keys=True) + "\n"

    if args.out == "-":
        sys.stdout.write(payload)
    else:
        Path(args.out).write_text(payload, encoding="utf-8")


if __name__ == "__main__":
    main()
