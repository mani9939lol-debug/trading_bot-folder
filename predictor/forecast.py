"""Hourly forecasting job (runs on GitHub Actions, not on Render).

For each symbol it asks up to three models (Kronos, Chronos-Bolt, TimesFM 2.5)
to forecast the next few candles, stores the forecasts in Supabase, and
grades older forecasts against what really happened.

Forecast accuracy is NOT profit. Check the scoreboard before trusting it.
"""

import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bot import DB  # noqa: E402
import marketdata  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("forecast")

HORIZON = int(os.getenv("HORIZON", "6"))
LOOKBACK = int(os.getenv("LOOKBACK", "400"))
INTERVAL = marketdata.INTERVAL
STEP = marketdata.interval_seconds(INTERVAL)
RETENTION_DAYS = 60


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _direction(ret_pct, min_move):
    if ret_pct >= min_move:
        return "up"
    if ret_pct <= -min_move:
        return "down"
    return "flat"


def _prob_above(quantiles, levels, ref):
    """Rough P(price > ref) from quantile forecasts by linear interpolation."""
    q = np.asarray(quantiles, dtype=float)
    lv = np.asarray(levels, dtype=float)
    if ref <= q[0]:
        return float(1 - lv[0] / 2)
    if ref >= q[-1]:
        return float((1 - lv[-1]) / 2)
    return float(1 - np.interp(ref, q, lv))


# ------------------------------------------------------------------ models --
class KronosModel:
    name = "kronos"

    def __init__(self):
        sys.path.insert(0, os.getenv("KRONOS_PATH", "kronos_src"))
        from model import Kronos, KronosPredictor, KronosTokenizer
        size = os.getenv("KRONOS_SIZE", "small")
        tok = KronosTokenizer.from_pretrained("NeoQuasar/Kronos-Tokenizer-base")
        mdl = Kronos.from_pretrained(f"NeoQuasar/Kronos-{size}")
        try:
            self.pred = KronosPredictor(mdl, tok, device="cpu", max_context=512)
        except TypeError:
            self.pred = KronosPredictor(mdl, tok, max_context=512)
        self.paths = int(os.getenv("KRONOS_PATHS", "5"))

    def forecast(self, c, horizon):
        n = min(len(c["close"]), 512)
        df = pd.DataFrame({k: c[k][-n:] for k in ("open", "high", "low", "close", "volume")})
        df["amount"] = df["volume"] * df["close"]
        x_ts = pd.Series(pd.to_datetime(c["time"][-n:], unit="s"))
        last = c["time"][-1]
        y_ts = pd.Series(pd.to_datetime([last + STEP * (i + 1) for i in range(horizon)], unit="s"))
        finals, first = [], None
        for _ in range(self.paths):
            out = self.pred.predict(df=df, x_timestamp=x_ts, y_timestamp=y_ts, pred_len=horizon,
                                    T=1.0, top_p=0.9, sample_count=1)
            finals.append(float(out["close"].iloc[-1]))
            if first is None:
                first = out
        ref = c["close"][-1]
        up_prob = float(np.mean([f > ref for f in finals]))
        fc = [{"t": last + STEP * (i + 1), "o": float(first["open"].iloc[i]),
               "h": float(first["high"].iloc[i]), "l": float(first["low"].iloc[i]),
               "c": float(first["close"].iloc[i])} for i in range(horizon)]
        return fc, float(np.mean(finals)), up_prob


class ChronosModel:
    name = "chronos"

    def __init__(self):
        import torch
        from chronos import BaseChronosPipeline
        self.torch = torch
        self.pipe = BaseChronosPipeline.from_pretrained(
            "amazon/chronos-bolt-small", device_map="cpu", torch_dtype=torch.float32)

    def forecast(self, c, horizon):
        ctx = self.torch.tensor(c["close"][-512:], dtype=self.torch.float32)
        quantiles, _ = self.pipe.predict_quantiles(
            ctx, prediction_length=horizon, quantile_levels=[0.1, 0.25, 0.5, 0.75, 0.9])
        q = quantiles[0].numpy()  # shape (horizon, 5)
        last = c["time"][-1]
        ref = c["close"][-1]
        fc = [{"t": last + STEP * (i + 1), "c": float(q[i, 2])} for i in range(horizon)]
        up_prob = _prob_above(q[-1], [0.1, 0.25, 0.5, 0.75, 0.9], ref)
        return fc, float(q[-1, 2]), up_prob


class TimesFMModel:
    name = "timesfm"

    def __init__(self):
        import timesfm
        cls = getattr(timesfm, "TimesFM_2p5_200M_torch", None)
        if cls is None:
            raise RuntimeError("this timesfm version has no 2.5 model class")
        self.model = cls.from_pretrained("google/timesfm-2.5-200m-pytorch")
        self.model.compile(timesfm.ForecastConfig(
            max_context=512, max_horizon=max(HORIZON, 8), normalize_inputs=True,
            use_continuous_quantile_head=True, force_flip_invariance=True,
            infer_is_positive=True, fix_quantile_crossing=True))

    def forecast(self, c, horizon):
        point, quant = self.model.forecast(horizon=horizon, inputs=[np.asarray(c["close"][-512:], dtype=float)])
        point = np.asarray(point)[0]
        last = c["time"][-1]
        ref = c["close"][-1]
        fc = [{"t": last + STEP * (i + 1), "c": float(point[i])} for i in range(horizon)]
        up_prob = None
        try:
            q = np.asarray(quant)[0][-1]  # (10,) mean + deciles 0.1..0.9
            up_prob = _prob_above(q[1:], [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9], ref)
        except Exception:
            pass
        return fc, float(point[-1]), up_prob


MODEL_CLASSES = [KronosModel, ChronosModel, TimesFMModel]


def load_models():
    models = []
    for cls in MODEL_CLASSES:
        try:
            models.append(cls())
            log.info("loaded %s", cls.name)
        except Exception as e:
            log.warning("could not load %s: %s", cls.name, e)
    return models


# -------------------------------------------------------------- grading ----
def grade_pending(db):
    now = datetime.now(timezone.utc)
    rows = db.select("predictions", extra={"evaluated_at": "is.null", "limit": "500"})
    cache = {}
    graded = 0
    for r in rows:
        eval_at = datetime.fromisoformat(r["eval_at"].replace("Z", "+00:00")) if r.get("eval_at") else None
        t0 = int(datetime.fromisoformat(r["last_candle_time"].replace("Z", "+00:00")).timestamp())
        target_open = t0 + r["horizon"] * STEP
        if now.timestamp() < target_open + STEP + 120:
            continue  # the target candle has not closed yet
        if now - datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) > timedelta(days=3):
            db.update("predictions", {"id": r["id"]}, {"evaluated_at": now.isoformat()})
            continue  # gave up: no data for this forecast
        sym = r["symbol"]
        try:
            if sym not in cache:
                cache[sym] = marketdata.get_candles("binance", sym, INTERVAL, 300)
            c = cache[sym]
            if target_open not in c["time"]:
                continue
            actual = c["close"][c["time"].index(target_open)]
        except Exception as e:
            log.warning("grading %s failed: %s", sym, e)
            continue
        last_close = float(r["last_close"])
        ret = (actual / last_close - 1) * 100
        direction = r.get("direction")
        correct = None if direction == "flat" else (ret > 0) == (direction == "up")
        db.update("predictions", {"id": r["id"]}, {
            "actual_close": actual, "actual_return_pct": ret, "correct": correct,
            "evaluated_at": now.isoformat()})
        graded += 1
    log.info("graded %d forecasts", graded)


# ---------------------------------------------------------------------- run --
def run():
    db = DB(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SECRET_KEY"])
    s = db.select("bot_settings", {"id": 1})[0]
    exchange = (s.get("exchange") or "binance").lower()
    markets = s.get("markets_enabled") or {"crypto": True, "forex": True}

    try:
        grade_pending(db)
    except Exception as e:
        log.warning("grading step failed: %s", e)

    symbols = []
    for raw in s["symbols"]:
        try:
            sym = marketdata.normalize(raw)[1]
        except ValueError:
            continue
        cls = marketdata.asset_class(sym)
        ok, _ = marketdata.paper_support(sym)
        if ok and markets.get(cls, True) and marketdata.market_open(cls) and sym not in symbols:
            symbols.append(sym)

    models = load_models()
    attempted = wrote = 0
    for sym in symbols:
        cls = marketdata.asset_class(sym)
        try:
            c = marketdata.get_candles(exchange, sym, INTERVAL, LOOKBACK)
        except Exception as e:
            log.warning("no candles for %s: %s", sym, e)
            continue
        min_move = float(s.get("ai_min_move_pct_forex" if cls == "forex" else "ai_min_move_pct_crypto") or 0.1)
        last_close = c["close"][-1]
        recent = [[c["time"][i], c["open"][i], c["high"][i], c["low"][i], c["close"][i]]
                  for i in range(-24, 0)]
        for m in models:
            attempted += 1
            try:
                fc, final_close, up_prob = m.forecast(c, HORIZON)
                ret = (final_close / last_close - 1) * 100
                db.insert("predictions", {
                    "symbol": sym, "asset_class": cls, "model": m.name, "interval": INTERVAL,
                    "horizon": HORIZON, "last_close": last_close,
                    "last_candle_time": _iso(c["time"][-1]), "forecast": fc, "recent": recent,
                    "predicted_return_pct": ret, "up_probability": up_prob,
                    "direction": _direction(ret, min_move), "min_move_pct": min_move,
                    "eval_at": _iso(c["time"][-1] + STEP * (HORIZON + 1))})
                wrote += 1
            except Exception as e:
                log.warning("%s failed on %s: %s", m.name, sym, e)

    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
        db.delete("predictions", {"created_at": f"lt.{cutoff}"})
    except Exception as e:
        log.warning("cleanup failed: %s", e)

    log.info("done: %d/%d forecasts written", wrote, attempted)
    if attempted > 0 and wrote == 0:
        sys.exit(1)


if __name__ == "__main__":
    run()
