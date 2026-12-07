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


class PriceHistorySync(db.Model):
    share_id = db.Column(db.Integer, db.ForeignKey("share.id", ondelete="CASCADE"), primary_key=True)
    fetched_through = db.Column(db.Date, nullable=False)
    yahoo_symbol = db.Column(db.String(30), nullable=False)


class YahooNoHistoryError(ValueError):
    pass


def fetch_yahoo_prices(symbol: str, center_date: date, max_history: bool = False) -> dict[date, float]:
    """Fetch daily closes up to a date; optionally fetch the ticker's full history."""
    start_day = date.min if max_history else center_date - timedelta(days=10)
    params = {
        "interval": "1d",
        "events": "history",
        "includeAdjustedClose": "true",
    }
    if max_history:
        params["range"] = "max"
    else:
        end_day = center_date + timedelta(days=2)  # Yahoo's period2 is exclusive.
        params["period1"] = int(datetime.combine(start_day, time.min, timezone.utc).timestamp())
        params["period2"] = int(datetime.combine(end_day, time.min, timezone.utc).timestamp())
    params = urlencode(params)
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
    """Fetch full available history, cache it, and build all horizon comparisons."""
    chosen_symbol = None
    chosen_prices = {}
    chosen_comparison = None
    best_score = -1
    last_yahoo_error = None
    for candidate in yahoo_symbol_candidates(share.symbol):
        try:
            prices = fetch_yahoo_prices(candidate, target_date, max_history=True)
        except YahooNoHistoryError as exc:
            last_yahoo_error = str(exc)
            continue
        comparison = comparison_from_prices(prices, target_date)
        if comparison is None:
            continue
        score = sum(value is not None for value in comparison["periods"].values())
        if score > best_score:
            chosen_symbol, chosen_prices, chosen_comparison = candidate, prices, comparison
            best_score = score
        if score == 6:  # All five anniversary periods plus Max.
            break

    if chosen_symbol is None:
        if not share.symbol.endswith((".NS", ".BO")) and not share.symbol.startswith("^"):
            raise ValueError(
                f"No Yahoo Finance history found for {share.symbol}. For an Indian share, try "
                f"{share.symbol}.NS (NSE) or {share.symbol}.BO (BSE)."
            )
        raise ValueError(f"No price history found for {share.symbol}: {last_yahoo_error or 'unknown ticker'}")

    sync = db.session.get(PriceHistorySync, share.id)
    if not sync or sync.yahoo_symbol != chosen_symbol:
        # Remove any earlier rows saved from a different ticker resolution.
        DailyPrice.query.filter_by(share_id=share.id).delete(synchronize_session=False)
        sync = PriceHistorySync(share_id=share.id, fetched_through=target_date, yahoo_symbol=chosen_symbol)
        db.session.add(sync)
    else:
        sync.fetched_through = max(sync.fetched_through, target_date)

    existing_rows = DailyPrice.query.filter_by(share_id=share.id).all()
    rows_by_date = {record.price_date: record for record in existing_rows}
    for price_day, close in chosen_prices.items():
        record = rows_by_date.get(price_day)
        if record:
            record.close = close
        else:
            db.session.add(DailyPrice(share_id=share.id, price_date=price_day, close=close))
    db.session.commit()
    return chosen_comparison


def anniversary(target_date: date, years: int) -> date:
    try:
        return target_date.replace(year=target_date.year - years)
    except ValueError:  # February 29 has no matching date in a non-leap year.
        return target_date.replace(year=target_date.year - years, day=28)


def comparison_from_prices(prices: dict[date, float], target_date: date) -> dict | None:
    """Build 1Y through 5Y and Max changes from a date-to-close history map."""
    available = {day: close for day, close in prices.items() if day <= target_date}
    current_date = max(
        (day for day in available if day >= target_date - timedelta(days=10)),
        default=None,
    )
    if current_date is None:
        return None
    periods = {}
    for years in range(1, 6):
        anchor = anniversary(target_date, years)
        period_date = max(
            (day for day in available if anchor - timedelta(days=10) <= day <= anchor),
            default=None,
        )
        periods[f"{years}Y"] = (
            {"date": period_date, "close": available[period_date]} if period_date else None
        )
    oldest_date = min(available)
    periods["Max"] = (
        {"date": oldest_date, "close": available[oldest_date]}
        if oldest_date < current_date else None
    )

    current_close = available[current_date]
    changes = {}
    for label, baseline in periods.items():
        if baseline is None:
            changes[label] = None
            continue
        difference = current_close - baseline["close"]
        changes[label] = {
            "date": baseline["date"],
            "close": baseline["close"],
            "difference": difference,
            "percent": difference / baseline["close"] * 100 if baseline["close"] else 0,
        }
    one_year = periods["1Y"]
    return {
        "current_date": current_date,
        "current_close": current_close,
        "previous_date": one_year["date"] if one_year else None,
        "previous_close": one_year["close"] if one_year else None,
        "periods": periods,
        "period_changes": changes,
    }


def cached_comparison(share: Share, target_date: date) -> dict | None:
    """Build comparisons from full history only when the cache covers the date."""
    sync = db.session.get(PriceHistorySync, share.id)
    if not sync or sync.fetched_through < target_date:
        return None
    rows = DailyPrice.query.filter(
        DailyPrice.share_id == share.id,
        DailyPrice.price_date <= target_date,
    ).all()
    return comparison_from_prices({row.price_date: row.close for row in rows}, target_date)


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
            result = cached_comparison(selected, chosen_date) or fetch_and_store(selected, chosen_date)
        except (ValueError, KeyError) as exc:
            db.session.rollback()
            flash(str(exc), "error")
            selected_date = date.today().isoformat()
        except Exception:
            db.session.rollback()
            flash("Could not fetch prices right now. Check the ticker and try again.", "error")

    try:
        comparison_date = date.fromisoformat(selected_date)
    except ValueError:
        comparison_date = date.today()
        selected_date = comparison_date.isoformat()
    watchlist_comparisons = {}
    for share in shares:
        if selected and share.id == selected.id and result:
            watchlist_comparisons[share.id] = result
            continue
        cached = cached_comparison(share, comparison_date)
        if cached:
            watchlist_comparisons[share.id] = cached
            continue
        try:
            watchlist_comparisons[share.id] = fetch_and_store(share, comparison_date)
        except Exception:
            db.session.rollback()

    chart_symbol = tradingview_symbol(selected.symbol) if selected else None
    return render_template("index.html", shares=shares, selected=selected, result=result,
                           chart_symbol=chart_symbol,
                           watchlist_comparisons=watchlist_comparisons,
                           selected_date=selected_date, today=date.today().isoformat())


@app.post("/shares/<int:share_id>/delete")
def delete_share(share_id):
    share = db.get_or_404(Share, share_id)
    PriceHistorySync.query.filter_by(share_id=share_id).delete(synchronize_session=False)
    db.session.delete(share)
    db.session.commit()
    flash(f"{share.symbol} was removed.", "success")
    return redirect(url_for("index"))


with app.app_context():
    db.create_all()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
