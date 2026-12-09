# Sterling Trade Bot

**Samuel's personal SEC Form 4 insider-trading terminal.**
(Bloomberg charges ~$25k a year for this data. EDGAR gives it away.)

Every purchase, sale, grant and gift US company insiders are legally
required to report, pulled from SEC EDGAR public filings — live, and now
also stored, so the platform remembers months of history instead of only
the latest pull.

> **Open access.** The terminal is publicly accessible — no login
> (the single-user gate still exists in `app/auth.py` but is disabled;
> see "Front door + access gate" below).

## What it does

- **Six live crawlers** (home screen) — computed server-side from one deep
  EDGAR pull: **F1 Latest**, **F2 Buys** (code P), **F3 Sells** (code S),
  **F4 Whales** (single trades ≥ $1M), **F5 C-Suite** (CEO / CFO / COO /
  President / Chief titles), **F6 Most Active** issuers. Auto-refresh 60s.
- **Spider webs** (home screen, TABLE / SPIDER WEB toggle) — one animated
  web per crawler, spun from that crawler's own live rows: company nodes
  (the biggest at the hub), insider nodes on the outer ring, and a strand
  only where the filings link that insider to that company (green =
  buy-dominant, red = sell-dominant, amber = mixed). A slice with no
  linked trades shows an honest empty web. Clicking a node opens its
  company page or insider profile.
- **Company search** — ticker or company name (e.g. `MSFT`) shows that
  issuer's recent live filings; clicking a company name anywhere opens its
  **stored company page**.
- **Company pages** (`#/company/MSFT`) — from the database: totals by
  transaction type, an activity timeline by month, top insiders, and the
  recent stored transactions.
- **Insider profiles** (`#/insider/…`) — click any insider name: their full
  cross-company history in the store, per-company breakdown and totals.
- **Screen** (`#/screen`) — filter the whole stored history by transaction
  type, minimum value, C-suite / officers only, date range, ticker /
  company / insider text, and sector (sector is populated from EDGAR
  submissions data where loaded).
- **Watchlist + alerts** — watch issuers and insiders; when ingestion
  stores a new filing that matches, an alert is generated in-app
  (`#/alerts`, NEW badge until seen). *Email alerts are the next step and
  are not built yet.*
- **Filing detail + Ask this filing** — click any row for the full parsed
  filing with footnotes. The filing view has an AI question box, grounded
  only in that filing's content, when an AI provider key is configured
  (see below); otherwise it honestly reports that AI is not configured.
- **Honest summary strips everywhere** — buy vs sell values computed only
  from the rows in view. No fake stats, no mock data: every figure comes
  from a real filing, shown exactly as reported. "Value" is shares × price
  per share as reported, for non-derivative trades only.

## Front door + access gate

The site root (`/`) is a **public landing page** — it carries no live
data (its tape is static illustrative content baked into the HTML) and
its buttons lead straight to the terminal at **`/app.html`**.

**The gate is DISABLED** (2026-12-09, on Samuel's instruction):
`AUTH_ENABLED = False` in `app/auth.py`, so every endpoint serves without
a session and there is no sign-in page. To restore the single-user gate,
set `AUTH_ENABLED = True` there — with both variables below set on the
API service, the terminal plus every data endpoint (everything except
the landing page, the login flow and `/api/health`) will again require
the single login:

| Variable | Purpose |
|---|---|
| `TRADEBOT_USERNAME` | the one username |
| `TRADEBOT_PASSWORD` | the one password (hashed before comparison; sessions are HMAC-signed cookies — changing the password invalidates all sessions) |

If either variable is absent the gate is **off** — that mode is for local
development only.

## Data engine

- **Store:** Postgres in production (`DATABASE_URL`, Neon), with tables for
  issuers, insiders, transactions (deduplicated on accession + transaction
  index), watchlist, alerts and ingestion state. Local dev falls back to
  SQLite automatically when `DATABASE_URL` is unset; the schema is
  Postgres-compatible by construction.
- **Backfill (first run):** the most recent ~5,000 Form 4 filings
  market-wide (tunable: `BACKFILL_TARGET_FILINGS`, `BACKFILL_MAX_DAYS`),
  plus deep history (up to `INGEST_COMPANY_CAP`, default 400 filings each)
  for a starter large-cap list: MSFT, AAPL, NVDA, AMZN, META, TSLA, GOOG,
  JPM, XOM, LLY.
- **Catch-up:** on startup and then every `CATCHUP_INTERVAL_MIN` minutes
  (default 15) *while the service is awake*, ingestion fetches filings from
  the last few days and dedupes them into the store. Render's free tier
  sleeps when idle — this is deliberately a **catch-up on wake** design,
  not a pretend 24/7 daemon: nothing is missed, it is simply fetched when
  the service next wakes.
- **Data source:** [SEC EDGAR](https://www.sec.gov/edgar) — free, official,
  no API key. Declared User-Agent, serialized pacing well under EDGAR's
  10 requests/sec fair-access limit, aggressive caching.

## Ask this filing (AI)

Env-gated, first match wins:

| Variable | Purpose |
|---|---|
| `OPENROUTER_API_KEY` | OpenRouter key (`OPENROUTER_MODEL` optional, default `openai/gpt-oss-120b:free`) |
| `GEMINI_API_KEY` | Google Gemini key (`GEMINI_MODEL` optional, default `gemini-2.0-flash`) |

With neither key set, the question box shows an honest "AI not configured"
state — answers are never fabricated locally.

## Stack

- **Backend:** FastAPI (Python) — `app/`
  - Live: `GET /api/latest`, `GET /api/crawlers`, `GET /api/companies`,
    `GET /api/company/{ticker}`, `GET /api/filing/{accession}`,
    `POST /api/filing/{accession}/ask`, `GET /api/health`
  - Stored: `GET /api/db/company/{ticker}`, `GET /api/db/insider/{key}`,
    `GET /api/db/insiders?q=`, `GET /api/screen`, `GET /api/stats`
  - Personal: `GET|POST /api/watchlist`, `DELETE /api/watchlist/{id}`,
    `GET /api/alerts`, `POST /api/alerts/seen`,
    `POST /api/login`, `POST /api/logout`, `GET /api/me`
- **Frontend:** single-page dark terminal UI (Bloomberg density × neon
  buy/sell semantics) — the terminal is `site/app.html`, the public
  landing page is `site/index.html`. (There is no login page — the gate
  is disabled; see above.)
  The API service serves the same UI at `/`, so it is a complete app on
  its own; the static site is the public entry point and proxies `/api/*`.

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# open http://localhost:8000 — gate is off unless TRADEBOT_* are set;
# the store is a local SQLite file (tradebot.db) unless DATABASE_URL is set.
```

## Deploy (Render free tier)

`render.yaml` is a ready blueprint: one web service (`insider-trades-api`)
plus one static site (`insider-trades-crawler`) whose `/api/*` requests are
rewritten to the API service. Both auto-deploy on every push to `main`.

**Set on the API service** (dashboard → Environment):

- `DATABASE_URL` — Neon Postgres connection string *(required — without
  it the API falls back to an ephemeral local SQLite file)*
- `TRADEBOT_USERNAME`, `TRADEBOT_PASSWORD` — the login *(required)*
- `OPENROUTER_API_KEY` or `GEMINI_API_KEY` — optional, for Ask this filing

Note: on the static-site deployment the terminal's HTML shell
(`app.html`) itself is served by Render's static host; the gate is
enforced by the API on every data call, and the UI redirects to the
login page before rendering any data. Pages served by the API service
are gated end-to-end (an unauthenticated hit on `/app.html` there
redirects to the login page).
