"""
Graham Number screener: data endpoint (Vercel Python serverless function).

GET /api/data  ->  JSON with every Nasdaq-listed stock, its price, EPS, book value
per share and Graham number.

Public data sources (no API keys needed):
  * Nasdaq stock screener API   - prices, market cap, sector, industry (one call)
  * SEC EDGAR company_tickers    - ticker -> CIK map
  * SEC EDGAR XBRL "frames" API  - EPS and stockholders' equity for every filer,
                                   one call per concept per period
  * FRED (St. Louis Fed)         - Moody's Aaa corporate bond yield

Graham number = sqrt(22.5 x EPS x BVPS), defined only when EPS > 0 and BVPS > 0.
Graham value  = EPS x (8.5 + 2g) x 4.4 / Y   (revised 1974 intrinsic-value formula)
                g = EPS growth rate in %, Y = current Aaa corporate bond yield in %.

Only the Python standard library is used, so no requirements.txt is needed.
The response is cached on Vercel's CDN (s-maxage), so the slow build runs at
most a few times a day; no database is required.
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import statistics
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

# SEC asks every client to identify itself with a name and contact e-mail.
# Set SEC_USER_AGENT in Vercel -> Project -> Settings -> Environment Variables.
SEC_UA = os.environ.get("SEC_USER_AGENT", "GrahamScreener admin@example.com")
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
CACHE_SECONDS = int(os.environ.get("CACHE_SECONDS", "43200"))  # 12 h on the CDN
TIMEOUT = 25

NASDAQ_URL = (
    "https://api.nasdaq.com/api/screener/stocks"
    "?tableonly=true&limit=10000&offset=0&download=true&exchange=nasdaq"
)
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
FRAME_URL = "https://data.sec.gov/api/xbrl/frames/{tax}/{tag}/{unit}/{period}.json"
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"

# Graham's revised formula. g is the historical EPS growth (CAGR, in %), clamped
# because the formula explodes with high growth; Graham himself warned against
# growth assumptions above the mid-teens.
GRAHAM_BASE_PE = 8.5
GRAHAM_BASE_YIELD = 4.4  # Aaa yield when Graham published the revised formula
GROWTH_MIN, GROWTH_MAX = 0.0, 15.0
GROWTH_YEARS = 5  # target lookback for the EPS CAGR
AAA_YIELD_ENV = os.environ.get("AAA_YIELD")  # e.g. "5.3" to skip the FRED lookup

# Exchange-traded debt ("baby bonds"), e.g. "Gladstone Capital Corp 7.75% Notes due 2028".
# These share the issuer's CIK, so they would inherit its EPS and book value and get
# a meaningless Graham number. Requires a debt word plus a coupon (%) or maturity (due).
DEBT_WORD = re.compile(r"\b(notes?|debentures?|bonds?)\b", re.I)
DEBT_TERMS = re.compile(r"\d%|\bdue\b", re.I)


# Depositary shares: preferred depositary shares and ADRs/ADSs. One depositary share
# is a fraction or multiple of an underlying share, so per-share EPS and book value
# don't line up with its price. "ADS"/"ADR" must stand alone (not "ADS-TEC Energy").
DEPOSITARY = re.compile(r"\bdeposit[ao]ry\b|(?<![\w-])AD[RS]s?(?![\w-])", re.I)


# Nasdaq's 5th-letter ticker suffixes for non-common securities: G/H/I convertible debt,
# M/N/O/P preferred, R rights, U units, V when-issued, W warrants, Y ADR, Z misc.
# A and B (share classes) and L (used for share classes, e.g. GOOGL) are kept.
NON_COMMON_SUFFIX = set("GHIMNOPRUVWYZ")


def is_sibling_security(ticker: str, tickers: dict) -> bool:
    """
    True for a 5-letter ticker with a non-common suffix whose 4-letter root is listed
    by the same company, e.g. GOOGM / GOOGN next to GOOG. Catches issues whose names
    don't say what they are (and the SEC fallback list, where every name is the issuer's).
    """
    t = norm_ticker(ticker)
    if len(t) != 5 or t[4] not in NON_COMMON_SUFFIX:
        return False
    me, root = tickers.get(t), tickers.get(t[:4])
    return bool(me and root and me["cik"] == root["cik"])


def is_excluded(name: str) -> bool:
    """True for listings that aren't common stock: exchange-traded debt and depositary shares."""
    if DEBT_WORD.search(name) and DEBT_TERMS.search(name):
        return True
    return bool(DEPOSITARY.search(name))

EPS_TAGS = ["EarningsPerShareDiluted", "EarningsPerShareBasic"]
EQUITY_TAGS = [
    "StockholdersEquity",
    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
]
# Annual cash-flow totals for the lifecycle stage; some filers only report the
# continuing-operations version.
CF_TAGS = {
    part: [f"NetCashProvidedByUsedIn{part}Activities", f"NetCashProvidedByUsedIn{part}ActivitiesContinuingOperations"]
    for part in ("Operating", "Investing", "Financing")
}
STAGES = ["Introduction", "Growth", "Mature", "Shake-out", "Decline"]


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def http_get(url: str, headers: dict, retries: int = 2, timeout: float = TIMEOUT):
    """GET a URL and return the body bytes. Returns None on 404."""
    hdrs = {"Accept-Encoding": "gzip", **headers}
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            last_err = e
            if e.code in (429, 503):
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        except Exception as e:  # timeouts, resets
            last_err = e
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"{url}: {last_err}")


def http_json(url: str, headers: dict, retries: int = 2):
    """GET a URL and parse JSON. Returns None on 404."""
    raw = http_get(url, headers, retries)
    return None if raw is None else json.loads(raw)


def sec_json(url: str):
    return http_json(url, {"User-Agent": SEC_UA, "Accept": "application/json"})


def nasdaq_json(url: str):
    return http_json(
        url,
        {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://www.nasdaq.com",
            "Referer": "https://www.nasdaq.com/",
        },
    )


# --------------------------------------------------------------------------- #
# Parsing helpers
# --------------------------------------------------------------------------- #
def num(s):
    """'$1,234.50' / '-0.5%' / '' -> float | None"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).replace("$", "").replace(",", "").replace("%", "").strip()
    if s in ("", "NA", "N/A", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def norm_ticker(t: str) -> str:
    return t.strip().upper().replace("/", "-").replace(".", "-")


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date() if s else None


def r(x, nd=2):
    return None if x is None or not math.isfinite(x) else round(x, nd)


# --------------------------------------------------------------------------- #
# Period selection
# --------------------------------------------------------------------------- #
def recent_quarters(today: date, n: int):
    """Last n completed calendar quarters, newest first, as (year, q)."""
    y, q = today.year, (today.month - 1) // 3  # q = current quarter - 1
    if q == 0:
        y, q = y - 1, 4
    out = []
    for _ in range(n):
        out.append((y, q))
        q -= 1
        if q == 0:
            y, q = y - 1, 4
    return out


def frame_plan(today: date):
    quarters = recent_quarters(today, 10)
    # enough fiscal years for a ~5-year EPS growth rate
    years = [today.year - i for i in range(GROWTH_YEARS + 2)]
    return {
        "annual": [f"CY{y}" for y in years],
        "quarterly": [f"CY{y}Q{q}" for y, q in quarters],
        "instant": [f"CY{y}Q{q}I" for y, q in quarters[:4]],
        "cashflow": [f"CY{y}" for y in years[:2]],
    }


# --------------------------------------------------------------------------- #
# Fundamentals from SEC frames
# --------------------------------------------------------------------------- #
def fetch_frame(tax, tag, unit, period):
    data = sec_json(FRAME_URL.format(tax=tax, tag=tag, unit=unit, period=period))
    return period, (data or {}).get("data", [])


def ttm_from_facts(annuals, quarters):
    """
    annuals / quarters: lists of dicts with start, end (date) and val.
    TTM = latest fiscal year + quarters reported after it - same quarters a year
    earlier. Falls back to the fiscal-year figure when quarters are incomplete.
    Returns (value, basis, period_end) or None.
    """
    if not annuals:
        return None
    a = max(annuals, key=lambda f: f["end"])
    after = [q for q in quarters if q["start"] >= a["end"] - timedelta(days=7)]
    if not after:
        return a["val"], "FY", a["end"]
    total = a["val"]
    for q in after:
        target = q["end"] - timedelta(days=364)
        prior = [p for p in quarters if abs((p["end"] - target).days) <= 12]
        if not prior:
            return a["val"], "FY", a["end"]
        total += q["val"] - prior[0]["val"]
    return total, "TTM", max(q["end"] for q in after)


def eps_growth(annuals):
    """
    EPS compound annual growth rate in %, from the fiscal year closest to
    GROWTH_YEARS before the latest one (2.5-6.5 years back) to the latest.
    Only defined when both endpoints are positive. Returns (g, years) or None.
    """
    if len(annuals) < 2:
        return None
    a = max(annuals, key=lambda f: f["end"])
    if a["val"] <= 0:
        return None
    best = None
    for b in annuals:
        span = (a["end"] - b["end"]).days / 365.25
        if 2.5 <= span <= 6.5 and b["val"] > 0:
            if best is None or abs(span - GROWTH_YEARS) < abs(best[1] - GROWTH_YEARS):
                best = (b, span)
    if not best:
        return None
    b, span = best
    return ((a["val"] / b["val"]) ** (1 / span) - 1) * 100, span


def lifecycle_stage(op: float, inv: float, fin: float) -> str:
    """
    Dickinson (2011) firm life-cycle stage from the signs of operating, investing
    and financing cash flow:
        Introduction  - - +     Growth  + - +     Mature  + - -
        Decline       - + any   Shake-out: every other combination
    """
    o, i, f = op > 0, inv > 0, fin > 0
    if not o and not i and f:
        return "Introduction"
    if o and not i:
        return "Growth" if f else "Mature"
    if not o and i:
        return "Decline"
    return "Shake-out"


def stage_from_cashflows(parts):
    """
    parts: {"Operating"|"Investing"|"Financing": {end: {tag: val}}}.
    Uses the latest fiscal year with all three totals. Returns
    (stage, end, op, inv, fin) or None.
    """
    if len(parts) < 3:
        return None
    ends = set.intersection(*(set(v) for v in parts.values()))
    if not ends:
        return None
    end = max(ends)
    vals = []
    for part, tags in CF_TAGS.items():
        by_tag = parts[part][end]
        vals.append(next(by_tag[t] for t in tags if t in by_tag))  # prefer the total over continuing ops
    return (lifecycle_stage(*vals), end, *vals)


def load_fundamentals(today: date):
    plan = frame_plan(today)
    jobs = []
    for tag in EPS_TAGS:
        for p in plan["annual"] + plan["quarterly"]:
            jobs.append(("eps", tag, "us-gaap", tag, "USD-per-shares", p))
    for tag in EQUITY_TAGS:
        for p in plan["instant"]:
            jobs.append(("eq", tag, "us-gaap", tag, "USD", p))
    for p in plan["instant"]:
        jobs.append(("sh", "shares", "dei", "EntityCommonStockSharesOutstanding", "shares", p))
    for part, tags in CF_TAGS.items():
        for tag in tags:
            for p in plan["cashflow"]:
                jobs.append(("cf", part, "us-gaap", tag, "USD", p))

    results = {}
    errors = []

    def run(job):
        kind, key, tax, tag, unit, p = job
        try:
            return job, fetch_frame(tax, tag, unit, p)[1]
        except Exception as e:
            errors.append(str(e)[:200])
            return job, []

    # SEC fair-access limit is 10 requests/second; 6 workers stays well under it.
    with ThreadPoolExecutor(max_workers=6) as ex:
        for job, rows in ex.map(run, jobs):
            results[job] = rows

    # eps facts: cik -> tag -> {"annual": [...], "quarterly": [...]}
    eps = {}
    equity = {}  # cik -> tag -> (end, val)
    shares = {}  # cik -> (end, val)
    cashflow = {}  # cik -> part -> end -> tag -> val
    for (kind, key, tax, tag, unit, p), rows in results.items():
        for row in rows:
            cik = int(row["cik"])
            if kind == "eps":
                f = {"start": parse_date(row.get("start")), "end": parse_date(row["end"]), "val": float(row["val"])}
                if f["start"] is None:
                    continue
                bucket = "quarterly" if "Q" in p else "annual"
                eps.setdefault(cik, {}).setdefault(key, {"annual": [], "quarterly": []})[bucket].append(f)
            elif kind == "eq":
                end = parse_date(row["end"])
                cur = equity.setdefault(cik, {}).get(key)
                if cur is None or end > cur[0]:
                    equity[cik][key] = (end, float(row["val"]))
            elif kind == "cf":
                if not row.get("start"):
                    continue
                end = parse_date(row["end"])
                cashflow.setdefault(cik, {}).setdefault(key, {}).setdefault(end, {})[tag] = float(row["val"])
            else:
                end = parse_date(row["end"])
                cur = shares.get(cik)
                if cur is None or end > cur[0]:
                    shares[cik] = (end, float(row["val"]))

    eps_out = {}
    growth_out = {}  # cik -> (g %, years), from the same EPS tag as eps_out
    stability_out = {}  # cik -> (fiscal years reported, years with EPS > 0)
    for cik, by_tag in eps.items():
        for tag in EPS_TAGS:  # diluted first
            if tag in by_tag:
                annuals = by_tag[tag]["annual"]
                res = ttm_from_facts(annuals, by_tag[tag]["quarterly"])
                if res:
                    eps_out[cik] = res
                    g = eps_growth(annuals)
                    if g:
                        growth_out[cik] = g
                    stability_out[cik] = (len(annuals), sum(1 for f in annuals if f["val"] > 0))
                    break

    eq_out = {}
    for cik, by_tag in equity.items():
        for tag in EQUITY_TAGS:
            if tag in by_tag:
                eq_out[cik] = by_tag[tag]
                break

    stage_out = {}  # cik -> (stage, end, op, inv, fin)
    for cik, parts in cashflow.items():
        res = stage_from_cashflows(parts)
        if res:
            stage_out[cik] = res

    return eps_out, growth_out, stability_out, eq_out, shares, stage_out, plan, errors


# --------------------------------------------------------------------------- #
# Aaa corporate bond yield (Y in Graham's formula)
# --------------------------------------------------------------------------- #
def load_aaa_yield():
    """Latest Moody's Aaa corporate bond yield in %, as (value, as_of, source)."""
    if AAA_YIELD_ENV:
        return float(AAA_YIELD_ENV), None, "AAA_YIELD environment variable"
    hdrs = {"User-Agent": BROWSER_UA, "Accept": "text/csv"}
    last_err = None
    for series in ("DAAA", "AAA"):  # daily, then monthly
        try:
            raw = http_get(FRED_URL.format(series=series), hdrs, retries=1, timeout=10)
            rows = [ln.split(",") for ln in (raw or b"").decode().splitlines()[1:]]
            vals = [(row[0], num(row[1])) for row in rows if len(row) == 2 and num(row[1])]
            if vals:
                return vals[-1][1], vals[-1][0], f"FRED {series} (Moody's Aaa corporate bond yield)"
        except Exception as e:
            last_err = e
    raise RuntimeError(f"FRED Aaa yield unavailable: {last_err}")


# --------------------------------------------------------------------------- #
# Universe and prices
# --------------------------------------------------------------------------- #
def load_sec_tickers():
    data = sec_json(SEC_TICKERS_URL)
    fields = data["fields"]
    i_cik, i_name, i_t, i_ex = (fields.index(k) for k in ("cik", "name", "ticker", "exchange"))
    m = {}
    for row in data["data"]:
        m[norm_ticker(row[i_t])] = {"cik": int(row[i_cik]), "name": row[i_name], "exchange": row[i_ex]}
    return m


def load_nasdaq():
    data = nasdaq_json(NASDAQ_URL)
    rows = ((data or {}).get("data") or {}).get("rows") or []
    out = []
    for row in rows:
        if is_excluded(row.get("name") or ""):
            continue
        out.append(
            {
                "t": row.get("symbol", "").strip(),
                "n": (row.get("name") or "").strip(),
                "price": num(row.get("lastsale")),
                "chgPct": num(row.get("pctchange")),
                "mcap": num(row.get("marketCap")),
                "vol": num(row.get("volume")),
                "sector": (row.get("sector") or "").strip() or "Unclassified",
                "industry": (row.get("industry") or "").strip(),
                "country": (row.get("country") or "").strip(),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# Build the dataset
# --------------------------------------------------------------------------- #
def build_dataset(today: date | None = None):
    t0 = time.time()
    today = today or datetime.now(timezone.utc).date()
    warnings = []

    with ThreadPoolExecutor(max_workers=4) as ex:
        f_tick = ex.submit(load_sec_tickers)
        f_nas = ex.submit(load_nasdaq)
        f_fun = ex.submit(load_fundamentals, today)
        f_aaa = ex.submit(load_aaa_yield)
        tickers = f_tick.result()
        try:
            quotes = f_nas.result()
        except Exception as e:
            quotes = []
            warnings.append(f"Nasdaq quotes unavailable ({str(e)[:120]}); showing SEC-listed Nasdaq companies without prices.")
        eps, growth, stability, equity, shares_dei, stages, plan, frame_errors = f_fun.result()
        try:
            aaa, aaa_date, aaa_source = f_aaa.result()
        except Exception as e:
            aaa, aaa_date, aaa_source = GRAHAM_BASE_YIELD, None, "fallback"
            warnings.append(
                f"Aaa bond yield unavailable ({str(e)[:120]}); Graham values use {GRAHAM_BASE_YIELD}%, "
                "which reduces to Graham's original 1962 formula. Set AAA_YIELD to override."
            )

    if frame_errors:
        warnings.append(f"{len(frame_errors)} SEC frame request(s) failed; some fundamentals may be missing.")

    if not quotes:  # fallback universe: SEC's list of Nasdaq tickers
        quotes = [
            {"t": t, "n": v["name"], "price": None, "chgPct": None, "mcap": None, "vol": None,
             "sector": "Unclassified", "industry": "", "country": ""}
            for t, v in tickers.items() if v["exchange"] == "Nasdaq"
        ]
    quotes = [q for q in quotes if not is_sibling_security(q["t"], tickers)]

    stocks = []
    for q in quotes:
        info = tickers.get(norm_ticker(q["t"]))
        cik = info["cik"] if info else None
        price, mcap = q["price"], q["mcap"]

        # Shares: market cap / price (Nasdaq), else SEC cover-page share count.
        shares = None
        if price and mcap and price > 0 and mcap > 0:
            shares = mcap / price
        elif cik in shares_dei:
            shares = shares_dei[cik][1]
            if price and shares:
                mcap = price * shares

        e = eps.get(cik)
        eq = equity.get(cik)
        eps_v = e[0] if e else None
        bvps = eq[1] / shares if (eq and shares) else None

        graham = None
        if eps_v is not None and bvps is not None and eps_v > 0 and bvps > 0:
            graham = math.sqrt(22.5 * eps_v * bvps)

        pe = price / eps_v if (price and eps_v and eps_v > 0) else None
        pb = price / bvps if (price and bvps and bvps > 0) else None
        mos = (graham - price) / graham if (graham and price) else None

        # Graham's revised intrinsic value: EPS x (8.5 + 2g) x 4.4 / Y
        g_raw = growth.get(cik)
        g = min(max(g_raw[0], GROWTH_MIN), GROWTH_MAX) if g_raw else None
        value = None
        if eps_v is not None and eps_v > 0 and g is not None:
            value = eps_v * (GRAHAM_BASE_PE + 2 * g) * GRAHAM_BASE_YIELD / aaa
        mos_v = (value - price) / value if (value and price) else None

        st = stages.get(cik)  # (stage, end, op, inv, fin)
        stab = stability.get(cik)  # (years, years with EPS > 0)

        # Flag obviously broken combinations (share-class or unit mismatches).
        flag = None
        if graham and price and (price / graham < 0.05 or price / graham > 50):
            flag = "check"

        stocks.append(
            {
                "t": q["t"], "n": q["n"], "cik": cik,
                "sector": q["sector"], "industry": q["industry"], "country": q["country"],
                "price": r(price), "chgPct": r(q["chgPct"]), "mcap": r(mcap, 0), "vol": q["vol"],
                "eps": r(eps_v, 3), "epsBasis": e[1] if e else None,
                "epsEnd": e[2].isoformat() if e else None,
                "bvps": r(bvps, 3), "eqEnd": eq[0].isoformat() if eq else None,
                "graham": r(graham), "mos": r(mos, 4),
                "growth": r(g, 2), "growthRaw": r(g_raw[0], 2) if g_raw else None,
                "growthYears": r(g_raw[1], 1) if g_raw else None,
                "epsYears": stab[0] if stab else None, "epsYearsPos": stab[1] if stab else None,
                "value": r(value), "mosValue": r(mos_v, 4),
                "stage": st[0] if st else None, "stageEnd": st[1].isoformat() if st else None,
                "cfo": r(st[2], 0) if st else None, "cfi": r(st[3], 0) if st else None,
                "cff": r(st[4], 0) if st else None,
                "pe": r(pe), "pb": r(pb), "pexpb": r(pe * pb if (pe and pb) else None),
                "flag": flag,
            }
        )

    with_g = [s for s in stocks if s["graham"] and s["price"] and not s["flag"]]
    below = [s for s in with_g if s["price"] < s["graham"]]
    summary = {
        "stocks": len(stocks),
        "withPrice": sum(1 for s in stocks if s["price"]),
        "withGraham": len(with_g),
        "belowGraham": len(below),
        "medianPriceToGraham": r(statistics.median([s["price"] / s["graham"] for s in with_g]), 3) if with_g else None,
        "withValue": sum(1 for s in stocks if s["value"] and s["price"]),
        "belowValue": sum(1 for s in stocks if s["value"] and s["price"] and s["price"] < s["value"]),
        "stages": {k: sum(1 for s in stocks if s["stage"] == k) for k in STAGES},
    }

    return {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "buildSeconds": round(time.time() - t0, 1),
        "summary": summary,
        "periods": plan,
        "aaaYield": {"value": r(aaa), "asOf": aaa_date, "source": aaa_source},
        "valueFormula": {"basePE": GRAHAM_BASE_PE, "baseYield": GRAHAM_BASE_YIELD,
                         "growthMin": GROWTH_MIN, "growthMax": GROWTH_MAX},
        "warnings": warnings,
        "sources": {
            "quotes": "Nasdaq stock screener (api.nasdaq.com), delayed",
            "fundamentals": "SEC EDGAR XBRL frames (data.sec.gov): EPS (diluted, else basic), stockholders' equity, cash flows",
            "tickers": "SEC company_tickers_exchange.json",
            "aaaYield": aaa_source,
        },
        "stocks": stocks,
    }


# --------------------------------------------------------------------------- #
# Vercel entry point
# --------------------------------------------------------------------------- #
class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        qs = parse_qs(urlparse(self.path).query)
        try:
            payload = build_dataset()
            if "ticker" in qs:  # /api/data?ticker=AAPL  -> one stock
                want = qs["ticker"][0].upper()
                payload = next((s for s in payload["stocks"] if s["t"].upper() == want), {"error": "not found"})
            body, status = json.dumps(payload, separators=(",", ":")).encode(), 200
            cache = f"public, max-age=300, s-maxage={CACHE_SECONDS}, stale-while-revalidate=86400"
        except Exception as e:
            body, status = json.dumps({"error": str(e)[:500]}).encode(), 502
            cache = "no-store"
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":  # python api/data.py > data.json
    print(json.dumps(build_dataset(), indent=1))
