"""Sterling Trade Bot — ingestion engine.

Moves ownership filings (Forms 3/4/5 incl. /A amendments) from SEC EDGAR
into the persistent store:

- **Backfill** (first run): the most recent ``BACKFILL_TARGET_FILINGS``
  (default 5,000) filings market-wide, enumerated day by day through EDGAR
  full-text search, plus deep history for the starter large-cap list.
- **Amendment reconciliation** (once): candidate amendment/original pairs
  among pre-IIS stored filings are confirmed against EDGAR and the
  originals superseded, repairing double-counted aggregates.
- **Historical deepening** (resumable): a day cursor walks backwards up to
  ``DEEPEN_MAX_DAYS``, fetching only filings not already stored, a bounded
  chunk per cycle — plus a deeper pass over the starter companies.
- **Catch-up** (every cycle after that, and on every startup): filings from
  the last few days, deduplicated against the store. Render's free tier
  sleeps when idle, so this is deliberately a *catch-up on wake* design —
  the watermark is the database itself, never an in-memory cursor.
- **Cluster detection** runs at the end of every cycle over stored data.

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
from .edgar import FTS_FORMS, FTS_URL, OWNERSHIP_FORMS, SUBMISSIONS_URL, EdgarClient

STARTER_TICKERS = ["MSFT", "AAPL", "NVDA", "AMZN", "META", "TSLA", "GOOG", "JPM", "XOM", "LLY"]

BACKFILL_TARGET = int(os.environ.get("BACKFILL_TARGET_FILINGS", "5000"))
BACKFILL_MAX_DAYS = int(os.environ.get("BACKFILL_MAX_DAYS", "180"))
COMPANY_CAP = int(os.environ.get("INGEST_COMPANY_CAP", "400"))
CATCHUP_OVERLAP_DAYS = int(os.environ.get("CATCHUP_OVERLAP_DAYS", "3"))
CATCHUP_CAP = int(os.environ.get("CATCHUP_CAP", "900"))
# Historical deepening: how far back the day cursor may walk, how many days
# and filings one cycle may process (bounded so a free-tier wake makes real
# progress without monopolising the service).
DEEPEN_MAX_DAYS = int(os.environ.get("DEEPEN_MAX_DAYS", "120"))
DEEPEN_DAYS_PER_CYCLE = int(os.environ.get("DEEPEN_DAYS_PER_CYCLE", "25"))
DEEPEN_FETCH_CAP = int(os.environ.get("DEEPEN_FETCH_CAP", "600"))
DEEPEN_COMPANY_CAP = int(os.environ.get("DEEPEN_COMPANY_CAP", "800"))
RECONCILE_CONFIRM_CAP = int(os.environ.get("RECONCILE_CONFIRM_CAP", "60"))


def store_filings(store: Store, filings: list[dict]) -> tuple[int, int]:
    """Insert parsed filings; returns (filings_new, transactions_new)."""
    f_new = t_new = 0
    for f in filings:
        n = store.insert_filing(f)
        if n:
            f_new += 1
            t_new += n
    return f_new, t_new


async def _enumerate_day(client: EdgarClient, day: date,
                         forms: str = FTS_FORMS) -> list[dict]:
    """All ownership-filing accessions filed on one day, via full-text
    search paging. The FTS root forms (3,4,5) include their /A amendments."""
    out: list[dict] = []
    start = 0
    for _ in range(60):  # safety: at most 60 pages (6,000 filings) per day
        params = {
            "dateRange": "custom",
            "startdt": day.isoformat(),
            "enddt": day.isoformat(),
            "forms": forms,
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
                           progress=None, skip_by: str = "transactions"
                           ) -> tuple[int, int]:
    """Fetch filings (skipping ones already stored) and insert them.
    skip_by='filings' re-processes filings that have transactions but no
    filings-table record (the legacy store) so their metadata backfills."""
    known = (store.known_filing_accessions() if skip_by == "filings"
             else store.known_accessions())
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
            if form in OWNERSHIP_FORMS:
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
    return await _fetch_and_store(client, store, picks, skip_by="filings")


async def _reconcile_amendments(client: EdgarClient, store: Store) -> dict:
    """One-time repair of pre-IIS stored data: candidate amendment/original
    pairs (near-identical transaction signatures under two accessions) are
    confirmed against EDGAR — one must be the /A amendment of the other's
    form, same period of report — and confirmed originals are superseded,
    so their transactions stop double-counting in every aggregate."""
    from .intelligence import find_supersession_candidates

    candidates = await asyncio.to_thread(find_supersession_candidates, store)
    store.set_state("amend_candidates", str(len(candidates)))
    fixed = int(store.get_state("amend_pairs_fixed") or 0)
    confirmed_now = 0
    for cand in candidates[:RECONCILE_CONFIRM_CAP]:
        earlier = await client.fetch_filing(cand["earlier"], None)
        later = await client.fetch_filing(cand["later"], None)
        if not earlier or not later:
            continue
        amend = orig = None
        for parsed in (earlier, later):
            if (parsed.get("form") or "").endswith("/A"):
                amend = parsed
            else:
                orig = parsed
        if amend is None or orig is None:
            continue  # not an amendment pair — leave both filings alone
        if (amend.get("form") or "")[:-2] != (orig.get("form") or ""):
            continue  # different base forms — not the same report
        pa, po = amend.get("period_of_report"), orig.get("period_of_report")
        if not pa or not po or pa != po:
            continue  # cannot prove the link — do not guess
        await asyncio.to_thread(store.apply_supersession, amend, orig)
        confirmed_now += 1
        fixed += 1
    from datetime import datetime, timezone

    store.set_state("amend_pairs_fixed", str(fixed))
    store.set_state(
        "amend_reconciled_at", datetime.now(timezone.utc).isoformat()
    )
    store.set_state("amend_reconcile_done", "1")
    return {"candidates": len(candidates), "fixed_now": confirmed_now}


async def _deepen(client: EdgarClient, store: Store) -> dict:
    """Historical deepening, resumable across wakes: a cursor day walks
    backwards from today to DEEPEN_MAX_DAYS back, a bounded chunk per
    cycle, fetching only filings not already stored. Plus one deeper pass
    over the starter companies via the submissions archive."""
    total_f_new = total_t_new = 0
    # Deeper starter-company history (once) — the submissions archive makes
    # this cheap: only filings past the original cap are new fetches.
    if store.get_state("deepen_companies_done") != "1":
        store.set_state("ingest_status", "deepening starter companies")
        tickers = await client.tickers()
        for t in STARTER_TICKERS:
            info = tickers.get(t)
            if info:
                f_new, t_new = await _company_history(
                    client, store, info["cik"], DEEPEN_COMPANY_CAP
                )
                total_f_new += f_new
                total_t_new += t_new
        store.set_state("deepen_companies_done", "1")

    today = date.today()
    horizon = today - timedelta(days=DEEPEN_MAX_DAYS)
    cursor_raw = store.get_state("deepen_cursor_day")
    cursor = None
    if cursor_raw:
        try:
            cursor = date.fromisoformat(cursor_raw)
        except ValueError:
            cursor = None
    if cursor is None:
        cursor = today
    added = int(store.get_state("deepen_added_filings") or 0)
    fetched = 0
    days_done = 0
    while cursor >= horizon and days_done < DEEPEN_DAYS_PER_CYCLE:
        picks = await _enumerate_day(client, cursor)
        known = store.known_accessions()
        todo = [p for p in picks if p["accession"] not in known]
        if len(todo) > DEEPEN_FETCH_CAP - fetched:
            todo = todo[: max(0, DEEPEN_FETCH_CAP - fetched)]
        if todo:
            f_new, t_new = await _fetch_and_store(client, store, todo)
            total_f_new += f_new
            total_t_new += t_new
            added += f_new
            fetched += len(todo)
        days_done += 1
        cursor = cursor - timedelta(days=1)
        store.set_state("deepen_cursor_day", cursor.isoformat())
        store.set_state("deepen_added_filings", str(added))
        if fetched >= DEEPEN_FETCH_CAP:
            break
    if cursor < horizon:
        store.set_state("deepen_done", "1")
    return {"filings_new": total_f_new, "transactions_new": total_t_new}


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

            # 2b) Amendment reconciliation over pre-IIS stored data — once.
            if store.get_state("amend_reconcile_done") != "1":
                store.set_state("ingest_status", "reconciling amendments")
                try:
                    await _reconcile_amendments(client, store)
                except Exception:
                    # Never let the repair pass kill the cycle; it retries
                    # on the next wake because the done flag stays unset.
                    pass

            # 2c) Historical deepening — resumable, until the horizon.
            if store.get_state("deepen_done") != "1":
                store.set_state("ingest_status", "deepening history")
                try:
                    rep = await _deepen(client, store)
                    total_new_txns += rep["transactions_new"]
                except Exception:
                    pass  # cursor state is persisted per day; safe to resume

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

            # 4) Cluster detection over the stored data (end of cycle).
            store.set_state("ingest_status", "detecting clusters")
            try:
                from .intelligence import run_cluster_detection

                await asyncio.to_thread(run_cluster_detection, store)
            except Exception:
                pass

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
        if form in OWNERSHIP_FORMS:
            picks.append(
                {
                    "accession": recent["accessionNumber"][i],
                    "filed_date": recent["filingDate"][i],
                }
            )
        if len(picks) >= cap:
            break
    await _fetch_and_store(client, store, picks, skip_by="filings")
    return True
