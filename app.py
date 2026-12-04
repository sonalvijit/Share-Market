from __future__ import annotations

import os
import json
from datetime import date, datetime, time, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, flash, redirect, render_template, request, url_for
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.exc import IntegrityError

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "local-development-key")
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///shares.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
db = SQLAlchemy(app)


class Share(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    symbol = db.Column(db.String(20), nullable=False, unique=True, index=True)
    name = db.Column(db.String(120), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    prices = db.relationship("DailyPrice", backref="share", cascade="all, delete-orphan")


class DailyPrice(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    share_id = db.Column(db.Integer, db.ForeignKey("share.id"), nullable=False, index=True)
    price_date = db.Column(db.Date, nullable=False, index=True)
    close = db.Column(db.Float, nullable=False)
    __table_args__ = (db.UniqueConstraint("share_id", "price_date", name="uq_share_price_date"),)


class YahooNoHistoryError(ValueError):
    pass


def fetch_yahoo_prices(symbol: str, center_date: date) -> dict[date, float]:
    """Fetch a short daily-price window around one date from Yahoo's chart JSON."""
    start_day = center_date - timedelta(days=10)
    end_day = center_date + timedelta(days=2)  # Yahoo's period2 is exclusive.
    params = urlencode({
        "period1": int(datetime.combine(start_day, time.min, timezone.utc).timestamp()),
        "period2": int(datetime.combine(end_day, time.min, timezone.utc).timestamp()),
        "interval": "1d",
        "events": "history",
        "includeAdjustedClose": "true",
    })
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}?{params}"
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 MarketNotes/1.0"})
    try:
        with urlopen(req, timeout=15) as response:
            payload = json.load(response)
    except HTTPError as exc:
        if exc.code == 404:
            raise YahooNoHistoryError(f"Yahoo Finance returned HTTP 404 for {symbol}.") from exc
        raise ValueError(f"Yahoo Finance returned HTTP {exc.code} for {symbol}.") from exc
    except OSError as exc:
        raise ValueError("Could not reach Yahoo Finance. Check your internet connection and try again.") from exc
    except json.JSONDecodeError as exc:
        raise ValueError("Yahoo Finance returned an unreadable price response.") from exc

    chart = payload.get("chart", {})
    if chart.get("error"):
        description = chart["error"].get("description") or "No price history returned."
        raise YahooNoHistoryError(description)
    results = chart.get("result") or []
    if not results:
        raise YahooNoHistoryError(f"No price history returned for {symbol}.")
    result = results[0]
    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators", {})
    quote_rows = (indicators.get("quote") or [{}])[0]
    closes = quote_rows.get("close") or []
    adjusted_rows = indicators.get("adjclose") or []
    adjusted_closes = adjusted_rows[0].get("adjclose", []) if adjusted_rows else []
    try:
        market_timezone = ZoneInfo(result.get("meta", {}).get("exchangeTimezoneName", "UTC"))
    except ZoneInfoNotFoundError:
        market_timezone = timezone.utc

    normalized = {}
    for index, timestamp in enumerate(timestamps):
        if timestamp is None:
            continue
        close = adjusted_closes[index] if index < len(adjusted_closes) else None
        if close is None and index < len(closes):
            close = closes[index]
        if close is None:
            continue
        price_day = datetime.fromtimestamp(timestamp, market_timezone).date()
        if start_day <= price_day <= center_date:
            normalized[price_day] = float(close)
    return normalized


def yahoo_symbol_candidates(symbol: str) -> list[str]:
    """Try explicit Yahoo symbol first, then common Indian exchange suffixes."""
    candidates = [symbol]
    if not symbol.startswith("^") and not symbol.endswith((".NS", ".BO")):
        candidates.extend([f"{symbol}.BO", f"{symbol}.NS"])
    return candidates


def fetch_and_store(share: Share, target_date: date) -> dict:
    """Fetch both comparison dates and store adjusted daily closes locally."""
    try:
        previous_year_date = target_date.replace(year=target_date.year - 1)
    except ValueError:  # February 29 has no matching date in the previous year.
        previous_year_date = target_date.replace(year=target_date.year - 1, day=28)

    current_prices = {}
    previous_prices = {}
    yahoo_symbol = None
    fallback_symbol = None
    fallback_current_prices = {}
    last_yahoo_error = None
    for candidate in yahoo_symbol_candidates(share.symbol):
        try:
            candidate_current_prices = fetch_yahoo_prices(candidate, target_date)
        except YahooNoHistoryError as exc:
            last_yahoo_error = str(exc)
            continue
        if not candidate_current_prices:
            continue

        # Keep a usable current quote as a fallback, but prefer a ticker that
        # also has the prior-year window. Bare Indian symbols can resolve to a
        # different or shorter Yahoo series than their .BO/.NS listings.
        if fallback_symbol is None:
            fallback_symbol = candidate
            fallback_current_prices = candidate_current_prices
        try:
            candidate_previous_prices = fetch_yahoo_prices(candidate, previous_year_date)
        except YahooNoHistoryError as exc:
            last_yahoo_error = str(exc)
            candidate_previous_prices = {}
        if candidate_previous_prices:
            yahoo_symbol = candidate
            current_prices = candidate_current_prices
            previous_prices = candidate_previous_prices
            break

    if yahoo_symbol is None and fallback_symbol is not None:
        yahoo_symbol = fallback_symbol
        current_prices = fallback_current_prices
    if yahoo_symbol is None:
        if not share.symbol.endswith((".NS", ".BO")) and not share.symbol.startswith("^"):
            raise ValueError(
                f"No Yahoo Finance history found for {share.symbol}. For an Indian share, try "
                f"{share.symbol}.NS (NSE) or {share.symbol}.BO (BSE)."
            )
        raise ValueError(f"No price history found for {share.symbol}: {last_yahoo_error or 'unknown ticker'}")

    normalized = {**previous_prices, **current_prices}

    for price_day, close in normalized.items():
        record = DailyPrice.query.filter_by(share_id=share.id, price_date=price_day).first()
        if record:
            record.close = close
        else:
            db.session.add(DailyPrice(share_id=share.id, price_date=price_day, close=close))
    db.session.flush()

    current = max((day for day in normalized if day <= target_date), default=None)
    prior = max((day for day in normalized if day <= previous_year_date), default=None)
    if current is None:
        raise ValueError(f"No trading session found on or before {target_date.isoformat()}.")
    if prior is None:
        prior = DailyPrice.query.filter(
            DailyPrice.share_id == share.id,
            DailyPrice.price_date <= previous_year_date,
        ).order_by(DailyPrice.price_date.desc()).with_entities(DailyPrice.price_date).first()
        prior = prior[0] if prior else None
    db.session.commit()

    prior_row = DailyPrice.query.filter_by(share_id=share.id, price_date=prior).first() if prior else None
    return {
        "current_date": current,
        "current_close": normalized[current],
        "previous_date": prior,
        "previous_close": prior_row.close if prior_row else None,
    }


def tradingview_symbol(symbol: str) -> str:
    """Translate common Yahoo Finance suffixes to TradingView exchange symbols."""
    if symbol.endswith(".NS"):
        return f"NSE:{symbol[:-3]}"
    if symbol.endswith(".BO"):
        return f"BSE:{symbol[:-3]}"
    return symbol


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        symbol = request.form.get("symbol", "").strip().upper()
        name = request.form.get("name", "").strip()
        if not symbol or len(symbol) > 20 or not all(c.isalnum() or c in ".-^=" for c in symbol):
            flash("Enter a valid ticker symbol, such as AAPL or RELIANCE.NS.", "error")
        elif not name or len(name) > 120:
            flash("Enter a name for this share (up to 120 characters).", "error")
        else:
            db.session.add(Share(symbol=symbol, name=name))
            try:
                db.session.commit()
                flash(f"{symbol} was added to your watchlist.", "success")
            except IntegrityError:
                db.session.rollback()
                flash(f"{symbol} is already in your watchlist.", "error")
        return redirect(url_for("index"))

    shares = Share.query.order_by(Share.name).all()
    selected_id = request.args.get("share", type=int)
    selected = next((share for share in shares if share.id == selected_id), shares[0] if shares else None)
    result = None
    selected_date = request.args.get("date", date.today().isoformat())
    if selected:
        try:
            chosen_date = date.fromisoformat(selected_date)
            if chosen_date > date.today():
                raise ValueError("Choose today or an earlier date.")
            selected_date = chosen_date.isoformat()
            result = fetch_and_store(selected, chosen_date)
        except (ValueError, KeyError) as exc:
            db.session.rollback()
            flash(str(exc), "error")
            selected_date = date.today().isoformat()
        except Exception:
            db.session.rollback()
            flash("Could not fetch prices right now. Check the ticker and try again.", "error")

    chart_symbol = tradingview_symbol(selected.symbol) if selected else None
    return render_template("index.html", shares=shares, selected=selected, result=result,
                           chart_symbol=chart_symbol,
                           selected_date=selected_date, today=date.today().isoformat())


@app.post("/shares/<int:share_id>/delete")
def delete_share(share_id):
    share = db.get_or_404(Share, share_id)
    db.session.delete(share)
    db.session.commit()
    flash(f"{share.symbol} was removed.", "success")
    return redirect(url_for("index"))


with app.app_context():
    db.create_all()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
