"""main.py — FastAPI backend for the Smart Dynamic Pricing dashboard.

Frontend -> Backend API -> dataset processing -> ML model -> prediction /
optimization -> JSON response -> frontend dashboard.

Deployable on Render (see render.yaml). No API keys or secrets required.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import logging
import os
import secrets
import subprocess
import threading
import time

from fastapi import FastAPI, File, UploadFile, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import dataset as ds
import pipeline as pl
import pricing as pr
import security as sec
from store import DatasetStore, estimate_df_bytes

logger = logging.getLogger("smart_pricing")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

def _json_safe(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        try:
            if v is None or isinstance(v, (str, int, float, bool)):
                out[k] = v
            else:
                out[k] = str(v)
        except Exception:
            out[k] = str(v)
    return out

_STATIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard"))

# in-memory dataset store with TTL + LRU/size eviction
STORE = DatasetStore()
_STOP_CLEANUP = threading.Event()
_TRAIN_LOCK = threading.Lock()
TRAIN_TIMEOUT_SECONDS = 120.0
_START_TIME = time.monotonic()


def _detect_version() -> str:
    commit = os.environ.get("RENDER_GIT_COMMIT", "").strip()
    if commit:
        return commit[:7]
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(__file__),
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return out.decode().strip() or "unknown"
    except Exception:
        return "unknown"


_VERSION = _detect_version()


def _memory_mb() -> float:
    try:
        with open("/proc/self/statm", "r", encoding="utf-8") as fh:
            pages = int(fh.read().split()[1])
        return round(pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 2)
    except Exception:
        pass
    try:
        import resource  # type: ignore[import-not-found]
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(rss / 1024.0, 2)
    except Exception:
        pass
    try:
        import psutil  # type: ignore[import-not-found]
        return round(psutil.Process().memory_info().rss / (1024 * 1024), 2)
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        h = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return round(pmc.WorkingSetSize / (1024 * 1024), 2)
    except Exception:
        pass
    return 0.0


def _cleanup_loop() -> None:
    while not _STOP_CLEANUP.wait(60.0):
        STORE.purge_expired()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _STOP_CLEANUP.clear()
    t = threading.Thread(target=_cleanup_loop, name="store-cleanup", daemon=True)
    t.start()
    try:
        yield
    finally:
        _STOP_CLEANUP.set()


app = FastAPI(
    title="Smart Dynamic Pricing API",
    version="1.0.0",
    description="Dataset profiling with quality scoring, real ML regression pipeline "
                "(Linear / Random Forest / Gradient Boosting / XGBoost) with cross-validation "
                "and rule-constrained dynamic price recommendations.",
    lifespan=_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=sec.allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", sec.SESSION_HEADER, sec.ACCESS_HEADER],
)

_MAX_UPLOAD_BODY = ds.MAX_BYTES + 1024 * 1024  # 10 MB CSV + multipart overhead
_MAX_JSON_BODY = 2 * 1024 * 1024               # 2 MB for JSON API calls

def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, "").strip() or default)
        return v if v > 0 else default
    except ValueError:
        return default


_RATE_RULES = {
    "/api/dataset/upload": ("upload", _env_int("RATE_LIMIT_UPLOAD", 10), 3600),
    "/api/pipeline/train": ("train", _env_int("RATE_LIMIT_TRAIN", 5), 3600),
    "/api/pricing/recommend": ("pricing", _env_int("RATE_LIMIT_PRICING", 120), 60),
    "/api/pricing/portfolio": ("pricing", _env_int("RATE_LIMIT_PRICING", 120), 60),
}


@app.middleware("http")
async def security_and_logging_middleware(request: Request, call_next):
    request_id = secrets.token_hex(6)
    request.state.request_id = request_id
    t0 = time.perf_counter()
    path = request.url.path
    method = request.method

    session_id, is_new_session = sec.get_session_id(request)
    request.state.session_id = session_id

    def _finalize(resp):
        for k, v in sec.SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        resp.headers.setdefault("X-Request-ID", request_id)
        if is_new_session:
            resp.set_cookie(
                key=sec.SESSION_COOKIE,
                value=session_id,
                httponly=True,
                samesite="lax",
                secure=request.url.scheme == "https",
                path="/",
            )
        return resp

    # Enforce body-size limit before reading the body when Content-Length is sent
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            cl_val = int(cl)
        except ValueError:
            cl_val = 0
        limit = _MAX_UPLOAD_BODY if path == "/api/dataset/upload" else _MAX_JSON_BODY
        if cl_val > limit:
            resp = JSONResponse(
                status_code=413,
                content={"detail": f"Request body too large (limit {limit // (1024 * 1024)} MB)."},
            )
            logger.info("request_id=%s route=%s %s status=413 duration_ms=%.1f error_type=PayloadTooLarge",
                        request_id, method, path, (time.perf_counter() - t0) * 1000)
            return _finalize(resp)

    # Optional access gate on /api/* except /api/health
    if path.startswith("/api/") and path != "/api/health" and method != "OPTIONS":
        if not sec.check_access_code(request):
            resp = JSONResponse(
                status_code=401,
                content={"detail": "Access code required.", "access_code_required": True},
            )
            logger.info("request_id=%s route=%s %s status=401 duration_ms=%.1f error_type=Unauthorized",
                        request_id, method, path, (time.perf_counter() - t0) * 1000)
            return _finalize(resp)

    # Rate limiting
    rule = _RATE_RULES.get(path) if method == "POST" else None
    if rule:
        bucket, lim, win = rule
        ip = sec.client_ip(request)
        allowed, retry_after = sec.RATE_LIMITER.check(bucket, ip, lim, win)
        if not allowed:
            resp = JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={"detail": f"Rate limit exceeded. Try again in {retry_after} seconds."},
            )
            logger.info("request_id=%s route=%s %s status=429 duration_ms=%.1f error_type=RateLimited",
                        request_id, method, path, (time.perf_counter() - t0) * 1000)
            return _finalize(resp)

    try:
        response = await call_next(request)
    except Exception as exc:
        error_id = secrets.token_hex(6)
        logger.error("request_id=%s route=%s %s status=500 duration_ms=%.1f error_type=%s error_id=%s",
                     request_id, method, path, (time.perf_counter() - t0) * 1000,
                     type(exc).__name__, error_id)
        return _finalize(JSONResponse(
            status_code=500,
            content={"detail": f"Internal server error (ref: {error_id}).", "error_id": error_id},
        ))

    logger.info("request_id=%s route=%s %s status=%d duration_ms=%.1f",
                request_id, method, path, response.status_code, (time.perf_counter() - t0) * 1000)
    return _finalize(response)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    error_id = secrets.token_hex(6)
    req_id = getattr(request.state, "request_id", "-")
    logger.error("request_id=%s route=%s %s status=500 error_type=%s error_id=%s",
                 req_id, request.method, request.url.path, type(exc).__name__, error_id)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error (ref: {error_id}).", "error_id": error_id},
    )


class TrainRequest(BaseModel):
    dataset_id: str
    target: str
    features: list[str] | None = None


class PricingRequest(BaseModel):
    dataset_id: str
    row: dict = Field(default_factory=dict)
    objective: str = "profit"
    prices_independent: bool | None = None


class TrustRequest(BaseModel):
    prices_independent: bool = False


class RLRequest(BaseModel):
    dataset_id: str
    row: dict = Field(default_factory=dict)


class NegotiateRequest(BaseModel):
    list_price: float
    cost: float = 0.0
    budget: float | None = None
    min_margin_pct: float = 20.0
    max_rounds: int = 5


def _get_df(dataset_id: str, request: Request | None = None):
    rec = STORE.get(dataset_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Dataset not found — upload it again.")
    if request is not None:
        owner = rec.get("session_id")
        sid = getattr(request.state, "session_id", None)
        if owner and sid != owner:
            raise HTTPException(status_code=403, detail="You do not have access to this dataset.")
    return rec["df"], rec


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "smart-pricing-api",
        "version": _VERSION,
        "uptime_seconds": round(time.monotonic() - _START_TIME, 1),
        "datasets_held": len(STORE),
        "memory_mb": _memory_mb(),
        "models_ready": True,
        "pricing_mode": "dataset",
        "ml": {
            "linear": True,
            "xgboost": pl.HAS_XGB,
        },
        "xgboost_available": pl.HAS_XGB,
    }


@app.get("/api/datasets/{dataset_id}")
def get_dataset(dataset_id: str, request: Request):
    df, rec = _get_df(dataset_id, request)
    profile = dict(rec["profile"])
    profile["dataset_id"] = dataset_id
    return profile


@app.post("/api/dataset/upload")
async def upload_dataset(request: Request, file: UploadFile = File(...)):
    filename = ds.sanitize_filename(file.filename or "upload.csv")
    if not filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Only .csv files are accepted — never "
                   "upload executable or spreadsheet binaries.",
        )
    chunks: list[bytes] = []
    total = 0
    chunk_size = 65536
    try:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            if total > ds.MAX_BYTES:
                raise HTTPException(status_code=413, detail="File exceeds the 10 MB limit.")
            chunks.append(chunk)
        data = b"".join(chunks)
    except HTTPException:
        raise
    except Exception as exc:  # pragma: no cover
        raise HTTPException(status_code=400, detail="Could not read the uploaded file.") from exc

    try:
        df = ds.parse_csv(data)
    except ds.DatasetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    profile = ds.profile(df)
    cols = pr.detect_columns(df)
    profile["filename"] = filename
    profile["pricing_columns"] = cols
    dataset_id = STORE.put({
        "df": df,
        "dedup_df": df.drop_duplicates(),
        "profile": profile,
        "cols": cols,
        "filename": filename,
        "prices_independent": False,
        "bytes": estimate_df_bytes(df),
        "session_id": getattr(request.state, "session_id", None),
    })
    profile["dataset_id"] = dataset_id
    profile["prices_independent"] = False
    return profile


@app.post("/api/dataset/{dataset_id}/trust")
def set_dataset_trust(dataset_id: str, req: TrustRequest, request: Request):
    _, rec = _get_df(dataset_id, request)
    rec["prices_independent"] = bool(req.prices_independent)
    return {"dataset_id": dataset_id, "prices_independent": rec["prices_independent"]}


@app.delete("/api/dataset/{dataset_id}")
def delete_dataset(dataset_id: str, request: Request):
    rec = STORE.get(dataset_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    owner = rec.get("session_id")
    sid = getattr(request.state, "session_id", None)
    if owner and sid != owner:
        raise HTTPException(status_code=403, detail="You do not have access to this dataset.")
    STORE.delete(dataset_id)
    return {"status": "deleted", "dataset_id": dataset_id}


@app.post("/api/pipeline/train")
async def train(req: TrainRequest, request: Request):
    df, rec = _get_df(req.dataset_id, request)
    if not _TRAIN_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=503,
            detail="Training is busy, try again in a minute.",
        )
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(pl.run_pipeline, df, req.target, req.features),
            timeout=TRAIN_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail="Model training timed out after 120 seconds. Try a smaller dataset.",
        ) from exc
    except pl.PipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # pragma: no cover
        raise HTTPException(
            status_code=500,
            detail="Model training failed.",
        ) from exc
    finally:
        _TRAIN_LOCK.release()
    result["dataset"]["filename"] = rec["filename"]
    result["dataset"]["pricing_columns"] = pr.detect_columns(df)
    return result


@app.post("/api/pricing/recommend")
def recommend(req: PricingRequest, request: Request):
    df, rec = _get_df(req.dataset_id, request)
    cols = rec.get("cols") or pr.detect_columns(df)
    target_df = rec.get("dedup_df") if rec.get("dedup_df") is not None else df
    indep = rec.get("prices_independent", False) if req.prices_independent is None else bool(req.prices_independent)
    try:
        result = pr.recommend(target_df, cols, req.row, objective=req.objective,
                              prices_independent=indep)
    except pr.PricingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["currency"] = "USD"  # display currency is handled by the frontend
    return result


@app.post("/api/rl-price")
def rl_price(req: RLRequest, request: Request):
    """Tabular Q-learning trained on the demand curve fitted from the dataset."""
    df, _ = _get_df(req.dataset_id, request)
    cols = pr.detect_columns(df)
    row = req.row or {}
    if not row:
        raise HTTPException(status_code=400, detail="A product row is required.")
    price = pr._n(row.get(cols["price"]), None) if cols["price"] else None
    if not price or price <= 0:
        raise HTTPException(status_code=400, detail="The row has no usable price.")
    cost = pr._n(row.get(cols["cost"]), 0.0) if cols["cost"] else 0.0
    inventory = pr._n(row.get(cols["inventory"]), None) if cols["inventory"] else None
    if not inventory or inventory <= 0:
        inventory = max(10.0, price * 10)
    competitor = pr._n(row.get(cols["competitor"]), None) if cols["competitor"] else None
    model = pr._fit_with_fallback(df, cols, row)
    if model.kind == "unsupported":
        raise HTTPException(
            status_code=400,
            detail="No usable demand curve in this dataset — the RL agent needs one.",
        )
    result = pr.q_learn(model, price, cost or 0.0, inventory, competitor)
    result["demand_model"] = {
        "kind": model.kind,
        "elasticity": round(model.elasticity, 3),
        "r2": round(model.r2, 3),
        "n_obs": model.n_obs,
    }
    return result


@app.post("/api/negotiate")
def negotiate(req: NegotiateRequest):
    """Multi-round negotiation simulation with a hard minimum margin."""
    try:
        return pr.negotiate(
            list_price=req.list_price,
            cost=req.cost,
            budget=req.budget,
            min_margin_pct=req.min_margin_pct,
            max_rounds=req.max_rounds,
        )
    except pr.PricingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class PortfolioRequest(BaseModel):
    dataset_id: str
    objective: str = "profit"
    top: int = 10
    prices_independent: bool | None = None


@app.post("/api/pricing/portfolio")
def portfolio(req: PortfolioRequest, request: Request):
    df, rec = _get_df(req.dataset_id, request)
    cols = rec.get("cols") or pr.detect_columns(df)
    target_df = rec.get("dedup_df") if rec.get("dedup_df") is not None else df
    indep = rec.get("prices_independent", False) if req.prices_independent is None else bool(req.prices_independent)
    result = pr.portfolio(target_df, cols, objective=req.objective, top=req.top,
                          prices_independent=indep)
    result["currency"] = "USD"
    result["objective"] = req.objective
    result["prices_independent"] = indep
    return result


@app.get("/api/dataset/sample")
def dataset_sample(dataset_id: str, request: Request, n: int = 500):
    """Raw rows for dashboard charts (price/demand scatter, history trends)."""
    df, _ = _get_df(dataset_id, request)
    n = max(20, min(int(n), 2000))
    cols = pr.detect_columns(df)
    keep = set()
    for role in ("price", "cost", "units", "competitor", "inventory", "discount", "group"):
        if cols.get(role):
            keep.add(cols[role])
    # date columns for time trends
    for c in df.columns:
        if "date" in str(c).lower() and c not in keep:
            keep.add(c)
            break
    keep_list = [c for c in df.columns if c in keep]
    sample = df.tail(n).copy()
    sample = sample[keep_list] if keep_list else sample
    sample = sample.replace({float("nan"): None, float("inf"): None})
    rows_json = [_json_safe(r) for r in sample.to_dict(orient="records")]
    return {"columns": list(sample.columns), "rows": rows_json,
            "pricing_columns": cols}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)


# Serve the dashboard from the same origin as the API (no CORS / secrets
# involved). Registered after all API routes so /api/* always wins.
if os.path.isdir(_STATIC_DIR):
    app.mount("/", StaticFiles(directory=_STATIC_DIR, html=True), name="dashboard")