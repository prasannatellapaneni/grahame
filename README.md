# Graham Number Screener (Nasdaq)

A small Vercel app that pulls every Nasdaq-listed stock, computes Benjamin Graham's
number from public SEC filings, and shows the results on a dashboard:

- **Calculator**: type EPS, book value per share (BVPS) and price, or look up a ticker
- **Price vs Graham number** scatter chart (log scales; click a dot to load that stock)
- **Top 20 margins of safety**, **median price ÷ Graham number by sector**, and a
  **distribution** chart
- **Sortable table** with filters (sector, market cap, below-Graham only, Graham's
  defensive screen of P/E ≤ 15 and P/B ≤ 1.5) and a **CSV download**

```
Graham number    = √(22.5 × EPS × BVPS)          (only defined when EPS > 0 and BVPS > 0)
Margin of safety = (Graham number − price) ÷ Graham number
```

## Data sources (all free and public, no API keys)

| What | Source |
|---|---|
| Prices, market cap, sector, industry | Nasdaq screener API (`api.nasdaq.com`): all Nasdaq stocks in one call, delayed quotes |
| Ticker → SEC CIK | `sec.gov/files/company_tickers_exchange.json` |
| EPS, stockholders' equity | SEC EDGAR XBRL **frames** API (`data.sec.gov`): one call returns a concept for every filer |

- **EPS** is trailing twelve months (latest fiscal year + quarters since − same quarters
  a year earlier), using diluted EPS and falling back to basic. If the quarters
  aren't all there, it uses the latest fiscal year and the table marks it **FY**.
- **BVPS** = latest reported stockholders' equity (parent) ÷ shares implied by
  market cap / price.
- Rows where price and Graham number differ by more than 20×–50× are flagged
  **check**. These are usually share-class or reporting mismatches. They're hidden by default.

## Deploy to Vercel

1. Put this folder in a GitHub repo (or run `npx vercel` inside it).
2. In Vercel: **Add New → Project → import the repo**. Framework preset: **Other**.
   There's no build step.
3. **Settings → Environment Variables**: add
   `SEC_USER_AGENT = YourName your@email.com`.
   The SEC requires a contact in the User-Agent header and may block requests without one.
4. Deploy and open the URL.

The first visit builds the dataset, which takes about 10–30 s (around 40 SEC requests
plus one Nasdaq request). The response is cached on Vercel's CDN for 12 hours
(`s-maxage`) and served stale while it refreshes, so later visits are instant.
**No database is needed.** Change the cache time with the `CACHE_SECONDS` env var.

API: `GET /api/data` returns the full dataset; `GET /api/data?ticker=AAPL` returns one stock.

## Run locally

Requires Python 3.9+ (standard library only).

```bash
python dev_server.py          # live data
python dev_server.py --mock   # offline, synthetic data run through the real pipeline
# open http://localhost:8000

python api/data.py > data.json   # dump the dataset to a file
```

## Limitations

- **Foreign filers** (20-F / 40-F, IFRS) have no US-GAAP facts in EDGAR, so most ADRs
  show no Graham number. Banks and REITs are included, but the Graham number suits
  them less well.
- **Nasdaq's API** is unofficial and sometimes rate-limits cloud IPs. If it fails,
  the app still loads the SEC's list of Nasdaq companies with fundamentals but
  without prices, and shows a warning.
- Per-share figures across multiple share classes (e.g. GOOG/GOOGL) are approximate.
- For research only. This is not investment advice.

## Files

```
api/data.py           serverless function: fetch, compute, return JSON
index.html            dashboard (vanilla JS + Chart.js)
vendor/chart.umd.min.js  Chart.js 4.6, bundled so there's no CDN dependency
vercel.json           function timeout (60 s)
dev_server.py         local server, with --mock mode
```
