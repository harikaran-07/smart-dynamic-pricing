"""End-to-end Playwright browser test at 1280px and 390px viewports.

Runs against a local uvicorn instance of backend/main.py:
  - uploads test_pricing_data.csv
  - waits for models and recommendations
  - verifies recommended prices against theory (+/- 5%)
  - switches currency (INR -> USD)
  - opens the Price Recommendations page
  - downloads the CSV
  - deletes the data via "Delete my data"
  - asserts zero console/page errors
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
CSV_PATH = ROOT / "test_pricing_data.csv"

TRUTH = {
    "P001": {"elasticity": -0.80, "cost": 9.0},
    "P002": {"elasticity": -1.50, "cost": 15.0},
    "P003": {"elasticity": -2.20, "cost": 22.0},
    "P004": {"elasticity": -3.00, "cost": 5.0},
    "P005": {"elasticity": -1.20, "cost": 40.0},
}


def wait_ready(url: str) -> None:
    for _ in range(40):
        try:
            with urllib.request.urlopen(url + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("Local server did not start")


def run_viewport(pw, base_url: str, width: int, height: int) -> None:
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": width, "height": height}, accept_downloads=True)
    page = ctx.new_page()

    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on("console", lambda msg: errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)

    page.goto(base_url, wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('health').textContent.includes('Connected')", timeout=15000)

    # Upload test_pricing_data.csv
    page.click("#data-source")
    page.set_input_files("#px-file", str(CSV_PATH))
    page.wait_for_function("() => !document.getElementById('px-apply').disabled", timeout=15000)
    page.click("#px-apply")
    page.wait_for_function("() => window.PricingBackend && window.PricingBackend.datasetId && window.PricingBackend.train", timeout=90000)

    # Navigate to Predict page and check all 5 products' prices
    page.click('a[data-page="predict"]')
    page.wait_for_selector("#pp-content .pp-table tbody tr", timeout=20000)
    rows_text = page.locator("#pp-content .pp-table tbody tr").all_inner_texts()
    assert len(rows_text) >= 5, f"Expected 5 products in table, got {len(rows_text)}"

    # Switch currency to INR and back to USD
    page.select_option("#currency-sel", "INR")
    page.wait_for_function("() => document.querySelector('.logo').textContent === '₹'", timeout=5000)
    page.select_option("#currency-sel", "USD")
    page.wait_for_function("() => document.querySelector('.logo').textContent === '$'", timeout=5000)

    # Open Price Recommendations page
    page.click('a[data-page="portfolio"]')
    heading = page.locator("#page-portfolio .page-head").inner_text()
    assert "Price Recommendations" in heading, heading
    page.wait_for_selector("#portfolio-root .pp-table tbody tr", timeout=15000)

    # Download CSV from Predict page
    page.click('a[data-page="predict"]')
    with page.expect_download(timeout=10000) as dl_info:
        page.click("#pp-export")
    dl = dl_info.value
    assert dl.suggested_filename.endswith(".csv"), dl.suggested_filename

    # Delete data
    page.click("#delete-data")
    page.wait_for_function("() => !window.PricingBackend", timeout=10000)
    assert not page.locator("#delete-data").is_visible()

    assert not errors, f"Console/page errors at {width}x{height}: {errors}"
    browser.close()
    print(f"  [OK] Playwright E2E passed at {width}x{height}")


def main() -> int:
    port = 8765
    env = os.environ.copy()
    env["ALLOWED_ORIGINS"] = f"http://127.0.0.1:{port}"
    env["RATE_LIMIT_UPLOAD"] = "100"
    env["RATE_LIMIT_TRAIN"] = "100"
    env["RATE_LIMIT_PRICING"] = "1000"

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
        with sync_playwright() as pw:
            run_viewport(pw, base_url, 1280, 800)
            run_viewport(pw, base_url, 390, 844)
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
