# Smart Dynamic Pricing

A dataset-driven pricing dashboard. Upload a sales history and the FastAPI backend fits a
demand curve per product, recommends a price, and shows the evidence behind it: elasticity
with a confidence interval, R², reliability, applied business rules and a sensitivity table.

The browser only parses and previews data. **Every price, metric and simulation is computed
by the backend** — there is no in-browser pricing model and no fabricated output.

## What it does

- **Upload & Analytics** — CSV upload, column mapping, data-quality score, backend model
  comparison (Linear / Random Forest / Gradient Boosting / XGBoost), feature importances,
  actual-vs-predicted and descriptive analytics (revenue, profit, seasonality, inventory).
- **Predict** — 5-step flow (Upload → Profile → Train → Price → Results). The
  recommendations table, chart, CSV export and product detail all come from the backend;
  the detail panel shows the candidate curve, binding rules and a ±10% sensitivity table.
- **Price Recommendations** — every product ranked by the size of the recommended change,
  with the current price taken as the median of the last 14 days.
- **Decision tools** — a real tabular Q-learning agent and a multi-round negotiation
  simulation, both run on the backend against the fitted demand curve. Both are labelled
  as simulations.

## Tech stack

Python 3.12 · pandas · NumPy · scikit-learn · XGBoost · FastAPI · uvicorn · plain-JS dashboard
(no build step) · Fraunces + Inter from Google Fonts.

## Project layout

```
backend/
  main.py             # FastAPI app, routes, static dashboard mount
  dataset.py          # CSV parsing, profiling, quality score
  pipeline.py         # model comparison, date features, random + time split
  pricing.py          # log-log demand model, optimiser, portfolio, Q-learning, negotiation
dashboard/
  index.html          # shell, design tokens, navigation, decision tools
  engine.js           # parsing, column mapping, cleaning, descriptive analytics
  analytics.js        # Upload & Analytics tabs
  predict.js          # dataset-only Predict + Portfolio pages
  upload.js           # upload flow, toasts, cross-module refresh
  ml.js               # backend pipeline panels
  charts.js           # canvas charts, colours from CSS variables
scripts/
  make_test_data.py   # regenerates test_pricing_data.csv
  test_engine.js      # engine + analytics harness
  test_dashboard_boot.js  # DOM-shim boot test with a mocked backend
  test_live_pages.js  # live asset/boot smoke test
  check_live_site.py  # tolerance-based acceptance check against a running service
  screenshots.py      # Playwright captures at 1280px and 390px
tests/
  test_backend_pricing.py  # pytest suite for the pricing/pipeline backend
test_pricing_data.csv      # 1,835-row fixture, 5 products, 10 duplicates
screenshots/               # captured pages
src/                       # legacy experiment package (not used by the deployed app)
```

## Run locally

```bash
pip install -r backend/requirements.txt
cd backend
python -m uvicorn main:app --reload
# dashboard + API on http://127.0.0.1:8000
```

The dashboard starts empty and pings `/api/health` on load; the action buttons stay disabled
until the API answers (Render free instances take 35–60 s to wake).

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | readiness probe used by the dashboard gate |
| POST | `/api/dataset/upload` | parse a CSV, score quality, suggest the target |
| DELETE | `/api/dataset/{id}` | delete your dataset from server memory |
| POST | `/api/pipeline/train` | train/compare models, random and time-split R² |
| POST | `/api/pricing/recommend` | demand model, optimal price, rules, sensitivity |
| POST | `/api/pricing/portfolio` | per-product recommendations |
| POST | `/api/rl-price` | tabular Q-learning price (simulation) |
| POST | `/api/negotiate` | multi-round negotiation with a margin floor (simulation) |
| GET | `/api/dataset/sample` | raw rows for the observed-data charts |

Example:

```bash
curl -X POST http://127.0.0.1:8000/api/pricing/recommend \
  -H "Content-Type: application/json" \
  -d '{"dataset_id":"...","objective":"profit",
       "row":{"product_id":"P002","price":35,"cost":15,"competitor_price":36,
              "discount_pct":5,"inventory":120,"units_sold":40,"date":"2025-12-01"}}'
```

The response contains `demand_model` (elasticity, standard error, 95% CI, p-value, R², n),
`current`, `optimal`, `rules` (only rules that actually bound), `reliability`
(High/Medium/Low with the reason) and `sensitivity` for −10…+10% price moves.

### Pricing rules

- Objective defaults to **profit** when a cost column exists; revenue is available and
  reports the profit change, warning when profit falls.
- Prices never exceed +20% of the current price and never fall below cost.
- Reliability is split into **Precision** (data/fit: refuses `n < 30` or price CV `< 5%`,
  rates `Low` when `R² < 0.10`, `n < 60`, 95% CI half-width `> 0.6`, or confounding is detected;
  `High` precision requires `R² ≥ 0.30`, `n ≥ 150`, CI half-width `≤ 0.35`, and elasticity ∈ `[−3, −0.3]`)
  and **Trust** (`Verified` only if an `experiment`/`ab_group` column varies within the product
  or the user confirms price changes were set on a schedule/test rather than in reaction to demand).
  Without Trust, overall reliability is capped at **Medium** and price moves are capped at **±10%**.
- Pooled fallback (`similar products` / `all products`) is used **only** when a product has
  `< 30` rows (never when a product's own fit is refused for positive elasticity or low variation),
  is capped at **Low** reliability and **±10%** moves, and is excluded from headline portfolio totals.
- Duplicates are dropped before fitting; a date column becomes month, day-of-week,
  is-weekend and sin/cos day-of-year features, and a chronological split is reported
  alongside the random split.

## Privacy, Retention & Limits

- **Session isolation**: each browser receives an opaque `HttpOnly`, `SameSite=Lax` session cookie;
  datasets can only be read, trained on, or deleted by the session that uploaded them.
- **Retention**: uploaded datasets are stored in server memory only, expire after **2 hours** of
  inactivity (`DATASET_TTL_SECONDS`), and are capped at **20 datasets** / **150 MB** with
  oldest-first eviction.
- **Auto-restore**: the browser caches your uploaded CSV in IndexedDB and silently re-uploads it
  if the free server restarts (`404` -> `"Restoring your data..."`). Click **Delete my data** in
  the header at any time to wipe both server and browser copies.
- **Rate limits & size caps**: 10 MB CSV max (enforced before reading the full body),
  10 uploads/hr/IP, 5 training runs/hr/IP, 120 recommend/portfolio calls/min/IP, 1 concurrent
  training job (120 s timeout). Exported CSVs escape leading `=`, `+`, `-`, `@` to prevent
  spreadsheet formula injection.
- **Logging**: only request ID, route, status, duration, and error type are logged — never file
  contents or row values.

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATASET_TTL_SECONDS` | `7200` | Inactivity TTL (seconds) before dataset eviction |
| `MAX_DATASETS` | `20` | Maximum datasets held in server memory |
| `MAX_STORE_BYTES` | `157286400` | Maximum total DataFrame memory (150 MB) |
| `APP_ACCESS_KEY` | *(unset)* | Optional access code required for `/api/*` (except `/api/health`) |
| `ALLOWED_ORIGINS` | `https://smart-dynamic-pricing.onrender.com` | Comma-separated CORS origins |
| `RATE_LIMIT_UPLOAD` | `10` | Uploads allowed per hour per IP |
| `RATE_LIMIT_TRAIN` | `5` | Training jobs allowed per hour per IP |
| `RATE_LIMIT_PRICING` | `120` | Recommend/portfolio requests allowed per minute per IP |

## Tests

```bash
python -m pytest tests/test_backend_pricing.py tests/test_security_and_store.py tests/test_accuracy_montecarlo.py -q
node scripts/test_engine.js
node scripts/test_dashboard_boot.js
node scripts/test_auto_restore.js
python scripts/test_e2e_playwright.py
python scripts/load_test.py --users 20 --duration 120
python scripts/check_live_site.py --base http://127.0.0.1:8000
```

`scripts/check_live_site.py` is tolerance-based: it regenerates the fixture expectations
(elasticity ±0.3, profit price within ±5% of the theoretical optimum, P001 not High,
competitor/discount sensitivity, 14-day median, negotiation floor) and can be pointed at a
deployed service, e.g. `--base https://smart-dynamic-pricing.onrender.com`.

## Deploy

`render.yaml` at the repo root describes the Render web service (`rootDir: .`, build
`pip install -r backend/requirements.txt`, start `cd backend && uvicorn main:app --host 0.0.0.0 --port $PORT`,
health check `/api/health`). `.github/workflows/keep-warm.yml` pings `/api/health` every 10 minutes
to reduce free-tier spin-downs.

**Upgrade path:** the free tier uses in-memory storage paired with browser IndexedDB auto-restore.
For durable multi-worker server-side persistence, attach a **Render paid persistent disk** or
**managed PostgreSQL** instance.
