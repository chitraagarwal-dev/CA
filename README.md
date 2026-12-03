# Tech Value Dashboard

A simple Streamlit dashboard for ranking top technology companies by undervaluation metrics.

## Setup

1. Create and activate a Python environment:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Run

```bash
streamlit run app.py
```

## What it does

- Pulls fundamentals (revenue, net income, cash flow, equity, EPS) for a universe of companies from **SEC EDGAR** (XBRL frames API, latest annual filings, cached 24h) in `edgar_data.py`
- Pulls share prices from Yahoo Finance in one batched call (EDGAR has no prices); price-based ratios pair the latest fiscal-year figures with the current price
- Computes valuation ratios like P/E, P/B, PEG, and FCF yield
- Creates a composite undervaluation score to rank companies
- Filters by subsector and shows selected company details
- Displays a 1-year price history chart and trading volume for the selected ticker
- Supports both Fortune 500 tech companies and a broader Top Fortune 500 company universe

## SEC EDGAR settings

The SEC asks every client to identify itself. Set `SEC_USER_AGENT` to `Your Name your@email.com` (on Streamlit Community Cloud, add it under App settings > Secrets as `SEC_USER_AGENT = "..."`; top-level secrets are also exposed as environment variables).

Tickers EDGAR does not know (non-US filers, or symbols that changed) show blank fundamentals.
