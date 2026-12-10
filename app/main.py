"""Sterling Trade Bot — FastAPI app.

Samuel's personal insider-trading terminal over SEC EDGAR Form 4 filings.

- Live views (six crawlers, company search, filing detail) are served from
  EDGAR in near-real time, exactly as before.
- The platform layer (company pages, insider profiles, screening,
  watchlist, alerts) is served from the persistent store, which the
  ingestion engine keeps filled (backfill once, then catch-up on wake).
- A single-user login gate exists (see app/auth.py) but is DISABLED —
  AUTH_ENABLED is False since 2026-12-09 on Samuel's instruction, so the
  terminal is publicly accessible. Flip that flag to restore the gate.
"""
from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from . import ai, auth
from .db import Store
from .edgar import EdgarClient, build_crawlers, flatten, summarize
from .ingest import Ingestor, ingest_company_live

SITE_DIR = Path(__file__).resolve().parent.parent / "site"
CATCHUP_INTERVAL_MIN = int(os.environ.get("CATCHUP_INTERVAL_MIN", "15"))

app = FastAPI(title="Sterling Trade Bot", version="2.0.0")
edgar = EdgarClient()
store = Store()
ingestor = Ingestor(store)


# --------------------------------------------------------------------------
# Access gate. DISABLED (auth.AUTH_ENABLED is False): the middleware below
# passes every request through. When the gate is restored, the public
# landing page (/), health checks and the login flow stay public;
# everything else — all data endpoints AND the terminal app at /app.html —
# requires the session cookie. The landing page carries no live data: its
# tape is static illustrative content baked into the HTML.
# --------------------------------------------------------------------------
_GATE_EXEMPT = {"/", "/index.html", "/api/health", "/api/login", "/login", "/login.html"}


class GateMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not auth.GATE_ON:
            return await call_next(request)
        path = request.url.path
        if path in _GATE_EXEMPT:
            return await call_next(request)
        if auth.verify_token(request.cookies.get(auth.COOKIE_NAME)):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse(
                {"detail": "login required", "login": "/login.html"},
                status_code=401,
            )
        return RedirectResponse("/login.html", status_code=302)


app.add_middleware(GateMiddleware)


# --------------------------------------------------------------------------
# Lifecycle: ingestion on startup + periodic catch-up while awake
# --------------------------------------------------------------------------
def _ingest_thread(reason: str):
    threading.Thread(
        target=ingestor.run_cycle, args=(reason,), daemon=True
    ).start()


async def _catchup_loop():
    while True:
        await asyncio.sleep(CATCHUP_INTERVAL_MIN * 60)
        _ingest_thread("scheduled")


@app.on_event("startup")
async def _startup():
    _ingest_thread("startup")
    asyncio.create_task(_catchup_loop())


@app.on_event("shutdown")
async def _shutdown():
    await edgar.close()


# --------------------------------------------------------------------------
# Auth endpoints
# --------------------------------------------------------------------------
class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login")
async def login(body: LoginBody):
    if not auth.GATE_ON:
        return {"ok": True, "gate_enabled": False}
    if not auth.check_credentials(body.username, body.password):
        await asyncio.sleep(0.6)  # blunt brute force; this is a single-user gate
        raise HTTPException(status_code=401, detail="invalid credentials")
    resp = JSONResponse({"ok": True, "gate_enabled": True})
    resp.set_cookie(value=auth.make_token(), **auth.cookie_kwargs())
    return resp


@app.post("/api/logout")
async def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


@app.get("/api/me")
async def me(request: Request):
    authed = (not auth.GATE_ON) or auth.verify_token(
        request.cookies.get(auth.COOKIE_NAME)
    )
    return {
        "gate_enabled": auth.GATE_ON,
        "authenticated": authed,
        "username": auth.USERNAME if authed and auth.GATE_ON else None,
        "ai_configured": ai.provider() is not None,
    }


@app.get("/login")
@app.get("/login.html")
async def login_page():
    # The sign-in page was removed 2026-12-09 (gate disabled — see
    # app/auth.py). Any stale link or bookmark lands in the terminal.
    return RedirectResponse("/app.html", status_code=302)


# --------------------------------------------------------------------------
# Live EDGAR views (unchanged behaviour)
# --------------------------------------------------------------------------
@app.get("/api/health")
async def health():
    return {"status": "ok", "source": "SEC EDGAR", "product": "Sterling Trade Bot"}


@app.get("/api/latest")
async def latest(
    days: int = Query(2, ge=1, le=5),
    max_filings: int = Query(36, ge=5, le=60),
):
    filings = await edgar.latest_form4(days=days, max_filings=max_filings)
    rows = flatten(filings)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "view": "latest",
        "transactions": rows,
        "summary": summarize(rows),
    }


@app.get("/api/crawlers")
async def crawlers(
    days: int = Query(2, ge=1, le=5),
    max_filings: int = Query(120, ge=20, le=200),
):
    """All six live crawlers, computed server-side from one deep EDGAR pull:
    latest, buys (P), sells (S), whales (value >= $1M), c-suite officers,
    and most-active issuers. Slices share the /api/latest cache TTLs."""
    rows, fetched_at = await edgar.crawlers_dataset(
        days=days, max_filings=max_filings
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset_fetched_at": fetched_at,
        "view": "crawlers",
        "source_rows": len(rows),
        "crawlers": build_crawlers(rows),
    }


@app.get("/api/companies")
async def companies(q: str = Query(..., min_length=1)):
    matches = await edgar.search_companies(q)
    return {"query": q, "companies": matches}


@app.get("/api/company/{ticker}")
async def company(
    ticker: str,
    max_filings: int = Query(15, ge=1, le=30),
):
    tickers = await edgar.tickers()
    info = tickers.get(ticker.upper())
    if info is None:
        raise HTTPException(status_code=404, detail="Ticker not found in EDGAR company list")
    filings = await edgar.company_form4(info["cik"], max_filings=max_filings)
    rows = flatten(filings)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "view": "company",
        "company": info,
        "transactions": rows,
        "summary": summarize(rows),
    }


@app.get("/api/filing/{accession}")
async def filing(accession: str):
    parsed = await edgar.fetch_filing(accession, None)
    if parsed is None:
        raise HTTPException(status_code=404, detail="Filing not found or not a parseable ownership filing")
    if parsed.get("filed_date") is None:
        parsed = {**parsed, "filed_date": None}
    # Amendment chain, when the store knows this filing: what it amends,
    # or the amendment that superseded it.
    chain = await asyncio.to_thread(store.filing_chain, accession)
    if chain is not None:
        parsed = {**parsed, "chain": chain}
    return parsed


class AskBody(BaseModel):
    question: str


@app.post("/api/filing/{accession}/ask")
async def ask_filing(accession: str, body: AskBody):
    """Ask this filing — AI Q&A grounded in the filing's parsed content.
    Honest states only: no provider key -> configured:false, never a
    locally fabricated answer."""
    if ai.provider() is None:
        return {"configured": False, "accession": accession}
    parsed = await edgar.fetch_filing(accession, None)
    if parsed is None:
        raise HTTPException(status_code=404, detail="Filing not found or not a parseable Form 4")
    try:
        result = await ai.ask(parsed, body.question.strip())
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI provider error: {exc}")
    return {"accession": accession, **result}


# --------------------------------------------------------------------------
# Platform layer — served from the persistent store
# --------------------------------------------------------------------------
@app.get("/api/stats")
def stats():
    return store.stats()


@app.get("/api/db/company/{ticker}")
async def db_company(ticker: str, limit: int = Query(100, ge=1, le=500)):
    profile = await asyncio.to_thread(store.company_profile, ticker.upper(), limit)
    if profile is None or (profile["meta"] or {}).get("txns", 0) == 0:
        # Not in the store yet — pull this issuer from EDGAR now, then re-read.
        found = await ingest_company_live(edgar, store, ticker)
        if not found:
            raise HTTPException(status_code=404, detail="Ticker not found in EDGAR company list")
        profile = await asyncio.to_thread(store.company_profile, ticker.upper(), limit)
        if profile is None:
            raise HTTPException(status_code=404, detail="No stored data for this issuer yet")
    profile["summary"] = summarize(profile["transactions"])
    # Ownership spider: current insider holdings at this issuer, from the
    # latest effective shares-owned statements.
    profile["holdings"] = await asyncio.to_thread(
        store.ownership_current, None, profile["issuer"]["cik"]
    )
    profile["generated_at"] = datetime.now(timezone.utc).isoformat()
    return profile


@app.get("/api/db/insider/{key}")
def db_insider(key: str, limit: int = Query(100, ge=1, le=500),
               offset: int = Query(0, ge=0)):
    profile = store.insider_profile(key, limit=limit, offset=offset)
    if profile is None:
        raise HTTPException(status_code=404, detail="Insider not found in stored data")
    profile["summary"] = summarize(profile["transactions"])
    if offset == 0:
        # Ownership + pattern spiders (first page only — they summarise
        # the insider's whole stored history, not this page of it).
        from .intelligence import insider_patterns

        iid = profile["insider"]["id"]
        profile["holdings"] = store.ownership_current(insider_id=iid)
        profile["holdings_history"] = store.ownership_history(
            insider_id=iid, limit=40
        )
        profile["patterns"] = insider_patterns(store, iid)
    return profile


@app.get("/api/clusters")
def clusters(limit: int = Query(100, ge=1, le=500)):
    """Detected insider clusters: 3+ distinct insiders buying the same
    company on the open market inside a rolling 14-day window."""
    from .intelligence import CLUSTER_MIN_INSIDERS, CLUSTER_WINDOW_DAYS

    rows = store.clusters_list(limit=limit)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "detected_at": store.get_state("clusters_detected_at"),
        "rule": {
            "min_insiders": CLUSTER_MIN_INSIDERS,
            "window_days": CLUSTER_WINDOW_DAYS,
            "code": "P",
        },
        "count": len(rows),
        "clusters": rows,
    }


@app.get("/api/db/insiders")
def db_insiders(q: str = Query(..., min_length=2)):
    return {"query": q, "insiders": store.search_insiders(q)}


@app.get("/api/screen")
def screen(
    codes: str | None = Query(None, description="comma list, e.g. P,S"),
    min_value: float | None = Query(None, ge=0),
    csuite_only: bool = Query(False),
    officers_only: bool = Query(False),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    q: str | None = Query(None),
    sector: str | None = Query(None),
    limit: int = Query(300, ge=1, le=1000),
):
    code_list = [c.strip().upper() for c in codes.split(",") if c.strip()] if codes else None
    rows = store.screen(
        codes=code_list, min_value=min_value, csuite_only=csuite_only,
        officers_only=officers_only, date_from=date_from, date_to=date_to,
        q=q, sector=sector, limit=limit,
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "view": "screen",
        "transactions": rows,
        "summary": summarize(rows),
    }


class WatchBody(BaseModel):
    kind: str  # "issuer" | "insider"
    ref: str
    label: str | None = None


@app.get("/api/watchlist")
def watchlist():
    return {"watchlist": store.watchlist()}


@app.post("/api/watchlist")
def watchlist_add(body: WatchBody):
    if body.kind not in ("issuer", "insider"):
        raise HTTPException(status_code=422, detail="kind must be 'issuer' or 'insider'")
    ref = body.ref.strip()
    if body.kind == "issuer":
        ref = ref.upper()
    if not ref:
        raise HTTPException(status_code=422, detail="ref is required")
    return store.watch_add(body.kind, ref, body.label)


@app.delete("/api/watchlist/{wid}")
def watchlist_remove(wid: int):
    if not store.watch_remove(wid):
        raise HTTPException(status_code=404, detail="watchlist entry not found")
    return {"ok": True}


@app.get("/api/alerts")
def alerts(limit: int = Query(100, ge=1, le=500)):
    rows = store.alerts(limit=limit)
    return {
        "alerts": rows,
        "unseen": store.unseen_alert_count(),
        "summary": summarize(rows),
    }


@app.post("/api/alerts/seen")
def alerts_seen():
    return {"marked_seen": store.mark_alerts_seen()}


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------
@app.get("/")
async def index():
    return FileResponse(SITE_DIR / "index.html")


@app.get("/index.html")
async def index_html():
    return FileResponse(SITE_DIR / "index.html")


@app.get("/app.html")
async def terminal():
    # The terminal app — publicly accessible while the gate is disabled
    # (see app/auth.py); the GateMiddleware guards it when restored.
    return FileResponse(SITE_DIR / "app.html")


if SITE_DIR.exists():
    app.mount("/static", StaticFiles(directory=SITE_DIR), name="static")
