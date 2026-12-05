"""Load test: 20 concurrent users doing upload + recommend for 2 minutes.

Asserts:
  - 0 5xx responses
  - server memory stays under 400 MB
  - p95 recommend latency under 1.0 s (excluding training)
"""
from __future__ import annotations

import argparse
import concurrent.futures
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
CSV_PATH = ROOT / "test_pricing_data.csv"


def wait_ready(url: str) -> None:
    for _ in range(40):
        try:
            with urllib.request.urlopen(url + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("Local server did not start")


def worker(base_url: str, csv_bytes: bytes, deadline: float) -> tuple[list[float], int, int]:
    latencies: list[float] = []
    errors_5xx = 0
    total = 0
    row = {
        "product_id": "P003",
        "price": 50.0,
        "cost": 22.0,
        "competitor_price": 49.0,
        "discount_pct": 0.0,
        "inventory": 100.0,
        "units_sold": 45.0,
        "date": "2025-12-31",
    }
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        r = client.post("/api/dataset/upload", files={"file": ("test.csv", csv_bytes, "text/csv")})
        total += 1
        if r.status_code >= 500:
            errors_5xx += 1
            return latencies, errors_5xx, total
        did = r.json()["dataset_id"]

        while time.monotonic() < deadline:
            t0 = time.perf_counter()
            rec = client.post("/api/pricing/recommend", json={"dataset_id": did, "objective": "profit", "row": row})
            dt = time.perf_counter() - t0
            total += 1
            if rec.status_code >= 500:
                errors_5xx += 1
            elif rec.status_code == 200:
                latencies.append(dt)
            time.sleep(0.05)

        client.delete(f"/api/dataset/{did}")
    return latencies, errors_5xx, total


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=20)
    ap.add_argument("--duration", type=int, default=120)
    args = ap.parse_args()

    port = 8766
    env = os.environ.copy()
    env["RATE_LIMIT_UPLOAD"] = "10000"
    env["RATE_LIMIT_PRICING"] = "100000"
    env["MAX_DATASETS"] = "40"

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT / "backend"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        base_url = f"http://127.0.0.1:{port}"
        wait_ready(base_url)
        csv_bytes = CSV_PATH.read_bytes()
        deadline = time.monotonic() + args.duration

        all_lat: list[float] = []
        total_5xx = 0
        total_reqs = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.users) as pool:
            futs = [pool.submit(worker, base_url, csv_bytes, deadline) for _ in range(args.users)]
            for f in concurrent.futures.as_completed(futs):
                lats, e5, tot = f.result()
                all_lat.extend(lats)
                total_5xx += e5
                total_reqs += tot

        health = httpx.get(base_url + "/api/health", timeout=10).json()
        p95 = float(np.percentile(all_lat, 95)) if all_lat else 999.0
        mem_mb = float(health.get("memory_mb", 0.0))
        print(f"Load test ({args.users} users, {args.duration}s): reqs={total_reqs}, 5xx={total_5xx}, p95={p95*1000:.1f}ms, mem={mem_mb}MB")
        assert total_5xx == 0, f"Had {total_5xx} 5xx responses"
        assert mem_mb < 400.0, f"Memory {mem_mb}MB >= 400MB"
        assert p95 < 1.0, f"p95 latency {p95:.3f}s >= 1.0s"
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
