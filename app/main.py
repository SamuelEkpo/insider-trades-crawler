"""Insider Trades Crawler — FastAPI app.

Serves the JSON API under /api/* and the static terminal UI at /.
All market data comes live from SEC EDGAR public filings.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .edgar import EdgarClient, build_crawlers, flatten, summarize

SITE_DIR = Path(__file__).resolve().parent.parent / "site"

app = FastAPI(title="Insider Trades Crawler", version="1.0.0")
edgar = EdgarClient()


@app.on_event("shutdown")
async def _shutdown():
    await edgar.close()


@app.get("/api/health")
async def health():
    return {"status": "ok", "source": "SEC EDGAR"}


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
        raise HTTPException(status_code=404, detail="Filing not found or not a parseable Form 4")
    if parsed.get("filed_date") is None:
        parsed = {**parsed, "filed_date": None}
    return parsed


@app.get("/")
async def index():
    return FileResponse(SITE_DIR / "index.html")


if SITE_DIR.exists():
    app.mount("/static", StaticFiles(directory=SITE_DIR), name="static")
