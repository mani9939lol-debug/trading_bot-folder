"""Strategy tester: replays a strategy over past candles with fake money.

A test request is a row in `backtest_runs` (status 'pending') whose `spec`
describes the strategy. The bot's server picks it up, runs it here, and
writes the result back for the dashboard.

Honesty rules built in:
- A signal is seen at a candle's CLOSE and filled at the NEXT candle's OPEN (no peeking).
- Same fees and slippage as the live paper bot.
- If a candle touches both stop-loss and take-profit, the stop-loss is assumed first.
- Results are split 70% / 30%: the last 30% is data the rules were never "tuned" on.
Past results never guarantee future results.
"""

import logging
import time
from datetime import datetime, timedelta, timezone

from bot import COSTS
from marketdata import (INTERVAL_SECONDS, MAX_HISTORY_BARS, asset_class, get_history,
                        normalize, paper_support)
from strategies import BUY, PROFILES, SELL, STRATEGIES

log = logging.getLogger("backtest")

OPS = {"<", ">", "<=", ">=", "crosses_above", "crosses_below"}
PRICE_FIELDS = {"close", "open", "high", "low", "volume"}
INDICATORS = PRICE_FIELDS | {"sma", "ema", "rsi", "pct_change", "highest", "lowest"}
WINDOW = 200  # candles shown to built-in strategies at each step
STALE_MINUTES = 15


# ------------------------------------------------------------- validation --
def _num(spec, key, default, lo, hi):
    v = spec.get(key, default)
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number")
    if not lo <= v <= hi:
        raise ValueError(f"'{key}' must be between {lo} and {hi}")
    return v


def _check_operand(o):
    if not isinstance(o, dict) or o.get("ind") not in INDICATORS:
        raise ValueError(f"unknown indicator in rule: {o}")
    if o["ind"] not in PRICE_FIELDS:
        p = o.get("period")
        if not isinstance(p, (int, float)) or not 1 <= p <= 500:
            raise ValueError(f"indicator '{o['ind']}' needs a period between 1 and 500")


def _check_rules(rules, name, required):
    if rules in (None, {}, []):
        if required:
            raise ValueError(f"'{name}' needs at least one rule")
        return []
    if not isinstance(rules, list) or len(rules) > 10:
        raise ValueError(f"'{name}' must be a list of at most 10 rules")
    for c in rules:
        _check_operand(c.get("left"))
        if c.get("op") not in OPS:
            raise ValueError(f"unknown operator '{c.get('op')}'")
        if "right" in c:
            _check_operand(c["right"])
        else:
            try:
                float(c.get("value"))
            except (TypeError, ValueError):
                raise ValueError("each rule needs a 'right' indicator or a number 'value'")
    return rules


def validate(spec):
    """Return a cleaned copy of the spec, or raise ValueError with a plain message."""
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    out = {}
    symbol = str(spec.get("symbol", "")).strip()
    if not symbol:
        raise ValueError("choose a symbol")
    out["symbol"] = normalize(symbol)[1]
    ok, why = paper_support(out["symbol"])
    if not ok:
        raise ValueError(why)
    out["interval"] = spec.get("interval", "1h")
    if out["interval"] not in INTERVAL_SECONDS:
        raise ValueError(f"interval must be one of {sorted(INTERVAL_SECONDS)}")
    out["days"] = _num(spec, "days", 90, 7, 730)
    out["start_cash"] = _num(spec, "start_cash", 10000, 100, 10_000_000)
    out["position_size_pct"] = _num(spec, "position_size_pct", 10, 1, 100)
    cls = asset_class(out["symbol"])
    out["stop_loss_pct"] = _num(spec, "stop_loss_pct", 0.5 if cls == "forex" else 3, 0.01, 50)
    out["take_profit_pct"] = _num(spec, "take_profit_pct", 1 if cls == "forex" else 6, 0.01, 200)
    out["mode"] = spec.get("mode", "rules")
    if out["mode"] == "rules":
        out["entry"] = _check_rules(spec.get("entry"), "entry", True)
        out["exit"] = _check_rules(spec.get("exit"), "exit", False)
    elif out["mode"] in ("builtin", "vote"):
        names = spec.get("builtin") or list(STRATEGIES)
        bad = [n for n in names if n not in STRATEGIES]
        if bad or not names:
            raise ValueError(f"unknown strategy {bad or names}; choose from {list(STRATEGIES)}")
        out["builtin"] = list(dict.fromkeys(names))
        thr = int(_num(spec, "vote_threshold", 1 if out["mode"] == "builtin" else 3, 1, 5))
        out["vote_threshold"] = min(thr, len(out["builtin"]))
    else:
        raise ValueError("mode must be 'rules', 'builtin' or 'vote'")
    return out


# ------------------------------------------------------------- indicators --
def _sma(v, n):
    out, s = [None] * len(v), 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n:
            s -= v[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def _ema(v, n):
    out, k, prev = [None] * len(v), 2 / (n + 1), None
    for i, x in enumerate(v):
        if i == n - 1:
            prev = sum(v[:n]) / n
            out[i] = prev
        elif i >= n:
            prev = x * k + prev * (1 - k)
            out[i] = prev
    return out


def _rsi(v, n):
    out = [None] * len(v)
    if len(v) <= n:
        return out
    g = l = 0.0
    for i in range(1, n + 1):
        d = v[i] - v[i - 1]
        g, l = g + max(d, 0), l + max(-d, 0)
    g, l = g / n, l / n
    out[n] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    for i in range(n + 1, len(v)):
        d = v[i] - v[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
        out[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def _series(o, c, cache):
    key = (o["ind"], int(o.get("period", 0)))
    if key in cache:
        return cache[key]
    ind, n = key
    close = c["close"]
    if ind in PRICE_FIELDS:
        s = c[ind]
    elif ind == "sma":
        s = _sma(close, n)
    elif ind == "ema":
        s = _ema(close, n)
    elif ind == "rsi":
        s = _rsi(close, n)
    elif ind == "pct_change":
        s = [None if i < n else (close[i] / close[i - n] - 1) * 100 for i in range(len(close))]
    elif ind == "highest":  # highest HIGH of the previous n candles (excludes the current one)
        s = [None if i < n else max(c["high"][i - n:i]) for i in range(len(close))]
    else:  # lowest LOW of the previous n candles
        s = [None if i < n else min(c["low"][i - n:i]) for i in range(len(close))]
    cache[key] = s
    return s


def _rule_true(rule, i, c, cache):
    L = _series(rule["left"], c, cache)
    if "right" in rule:
        R = _series(rule["right"], c, cache)
        r_now, r_prev = R[i], R[i - 1] if i else None
    else:
        r_now = r_prev = float(rule["value"])
    l_now, l_prev = L[i], L[i - 1] if i else None
    if l_now is None or r_now is None:
        return False
    op = rule["op"]
    if op == "<":
        return l_now < r_now
    if op == ">":
        return l_now > r_now
    if op == "<=":
        return l_now <= r_now
    if op == ">=":
        return l_now >= r_now
    if l_prev is None or r_prev is None:
        return False
    if op == "crosses_above":
        return l_prev <= r_prev and l_now > r_now
    return l_prev >= r_prev and l_now < r_now  # crosses_below


# ---------------------------------------------------------------- signals --
def _make_signal(spec, c):
    """Return f(i) -> (enter?, exit?) judged on the candle that closed at index i."""
    if spec["mode"] == "rules":
        cache = {}
        entry, exit_ = spec["entry"], spec["exit"]
        return (lambda i: (all(_rule_true(r, i, c, cache) for r in entry),
                           bool(exit_) and any(_rule_true(r, i, c, cache) for r in exit_)))
    profile = PROFILES.get(asset_class(spec["symbol"]), {})
    fns = [(n, STRATEGIES[n]) for n in spec["builtin"]]
    thr = spec["vote_threshold"]

    def f(i):
        lo = max(0, i + 1 - WINDOW)
        win = {k: c[k][lo:i + 1] for k in ("open", "high", "low", "close")}
        buys = sells = 0
        for name, fn in fns:
            try:
                v = fn(win, **profile.get(name, {}))
            except Exception:
                continue
            buys += v == BUY
            sells += v == SELL
        return buys >= thr, sells >= thr
    return f


def _warmup(spec):
    if spec["mode"] == "rules":
        ps = [r_["period"] for rule in spec["entry"] + spec["exit"]
              for r_ in (rule["left"], rule.get("right") or {}) if "period" in r_]
        return max([30] + [int(p) + 2 for p in ps])
    return 80 if "key_levels" in spec["builtin"] else 40


# ----------------------------------------------------------------- engine --
def simulate(spec, c):
    n = len(c["close"])
    cls = asset_class(spec["symbol"])
    fee_rate, slip = COSTS[cls]
    warm = _warmup(spec)
    if n < warm + 50:
        raise RuntimeError(f"only {n} candles available; need at least {warm + 50}")
    signal = _make_signal(spec, c)

    cash = spec["start_cash"]
    pos = None
    trades, equity = [], []
    want_in = want_out = False

    def close_pos(i, raw_price, reason):
        nonlocal cash, pos
        fill = raw_price * (1 - slip)
        proceeds = pos["qty"] * fill
        fee = proceeds * fee_rate
        pnl = proceeds - fee - pos["cost"] - pos["fee"]
        cash += proceeds - fee
        trades.append({"entry_t": pos["t"], "exit_t": c["time"][i], "entry": round(pos["entry"], 8),
                       "exit": round(fill, 8), "pnl": round(pnl, 4),
                       "pnl_pct": round(pnl / (pos["cost"] + pos["fee"]) * 100, 4), "reason": reason})
        pos = None

    for i in range(warm, n):
        o, h, l, cl = c["open"][i], c["high"][i], c["low"][i], c["close"][i]
        if pos and want_out:
            close_pos(i, o, "exit_rule")
        if not pos and want_in:
            eq = cash
            size = min(eq * spec["position_size_pct"] / 100, cash / (1 + fee_rate))
            if size >= 10:
                fill = o * (1 + slip)
                pos = {"qty": size / fill, "entry": fill, "cost": size, "fee": size * fee_rate,
                       "t": c["time"][i], "stop": fill * (1 - spec["stop_loss_pct"] / 100),
                       "tp": fill * (1 + spec["take_profit_pct"] / 100)}
                cash -= size + pos["fee"]
        want_in = want_out = False
        if pos:  # stop-loss first if both were touched inside the same candle
            if l <= pos["stop"]:
                close_pos(i, min(o, pos["stop"]), "stop_loss")
            elif h >= pos["tp"]:
                close_pos(i, max(o, pos["tp"]), "take_profit")
        equity.append(cash + (pos["qty"] * cl if pos else 0))
        if i < n - 1:
            enter, leave = signal(i)
            if pos and leave:
                want_out = True
            elif not pos and enter:
                want_in = True
        if i % 200 == 0:
            time.sleep(0)  # let the live bot's thread run too
    if pos:
        close_pos(n - 1, c["close"][-1], "end_of_test")
        equity[-1] = cash
    return warm, trades, equity


# ---------------------------------------------------------------- metrics --
def _max_dd(eq):
    peak, worst = eq[0], 0.0
    for x in eq:
        peak = max(peak, x)
        worst = min(worst, x / peak - 1)
    return round(worst * -100, 2)


def _metrics(eq, trades, closes):
    wins = [t for t in trades if t["pnl"] > 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
    return {
        "return_pct": round((eq[-1] / eq[0] - 1) * 100, 2),
        "buy_hold_pct": round((closes[-1] / closes[0] - 1) * 100, 2),
        "max_drawdown_pct": _max_dd(eq),
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "avg_trade_pct": round(sum(t["pnl_pct"] for t in trades) / len(trades), 3) if trades else None,
        "best_trade_pct": max((t["pnl_pct"] for t in trades), default=None),
        "worst_trade_pct": min((t["pnl_pct"] for t in trades), default=None),
    }


def _downsample(points, limit=300):
    if len(points) <= limit:
        return points
    step = len(points) / limit
    out = [points[int(i * step)] for i in range(limit)]
    out[-1] = points[-1]
    return out


def run_backtest(spec, c):
    """spec: validated spec. c: candles dict. Returns the result dict stored for the dashboard."""
    warm, trades, equity = simulate(spec, c)
    times, closes = c["time"][warm:], c["close"][warm:]
    cut = int(len(equity) * 0.7)
    cut_t = times[cut]
    first = [t for t in trades if t["exit_t"] < cut_t]
    second = [t for t in trades if t["exit_t"] >= cut_t]
    full = _metrics(equity, trades, closes)
    ins = _metrics(equity[:cut], first, closes[:cut])
    oos = _metrics(equity[cut - 1:], second, closes[cut - 1:])

    warnings = []
    if full["trades"] < 30:
        warnings.append(f"Only {full['trades']} trades. Fewer than 30 is too few to trust either way.")
    if full["return_pct"] <= full["buy_hold_pct"]:
        warnings.append("It did not beat simply buying and holding over the same period.")
    if ins["return_pct"] > 0 and oos["return_pct"] <= 0:
        warnings.append("It made money in the first 70% but lost in the last 30%. That is a classic sign of overfitting.")
    if len(c["close"]) >= MAX_HISTORY_BARS:
        warnings.append(f"History was capped at {MAX_HISTORY_BARS} candles.")
    if full["max_drawdown_pct"] > 25:
        warnings.append("Its worst drop was over 25%. Could you sit through that?")

    base = closes[0]
    equity_curve = _downsample([[times[i], round(equity[i], 2)] for i in range(len(equity))])
    hold_curve = _downsample([[times[i], round(spec["start_cash"] * closes[i] / base, 2)]
                              for i in range(len(closes))])
    return {
        "candles": len(c["close"]), "tested_candles": len(equity),
        "from": datetime.fromtimestamp(times[0], timezone.utc).isoformat(),
        "to": datetime.fromtimestamp(times[-1], timezone.utc).isoformat(),
        "split_at": datetime.fromtimestamp(cut_t, timezone.utc).isoformat(),
        "full": full, "in_sample": ins, "out_of_sample": oos,
        "warnings": warnings, "equity_curve": equity_curve, "buy_hold_curve": hold_curve,
        "trades": trades[-300:], "trades_total": len(trades),
        "note": "Fake money. Past results do not predict the future.",
    }


# ----------------------------------------------------------------- worker --
def run_pending(db, exchange="binance", history_fn=get_history):
    """Run at most one queued test. Safe to call often."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=STALE_MINUTES)).isoformat()
    for r in db.select("backtest_runs", {"status": "running"}):
        if r["created_at"] < cutoff:  # the server restarted while it was running
            db.update("backtest_runs", {"id": r["id"]}, {
                "status": "error", "error": "Interrupted (server restarted). Please run it again.",
                "finished_at": datetime.now(timezone.utc).isoformat()})
    rows = db.select("backtest_runs", {"status": "pending"}, {"order": "created_at.asc", "limit": "1"})
    if not rows:
        return False
    row = rows[0]
    db.update("backtest_runs", {"id": row["id"]}, {"status": "running"})
    try:
        spec = validate(row["spec"])
        c = history_fn(exchange, spec["symbol"], spec["interval"], spec["days"])
        result = run_backtest(spec, c)
        result["spec"] = spec
        db.update("backtest_runs", {"id": row["id"]}, {
            "status": "done", "result": result,
            "finished_at": datetime.now(timezone.utc).isoformat()})
    except Exception as e:
        log.exception("backtest %s failed", row["id"])
        db.update("backtest_runs", {"id": row["id"]}, {
            "status": "error", "error": str(e)[:400],
            "finished_at": datetime.now(timezone.utc).isoformat()})
    return True
