"""Monte Carlo accuracy & confounding regression harness.

Generates 5 products x 3 noise levels (log-normal sigma 0.05, 0.15, 0.35)
x 2 sizes (60 and 365 days), with true elasticity uniform in [-4, -0.5],
promos on 25% of days, and log-normal noise.

Thresholds on clean 365-day data:
  - mean profit captured >= 99%
  - median price error <= 2%
  - 95% CI covers the truth 90-100%

Confounded set (price = base * (1 + 0.35 * (demand_shock - 1))):
  - no product may be rated High
  - every product is either refused or rated Low with the confounding warning
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

import pricing as pr  # noqa: E402


def _true_optimal_price(elasticity: float, cost: float, cur_price: float) -> float:
    lo = max(cost, 0.6 * cur_price)
    hi = 1.2 * cur_price
    if elasticity < -1.0:
        unconstrained = cost * elasticity / (1.0 + elasticity)
        return float(min(max(unconstrained, lo), hi))
    return float(hi)


def _true_profit(price: float, cost: float, base_demand: float, base_price: float, elasticity: float) -> float:
    d = base_demand * ((price / base_price) ** elasticity)
    return float((price - cost) * d)


def _generate_clean(seed: int, n_days: int, sigma: float):
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2025-01-01", periods=n_days, freq="D")
    doy = dates.dayofyear.to_numpy()
    dow = dates.dayofweek.to_numpy()
    season = 1.0 + 0.15 * np.sin(2.0 * np.pi * doy / 365.25) + 0.06 * np.isin(dow, [5, 6])

    rows = []
    truth = {}
    for i in range(5):
        pid = f"MC_{i+1}"
        e = float(rng.uniform(-4.0, -0.5))
        base_price = float(rng.uniform(20.0, 80.0))
        cost = round(base_price * float(rng.uniform(0.35, 0.55)), 2)
        base_demand = float(rng.uniform(40.0, 150.0))

        promo = rng.random(n_days) < 0.25
        disc = np.where(promo, rng.uniform(0.10, 0.25, n_days), 0.0)
        price = base_price * (1.0 - disc) * rng.uniform(0.95, 1.05, n_days)
        noise = np.exp(rng.normal(0.0, sigma, n_days))
        units = np.maximum(1.0, base_demand * season * ((price / base_price) ** e) * noise)

        truth[pid] = {
            "elasticity": e,
            "cost": cost,
            "base_price": base_price,
            "base_demand": base_demand,
        }
        for k in range(n_days):
            rows.append({
                "product_id": pid,
                "date": dates[k].strftime("%Y-%m-%d"),
                "price": round(float(price[k]), 2),
                "cost": cost,
                "units_sold": round(float(units[k]), 2),
            })
    return pd.DataFrame(rows), truth


def _run_clean_eval(n_days: int, sigma: float, seed_base: int = 100, prices_independent: bool = True):
    profit_captured = []
    price_errors = []
    ci_covered = []
    levels = []

    for rep in range(4):  # 4 x 5 = 20 products per (n_days, sigma) cell
        df, truth = _generate_clean(seed_base + rep, n_days, sigma)
        cols = pr.detect_columns(df)
        for pid, tr in truth.items():
            sub = df[df["product_id"] == pid]
            row = pr._recent_row(sub, cols)
            rec = pr.recommend(df, cols, row, objective="profit",
                               prices_independent=prices_independent)
            if not rec.get("supports_optimization"):
                continue
            levels.append(rec["reliability"]["level"])
            cur_p = rec["current"]["price"]
            rec_p = rec["optimal"]["price"]
            opt_p = _true_optimal_price(tr["elasticity"], tr["cost"], cur_p)

            p_rec = _true_profit(rec_p, tr["cost"], tr["base_demand"], tr["base_price"], tr["elasticity"])
            p_opt = _true_profit(opt_p, tr["cost"], tr["base_demand"], tr["base_price"], tr["elasticity"])
            if p_opt > 0:
                profit_captured.append(p_rec / p_opt)
            price_errors.append(abs(rec_p - opt_p) / opt_p)

            ci = rec["demand_model"].get("elasticity_ci95")
            if ci is not None:
                ci_covered.append(ci[0] <= tr["elasticity"] <= ci[1])

    return {
        "mean_profit_captured": float(np.mean(profit_captured)) if profit_captured else 0.0,
        "median_price_error": float(np.median(price_errors)) if price_errors else 1.0,
        "ci_coverage": float(np.mean(ci_covered)) if ci_covered else 0.0,
        "high_count": sum(1 for lv in levels if lv == "High"),
        "n": len(profit_captured),
    }


def test_montecarlo_clean_365_thresholds():
    # Evaluate all 6 grid cells (sigma x size) with prices_independent=True
    summary = {}
    for n_days in (60, 365):
        for sigma in (0.05, 0.15, 0.35):
            summary[(n_days, sigma)] = _run_clean_eval(n_days, sigma, seed_base=100 + n_days, prices_independent=True)

    clean = summary[(365, 0.05)]
    print(f"\nClean 365d (sigma=0.05, trusted): {clean}")
    assert clean["mean_profit_captured"] >= 0.99, clean
    assert clean["median_price_error"] <= 0.02, clean
    assert 0.90 <= clean["ci_coverage"] <= 1.00, clean
    assert clean["high_count"] > 0, clean

    # Without checkbox (prices_independent=False), capped at Medium (0 High)
    untrusted = _run_clean_eval(365, 0.05, seed_base=100 + 365, prices_independent=False)
    assert untrusted["high_count"] == 0, untrusted


def test_montecarlo_confounded_never_high():
    rng = np.random.default_rng(77)
    n_days = 365
    dates = pd.date_range("2025-01-01", periods=n_days, freq="D")
    doy = dates.dayofyear.to_numpy()
    # Seasonal demand surge where prices are raised during high-demand periods
    demand_shock = 1.0 + 0.30 * np.sin(2.0 * np.pi * doy / 365.25)

    for i, e in enumerate([-0.8, -1.5, -2.2, -3.0, -3.5]):
        base_price = 50.0
        cost = 20.0
        promo = rng.random(n_days) < 0.25
        disc = np.where(promo, rng.uniform(0.10, 0.25, n_days), 0.0)
        price = base_price * (1.0 - disc) * (1.0 + 0.35 * (demand_shock - 1.0))
        noise = np.exp(rng.normal(0.0, 0.08, n_days))
        units = np.maximum(1.0, 100.0 * ((price / base_price) ** e) * (demand_shock ** 2.5) * noise)

        df = pd.DataFrame({
            "product_id": f"CONF_{i}",
            "date": dates.strftime("%Y-%m-%d"),
            "price": np.round(price, 2),
            "cost": cost,
            "units_sold": np.round(units, 2),
        })
        cols = pr.detect_columns(df)
        rec = pr.recommend(df, cols, df.iloc[-1].to_dict(), objective="profit")
        assert rec.get("reliability", {}).get("level") != "High"
        if rec["supports_optimization"]:
            assert rec["reliability"]["level"] == "Low", (e, rec["reliability"])
            assert any("raised when demand was already high" in w for w in rec["warnings"]), rec["warnings"]
