"""Tests for Problem 2 (honest pooled fallback) and Trust (experiment column)."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

import pricing as pr  # noqa: E402


def _make_product_df(pid: str, n_rows: int, elasticity: float, seed: int = 1,
                     with_experiment: bool = False) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2025-01-01", periods=n_rows, freq="D")
    base_price = 40.0
    prices = base_price * rng.uniform(0.80, 1.20, n_rows)
    units = np.maximum(1.0, 100.0 * ((prices / base_price) ** elasticity) * np.exp(rng.normal(0, 0.05, n_rows)))
    data = {
        "product_id": pid,
        "date": dates.strftime("%Y-%m-%d"),
        "price": np.round(prices, 2),
        "cost": 15.0,
        "units_sold": np.round(units, 2),
    }
    if with_experiment:
        data["ab_group"] = np.where(np.arange(n_rows) % 2 == 0, "control", "test")
    return pd.DataFrame(data)


def test_pooled_only_when_too_few_rows_and_positive_is_refused():
    # P_GOOD has 180 rows (elasticity -1.8), P_SMALL has 20 rows (< 30), P_POS has 80 rows (positive +0.8)
    df = pd.concat([
        _make_product_df("P_GOOD", 180, -1.8, seed=10),
        _make_product_df("P_SMALL", 20, -1.5, seed=11),
        _make_product_df("P_POS", 80, +0.8, seed=12),
    ], ignore_index=True)
    cols = pr.detect_columns(df)

    # Small product (< 30 rows) falls back to pooled, but is Low, +/-10% capped, and estimate_source != "this product"
    rec_small = pr.recommend(df, cols, df[df["product_id"] == "P_SMALL"].iloc[-1].to_dict(),
                             objective="profit", prices_independent=True)
    assert rec_small["supports_optimization"] is True
    assert rec_small["estimate_source"] != "this product"
    assert rec_small["reliability"]["level"] == "Low"
    assert abs(rec_small["optimal"]["change_pct"]) <= 10.0 + 1e-6

    # Positive elasticity product (>= 30 rows) is REFUSED, never pooled
    rec_pos = pr.recommend(df, cols, df[df["product_id"] == "P_POS"].iloc[-1].to_dict(),
                           objective="profit", prices_independent=True)
    assert rec_pos["supports_optimization"] is False


def test_experiment_column_enables_high_without_checkbox():
    df = _make_product_df("P_EXP", 200, -1.8, seed=21, with_experiment=True)
    cols = pr.detect_columns(df)
    assert cols["experiment"] == "ab_group"

    rec = pr.recommend(df, cols, df.iloc[-1].to_dict(), objective="profit", prices_independent=False)
    assert rec["supports_optimization"] is True
    assert rec["reliability"]["precision"] == "High"
    assert rec["reliability"]["trust"] == "Verified"
    assert rec["reliability"]["level"] == "High"
