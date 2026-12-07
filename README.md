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

The app caches adjusted daily closes from Yahoo Finance's chart endpoint using Python's standard library; it does not use `yfinance` or pandas. Watchlist rows compare the selected price with the closest available trading sessions 1, 2, 3, 4, and 5 years earlier, plus the earliest available quote (`Max`). Weekends, holidays, and periods before a share's available history are handled in the display. Yahoo's chart endpoint is unofficial and may rate-limit or change. The embedded TradingView chart requires an internet connection. Prices may be delayed or unavailable; this app is for research and learning, not investment advice.
