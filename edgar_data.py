"""SEC EDGAR fundamentals for the dashboard, via the XBRL "frames" API (data.sec.gov).

A frame returns one reported value per company for a calendar period, so a whole
universe needs a few dozen requests in total instead of one request per ticker.

Share prices are not part of EDGAR. Price-based ratios (P/E, P/B, EV/EBITDA, FCF
yield, market cap) combine the latest EDGAR annual figures with a price from
Yahoo Finance, fetched in ONE batched call (see ``fetch_prices``).

Set the SEC_USER_AGENT environment variable (or Streamlit secret exported as an
env var) to "Your Name your@email.com": the SEC asks every client to identify itself.
"""
from __future__ import annotations

import datetime as dt
import os
import time
from typing import Callable, Optional

import numpy as np
import requests

USER_AGENT = os.environ.get(
    "SEC_USER_AGENT",
    "Fortune500Dashboard/1.0 (https://github.com/chitraagarwal-dev/CA)",
)
HEADERS = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"}
FRAMES_URL = "https://data.sec.gov/api/xbrl/frames/{tax}/{tag}/{unit}/{period}.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FILINGS_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik:010d}&type=10-K"

_MIN_GAP_SECONDS = 0.15  # SEC allows 10 requests/second; stay well under it
_last_call = 0.0


class EdgarError(RuntimeError):
    """Raised when EDGAR cannot be reached or returns nothing usable."""


# concept -> (taxonomy, [xbrl tags in priority order], unit, aggregation)
# aggregation "max": take the largest value across tags (revenue is reported under
# different tags by different companies); "first": first tag that has a value.
DURATION_CONCEPTS = {
    "revenue":    ("us-gaap", ["Revenues",
                               "RevenueFromContractWithCustomerExcludingAssessedTax",
                               "RevenueFromContractWithCustomerIncludingAssessedTax",
                               "SalesRevenueNet"], "USD", "max"),
    "net_income": ("us-gaap", ["NetIncomeLoss"], "USD", "first"),
    "eps":        ("us-gaap", ["EarningsPerShareDiluted"], "USD-per-shares", "first"),
    "ocf":        ("us-gaap", ["NetCashProvidedByUsedInOperatingActivities"], "USD", "first"),
    "capex":      ("us-gaap", ["PaymentsToAcquirePropertyPlantAndEquipment",
                               "PaymentsToAcquireProductiveAssets"], "USD", "first"),
    "shares":     ("us-gaap", ["WeightedAverageNumberOfDilutedSharesOutstanding"], "shares", "first"),
    "op_income":  ("us-gaap", ["OperatingIncomeLoss"], "USD", "first"),
    "da":         ("us-gaap", ["DepreciationDepletionAndAmortization",
                               "DepreciationAmortizationAndAccretionNet"], "USD", "first"),
    "gross_profit": ("us-gaap", ["GrossProfit"], "USD", "first"),
    "dps":        ("us-gaap", ["CommonStockDividendsPerShareDeclared"], "USD-per-shares", "first"),
}
INSTANT_CONCEPTS = {
    "equity": ("us-gaap", ["StockholdersEquity"], "USD", "first"),
    "debt":   ("us-gaap", ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount"], "USD", "first"),
    "cash":   ("us-gaap", ["CashAndCashEquivalentsAtCarryingValue"], "USD", "first"),
}


# ── HTTP ───────────────────────────────────────────────────────────────────────
def _get_json(url: str, retries: int = 3, allow_404: bool = False):
    global _last_call
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        wait = _MIN_GAP_SECONDS - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()
        try:
            r = requests.get(url, headers=HEADERS, timeout=45)
        except requests.RequestException as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code == 404 and allow_404:
            return None
        if r.status_code in (429, 500, 502, 503, 504):
            last_err = EdgarError(f"HTTP {r.status_code} from {url}")
            time.sleep(2.0 * (attempt + 1))
            continue
        if r.status_code == 403:
            raise EdgarError(
                "SEC EDGAR refused the request (HTTP 403). Set SEC_USER_AGENT to "
                "'Your Name your@email.com' as the SEC requires."
            )
        r.raise_for_status()
        return r.json()
    raise EdgarError(f"Could not fetch {url}: {last_err}")


def ticker_to_cik() -> dict[str, int]:
    """Map upper-case ticker -> CIK, from the SEC's company_tickers.json."""
    data = _get_json(TICKERS_URL)
    return {str(v["ticker"]).upper(): int(v["cik_str"]) for v in data.values()}


def fetch_frame(taxonomy: str, tag: str, unit: str, period: str) -> dict[int, tuple[float, str]]:
    """One frame -> {cik: (value, period_end_date)}. Missing frames (404) are empty."""
    data = _get_json(FRAMES_URL.format(tax=taxonomy, tag=tag, unit=unit, period=period), allow_404=True)
    if not data:
        return {}
    return {int(d["cik"]): (float(d["val"]), d.get("end", "")) for d in data.get("data", [])}


def _merge(frames: list[dict], how: str) -> dict[int, tuple[float, str]]:
    out: dict[int, tuple[float, str]] = {}
    for frame in frames:
        for cik, (val, end) in frame.items():
            if cik not in out:
                out[cik] = (val, end)
            elif how == "max" and val > out[cik][0]:
                out[cik] = (val, end)
    return out


def quarter_label(end_date: str) -> Optional[str]:
    """Calendar-quarter instant frame (e.g. 'CY2025Q4I') nearest to a period-end date."""
    try:
        d = dt.date.fromisoformat(end_date)
    except (TypeError, ValueError):
        return None
    best, best_gap = None, None
    for year in (d.year - 1, d.year, d.year + 1):
        for q, (m, day) in enumerate(((3, 31), (6, 30), (9, 30), (12, 31)), start=1):
            gap = abs((dt.date(year, m, day) - d).days)
            if best_gap is None or gap < best_gap:
                best, best_gap = f"CY{year}Q{q}I", gap
    return best


# ── Collection ─────────────────────────────────────────────────────────────────
def collect_frames(years: list[int], progress: Optional[Callable[[float, str], None]] = None):
    """Download all annual (duration) frames for `years`; returns (frames, n_calls)."""
    frames: dict[tuple[str, int], dict[int, tuple[float, str]]] = {}
    jobs = [(c, y) for c in DURATION_CONCEPTS for y in years]
    for i, (concept, year) in enumerate(jobs):
        if progress:
            progress(i / (len(jobs) + 6), f"SEC EDGAR: {concept} CY{year}")
        tax, tags, unit, how = DURATION_CONCEPTS[concept]
        frames[(concept, year)] = _merge([fetch_frame(tax, t, unit, f"CY{year}") for t in tags], how)
    return frames


def collect_instants(labels: set[str], progress: Optional[Callable[[float, str], None]] = None):
    inst: dict[tuple[str, str], dict[int, tuple[float, str]]] = {}
    jobs = [(c, l) for c in INSTANT_CONCEPTS for l in sorted(labels)]
    for i, (concept, label) in enumerate(jobs):
        if progress:
            progress(0.8 + 0.2 * i / max(len(jobs), 1), f"SEC EDGAR: {concept} {label}")
        tax, tags, unit, how = INSTANT_CONCEPTS[concept]
        inst[(concept, label)] = _merge([fetch_frame(tax, t, unit, label) for t in tags], how)
    return inst


def assemble(tickers: list[str], cik_by_ticker: dict[str, int], frames: dict, instants: dict,
             years: list[int]) -> dict[str, dict]:
    """Combine frames into one record per ticker: the latest fiscal year available."""
    out: dict[str, dict] = {}
    for ticker in tickers:
        cik = cik_by_ticker.get(ticker.upper())
        if cik is None:
            continue
        fy = next((y for y in years if cik in frames.get(("revenue", y), {})), None)
        if fy is None:
            continue
        rev, end = frames[("revenue", fy)][cik]

        def get(concept: str, year: int = fy):
            hit = frames.get((concept, year), {}).get(cik)
            return hit[0] if hit else None

        label = quarter_label(end)

        def inst(concept: str):
            hit = instants.get((concept, label), {}).get(cik) if label else None
            return hit[0] if hit else None

        out[ticker] = {
            "cik": cik, "fiscal_year": fy, "period_end": end,
            "revenue": rev, "prev_revenue": get("revenue", fy - 1),
            "net_income": get("net_income"),
            "eps": get("eps"), "prev_eps": get("eps", fy - 1),
            "ocf": get("ocf"), "capex": get("capex"),
            "shares": get("shares"),
            "op_income": get("op_income"), "da": get("da"),
            "gross_profit": get("gross_profit"), "dps": get("dps"),
            "equity": inst("equity"), "debt": inst("debt"), "cash": inst("cash"),
        }
    return out


def load_fundamentals(tickers: list[str], progress: Optional[Callable[[float, str], None]] = None,
                      today: Optional[dt.date] = None) -> dict[str, dict]:
    """Latest annual fundamentals from EDGAR for each ticker EDGAR knows about."""
    today = today or dt.date.today()
    years = [today.year - 1, today.year - 2]
    cik_map = ticker_to_cik()
    frames = collect_frames(years, progress)
    if not any(frames[("revenue", y)] for y in years):
        raise EdgarError("EDGAR returned no revenue data for the requested years.")

    # Balance-sheet items are point-in-time: fetch the quarter-end frame that matches
    # each company's own fiscal year-end.
    labels = set()
    for t in tickers:
        cik = cik_map.get(t.upper())
        for y in years:
            hit = frames[("revenue", y)].get(cik) if cik else None
            if hit:
                lab = quarter_label(hit[1])
                if lab:
                    labels.add(lab)
                break
    instants = collect_instants(labels, progress)
    out = assemble(tickers, cik_map, frames, instants, years)
    if not out:
        raise EdgarError("None of the selected tickers were found in EDGAR's XBRL data.")
    return out


# ── Prices (Yahoo Finance, one batched call) ───────────────────────────────────
def fetch_prices(tickers: list[str]) -> dict[str, dict]:
    """Latest close plus 52-week high/low for every ticker in a single download."""
    import pandas as pd
    import yfinance as yf

    raw = yf.download(list(tickers), period="1y", interval="1d", auto_adjust=False,
                      progress=False, group_by="ticker", threads=False)
    prices: dict[str, dict] = {}
    if raw is None or raw.empty:
        return prices
    for t in tickers:
        try:
            sub = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            close = sub["Close"].dropna()
            if close.empty:
                continue
            prices[t] = {"Price": float(close.iloc[-1]),
                         "52W High": float(sub["High"].max()),
                         "52W Low": float(sub["Low"].min())}
        except KeyError:
            continue
    return prices


# ── Dashboard frame ────────────────────────────────────────────────────────────
OUTPUT_COLUMNS = [
    "Ticker", "Company", "Subsector", "F500 Rank", "Price", "Market Cap ($B)",
    "P/E", "Fwd P/E", "P/B", "ROE (%)", "P/B ÷ ROE", "PEG", "EV/EBITDA",
    "FCF Yield (%)", "Free Cash Flow ($B)", "Shares Outstanding",
    "Rev Growth (%)", "EPS Growth (%)", "Gross Margin (%)",
    "Div Yield (%)", "Beta", "52W High", "52W Low", "Revenue ($B)",
    "Analyst Rating", "Analyst Score", "Analyst Count",
    "Fiscal Year End", "SEC Filings",
]


def _n(x) -> Optional[float]:
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(x) or np.isinf(x) else x


def build_rows(tickers: list[str], fundamentals: dict[str, dict], prices: dict[str, dict],
               meta_dict: dict) -> list[dict]:
    """Turn EDGAR fundamentals + prices into the dashboard's metric rows."""
    rows = []
    for t in tickers:
        meta = meta_dict.get(t, (t, "Other", None))
        row = {c: None for c in OUTPUT_COLUMNS}
        row.update({"Ticker": t, "Company": meta[0], "Subsector": meta[1], "F500 Rank": meta[2]})
        f = fundamentals.get(t)
        if f:
            rev, prev_rev = _n(f["revenue"]), _n(f["prev_revenue"])
            ni, eps, prev_eps = _n(f["net_income"]), _n(f["eps"]), _n(f["prev_eps"])
            ocf, capex = _n(f["ocf"]), _n(f["capex"])
            shares, equity = _n(f["shares"]), _n(f["equity"])
            op, da, gp, dps = _n(f["op_income"]), _n(f["da"]), _n(f["gross_profit"]), _n(f["dps"])
            debt, cash = _n(f["debt"]), _n(f["cash"])
            fcf = ocf - capex if ocf is not None and capex is not None else None
            ebitda = op + da if op is not None and da is not None else None

            p = prices.get(t, {})
            price = _n(p.get("Price"))
            mktcap = price * shares if price and shares else None
            pe = price / eps if price and eps and eps > 0 else None
            eps_growth = (eps / prev_eps - 1) * 100 if eps and prev_eps and prev_eps > 0 else None
            roe = ni / equity if ni is not None and equity and equity > 0 else None
            pb = mktcap / equity if mktcap and equity and equity > 0 else None
            ev = mktcap + debt - cash if mktcap and debt is not None and cash is not None else None

            row.update({
                "Price": price,
                "Market Cap ($B)": round(mktcap / 1e9, 2) if mktcap else None,
                "P/E": round(pe, 2) if pe else None,
                "P/B": round(pb, 2) if pb else None,
                "ROE (%)": round(roe * 100, 1) if roe is not None else None,
                "P/B ÷ ROE": round(pb / roe, 2) if pb and roe and roe > 0 else None,
                "PEG": round(pe / eps_growth, 2) if pe and eps_growth and eps_growth > 0 else None,
                "EV/EBITDA": round(ev / ebitda, 2) if ev and ebitda and ebitda > 0 else None,
                "FCF Yield (%)": round(fcf / mktcap * 100, 2) if fcf is not None and mktcap else None,
                "Free Cash Flow ($B)": round(fcf / 1e9, 2) if fcf is not None else None,
                "Shares Outstanding": shares,
                "Rev Growth (%)": round((rev / prev_rev - 1) * 100, 1) if rev and prev_rev else None,
                "EPS Growth (%)": round(eps_growth, 1) if eps_growth is not None else None,
                "Gross Margin (%)": round(gp / rev * 100, 1) if gp is not None and rev else None,
                "Div Yield (%)": round(dps / price * 100, 2) if dps is not None and price else None,
                "52W High": _n(p.get("52W High")),
                "52W Low": _n(p.get("52W Low")),
                "Revenue ($B)": round(rev / 1e9, 2) if rev else None,
                "Fiscal Year End": f["period_end"],
                "SEC Filings": FILINGS_URL.format(cik=f["cik"]),
            })
        rows.append(row)
    return rows
