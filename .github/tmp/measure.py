"""Temporary: time until healthy, memory and image size of each stand-in, on the runner."""

import json
import statistics
import subprocess
import time
import urllib.request
from pathlib import Path

from infra2_sdk.storage import S3

TESTKIT = "src/infra2_sdk/data/testkit.yaml"
RUSTFS = Path("/tmp/rustfs.yaml")
RUSTFS.write_text(
    """services:
  rustfs:
    image: rustfs/rustfs:1.0.0
    command: ["--address", ":9000", "/data"]
    environment:
      RUSTFS_CONSOLE_ENABLE: "false"
      RUSTFS_HEALTH_ENDPOINT_ENABLE: "true"
      RUSTFS_ACCESS_KEY: testkit-s3
      RUSTFS_SECRET_KEY: testkit-s3-secret
    ports: ["127.0.0.1:9100:9000"]
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS -o /dev/null http://127.0.0.1:9000/minio/health/live"]
      interval: 1s
      timeout: 3s
      retries: 60
"""
)
NAMES = ("postgres", "redis", "s3", "rustfs", "otlp-signals", "openpanel", "llm", "prefect")


def compose(name: str, *args: str) -> None:
    file = str(RUSTFS) if name == "rustfs" else TESTKIT
    project = "tkr" if name == "rustfs" else "tkm"
    subprocess.run(["docker", "compose", "-p", project, "-f", file, *args], check=True)


def notice(title: str, text: str) -> None:
    print(f"::notice title={title}::{text}", flush=True)


def memory() -> str:
    out = subprocess.check_output(
        ["docker", "stats", "--no-stream", "--format", "{{.Name}}={{.MemUsage}}"], text=True
    )
    return "; ".join(sorted(line.split(" /")[0] for line in out.splitlines()))


compose("s3", "--profile", "prefect", "pull", "-q")
compose("rustfs", "pull", "-q")
config = json.loads(
    subprocess.check_output(
        ["docker", "compose", "-f", TESTKIT, "--profile", "prefect", "config", "--format", "json"]
    )
)
images = {s["image"] for s in config["services"].values()} | {"rustfs/rustfs:1.0.0"}
sizes = []
for image in sorted(images):
    size = subprocess.check_output(["docker", "image", "inspect", "-f", "{{.Size}}", image])
    sizes.append(f"{image.split('@')[0]}={int(size) / 1e6:.0f}MB")
notice("image sizes", "; ".join(sizes))

times = {}
for name in NAMES:
    runs = []
    for _ in range(3):
        started = time.perf_counter()
        compose(name, "up", "-d", "--wait", name)
        runs.append(time.perf_counter() - started)
        compose(name, "--profile", "prefect", "down", "--volumes", "-t", "1")
    times[name] = f"{statistics.median(runs):.1f}s ({min(runs):.1f}-{max(runs):.1f})"
notice("time until healthy, median of 3", "; ".join(f"{k}={v}" for k, v in times.items()))

compose("s3", "up", "-d", "--wait", *[n for n in NAMES if n != "rustfs"])
compose("rustfs", "up", "-d", "--wait")
time.sleep(30)
notice("memory idle 30 s", memory())


def workload(port: int) -> str:
    s3 = S3(
        endpoint_url=f"http://127.0.0.1:{port}",
        bucket="measure",
        access_key_id="testkit-s3",
        secret_access_key="testkit-s3-secret",
    )
    started = time.perf_counter()
    s3.ensure_bucket()
    client = s3.client()
    for index in range(200):
        client.put_object(Bucket="measure", Key=f"a/{index}", Body=b"x" * 65536)
        assert client.get_object(Bucket="measure", Key=f"a/{index}")["Body"].read()
    for index in range(5):
        client.put_object(Bucket="measure", Key=f"b/{index}", Body=b"x" * 8_000_000)
    url = s3.presign_get("b/0", public=False)
    with urllib.request.urlopen(url, timeout=30) as response:
        assert len(response.read()) == 8_000_000
    return f"{time.perf_counter() - started:.1f}s"


notice(
    "s3 workload: 200x64KB put+get, 5x8MB put, presigned GET",
    f"versitygw={workload(9000)}; rustfs={workload(9100)}",
)
notice("memory after s3 workload", memory())
