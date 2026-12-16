"""
Local development server.

    python dev_server.py            # live data (needs internet access to sec.gov and nasdaq.com)
    python dev_server.py --mock     # synthetic data run through the real pipeline (offline)

Then open http://localhost:8000
"""

import json
import math
import random
import sys
from datetime import date
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "api"))
import data as api  # noqa: E402

MOCK = "--mock" in sys.argv


def install_mock():
    """Replace the network calls with synthetic but realistically shaped responses."""
    rnd = random.Random(7)
    sectors = ["Technology", "Health Care", "Finance", "Consumer Discretionary", "Industrials",
               "Energy", "Real Estate", "Utilities", "Telecommunications", "Basic Materials",
               "Consumer Staples", "Miscellaneous"]
    cos = []
    for i in range(1800):
        t = "".join(rnd.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(rnd.choice([3, 4, 4])))
        shares = 10 ** rnd.uniform(6.5, 10)
        bvps = rnd.lognormvariate(2.2, 1.0) * (1 if rnd.random() > 0.12 else -0.3)
        eps = rnd.lognormvariate(0.3, 1.1) * (1 if rnd.random() > 0.35 else -0.7)
        fair = math.sqrt(22.5 * max(eps, 0.01) * max(bvps, 0.5))
        price = fair * rnd.lognormvariate(0.6, 0.8)
        growth = rnd.gauss(0.06, 0.09)  # yearly EPS growth
        history = rnd.choice([2, 6, 6, 6])  # years of annual filings before 2025 (recent IPOs have few)
        # signs of operating / investing / financing cash flow (sets the lifecycle stage)
        cf = rnd.choices([(-1, -1, 1), (1, -1, 1), (1, -1, -1), (-1, -1, -1), (1, 1, -1), (-1, 1, 1)],
                         weights=[12, 22, 45, 6, 8, 7])[0]
        cos.append(dict(t=t + str(i % 10) if i > 1500 else t, cik=100000 + i, shares=shares,
                        bvps=bvps, eps=eps, price=price, sector=rnd.choice(sectors),
                        growth=growth, history=history, cf=cf))

    def nasdaq_json(url):
        rows = [{"symbol": c["t"], "name": f"{c['t'].title()} Holdings Inc. Common Stock",
                 "lastsale": f"${c['price']:.2f}", "pctchange": f"{rnd.uniform(-4, 4):.2f}%",
                 "marketCap": f"{c['price'] * c['shares']:.2f}", "volume": str(rnd.randint(10_000, 50_000_000)),
                 "sector": c["sector"], "industry": "Mock industry", "country": "United States"}
                for c in cos]
        # exchange-traded notes and depositary shares, which load_nasdaq should drop
        rows += [{"symbol": c["t"] + "L", "name": f"{c['t'].title()} Holdings Inc. {kind}",
                  "lastsale": "$24.80", "pctchange": "0.10%", "marketCap": "", "volume": "12000",
                  "sector": c["sector"], "industry": "Mock industry", "country": "United States"}
                 for c, kind in zip(cos, ["7.75% Notes due 2028", "6.50% Senior Notes due 2029",
                                          "5.875% Fixed-to-Floating Rate Subordinated Debentures due 2031",
                                          "Depositary Shares, each representing a 1/40th interest in a share of 7.00% Series A Preferred Stock",
                                          "American Depositary Shares"])]
        return {"data": {"rows": rows}}

    def sec_json(url):
        if "company_tickers_exchange" in url:
            return {"fields": ["cik", "name", "ticker", "exchange"],
                    "data": [[c["cik"], c["t"], c["t"], "Nasdaq"] for c in cos]}
        period = url.rsplit("/", 1)[1].removesuffix(".json")
        if "EarningsPerShareBasic" in url or "Including" in url or "ContinuingOperations" in url:
            return {"data": []}
        if "NetCashProvidedByUsedIn" in url:
            y = int(period[2:])
            if y >= 2026:
                return {"data": []}
            part = next(i for i, p in enumerate(("Operating", "Investing", "Financing")) if p in url)
            return {"data": [{"cik": c["cik"], "start": f"{y}-01-01", "end": f"{y}-12-31",
                              "val": c["cf"][part] * c["shares"] * abs(c["eps"])}
                             for c in cos if c["cik"] % 13]}  # some filers without cash-flow facts
        rows = []
        for c in cos:
            if c["cik"] % 17 == 0:  # some filers missing (foreign / IFRS filers)
                continue
            if "SharesOutstanding" in url:
                continue
            if "StockholdersEquity" in url:
                y, q = int(period[2:6]), int(period[7])
                end = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[q]
                rows.append({"cik": c["cik"], "end": f"{y}-{end}", "val": c["bvps"] * c["shares"]})
            elif "Q" not in period:
                y = int(period[2:])
                if y >= 2026 or 2025 - y > c["history"]:
                    continue
                val = c["eps"] / (1 + c["growth"]) ** (2025 - y)
                rows.append({"cik": c["cik"], "start": f"{y}-01-01", "end": f"{y}-12-31", "val": round(val, 2)})
            else:
                y, q = int(period[2:6]), int(period[7])
                if q == 4 or (y, q) > (2026, 3):
                    continue
                s, e = {1: ("01-01", "03-31"), 2: ("04-01", "06-30"), 3: ("07-01", "09-30")}[q]
                growth = 1.1 if y == 2026 else 1.0
                rows.append({"cik": c["cik"], "start": f"{y}-{s}", "end": f"{y}-{e}", "val": round(c["eps"] / 4 * growth, 3)})
        return {"data": rows}

    api.nasdaq_json = nasdaq_json
    api.sec_json = sec_json
    api.load_aaa_yield = lambda: (5.25, "2026-12-15", "mock")


CACHE = {}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def do_GET(self):
        if self.path.startswith("/api/data"):
            if "d" not in CACHE:
                CACHE["d"] = json.dumps(api.build_dataset(date(2026, 12, 16) if MOCK else None)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(CACHE["d"])
        else:
            super().do_GET()


if __name__ == "__main__":
    if MOCK:
        install_mock()
    print(f"Serving on http://localhost:8000  ({'mock' if MOCK else 'live'} data)")
    ThreadingHTTPServer(("", 8000), Handler).serve_forever()
