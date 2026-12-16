# Graham Number Screener (Nasdaq)

A small Vercel app that pulls every Nasdaq-listed stock, computes Benjamin Graham's
number and his growth-based intrinsic value from public SEC filings, and shows the
results on a dashboard:

- **Calculator**: type EPS, book value per share (BVPS), price, growth and bond yield,
  or look up a ticker
- **Price vs Graham number** scatter chart (log scales; click a dot to load that stock)
- **Top 20 margins of safety**, **median price ÷ Graham number by sector**, and a
  **distribution** chart
- **Sortable table** with filters (sector, market cap, below Graham number or Graham
  value, Graham's defensive screen of P/E ≤ 15 and P/B ≤ 1.5) and a **CSV download**

```
Graham number    = √(22.5 × EPS × BVPS)          (only defined when EPS > 0 and BVPS > 0)
Graham value     = EPS × (8.5 + 2g) × 4.4 ÷ Y    (revised 1974 formula; only when EPS > 0)
Margin of safety = (Graham number or value − price) ÷ (Graham number or value)
```

The two answer different questions. The **Graham number** is the most a defensive
investor should pay (22.5 = P/E 15 × P/B 1.5). The **Graham value** is an intrinsic
value that rewards growth: 8.5 is the fair P/E for a no-growth company, `g` is the
expected yearly EPS growth in %, 4.4 is the Aaa bond yield when Graham wrote it, and
`Y` is today's Aaa yield.

## Data sources (all free and public, no API keys)

| What | Source |
|---|---|
| Prices, market cap, sector, industry | Nasdaq screener API (`api.nasdaq.com`): all Nasdaq stocks in one call, delayed quotes |
| Ticker → SEC CIK | `sec.gov/files/company_tickers_exchange.json` |
| EPS, stockholders' equity, cash flows | SEC EDGAR XBRL **frames** API (`data.sec.gov`): one call returns a concept for every filer |
| Aaa corporate bond yield (`Y`) | FRED series `DAAA` (daily), falling back to `AAA` (monthly) |

- **EPS** is trailing twelve months (latest fiscal year + quarters since − same quarters
  a year earlier), using diluted EPS and falling back to basic. If the quarters
  aren't all there, it uses the latest fiscal year and the table marks it **FY**.
- **Lifecycle stage** (Dickinson 2011) comes from the signs of operating, investing
  and financing cash flow in the latest fiscal year (the total, or continuing
  operations if that's all the company reports):

  | Operating | Investing | Financing | Stage |
  |---|---|---|---|
  | − | − | + | Introduction |
  | + | − | + | Growth |
  | + | − | − | Mature |
  | − | + | + or − | Decline |
  | any other combination | | | Shake-out |

  There's a stage filter, a table column (hover a cell to see the three cash flows) and a
  chart of median price ÷ Graham number per stage (click a bar to filter). Companies
  without a US-GAAP cash-flow statement (mostly foreign filers) are **Unclassified**.
- **Score** (0–9) is the number of these checks a stock passes, mostly Graham's
  defensive-investor criteria. The table sorts by it by default (ties ranked by margin of
  safety), and there's a **minimum score** filter. Hover over a score, or click a row, to
  see which checks passed. The checks are the `CHECKS` list in `index.html`; edit it to
  change them.
  1. Price below Graham number
  2. Price below Graham value
  3. P/E ≤ 15
  4. P/B ≤ 1.5
  5. EPS growth ≥ 3%/yr (Graham asked for +⅓ over 10 years)
  6. Positive EPS in every fiscal year on file, with 5+ years on file
  7. Positive operating cash flow
  8. Growth or Mature lifecycle stage
  9. Market cap ≥ $2B

  Rows flagged **check**, or with no price, get no score. Banks and insurers tend to
  score high because they trade near book value. Use the sector filter to compare like
  with like.
- **Bonds are excluded.** Exchange-traded notes, debentures and bonds are dropped:
  any name with one of those words plus a coupon (`%`) or a maturity (`due`), e.g.
  *"… 7.75% Notes due 2028"*. They share the issuer's CIK, so they would otherwise get
  the issuer's EPS and book value and a meaningless Graham number.
- **Depositary shares are excluded** for the same reason: preferred depositary shares
  and ADRs/ADSs ("Depositary/Depository Shares", or a standalone "ADS"/"ADR" in the
  name). One depositary share is a fraction or multiple of an underlying share, so
  its price doesn't line up with per-share EPS and book value.
- **Other issues of the same company are excluded by ticker.** A 5-letter ticker is dropped
  when its 4-letter root is listed by the same SEC filer (same CIK) and its 5th letter is
  a Nasdaq non-common suffix: G/H/I convertible debt, M/N/O/P preferred, R rights,
  U units, V when-issued, W warrants, Y ADR, Z misc. This catches GOOGM/GOOGN
  (Alphabet), METAM (Meta) and TMUSI (T-Mobile), whose names don't always say they're
  debt, while keeping share classes like GOOG/GOOGL. On the current SEC list this
  removes about 720 of about 4,330 Nasdaq tickers, mostly SPAC warrants and units.
- **BVPS** = latest reported stockholders' equity (parent) ÷ shares implied by
  market cap / price.
- **g** = compound annual growth of fiscal-year EPS, from the year closest to 5 years
  before the latest one (2.5–6.5 years back) to the latest. Both years must have
  positive EPS. Graham meant *expected* growth over the next 7–10 years, so past growth is only a stand-in. It's
  capped to **0–15%** (table tag **cap**) because the formula gets out of hand at high
  growth. The calculator uses whatever `g` you type, with no cap.
- **Y**: if FRED can't be reached, the app uses 4.4% and shows a warning. That turns
  the formula into Graham's original `EPS × (8.5 + 2g)`. Set the `AAA_YIELD` env var
  (e.g. `5.3`) to pin the yield and skip the lookup.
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

The first visit builds the dataset, which takes about 10–30 s (around 60 SEC requests
plus one Nasdaq request and one FRED request). The response is cached on Vercel's CDN for 12 hours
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
- **Growth across stock splits**: SEC frames return EPS as last reported. Older
  years may not be adjusted for a later split, which distorts `g`. The 0–15% cap
  limits the damage, but check `g` before trusting a Graham value.
- For research only. This is not investment advice.

## Files

```
api/data.py           serverless function: fetch, compute, return JSON
index.html            dashboard (vanilla JS + Chart.js)
vendor/chart.umd.min.js  Chart.js 4.6, bundled so there's no CDN dependency
vercel.json           function timeout (60 s)
dev_server.py         local server, with --mock mode
```
