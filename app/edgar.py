"""SEC EDGAR client + ownership (Forms 3/4/5) XML parser.

Data source: SEC EDGAR public filings only (free, official, no API key).
Fair access: EDGAR asks for <= 10 requests/second and a declared User-Agent.
We stay well under that (serialized pacing + a small semaphore) and cache
aggressively in memory.

Forms 3, 4 and 5 (and their /A amendments) share the same ownership XML
schema. Form 3 is an *initial* statement of beneficial ownership: it reports
holdings, typically with no transactions at all — the parser surfaces those
holdings as holdings, never as invented transactions.
"""
from __future__ import annotations

import asyncio
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

import httpx

USER_AGENT = (
    "SterlingTechnologies sterling-trade-bot/2.0 "
    "(contact: sterlingtechnologiesng@outlook.com)"
)
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
FTS_URL = "https://efts.sec.gov/LATEST/search-index"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

# Ownership form family handled by this platform. In EDGAR full-text search
# the root forms ("3,4,5") already match their "/A" amendments; in the
# submissions API the form strings are exact, amendments included.
OWNERSHIP_FORMS = ("3", "3/A", "4", "4/A", "5", "5/A")
FTS_FORMS = "3,4,5"

# SEC Form 4 transaction codes (official meanings, Regulation S-K / Form 4 instructions).
CODE_LABELS = {
    "P": "Open-market purchase",
    "S": "Open-market sale",
    "A": "Grant / award",
    "G": "Gift",
    "M": "Option exercise",
    "F": "Tax withholding",
    "C": "Conversion of derivative",
    "D": "Disposition to issuer",
    "E": "Expiration of short position",
    "H": "Expiration of long position",
    "I": "Discretionary transaction",
    "J": "Other acquisition/disposition",
    "K": "Equity swap / similar",
    "L": "Small acquisition",
    "U": "Tender disposition",
    "V": "Voluntarily reported early",
    "W": "Will / inheritance",
    "X": "Option exercise (in/at-the-money)",
    "Z": "Voting-trust deposit/withdrawal",
}


def _txt(node, path):
    """Text of a child element (handling the Form 4 <value> wrapper)."""
    if node is None:
        return None
    el = node.find(path)
    if el is None:
        return None
    if el.text and el.text.strip():
        return el.text.strip()
    val = el.find("value")
    if val is not None and val.text and val.text.strip():
        return val.text.strip()
    return None


def _num(node, path):
    raw = _txt(node, path)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _is_yes(node, tag):
    raw = _txt(node, tag)
    return raw in ("1", "true", "True")


def _ownership_nature(node) -> tuple[str | None, str | None]:
    """(directOrIndirectOwnership 'D'/'I', natureOfOwnership text) from a
    transaction or holding element's <ownershipNature> block."""
    if node is None:
        return None, None
    dio = _txt(node, "ownershipNature/directOrIndirectOwnership")
    nature = _txt(node, "ownershipNature/natureOfOwnership")
    return (dio.strip().upper() if dio else None), nature


def parse_form4(xml_bytes: bytes, accession: str, filed_date: str | None) -> dict:
    """Parse one ownership XML document (Form 3, 4 or 5, incl. /A variants)
    into a plain dict: transactions, holdings, footnotes, identity."""
    root = ET.fromstring(xml_bytes)

    issuer = root.find("issuer")
    owner = root.find("reportingOwner")
    owner_id = owner.find("reportingOwnerId") if owner is not None else None
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None

    roles = []
    title = None
    if rel is not None:
        if _is_yes(rel, "isOfficer"):
            title = _txt(rel, "officerTitle")
            roles.append(f"Officer ({title})" if title else "Officer")
        if _is_yes(rel, "isDirector"):
            roles.append("Director")
        if _is_yes(rel, "isTenPercentOwner"):
            roles.append("10% Owner")
        if not roles:
            other = _txt(rel, "otherText")
            if other:
                roles.append(other)

    footnotes = {}
    fn_root = root.find("footnotes")
    if fn_root is not None:
        for fn in fn_root.findall("footnote"):
            fid = fn.get("id")
            if fid and fn.text:
                footnotes[fid] = fn.text.strip()

    transactions = []

    def add_txn(txn_el, table_kind, underlying=None):
        code = _txt(txn_el, "transactionCoding/transactionCode")
        shares = _num(txn_el, "transactionAmounts/transactionShares")
        price = _num(txn_el, "transactionAmounts/transactionPricePerShare")
        ad = _txt(txn_el, "transactionAmounts/transactionAcquiredDisposedCode")
        owned_after = _num(
            txn_el, "postTransactionAmounts/sharesOwnedFollowingTransaction"
        )
        # Total value is only meaningful for non-derivative (share) trades:
        # shares x price per share as reported on the form.
        value = None
        if table_kind == "nonDerivative" and shares is not None and price is not None:
            value = round(shares * price, 2)
        fn_ids = []
        for ref in txn_el.iter("footnoteId"):
            if ref.get("id"):
                fn_ids.append(ref.get("id"))
        dio, nature = _ownership_nature(txn_el)
        transactions.append(
            {
                "accession": accession,
                "filed_date": filed_date,
                "form": _txt(root, "documentType") or "4",
                "issuer_name": _txt(issuer, "issuerName"),
                "issuer_ticker": _txt(issuer, "issuerTradingSymbol"),
                "issuer_cik": _txt(issuer, "issuerCik"),
                "insider_name": _txt(owner_id, "rptOwnerName"),
                "insider_cik": _txt(owner_id, "rptOwnerCik"),
                "insider_role": ", ".join(roles) if roles else "—",
                "officer_title": title,
                "security_title": _txt(txn_el, "securityTitle"),
                "underlying_title": underlying,
                "table": table_kind,
                "txn_date": _txt(txn_el, "transactionDate"),
                "code": code,
                "code_label": CODE_LABELS.get(code, "Other"),
                "acquired_disposed": ad,  # "A" acquired / "D" disposed
                "shares": shares,
                "price": price,
                "value": value,
                "owned_after": owned_after,
                "direct_indirect": dio,       # "D" direct / "I" indirect
                "indirect_nature": nature,    # e.g. "By spouse" (for I)
                "footnote_ids": fn_ids,
                "footnote_texts": [
                    footnotes[fid] for fid in fn_ids if fid in footnotes
                ],
            }
        )

    holdings = []

    def add_holding(hold_el, table_kind, underlying=None):
        shares = _num(
            hold_el, "postTransactionAmounts/sharesOwnedFollowingTransaction"
        )
        dio, nature = _ownership_nature(hold_el)
        fn_ids = []
        for ref in hold_el.iter("footnoteId"):
            if ref.get("id"):
                fn_ids.append(ref.get("id"))
        holdings.append(
            {
                "accession": accession,
                "filed_date": filed_date,
                "form": _txt(root, "documentType") or "4",
                "issuer_name": _txt(issuer, "issuerName"),
                "issuer_ticker": _txt(issuer, "issuerTradingSymbol"),
                "issuer_cik": _txt(issuer, "issuerCik"),
                "insider_name": _txt(owner_id, "rptOwnerName"),
                "insider_cik": _txt(owner_id, "rptOwnerCik"),
                "security_title": _txt(hold_el, "securityTitle"),
                "underlying_title": underlying,
                "table": table_kind,
                "shares": shares,
                "direct_indirect": dio,
                "indirect_nature": nature,
                "footnote_ids": fn_ids,
                "footnote_texts": [
                    footnotes[fid] for fid in fn_ids if fid in footnotes
                ],
            }
        )

    nd = root.find("nonDerivativeTable")
    if nd is not None:
        for txn in nd.findall("nonDerivativeTransaction"):
            add_txn(txn, "nonDerivative")
        for hold in nd.findall("nonDerivativeHolding"):
            add_holding(hold, "nonDerivative")

    dv = root.find("derivativeTable")
    if dv is not None:
        for txn in dv.findall("derivativeTransaction"):
            underlying = _txt(
                txn, "underlyingSecurity/underlyingSecurityTitle"
            )
            add_txn(txn, "derivative", underlying=underlying)
        for hold in dv.findall("derivativeHolding"):
            underlying = _txt(
                hold, "underlyingSecurity/underlyingSecurityTitle"
            )
            add_holding(hold, "derivative", underlying=underlying)

    return {
        "accession": accession,
        "filed_date": filed_date,
        "form": _txt(root, "documentType") or "4",
        "period_of_report": _txt(root, "periodOfReport"),
        "issuer_name": _txt(issuer, "issuerName"),
        "issuer_ticker": _txt(issuer, "issuerTradingSymbol"),
        "issuer_cik": _txt(issuer, "issuerCik"),
        "insider_name": _txt(owner_id, "rptOwnerName"),
        "insider_cik": _txt(owner_id, "rptOwnerCik"),
        "insider_role": ", ".join(roles) if roles else "—",
        "transactions": transactions,
        "holdings": holdings,
        "footnotes": footnotes,
        "source_url": (
            f"{ARCHIVES}/{int(accession.split('-')[0])}/"
            f"{accession.replace('-', '')}/"
        ),
    }


class EdgarClient:
    """Async EDGAR client with fair-access pacing and in-memory caching."""

    def __init__(self):
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "gzip, deflate",
            },
            timeout=httpx.Timeout(40.0),
            follow_redirects=True,
        )
        self._sem = asyncio.Semaphore(5)
        self._pace_lock = asyncio.Lock()
        self._last_request = 0.0
        self._cache: dict[str, tuple[float, object]] = {}

    async def close(self):
        await self._client.aclose()

    def _cached(self, key, ttl):
        hit = self._cache.get(key)
        if hit and (time.monotonic() - hit[0]) < ttl:
            return hit[1]
        return None

    def _store(self, key, value):
        self._cache[key] = (time.monotonic(), value)

    async def _get(self, url: str) -> httpx.Response:
        async with self._sem:
            async with self._pace_lock:
                wait = 0.15 - (time.monotonic() - self._last_request)
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last_request = time.monotonic()
            resp = await self._client.get(url)
            resp.raise_for_status()
            return resp

    async def _get_json(self, url: str, ttl: float):
        cached = self._cached(url, ttl)
        if cached is not None:
            return cached
        resp = await self._get(url)
        data = resp.json()
        self._store(url, data)
        return data

    # ---- reference data -------------------------------------------------
    async def tickers(self) -> dict:
        """ticker -> {cik, name} from EDGAR's company_tickers.json."""
        cached = self._cached("tickers", 24 * 3600)
        if cached is not None:
            return cached
        data = await self._get_json(TICKERS_URL, 24 * 3600)
        out = {}
        for row in data.values():
            out[row["ticker"].upper()] = {
                "cik": int(row["cik_str"]),
                "name": row["title"],
                "ticker": row["ticker"].upper(),
            }
        self._store("tickers", out)
        return out

    async def search_companies(self, q: str, limit: int = 12) -> list[dict]:
        tickers = await self.tickers()
        q_up = q.strip().upper()
        if not q_up:
            return []
        exact = tickers.get(q_up)
        results = []
        if exact:
            results.append(exact)
        for t in tickers.values():
            if len(results) >= limit:
                break
            if t["ticker"] == q_up:
                continue
            if q_up in t["ticker"] or q_up.lower() in t["name"].lower():
                results.append(t)
        return results[:limit]

    # ---- filings --------------------------------------------------------
    async def fetch_filing(self, accession: str, filed_date: str | None) -> dict | None:
        """Fetch + parse one ownership filing (Form 3/4/5 incl. /A) by
        accession number. Cached 1h."""
        key = f"filing:{accession}"
        cached = self._cached(key, 3600)
        if cached is not None:
            return cached
        filer_cik = int(accession.split("-")[0])
        acc_nodash = accession.replace("-", "")
        index_url = f"{ARCHIVES}/{filer_cik}/{acc_nodash}/index.json"
        try:
            index = await self._get_json(index_url, 3600)
        except httpx.HTTPError:
            return None
        items = index.get("directory", {}).get("item", [])
        xml_name = None
        for item in items:
            name = item.get("name", "")
            if name.lower().endswith(".xml") and item.get("type") in OWNERSHIP_FORMS:
                xml_name = name
                break
        if xml_name is None:
            for item in items:
                name = item.get("name", "")
                low = name.lower()
                if low.endswith(".xml") and "form4" in low.replace("-", "").replace("_", ""):
                    xml_name = name
                    break
        if xml_name is None:
            xmls = [
                i["name"]
                for i in items
                if i.get("name", "").lower().endswith(".xml")
                and not i["name"].lower().startswith("r")
            ]
            xml_name = xmls[0] if xmls else None
        if xml_name is None:
            return None
        xml_url = f"{ARCHIVES}/{filer_cik}/{acc_nodash}/{xml_name}"
        try:
            resp = await self._get(xml_url)
            parsed = parse_form4(resp.content, accession, filed_date)
        except (httpx.HTTPError, ET.ParseError):
            return None
        parsed["xml_url"] = xml_url
        parsed["source_url"] = f"{ARCHIVES}/{filer_cik}/{acc_nodash}/"
        self._store(key, parsed)
        return parsed

    async def latest_form4(self, days: int = 2, max_filings: int = 36) -> list[dict]:
        """Most recent ownership filings (Forms 3/4/5 incl. amendments)
        market-wide, via EDGAR full-text search with a forms=3,4,5 filter
        and no text query (returns all matches). Amendments supersede their
        originals in flatten()/dedupe_amendments()."""
        cache_key = f"latest:{days}:{max_filings}"
        cached = self._cached(cache_key, 180)
        if cached is not None:
            return cached
        today = date.today()
        hits: dict[str, dict] = {}
        for back in range(days):
            day = today - timedelta(days=back)
            for start in (0, 100):
                params = {
                    "dateRange": "custom",
                    "startdt": day.isoformat(),
                    "enddt": day.isoformat(),
                    "forms": FTS_FORMS,
                    "from": start,
                }
                try:
                    data = await self._get_json(
                        httpx.URL(FTS_URL, params=params).__str__(), 180
                    )
                except httpx.HTTPError:
                    data = None
                if not data:
                    break
                page = data.get("hits", {}).get("hits", [])
                for h in page:
                    acc = h["_id"].split(":")[0]
                    hits[acc] = {
                        "accession": acc,
                        "filed_date": h["_source"].get("file_date"),
                    }
                total = data.get("hits", {}).get("total", {}).get("value", 0)
                if start + len(page) >= total or not page:
                    break
        ordered = sorted(
            hits.values(),
            key=lambda h: (h["filed_date"] or "", h["accession"]),
            reverse=True,
        )[:max_filings]
        filings = await asyncio.gather(
            *(self.fetch_filing(h["accession"], h["filed_date"]) for h in ordered)
        )
        result = [f for f in filings if f]
        self._store(cache_key, result)
        return result

    def cache_timestamp(self, key: str) -> str | None:
        """Wall-clock ISO time at which a cache entry was stored (or None)."""
        hit = self._cache.get(key)
        if hit is None:
            return None
        age = time.monotonic() - hit[0]
        return (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()

    async def crawlers_dataset(
        self, days: int = 2, max_filings: int = 120
    ) -> tuple[list[dict], str | None]:
        """Deep market-wide pull that feeds all six crawlers.

        Returns (flattened transaction rows, dataset_fetched_at ISO string).
        Filing-level parses are shared with the other endpoints via the
        per-accession cache, so the deep pull only pays full price once.
        """
        filings = await self.latest_form4(days=days, max_filings=max_filings)
        fetched_at = self.cache_timestamp(f"latest:{days}:{max_filings}")
        return flatten(filings), fetched_at

    async def company_form4(self, cik: int, max_filings: int = 15) -> list[dict]:
        """Recent ownership filings (Forms 3/4/5 incl. /A) for one issuer,
        via the submissions API."""
        cache_key = f"company:{cik}:{max_filings}"
        cached = self._cached(cache_key, 300)
        if cached is not None:
            return cached
        subs = await self._get_json(SUBMISSIONS_URL.format(cik=cik), 300)
        recent = subs["filings"]["recent"]
        picks = []
        for i, form in enumerate(recent["form"]):
            if form in OWNERSHIP_FORMS:
                picks.append(
                    {
                        "accession": recent["accessionNumber"][i],
                        "filed_date": recent["filingDate"][i],
                    }
                )
            if len(picks) >= max_filings:
                break
        filings = await asyncio.gather(
            *(self.fetch_filing(p["accession"], p["filed_date"]) for p in picks)
        )
        result = [f for f in filings if f]
        self._store(cache_key, result)
        return result


def summarize(transactions: list[dict]) -> dict:
    """Summary computed strictly from the rows in view (open-market P/S only)."""
    buys = [t for t in transactions if t["code"] == "P" and t["value"]]
    sells = [t for t in transactions if t["code"] == "S" and t["value"]]
    buy_value = round(sum(t["value"] for t in buys), 2)
    sell_value = round(sum(t["value"] for t in sells), 2)
    return {
        "rows": len(transactions),
        "open_market_buy_count": len(buys),
        "open_market_buy_value": buy_value,
        "open_market_sell_count": len(sells),
        "open_market_sell_value": sell_value,
        "net_open_market_value": round(buy_value - sell_value, 2),
    }


def dedupe_amendments(filings: list[dict]) -> list[dict]:
    """Amendment supersession for a live pull: when a filing and its /A
    amendment are both present (same issuer + insider + period of report),
    only the amendment's version counts. With several amendments to the
    same original, the latest-filed amendment wins. Filings without a
    period of report cannot be linked and are left untouched."""
    groups: dict[tuple, list[dict]] = {}
    passthrough: list[dict] = []
    for f in filings:
        period = f.get("period_of_report")
        if not period:
            passthrough.append(f)
            continue
        key = (
            f.get("issuer_cik") or f.get("issuer_ticker") or f.get("issuer_name"),
            f.get("insider_cik") or f.get("insider_name"),
            period,
        )
        groups.setdefault(key, []).append(f)
    out = list(passthrough)
    for group in groups.values():
        amendments = [
            f for f in group if (f.get("form") or "").endswith("/A")
        ]
        if amendments:
            amendments.sort(key=lambda f: f.get("filed_date") or "")
            out.append(amendments[-1])
        else:
            out.extend(group)
    return out


def flatten(filings: list[dict]) -> list[dict]:
    rows = []
    for f in dedupe_amendments(filings):
        rows.extend(f["transactions"])
    rows.sort(
        key=lambda t: (t["filed_date"] or "", t["txn_date"] or ""),
        reverse=True,
    )
    return rows


# ---- the six crawlers ----------------------------------------------------
# Every slice below is computed server-side from the same parsed dataset —
# no slice ever invents rows the filings do not contain.

WHALE_MIN_VALUE = 1_000_000  # total value (USD) at/above which a trade is a "whale"

_CSUITE_PATTERNS = [
    re.compile(r"\bCEO\b", re.IGNORECASE),
    re.compile(r"\bCFO\b", re.IGNORECASE),
    re.compile(r"\bCOO\b", re.IGNORECASE),
    re.compile(r"Chief Executive", re.IGNORECASE),
    re.compile(r"Chief Financial", re.IGNORECASE),
    re.compile(r"Chief Operating", re.IGNORECASE),
]
_PRESIDENT_RE = re.compile(r"President", re.IGNORECASE)
_VICE_PRESIDENT_RE = re.compile(r"Vice President", re.IGNORECASE)


def is_csuite_title(title: str | None) -> bool:
    """True when an officer title is a C-suite title.

    Matches CEO / CFO / COO (as standalone abbreviations), Chief Executive,
    Chief Financial, Chief Operating, and President — but not Vice President
    (a VP title is not the top job). Directors and 10% owners carry no
    officer title and therefore never match.
    """
    if not title:
        return False
    if any(p.search(title) for p in _CSUITE_PATTERNS):
        return True
    if _PRESIDENT_RE.search(title) and not _VICE_PRESIDENT_RE.search(title):
        return True
    return False


def rank_active(rows: list[dict], limit: int = 10) -> list[dict]:
    """Issuers ranked by filing activity in the dataset: most transactions
    first, total reported value as the tiebreak."""
    by_issuer: dict[str, dict] = {}
    for t in rows:
        key = t.get("issuer_cik") or t.get("issuer_ticker") or t.get("issuer_name") or "?"
        agg = by_issuer.setdefault(
            key,
            {
                "issuer_cik": t.get("issuer_cik"),
                "issuer_ticker": t.get("issuer_ticker"),
                "issuer_name": t.get("issuer_name"),
                "txn_count": 0,
                "total_value": 0.0,
                "buy_count": 0,
                "sell_count": 0,
                "last_filed": None,
            },
        )
        agg["txn_count"] += 1
        if t.get("value") is not None:
            agg["total_value"] += t["value"]
        if t.get("code") == "P":
            agg["buy_count"] += 1
        elif t.get("code") == "S":
            agg["sell_count"] += 1
        filed = t.get("filed_date")
        if filed and (agg["last_filed"] is None or filed > agg["last_filed"]):
            agg["last_filed"] = filed
    ranked = sorted(
        by_issuer.values(),
        key=lambda a: (a["txn_count"], a["total_value"]),
        reverse=True,
    )
    for rank, agg in enumerate(ranked[:limit], start=1):
        agg["rank"] = rank
        agg["total_value"] = round(agg["total_value"], 2)
    return ranked[:limit]


def _slice(rows: list[dict]) -> dict:
    return {
        "count": len(rows),
        "transactions": rows,
        "summary": summarize(rows),
    }


def build_crawlers(rows: list[dict]) -> dict:
    """Compute all six crawler views from one flattened dataset."""
    buys = [t for t in rows if t["code"] == "P"]
    sells = [t for t in rows if t["code"] == "S"]
    # `value` is only ever set for non-derivative trades (shares x price as
    # reported), so the whale slice is automatically non-derivative only.
    whales = [
        t for t in rows if t.get("value") is not None and t["value"] >= WHALE_MIN_VALUE
    ]
    csuite = [t for t in rows if is_csuite_title(t.get("officer_title"))]
    active = rank_active(rows)
    return {
        "latest": _slice(rows),
        "buys": _slice(buys),
        "sells": _slice(sells),
        "whales": _slice(whales),
        "csuite": _slice(csuite),
        "active": {"count": len(active), "companies": active},
    }
