"""Sterling Trade Bot — intelligence spiders.

Deterministic analysis over the persistent store. Nothing here invents
data: every cluster and every pattern flag is computed from stored,
effective (non-superseded) filing rows and is reported together with the
evidence it rests on.

- **Cluster spider** — 3+ distinct insiders buying the same company on the
  open market (code P) inside a rolling 14-day window.
- **Pattern spider** — per-insider recurring-behaviour flags, each with
  its sample size and date range. Descriptive only; no predictions.
- **Amendment reconciliation** — finds candidate amendment/original pairs
  among filings stored before amendment tracking existed (identical
  transaction signatures under two accessions) so the ingestor can confirm
  them against EDGAR and supersede the original.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

# ---- cluster configuration (single place, per the IIS brief) -------------
CLUSTER_MIN_INSIDERS = 3        # distinct insiders required for a cluster
CLUSTER_WINDOW_DAYS = 14        # rolling window, by transaction date
CLUSTER_CODE = "P"              # open-market purchases only

# ---- pattern configuration ------------------------------------------------
SMALL_BUY_MAX_VALUE = 25_000    # a "small" open-market buy, USD as reported
SMALL_BUY_MIN_COUNT = 5         # occurrences before the flag is raised
GRANT_SELL_WINDOW_DAYS = 30     # sale within this many days after a grant
EXERCISE_SELL_WINDOW_DAYS = 7   # sale within this many days after exercise
_PLAN_RE = re.compile(r"10b5-1", re.IGNORECASE)


def _d(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


# ==========================================================================
# Cluster spider
# ==========================================================================
def detect_clusters(store) -> list[dict]:
    """Detect insider clusters over stored effective transactions.

    A cluster is a maximal set of open-market purchases (code P) at one
    issuer, inside a rolling 14-day window (by transaction date), made by
    at least CLUSTER_MIN_INSIDERS distinct insiders. Overlapping candidate
    windows that share transactions or insiders merge into one cluster.
    Returns the cluster dicts (also persisted via store.upsert_cluster).
    """
    rows = store._all(
        """SELECT id, accession, insider_id, insider_name, issuer_cik,
                  issuer_ticker, issuer_name, txn_date, value
           FROM transactions
           WHERE code = ? AND superseded = 0 AND txn_date IS NOT NULL
             AND insider_id IS NOT NULL
           ORDER BY issuer_cik, txn_date""",
        (CLUSTER_CODE,),
    )
    by_issuer: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        key = r["issuer_cik"] or r["issuer_ticker"] or r["issuer_name"] or "?"
        by_issuer[key].append(r)

    clusters: list[dict] = []
    for key, txns in by_issuer.items():
        txns.sort(key=lambda t: (t["txn_date"], t["id"]))
        # Candidate windows: start at each transaction, extend 14 days.
        candidates: list[dict] = []
        for i, start_txn in enumerate(txns):
            start = _d(start_txn["txn_date"])
            if start is None:
                continue
            end_limit = start + timedelta(days=CLUSTER_WINDOW_DAYS - 1)
            window = []
            for t in txns[i:]:
                d = _d(t["txn_date"])
                if d is None or d > end_limit:
                    break
                window.append(t)
            insiders = {t["insider_id"] for t in window}
            if len(insiders) >= CLUSTER_MIN_INSIDERS:
                candidates.append(
                    {
                        "start": window[0]["txn_date"],
                        "end": window[-1]["txn_date"],
                        "txns": window,
                    }
                )
        # Merge overlapping candidates that share a transaction or insider.
        merged: list[dict] = []
        for cand in candidates:
            ids = {t["id"] for t in cand["txns"]}
            ins = {t["insider_id"] for t in cand["txns"]}
            placed = False
            for m in merged:
                if cand["start"] <= m["end"] and (
                    ids & m["txn_ids"] or ins & m["insider_ids"]
                ):
                    m["txns"].extend(
                        t for t in cand["txns"] if t["id"] not in m["txn_ids"]
                    )
                    m["txn_ids"] |= ids
                    m["insider_ids"] |= ins
                    m["start"] = min(m["start"], cand["start"])
                    m["end"] = max(m["end"], cand["end"])
                    placed = True
                    break
            if not placed:
                merged.append(
                    {
                        "start": cand["start"],
                        "end": cand["end"],
                        "txns": list(cand["txns"]),
                        "txn_ids": set(ids),
                        "insider_ids": set(ins),
                    }
                )
        for m in merged:
            m["txns"].sort(key=lambda t: (t["txn_date"], t["id"]))
            names: dict[int, str] = {}
            for t in m["txns"]:
                names.setdefault(t["insider_id"], t["insider_name"])
            total = round(
                sum(t["value"] for t in m["txns"] if t["value"] is not None), 2
            )
            first = m["txns"][0]
            cluster_key = hashlib.sha1(
                (
                    f"{key}|{m['start']}|"
                    + ",".join(str(i) for i in sorted(m["insider_ids"]))
                ).encode()
            ).hexdigest()[:24]
            clusters.append(
                {
                    "cluster_key": cluster_key,
                    "issuer_cik": first["issuer_cik"],
                    "issuer_ticker": first["issuer_ticker"],
                    "issuer_name": first["issuer_name"],
                    "window_start": m["start"],
                    "window_end": m["end"],
                    "insider_count": len(m["insider_ids"]),
                    "txn_count": len(m["txns"]),
                    "total_value": total,
                    "insider_ids": sorted(m["insider_ids"]),
                    "insider_names": [
                        names[i] for i in sorted(m["insider_ids"])
                    ],
                    "accessions": sorted({t["accession"] for t in m["txns"]}),
                    "txn_ids": sorted(m["txn_ids"]),
                }
            )
    clusters.sort(key=lambda c: (c["window_end"], c["total_value"]), reverse=True)
    return clusters


def run_cluster_detection(store) -> dict:
    """Detect + persist clusters, then raise watchlist alerts for clusters
    at watched issuers through the existing per-transaction alert
    machinery. Returns a small report dict."""
    clusters = detect_clusters(store)
    for c in clusters:
        store.upsert_cluster(c)
    watch = store.watchlist()
    watched_tickers = {w["ref"] for w in watch if w["kind"] == "issuer"}
    alerted = 0
    if watched_tickers:
        stored = {c["cluster_key"]: c for c in store.clusters_list(limit=10000)}
        for c in clusters:
            rec = stored.get(c["cluster_key"])
            if (
                (c["issuer_ticker"] or "") in watched_tickers
                and rec is not None
                and not rec["alerted"]
            ):
                store._generate_alerts(c["txn_ids"])
                store.mark_cluster_alerted(c["cluster_key"])
                alerted += 1
    from .db import _now

    store.set_state("clusters_detected_at", _now())
    return {"clusters": len(clusters), "alerted": alerted}


# ==========================================================================
# Pattern spider
# ==========================================================================
def insider_patterns(store, insider_id: int) -> list[dict]:
    """Recurring-behaviour flags for one insider, computed only from their
    stored effective transactions. Every flag carries its count, the
    sample it was computed over, and the date range of the evidence."""
    rows = store._all(
        """SELECT id, accession, issuer_cik, issuer_ticker, txn_date,
                  filed_date, code, value, footnote_texts
           FROM transactions
           WHERE insider_id = ? AND superseded = 0
           ORDER BY txn_date, filed_date""",
        (insider_id,),
    )
    sample = len(rows)
    flags: list[dict] = []
    if sample == 0:
        return flags

    def rng(txns) -> tuple[str | None, str | None]:
        dates = sorted(t["txn_date"] for t in txns if t["txn_date"])
        return (dates[0], dates[-1]) if dates else (None, None)

    # 1) Sales under a Rule 10b5-1 plan — only where the filing's own
    #    footnotes say so (footnote text is stored per transaction).
    plan_sales = []
    for t in rows:
        if t["code"] != "S":
            continue
        try:
            texts = json.loads(t["footnote_texts"] or "[]")
        except (ValueError, TypeError):
            texts = []
        if any(_PLAN_RE.search(x or "") for x in texts):
            plan_sales.append(t)
    if plan_sales:
        d0, d1 = rng(plan_sales)
        flags.append(
            {
                "kind": "plan_sales",
                "label": "Sales under a Rule 10b5-1 plan (per filing footnotes)",
                "count": len(plan_sales),
                "sample_size": sample,
                "date_from": d0,
                "date_to": d1,
                "evidence": (
                    f"{len(plan_sales)} open-market sales carry a footnote "
                    f"referencing a Rule 10b5-1 trading plan, {d0} → {d1}."
                ),
            }
        )

    # 2) Grant-then-sell and 3) exercise-then-sell sequences, per issuer.
    by_issuer: dict[str, list[dict]] = defaultdict(list)
    for t in rows:
        by_issuer[t["issuer_cik"] or t["issuer_ticker"] or "?"].append(t)

    def follow_sales(trigger_codes: set[str], window_days: int) -> list[dict]:
        hits: list[dict] = []
        for txns in by_issuer.values():
            triggers = [
                _d(t["txn_date"]) for t in txns
                if t["code"] in trigger_codes and _d(t["txn_date"])
            ]
            if not triggers:
                continue
            for t in txns:
                if t["code"] != "S":
                    continue
                d = _d(t["txn_date"])
                if d and any(
                    timedelta(0) <= d - g <= timedelta(days=window_days)
                    for g in triggers
                ):
                    hits.append(t)
        return hits

    grant_sales = follow_sales({"A"}, GRANT_SELL_WINDOW_DAYS)
    if grant_sales:
        d0, d1 = rng(grant_sales)
        flags.append(
            {
                "kind": "grant_then_sell",
                "label": (
                    f"Sold within {GRANT_SELL_WINDOW_DAYS} days of a grant/award"
                ),
                "count": len(grant_sales),
                "sample_size": sample,
                "date_from": d0,
                "date_to": d1,
                "evidence": (
                    f"{len(grant_sales)} sales landed within "
                    f"{GRANT_SELL_WINDOW_DAYS} days after a grant/award (code A) "
                    f"at the same issuer, {d0} → {d1}."
                ),
            }
        )

    ex_sales = follow_sales({"M", "X"}, EXERCISE_SELL_WINDOW_DAYS)
    if ex_sales:
        d0, d1 = rng(ex_sales)
        flags.append(
            {
                "kind": "exercise_then_sell",
                "label": (
                    f"Sold within {EXERCISE_SELL_WINDOW_DAYS} days of an "
                    "option exercise"
                ),
                "count": len(ex_sales),
                "sample_size": sample,
                "date_from": d0,
                "date_to": d1,
                "evidence": (
                    f"{len(ex_sales)} sales landed within "
                    f"{EXERCISE_SELL_WINDOW_DAYS} days after an option exercise "
                    f"(code M/X) at the same issuer, {d0} → {d1}."
                ),
            }
        )

    # 4) Frequent small open-market buys.
    small_buys = [
        t for t in rows
        if t["code"] == "P"
        and t["value"] is not None
        and t["value"] < SMALL_BUY_MAX_VALUE
    ]
    if len(small_buys) >= SMALL_BUY_MIN_COUNT:
        d0, d1 = rng(small_buys)
        flags.append(
            {
                "kind": "frequent_small_buys",
                "label": (
                    f"Frequent small open-market buys "
                    f"(< ${SMALL_BUY_MAX_VALUE:,})"
                ),
                "count": len(small_buys),
                "sample_size": sample,
                "date_from": d0,
                "date_to": d1,
                "evidence": (
                    f"{len(small_buys)} open-market purchases below "
                    f"${SMALL_BUY_MAX_VALUE:,} each, {d0} → {d1}."
                ),
            }
        )
    return flags


# ==========================================================================
# Amendment reconciliation (pre-IIS stored data)
# ==========================================================================
def find_supersession_candidates(store) -> list[dict]:
    """Candidate amendment/original pairs among stored transactions whose
    filings predate amendment tracking: two accessions for the same issuer
    + insider whose transaction signatures (date, code, shares, price)
    overlap almost completely. Signatures rarely collide by chance — but
    candidates are only *candidates*: the ingestor confirms each pair
    against EDGAR (one must be the /A of the other's form, same period)
    before anything is superseded."""
    resolved = {
        r["accession"]
        for r in store._all(
            "SELECT accession FROM filings WHERE status = 'superseded' "
            "OR amends_accession IS NOT NULL OR superseded_by IS NOT NULL"
        )
    }
    rows = store._all(
        """SELECT accession, issuer_cik, insider_id, filed_date, txn_date,
                  code, shares, price
           FROM transactions
           WHERE insider_id IS NOT NULL AND issuer_cik IS NOT NULL"""
    )
    rows = [r for r in rows if r["accession"] not in resolved]
    by_accession: dict[str, dict] = {}
    for r in rows:
        acc = by_accession.setdefault(
            r["accession"],
            {
                "accession": r["accession"],
                "issuer_cik": r["issuer_cik"],
                "insider_id": r["insider_id"],
                "filed_date": r["filed_date"],
                "sigs": Counter(),
            },
        )
        acc["sigs"][(r["txn_date"], r["code"], r["shares"], r["price"])] += 1
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for acc in by_accession.values():
        groups[(acc["issuer_cik"], acc["insider_id"])].append(acc)
    candidates: list[dict] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda a: a["filed_date"] or "")
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                if a["filed_date"] == b["filed_date"]:
                    continue
                inter = sum((a["sigs"] & b["sigs"]).values())
                union = sum((a["sigs"] | b["sigs"]).values())
                if union and inter / union >= 0.8 and inter >= 1:
                    candidates.append(
                        {
                            "earlier": a["accession"],
                            "later": b["accession"],
                            "overlap": round(inter / union, 3),
                        }
                    )
    return candidates
