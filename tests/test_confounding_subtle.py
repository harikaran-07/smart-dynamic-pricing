"""Subtle confounding regression test (Problem 1).

Generator:
  shock ~ lognormal(0, 0.15)
  price = base * (1 + 0.35 * (shock - 1)) * U(0.97, 1.03)
  365 days, 5 products, true elasticity uniform in [-4, -0.5]

With prices_independent unset (False):
  - no product may be rated High
  - every recommendation changes price by at most 10%
  - the "assumes prices were not changed in reaction to demand" message is present
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

import pricing as pr  # noqa: E402


def _generate_subtle_confounded(seed: int, n_days: int = 365):
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2025-01-01", periods=n_days, freq="D")
    rows = []
    truth = {}
    for i in range(5):
        pid = f"SUB_{i+1}"
        e = float(rng.uniform(-4.0, -0.5))
        base_price = float(rng.uniform(20.0, 80.0))
        cost = round(base_price * 0.45, 2)
        base_demand = 100.0
        shock = np.exp(rng.normal(0.0, 0.15, n_days))
        price = base_price * (1.0 + 0.35 * (shock - 1.0)) * rng.uniform(0.97, 1.03, n_days)
        units = np.maximum(1.0, base_demand * ((price / base_price) ** e) * shock)
        truth[pid] = {"elasticity": e, "cost": cost, "base_price": base_price, "base_demand": base_demand}
        for k in range(n_days):
            rows.append({
                "product_id": pid,
                "date": dates[k].strftime("%Y-%m-%d"),
                "price": round(float(price[k]), 2),
                "cost": cost,
                "units_sold": round(float(units[k]), 2),
            })
    return pd.DataFrame(rows), truth


@pytest.mark.parametrize("seed", [3, 4, 5])
def test_subtle_confounding_capped_and_warned(seed: int):
    df, truth = _generate_subtle_confounded(seed)
    cols = pr.detect_columns(df)
    labels = []
    for pid in truth:
        sub = df[df["product_id"] == pid]
        row = pr._recent_row(sub, cols)
        rec = pr.recommend(df, cols, row, objective="profit", prices_independent=False)
        if not rec["supports_optimization"]:
            labels.append((pid, "Refused"))
            continue
        level = rec["reliability"]["level"]
        labels.append((pid, level))
        assert level != "High", (seed, pid, rec["reliability"])
        assert abs(rec["optimal"]["change_pct"]) <= 10.0 + 1e-6, (seed, pid, rec["optimal"])
        assert any(
            "assumes prices were not changed in reaction to demand" in w
            for w in rec["warnings"]
        ), rec["warnings"]
    print(f"\nSeed {seed} labels: {labels}")
