# Insider Trades Crawler

**Bloomberg charges ~$25k a year. This crawler is free.**

A live terminal for **SEC Form 4 insider trades** — every purchase, sale, grant
and gift US company insiders are legally required to report, pulled straight
from SEC EDGAR public filings in near-real time.

## What it does

- **Six live crawlers** — one deep EDGAR pull (the ~120 most recent Form 4
  filings market-wide), sliced six ways server-side. Switch with the F-key
  tabs (or number keys 1–6); every tab shows a live count, the view shows the
  dataset time, and the visible crawler auto-refreshes every 60 seconds:
  1. **F1 LATEST** — every transaction in the pull, newest first.
  2. **F2 BUYS** — open-market purchases only (transaction code `P`).
  3. **F3 SELLS** — open-market sales only (code `S`).
  4. **F4 WHALES** — single trades worth **$1,000,000 or more** (non-derivative
     rows with a computed value only).
  5. **F5 C-SUITE** — trades by officers whose title is CEO, CFO, COO, Chief
     Executive / Financial / Operating, or President (Vice Presidents and
     directors / 10% owners without such a title are excluded).
  6. **F6 ACTIVE** — issuers ranked by activity in the current pull
     (transaction count, then total value); click a row — or the Most Active
     sidebar panel — to load that company.
- **Company search** — type a ticker or company name (e.g. `MSFT`) to see that
  issuer's recent insider transactions. Search overrides the crawler view;
  click any crawler tab to go back.
- **Filing detail** — click any transaction row for the full filing: every
  transaction, footnotes as reported, and a link to the source document on
  EDGAR.
- **Honest summary strip** — open-market buy vs sell value computed only from
  the rows on screen. No fake stats, no mock data: every figure comes from a
  real filing.

Each row shows: filed date, transaction date, insider name and role
(officer / director / 10% owner), issuer and ticker, transaction code with its
official meaning (P = open-market purchase, S = sale, A = grant/award,
G = gift, M = option exercise, F = tax withholding, …), shares, price per
share, total value (shares × price, non-derivative trades) and shares owned
after the transaction.

## Data source

[SEC EDGAR](https://www.sec.gov/edgar) — free, official, no API key.
The app declares a proper User-Agent, stays well under EDGAR's 10 requests/sec
fair-access limit, and caches aggressively. Filings data is displayed as
reported.

## Stack

- **Backend:** FastAPI (Python) — `app/`
  - `GET /api/crawlers` — all six crawlers in one payload, computed from a
    single deep pull (query params: `days`, `max_filings`). Each slice
    carries its transactions, a summary, and a count; `active` carries the
    ranked issuer list. `dataset_fetched_at` reports when the underlying
    EDGAR data was actually pulled (slices share the `/api/latest` cache
    TTLs — 180 s for the market pull, 1 h per filing).
  - `GET /api/latest` — latest Form 4 transactions market-wide (shallow pull)
  - `GET /api/company/{ticker}` — one issuer's recent Form 4 transactions
  - `GET /api/companies?q=` — ticker/company resolution
  - `GET /api/filing/{accession}` — full parsed filing incl. footnotes
  - `GET /api/health`
- **Frontend:** single-page dark terminal UI — `site/index.html`
  (also served by the API at `/`, so the web service alone is a complete app)

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# open http://localhost:8000
```

## Deploy (Render free tier)

`render.yaml` is a ready blueprint: one web service (`insider-trades-api`)
plus one static site (`insider-trades-crawler`) whose `/api/*` requests are
rewritten to the API service. In the Render dashboard: **New → Blueprint →
connect this repo → Apply**. Both services auto-deploy on every push to
`main`.

## Roadmap

- **Fast-follow:** "Ask this filing" — AI Q&A over a filing's contents (the
  feature demoed in the reference video), grounded strictly in the filing text.

---

Data: SEC EDGAR public filings. For information only — not financial advice.
Built by Sterling Technologies.
