# Market Notes

A small Flask app for keeping a local stock watchlist, viewing TradingView charts, and comparing a selected daily close with the closest available trading session on or before the same calendar date one year earlier.

## Run locally

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:5000>. The SQLite database (`instance/shares.db`) is created automatically. Use the Yahoo Finance ticker format, for example `AAPL`, `TATAPOWER.NS` (NSE), or `TATAPOWER.BO` (BSE). If an Indian ticker is entered without a suffix, the app tries BSE and then NSE.

The comparison fetches adjusted daily closes from Yahoo Finance's chart endpoint using Python's standard library, then caches them locally; it does not use `yfinance` or pandas. For weekends, holidays, or other non-trading dates, it uses the most recent session on or before the requested date. Yahoo's chart endpoint is unofficial and may rate-limit or change. The embedded TradingView chart requires an internet connection. Prices may be delayed or unavailable; this app is for research and learning, not investment advice.
