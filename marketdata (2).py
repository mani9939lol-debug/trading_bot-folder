"""Market data for the bot: crypto (any exchange supported by ccxt) and forex
(Yahoo Finance or Twelve Data). Public data only: no trading, no exchange keys.

Every candle set is a dict of lists, oldest -> newest, closed candles only:
  {"time": [epoch seconds], "open": [...], "high": [...], "low": [...],
   "close": [...], "volume": [...]}
"""

import logging
import os
import time
from datetime import datetime, timezone

import requests

log = logging.getLogger("marketdata")

INTERVAL = os.getenv("CANDLE_INTERVAL", "1h")
INTERVAL_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800,
                    "1h": 3600, "4h": 14400, "1d": 86400}
BINANCE_HOSTS = ["https://data-api.binance.vision", "https://api.binance.com"]
QUOTES = ("USDT", "USDC", "BUSD", "USD", "EUR", "GBP", "BTC", "ETH")
FIAT = {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD", "SEK", "NOK",
        "DKK", "SGD", "HKD", "MXN", "ZAR", "TRY", "PLN", "CZK", "HUF", "INR"}
UA = {"User-Agent": "Mozilla/5.0 (compatible; paper-trading-bot)"}


def interval_seconds(interval):
    return INTERVAL_SECONDS[interval]


# ------------------------------------------------------------------ symbols --
def normalize(symbol):
    """'btcusdt', 'BTC/USDT', 'eur-usd' -> ('BTC/USDT', 'BTCUSDT')."""
    s = str(symbol).strip().upper().replace("-", "/").replace("_", "/")
    if "/" in s:
        base, quote = s.split("/", 1)
    elif len(s) == 6 and s[:3] in FIAT and s[3:] in FIAT:
        base, quote = s[:3], s[3:]
    else:
        for q in QUOTES:
            if s.endswith(q) and len(s) > len(q):
                base, quote = s[:-len(q)], q
                break
        else:
            raise ValueError(f"Cannot read symbol '{symbol}'")
    if not base or not quote:
        raise ValueError(f"Cannot read symbol '{symbol}'")
    return f"{base}/{quote}", f"{base}{quote}"


def asset_class(symbol):
    base, quote = normalize(symbol)[0].split("/", 1)
    return "forex" if base in FIAT and quote in FIAT else "crypto"


def paper_support(symbol):
    """(True, '') if the bot can paper trade this symbol, else (False, reason)."""
    try:
        pair = normalize(symbol)[0]
    except ValueError as e:
        return False, str(e)
    if asset_class(symbol) == "forex" and pair.split("/")[1] != "USD":
        return False, "only USD-quoted forex pairs (like EURUSD) are supported for now"
    return True, ""


def market_open(cls, now=None):
    """Crypto never closes. Spot forex is closed from about Fri 21:00 to Sun 22:00 UTC."""
    if cls != "forex":
        return True
    now = now or datetime.now(timezone.utc)
    wd, hr = now.weekday(), now.hour
    if wd == 5:
        return False
    if wd == 4 and hr >= 21:
        return False
    if wd == 6 and hr < 22:
        return False
    return True


# -------------------------------------------------------------------- cache --
_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    now = time.time()
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = fn()
    _cache[key] = (now, value)
    return value


def _pack(rows):
    """rows: (epoch_seconds, open, high, low, close, volume) oldest -> newest."""
    return {"time": [int(r[0]) for r in rows], "open": [float(r[1]) for r in rows],
            "high": [float(r[2]) for r in rows], "low": [float(r[3]) for r in rows],
            "close": [float(r[4]) for r in rows], "volume": [float(r[5] or 0) for r in rows]}


# ------------------------------------------------------------------- crypto --
_exchanges = {}


def _exchange(name):
    if name not in _exchanges:
        import ccxt
        if name not in ccxt.exchanges:
            raise ValueError(f"Unknown exchange '{name}'")
        _exchanges[name] = getattr(ccxt, name)({"enableRateLimit": True, "timeout": 15000})
    return _exchanges[name]


def _binance_get(path, params):
    last_err = None
    for host in BINANCE_HOSTS:
        try:
            r = requests.get(f"{host}{path}", params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Binance public data unavailable: {last_err}")


def _crypto_candles(exchange, pair, compact, interval, limit):
    try:
        rows = _exchange(exchange).fetch_ohlcv(pair, interval, limit=limit)[:-1]  # drop forming candle
        if len(rows) < 60:
            raise RuntimeError("too few candles")
        return _pack([(r[0] / 1000, r[1], r[2], r[3], r[4], r[5]) for r in rows])
    except Exception as e:
        log.warning("%s candles for %s failed (%s); falling back to Binance public data",
                    exchange, pair, e)
    rows = _binance_get("/api/v3/klines",
                        {"symbol": compact, "interval": interval, "limit": limit})[:-1]
    return _pack([(x[0] / 1000, x[1], x[2], x[3], x[4], x[5]) for x in rows])


def _crypto_price(exchange, pair, compact):
    try:
        return float(_exchange(exchange).fetch_ticker(pair)["last"])
    except Exception as e:
        log.warning("%s price for %s failed (%s); falling back to Binance public data",
                    exchange, pair, e)
    return float(_binance_get("/api/v3/ticker/price", {"symbol": compact})["price"])


# -------------------------------------------------------------------- forex --
YAHOO_INTERVAL = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "1d": "1d"}
YAHOO_RANGE = {"1m": "5d", "5m": "30d", "15m": "30d", "30m": "30d", "1h": "60d", "1d": "2y"}
TD_INTERVAL = {"1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min",
               "1h": "1h", "4h": "4h", "1d": "1day"}


def _providers():
    return [p.strip() for p in os.getenv("FOREX_PROVIDERS", "yahoo,twelvedata").split(",") if p.strip()]


def _yahoo_candles(base, quote, interval, limit):
    if interval not in YAHOO_INTERVAL:
        raise ValueError(f"Yahoo does not support interval {interval}")
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{base}{quote}=X",
                     params={"interval": YAHOO_INTERVAL[interval], "range": YAHOO_RANGE[interval]},
                     headers=UA, timeout=15)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    vols = q.get("volume") or []
    rows = []
    for i, t in enumerate(res.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        rows.append((t, o, h, l, c, vols[i] if i < len(vols) and vols[i] else 0))
    rows = rows[:-1][-limit:]  # drop the still-forming candle
    if len(rows) < 60:
        raise RuntimeError("too few candles from Yahoo")
    return _pack(rows)


def _twelvedata_candles(base, quote, interval, limit):
    key = os.getenv("TWELVEDATA_API_KEY")
    if not key:
        raise RuntimeError("TWELVEDATA_API_KEY is not set")
    if interval not in TD_INTERVAL:
        raise ValueError(f"Twelve Data does not support interval {interval}")
    r = requests.get("https://api.twelvedata.com/time_series", timeout=15,
                     params={"symbol": f"{base}/{quote}", "interval": TD_INTERVAL[interval],
                             "outputsize": limit + 1, "timezone": "UTC", "apikey": key})
    j = r.json()
    if j.get("status") == "error" or "values" not in j:
        raise RuntimeError(j.get("message", "Twelve Data error"))
    rows = []
    for v in reversed(j["values"]):  # API returns newest first
        fmt = "%Y-%m-%d %H:%M:%S" if " " in v["datetime"] else "%Y-%m-%d"
        t = datetime.strptime(v["datetime"], fmt).replace(tzinfo=timezone.utc).timestamp()
        rows.append((t, v["open"], v["high"], v["low"], v["close"], v.get("volume") or 0))
    rows = rows[:-1][-limit:]
    if len(rows) < 60:
        raise RuntimeError("too few candles from Twelve Data")
    return _pack(rows)


def _forex_candles(pair, interval, limit):
    base, quote = pair.split("/")
    errors = []
    for provider in _providers():
        try:
            if provider == "yahoo":
                return _yahoo_candles(base, quote, interval, limit)
            if provider == "twelvedata":
                return _twelvedata_candles(base, quote, interval, limit)
        except Exception as e:
            errors.append(f"{provider}: {e}")
    raise RuntimeError("forex candles unavailable (" + "; ".join(errors) + ")")


def _forex_price(pair):
    base, quote = pair.split("/")
    errors = []
    for provider in _providers():
        try:
            if provider == "yahoo":
                r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{base}{quote}=X",
                                 params={"interval": "1m", "range": "1d"}, headers=UA, timeout=15)
                r.raise_for_status()
                return float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
            if provider == "twelvedata":
                key = os.getenv("TWELVEDATA_API_KEY")
                if not key:
                    raise RuntimeError("TWELVEDATA_API_KEY is not set")
                r = requests.get("https://api.twelvedata.com/price", timeout=15,
                                 params={"symbol": f"{base}/{quote}", "apikey": key})
                return float(r.json()["price"])
        except Exception as e:
            errors.append(f"{provider}: {e}")
    raise RuntimeError("forex price unavailable (" + "; ".join(errors) + ")")


# ------------------------------------------------------------------- public --
def get_candles(exchange, symbol, interval=INTERVAL, limit=200):
    pair, compact = normalize(symbol)
    if asset_class(symbol) == "forex":
        # hourly candles change once an hour, so a 10-minute cache keeps free API limits safe
        return _cached(("fx-candles", pair, interval, limit), 600,
                       lambda: _forex_candles(pair, interval, limit))
    return _crypto_candles(exchange, pair, compact, interval, limit)


def get_price(exchange, symbol):
    pair, compact = normalize(symbol)
    if asset_class(symbol) == "forex":
        return _cached(("fx-price", pair), 20, lambda: _forex_price(pair))
    return _crypto_price(exchange, pair, compact)


# ------------------------------------------------------------------ history --
MAX_HISTORY_BARS = 6000


def _crypto_history(exchange, pair, compact, interval, need):
    step_ms = INTERVAL_SECONDS[interval] * 1000
    start = int(time.time() * 1000) - (need + 2) * step_ms
    rows = []
    try:
        since = start
        while len(rows) < need + 2:
            page = _exchange(exchange).fetch_ohlcv(pair, interval, since=since, limit=1000)
            if not page:
                break
            rows += page
            since = page[-1][0] + step_ms
            if len(page) < 2:
                break
        if len(rows) < 100:
            raise RuntimeError("too little history")
        rows = [(r[0] / 1000, *r[1:6]) for r in rows]
    except Exception as e:
        log.warning("%s history for %s failed (%s); using Binance public data", exchange, pair, e)
        rows, since = [], start
        while len(rows) < need + 2:
            page = _binance_get("/api/v3/klines", {"symbol": compact, "interval": interval,
                                                   "startTime": since, "limit": 1000})
            if not page:
                break
            rows += [(x[0] / 1000, x[1], x[2], x[3], x[4], x[5]) for x in page]
            since = page[-1][0] + step_ms
            if len(page) < 2:
                break
    seen, out = set(), []
    for r in rows[:-1]:  # drop the still-forming candle
        if r[0] not in seen:
            seen.add(r[0])
            out.append(r)
    return _pack(out[-need:])


def _yahoo_history(base, quote, interval, days):
    if interval not in YAHOO_INTERVAL:
        raise ValueError(f"Yahoo does not support interval {interval} (try 1h or 1d)")
    now = int(time.time())
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{base}{quote}=X",
                     params={"interval": YAHOO_INTERVAL[interval], "period1": now - int(days * 86400),
                             "period2": now}, headers=UA, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    vols = q.get("volume") or []
    rows = []
    for i, t in enumerate(res.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None not in (o, h, l, c):
            rows.append((t, o, h, l, c, vols[i] if i < len(vols) and vols[i] else 0))
    return _pack(rows[:-1])


def get_history(exchange, symbol, interval, days):
    """Up to `days` of closed candles (capped at MAX_HISTORY_BARS) for strategy tests."""
    pair, compact = normalize(symbol)
    need = min(MAX_HISTORY_BARS, max(100, int(days * 86400 / INTERVAL_SECONDS[interval])))
    if asset_class(symbol) == "forex":
        base, quote = pair.split("/")
        c = _yahoo_history(base, quote, interval, days)
        n = len(c["close"])
        if n < 100:
            raise RuntimeError("not enough forex history (Yahoo gives about 7 days of 1m, 60 days of 5-30m, 2 years of 1h)")
        return {k: v[-need:] for k, v in c.items()}
    return _crypto_history(exchange, pair, compact, interval, need)
