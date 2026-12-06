import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI

try:
    from backtest import run_pending
except Exception as _e:  # the strategy tester must never stop the trading bot from starting
    logging.basicConfig(level=logging.INFO)
    logging.error("strategy tester disabled: %s", _e)
    run_pending = None
from bot import DB, Bot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
TICK_SECONDS = 15

db = DB(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SECRET_KEY"])
bot = Bot(db)
state = {"last_tick": None, "last_error": None}


def run_forever():
    while True:
        try:
            bot.tick()
            state["last_tick"] = datetime.now(timezone.utc).isoformat()
            state["last_error"] = None
        except Exception as e:  # never let the loop die
            logging.exception("tick failed")
            state["last_error"] = str(e)[:300]
        time.sleep(TICK_SECONDS)


def run_backtests():
    """Separate thread so a long strategy test never delays the trading loop."""
    while True:
        try:
            if run_pending is None:
                return
            busy = run_pending(db, bot.exchange)
        except Exception:
            logging.exception("backtest loop failed")
            busy = False
        time.sleep(1 if busy else 10)


@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=run_forever, daemon=True).start()
    threading.Thread(target=run_backtests, daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan)


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    """Ping this URL every 5 minutes (UptimeRobot) so the free server stays awake."""
    return {"ok": True, **state}
