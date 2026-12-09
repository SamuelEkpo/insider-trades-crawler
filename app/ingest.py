"""Sterling Trade Bot — ingestion engine.

Moves Form 4 data from SEC EDGAR into the persistent store:

- **Backfill** (first run): the most recent ``BACKFILL_TARGET_FILINGS``
  (default 5,000) Form 4 filings market-wide, enumerated day by day through
  EDGAR full-text search, plus deep history for the starter large-cap list.
- **Catch-up** (every cycle after that, and on every startup): filings from
  the last few days, deduplicated against the store. Render's free tier
  sleeps when idle, so this is deliberately a *catch-up on wake* design —
  the watermark is the database itself, never an in-memory cursor.

EDGAR fair access is inherited from EdgarClient (declared User-Agent,
serialized pacing well under 10 req/s, semaphore). Ingestion runs in its
own thread with its own EdgarClient and event loop; it never holds the
store lock across a network fetch.
"""
from __future__ import annotations

import asyncio
import os
import threading
from datetime import date, timedelta

import httpx

from .db import Store
from .edgar import FTS_URL, SUBMISSIONS_URL, EdgarClient

STARTER_TICKERS = ["MSFT", "AAPL", "NVDA", "AMZN", "META", "TSLA", "GOOG", "JPM", "XOM", "LLY"]

BACKFILL_TARGET = int(os.environ.get("BACKFILL_TARGET_FILINGS", "5000"))
BACKFILL_MAX_DAYS = int(os.environ.get("BACKFILL_MAX_DAYS", "180"))
COMPANY_CAP = int(os.environ.get("INGEST_COMPANY_CAP", "400"))
CATCHUP_OVERLAP_DAYS = int(os.environ.get("CATCHUP_OVERLAP_DAYS", "3"))
CATCHUP_CAP = int(os.environ.get("CATCHUP_CAP", "900"))


def store_filings(store: Store, filings: list[dict]) -> tuple[int, int]:
    """Insert parsed filings; returns (filings_new, transactions_new)."""
    f_new = t_new = 0
    for f in filings:
        n = store.insert_filing(f)
        if n:
            f_new += 1
            t_new += n
    return f_new, t_new


async def _enumerate_day(client: EdgarClient, day: date) -> list[dict]:
    """All Form 4 accessions filed on one day, via full-text search paging."""
    out: list[dict] = []
    start = 0
    for _ in range(60):  # safety: at most 60 pages (6,000 filings) per day
        params = {
            "dateRange": "custom",
            "startdt": day.isoformat(),
            "enddt": day.isoformat(),
            "forms": "4",
            "from": start,
        }
        url = httpx.URL(FTS_URL, params=params).__str__()
        try:
            data = await client._get_json(url, 0)
        except httpx.HTTPError:
            break
        if not data:
            break
        page = data.get("hits", {}).get("hits", [])
        for h in page:
            out.append(
                {
                    "accession": h["_id"].split(":")[0],
                    "filed_date": h["_source"].get("file_date"),
                }
            )
        total = data.get("hits", {}).get("total", {}).get("value", 0)
        start += len(page)
        if not page or start >= total:
            break
    return out


async def _fetch_and_store(client: EdgarClient, store: Store, picks: list[dict],
                           progress=None) -> tuple[int, int]:
    """Fetch filings (skipping ones already stored) and insert them."""
    known = store.known_accessions()
    todo = [p for p in picks if p["accession"] not in known]
    f_new = t_new = 0
    done = 0
    for i in range(0, len(todo), 8):
        batch = todo[i:i + 8]
        parsed = await asyncio.gather(
            *(client.fetch_filing(p["accession"], p["filed_date"]) for p in batch)
        )
        good = [f for f in parsed if f]
        if good:
            nf, nt = await asyncio.to_thread(store_filings, store, good)
            f_new += nf
            t_new += nt
        done += len(batch)
        if progress:
            progress(done, len(todo))
    return f_new, t_new


async def _company_history(client: EdgarClient, store: Store, cik: int,
                           cap: int) -> tuple[int, int]:
    """Deep Form 4 history for one issuer from the submissions API —
    the recent block plus the archived submission files behind it."""
    subs = await client._get_json(SUBMISSIONS_URL.format(cik=cik), 0)
    filings = subs.get("filings", {})
    tickers = subs.get("tickers") or []
    await asyncio.to_thread(
        store.upsert_issuer, cik, tickers[0] if tickers else None,
        subs.get("name"), subs.get("sicDescription"), subs.get("sic"),
    )
    picks: list[dict] = []
    seen: set[str] = set()

    def collect(block: dict):
        forms = block.get("form", [])
        for i, form in enumerate(forms):
            if len(picks) >= cap:
                return
            if form in ("4", "4/A"):
                acc = block["accessionNumber"][i]
                if acc not in seen:
                    seen.add(acc)
                    picks.append(
                        {"accession": acc, "filed_date": block["filingDate"][i]}
                    )

    collect(filings.get("recent", {}))
    for extra in filings.get("files", []):
        if len(picks) >= cap:
            break
        try:
            block = await client._get_json(
                f"https://data.sec.gov/submissions/{extra['name']}", 0
            )
        except httpx.HTTPError:
            continue
        collect(block)
    return await _fetch_and_store(client, store, picks)


class Ingestor:
    """Runs ingestion cycles in a background thread; cycles never overlap."""

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()

    def run_cycle(self, reason: str) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"skipped": "already running"}
        try:
            return asyncio.run(self._cycle(reason))
        finally:
            self._lock.release()

    async def _cycle(self, reason: str) -> dict:
        store = self.store
        client = EdgarClient()
        total_new_txns = 0
        try:
            # 1) Market-wide backfill — only until the target is reached once.
            if store.get_state("backfill_done") != "1":
                store.set_state("ingest_status", "backfilling market history")
                have = int(store.get_state("backfill_filings") or 0)
                picks: list[dict] = []
                today = date.today()
                for back in range(BACKFILL_MAX_DAYS):
                    if len(picks) >= BACKFILL_TARGET:
                        break
                    day = today - timedelta(days=back)
                    picks.extend(await _enumerate_day(client, day))
                picks.sort(
                    key=lambda p: (p["filed_date"] or "", p["accession"]),
                    reverse=True,
                )
                picks = picks[:BACKFILL_TARGET]

                def prog(done, total):
                    store.set_state(
                        "ingest_status", f"backfilling market history {done}/{total}"
                    )

                f_new, t_new = await _fetch_and_store(client, store, picks, prog)
                total_new_txns += t_new
                store.set_state("backfill_filings", str(have + f_new))
                store.set_state("backfill_done", "1")

            # 2) Deep history for the starter large-cap list — once.
            if store.get_state("companies_done") != "1":
                store.set_state("ingest_status", "backfilling starter companies")
                tickers = await client.tickers()
                for t in STARTER_TICKERS:
                    info = tickers.get(t)
                    if info:
                        _, t_new = await _company_history(
                            client, store, info["cik"], COMPANY_CAP
                        )
                        total_new_txns += t_new
                store.set_state("companies_done", "1")

            # 3) Catch-up — every cycle: the last few days, deduped.
            store.set_state("ingest_status", "catching up")
            picks = []
            today = date.today()
            for back in range(CATCHUP_OVERLAP_DAYS + 1):
                picks.extend(await _enumerate_day(client, today - timedelta(days=back)))
            picks.sort(
                key=lambda p: (p["filed_date"] or "", p["accession"]), reverse=True
            )
            _, t_new = await _fetch_and_store(client, store, picks[:CATCHUP_CAP])
            total_new_txns += t_new

            store.set_state("last_ingest_new", str(total_new_txns))
            store.set_state("ingest_status", "idle")
            return {"reason": reason, "new_transactions": total_new_txns}
        except Exception as exc:  # keep the service alive; state shows the failure
            store.set_state("ingest_status", f"error: {type(exc).__name__}: {exc}"[:200])
            raise
        finally:
            from datetime import datetime, timezone

            store.set_state(
                "last_ingest_at", datetime.now(timezone.utc).isoformat()
            )
            await client.close()


async def ingest_company_live(client: EdgarClient, store: Store, ticker: str,
                              cap: int = 60) -> bool:
    """Targeted ingest for one ticker using the app's own EDGAR client —
    used when a company page is requested before the backfill reached it.
    Returns True when the issuer exists in EDGAR's company list."""
    tickers = await client.tickers()
    info = tickers.get(ticker.upper())
    if info is None:
        return False
    subs = await client._get_json(SUBMISSIONS_URL.format(cik=info["cik"]), 300)
    await asyncio.to_thread(
        store.upsert_issuer, info["cik"], info["ticker"], info["name"],
        subs.get("sicDescription"), subs.get("sic"),
    )
    recent = subs.get("filings", {}).get("recent", {})
    picks = []
    for i, form in enumerate(recent.get("form", [])):
        if form in ("4", "4/A"):
            picks.append(
                {
                    "accession": recent["accessionNumber"][i],
                    "filed_date": recent["filingDate"][i],
                }
            )
        if len(picks) >= cap:
            break
    await _fetch_and_store(client, store, picks)
    return True
