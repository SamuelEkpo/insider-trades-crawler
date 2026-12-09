# Insider Trades Crawler

**Bloomberg charges ~$25k a year. This crawler is free.**

A live terminal for **SEC Form 4 insider trades** — every purchase, sale, grant
and gift US company insiders are legally required to report, pulled straight
from SEC EDGAR public filings in near-real time.

## What it does

- **Latest market feed** — the most recent Form 4 transactions across all
  issuers, as they are filed.
- **Company search** — type a ticker or company name (e.g. `MSFT`) to see that
  issuer's recent insider transactions.
- **Filing detail** — click any row for the full filing: every transaction,
  footnotes as reported, and a link to the source document on EDGAR.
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
  - `GET /api/latest` — latest Form 4 transactions market-wide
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
