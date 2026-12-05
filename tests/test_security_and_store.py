"""Security, store lifecycle, rate-limit, and reliability-gate tests."""
from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

import main as backend_main  # noqa: E402
import pricing as pr          # noqa: E402
import security as sec        # noqa: E402
from store import DatasetStore  # noqa: E402


def _make_csv_bytes(n_rows: int = 65, pid: str = "P1", cv_ok: bool = True) -> bytes:
    rng = np.random.default_rng(123)
    dates = pd.date_range("2025-01-01", periods=n_rows, freq="D")
    if cv_ok:
        prices = 40.0 * rng.uniform(0.80, 1.20, size=n_rows)
    else:
        prices = np.full(n_rows, 40.0)
    units = 100.0 * (prices / 40.0) ** (-1.8) * np.exp(rng.normal(0, 0.05, size=n_rows))
    df = pd.DataFrame({
        "product_id": pid,
        "date": dates.strftime("%Y-%m-%d"),
        "price": np.round(prices, 2),
        "cost": 15.0,
        "units_sold": np.round(units, 2),
    })
    return df.to_csv(index=False).encode("utf-8")


@pytest.fixture(autouse=True)
def _reset_limits():
    sec.RATE_LIMITER.reset()
    yield
    sec.RATE_LIMITER.reset()


# --------------------------------------------------------------------------
# Store TTL & LRU/bytes eviction
# --------------------------------------------------------------------------
def test_store_ttl_and_eviction():
    st = DatasetStore(ttl_seconds=10, max_datasets=2, max_bytes=10_000)
    id1 = st.put({"df": pd.DataFrame({"a": [1]}), "bytes": 4000})
    id2 = st.put({"df": pd.DataFrame({"a": [2]}), "bytes": 4000})
    assert len(st) == 2
    # Adding id3 exceeds max_datasets=2 -> evicts oldest (id1)
    id3 = st.put({"df": pd.DataFrame({"a": [3]}), "bytes": 4000})
    assert st.get(id1) is None
    assert st.get(id2) is not None
    assert st.get(id3) is not None

    # Adding a 7000-byte entry exceeds max_bytes=10000 -> evicts id2 (oldest)
    id4 = st.put({"df": pd.DataFrame({"a": [4]}), "bytes": 7000})
    assert st.get(id2) is None
    assert st.get(id4) is not None

    # TTL expiration
    future = time.monotonic() + 20
    purged = st.purge_expired(now=future)
    assert purged >= 1
    assert len(st) == 0


# --------------------------------------------------------------------------
# Session isolation, DELETE, unknown IDs, access key
# --------------------------------------------------------------------------
def test_session_isolation_and_delete():
    c_a = TestClient(backend_main.app)
    c_b = TestClient(backend_main.app)

    r = c_a.post("/api/dataset/upload", files={"file": ("a.csv", _make_csv_bytes(), "text/csv")})
    assert r.status_code == 200
    did = r.json()["dataset_id"]
    assert len(did) >= 16

    # Session B cannot read, recommend, train, or delete Session A's dataset
    assert c_b.get(f"/api/datasets/{did}").status_code == 403
    assert c_b.post("/api/pricing/portfolio", json={"dataset_id": did}).status_code == 403
    assert c_b.delete(f"/api/dataset/{did}").status_code == 403

    # Unknown dataset returns 404
    assert c_a.get("/api/datasets/does-not-exist-123").status_code == 404

    # Session A can delete its own dataset, and then it's 404
    d = c_a.delete(f"/api/dataset/{did}")
    assert d.status_code == 200
    assert c_a.get(f"/api/datasets/{did}").status_code == 404


def test_access_gate_when_configured(monkeypatch):
    monkeypatch.setenv("APP_ACCESS_KEY", "secret-gate-123")
    c = TestClient(backend_main.app)
    # /api/health remains open
    assert c.get("/api/health").status_code == 200
    # /api/dataset/upload requires X-Access-Code
    r_no = c.post("/api/dataset/upload", files={"file": ("a.csv", _make_csv_bytes(), "text/csv")})
    assert r_no.status_code == 401
    r_ok = c.post(
        "/api/dataset/upload",
        headers={"X-Access-Code": "secret-gate-123"},
        files={"file": ("a.csv", _make_csv_bytes(), "text/csv")},
    )
    assert r_ok.status_code == 200


# --------------------------------------------------------------------------
# Rate limiting, CORS, body size limit, headers, strict CSV
# --------------------------------------------------------------------------
def test_rate_limiting():
    c = TestClient(backend_main.app)
    csv_bytes = _make_csv_bytes()
    for _ in range(10):
        res = c.post("/api/dataset/upload", files={"file": ("a.csv", csv_bytes, "text/csv")})
        assert res.status_code == 200
    res_11 = c.post("/api/dataset/upload", files={"file": ("a.csv", csv_bytes, "text/csv")})
    assert res_11.status_code == 429
    assert "Retry-After" in res_11.headers


def test_cors_and_security_headers():
    c = TestClient(backend_main.app)
    r_allowed = c.get("/api/health", headers={"Origin": "https://smart-dynamic-pricing.onrender.com"})
    assert r_allowed.status_code == 200
    assert r_allowed.headers.get("access-control-allow-origin") == "https://smart-dynamic-pricing.onrender.com"
    assert r_allowed.headers.get("x-content-type-options") == "nosniff"
    assert r_allowed.headers.get("x-frame-options") == "DENY"
    assert "content-security-policy" in r_allowed.headers

    r_blocked = c.get("/api/health", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in r_blocked.headers

    # Health includes required observability fields
    body = r_allowed.json()
    for field in ("status", "version", "uptime_seconds", "datasets_held", "memory_mb"):
        assert field in body


def test_body_size_limit_and_strict_csv():
    c = TestClient(backend_main.app)
    # Content-Length limit enforced before reading
    big_res = c.post(
        "/api/negotiate",
        headers={"Content-Length": str(5 * 1024 * 1024)},
        content=b"{}",
    )
    assert big_res.status_code == 413

    # Binary signature rejected
    bin_res = c.post("/api/dataset/upload", files={"file": ("evil.csv", b"PK\x03\x04binary", "text/csv")})
    assert bin_res.status_code == 400


# --------------------------------------------------------------------------
# Training concurrency lock & large-dataset model skipping
# --------------------------------------------------------------------------
def test_training_lock_returns_503():
    c = TestClient(backend_main.app)
    r = c.post("/api/dataset/upload", files={"file": ("a.csv", _make_csv_bytes(), "text/csv")})
    did = r.json()["dataset_id"]

    assert backend_main._TRAIN_LOCK.acquire(blocking=False)
    try:
        res = c.post("/api/pipeline/train", json={"dataset_id": did, "target": "units_sold"})
        assert res.status_code == 503
    finally:
        backend_main._TRAIN_LOCK.release()


def test_large_dataset_skips_heavy_models():
    import pipeline as pl
    rng = np.random.default_rng(7)
    n = pl.LARGE_DATASET_ROWS + 50
    df = pd.DataFrame({
        "price": rng.uniform(10, 50, n),
        "cost": 5.0,
        "units_sold": rng.uniform(20, 200, n),
    })
    res = pl.run_pipeline(df, "units_sold")
    skipped = {s["name"] for s in res.get("skipped_models", [])}
    assert "Random Forest" in skipped
    assert "Gradient Boosting" in skipped


# --------------------------------------------------------------------------
# Reliability gates: n < 30 refused, n < 60 Low, CV < 5% refused
# --------------------------------------------------------------------------
def test_reliability_sample_size_and_price_cv_gates():
    # n = 25 -> refused
    df_25 = pd.read_csv(io.BytesIO(_make_csv_bytes(n_rows=25)))
    cols = pr.detect_columns(df_25)
    rec_25 = pr.recommend(df_25, cols, df_25.iloc[-1].to_dict())
    assert rec_25["supports_optimization"] is False

    # n = 40 -> Low reliability (never Medium or High)
    df_40 = pd.read_csv(io.BytesIO(_make_csv_bytes(n_rows=40)))
    rec_40 = pr.recommend(df_40, cols, df_40.iloc[-1].to_dict())
    assert rec_40["supports_optimization"] is True
    assert rec_40["reliability"]["level"] == "Low"

    # price CV < 5% -> refused
    df_flat = pd.read_csv(io.BytesIO(_make_csv_bytes(n_rows=80, cv_ok=False)))
    rec_flat = pr.recommend(df_flat, cols, df_flat.iloc[-1].to_dict())
    assert rec_flat["supports_optimization"] is False
    assert "barely changed" in rec_flat["reason"].lower()
