"""BotA Windows MT5 trading bot with web dashboard and chat commands.

This module contains an improved version of the trading bot originally provided
by the user. The main improvements are:

* Structured configuration via :class:`BotConfig` with environment variable
  overrides to avoid committing secrets in source control.
* A :class:`TradingBot` class encapsulating bot state, MT5 interaction and the
  background loop (instead of relying on module level globals).
* A :class:`TradeDatabase` helper that wraps the SQLite persistence logic using
  context managers for safer resource handling.
* Logging throughout the code base using Python's :mod:`logging` module to
  simplify debugging and production monitoring.
* A dedicated :func:`create_app` factory that wires the bot into a Flask web
  application, simplifying testing and deployment.
* Additional validation, defensive programming and docstrings for improved
  maintainability.

The code is intentionally written as a single module to keep parity with the
original script, yet it is structured so individual components can be unit
tested or reused in other contexts.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple

import pandas as pd
import MetaTrader5 as mt5
from flask import Flask, jsonify, render_template_string, request
from ta.momentum import RSIIndicator
from ta.trend import EMAIndicator
from ta.volatility import AverageTrueRange

LOGGER = logging.getLogger("bota")


# ----------------------------------------------------------------------
# Environment helper functions are defined before the dataclass default
# factories so that they are available during class creation.
# ----------------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        LOGGER.warning("Invalid integer for %s, falling back to %s", name, default)
        return default


def _env_json_list(name: str, default: List[str]) -> List[str]:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = json.loads(raw)
        if isinstance(value, list):
            return [str(item).upper() for item in value if item]
    except json.JSONDecodeError:
        LOGGER.warning("Failed to decode JSON list from %s", name)
    return default


@dataclass
class BotConfig:
    """Configuration values for the MT5 trading bot.

    Attributes are populated from environment variables (prefixed with
    ``BOTA_``) or fall back to safe defaults.
    """

    login: int = field(default_factory=lambda: _env_int("BOTA_LOGIN", 0))
    password: str = field(default_factory=lambda: os.getenv("BOTA_PASSWORD", ""))
    server: str = field(default_factory=lambda: os.getenv("BOTA_SERVER", ""))
    symbols: List[str] = field(default_factory=lambda: _env_json_list("BOTA_SYMBOLS", ["XAUUSD"]))
    timeframe: int = field(default_factory=lambda: _env_int("BOTA_TIMEFRAME", mt5.TIMEFRAME_M1))
    loop_seconds: float = field(default_factory=lambda: float(os.getenv("BOTA_LOOP_SECONDS", "4")))

    risk_usd_per_trade: float = field(default_factory=lambda: float(os.getenv("BOTA_RISK_USD_PER_TRADE", "5.0")))
    max_positions_global: int = field(default_factory=lambda: _env_int("BOTA_MAX_POS_GLOBAL", 5))
    max_positions_per_symbol: int = field(default_factory=lambda: _env_int("BOTA_MAX_POS_PER_SYM", 3))

    ema_fast: int = field(default_factory=lambda: _env_int("BOTA_EMA_FAST", 20))
    ema_slow: int = field(default_factory=lambda: _env_int("BOTA_EMA_SLOW", 50))
    rsi_length: int = field(default_factory=lambda: _env_int("BOTA_RSI_LEN", 14))
    atr_length: int = field(default_factory=lambda: _env_int("BOTA_ATR_LEN", 14))
    sl_atr: float = field(default_factory=lambda: float(os.getenv("BOTA_SL_ATR", "1.5")))
    tp_atr: float = field(default_factory=lambda: float(os.getenv("BOTA_TP_ATR", "1.8")))

    host: str = field(default_factory=lambda: os.getenv("BOTA_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("BOTA_PORT", 8080))

    database: Path = field(
        default_factory=lambda: Path(os.getenv("BOTA_DB_FILE", "trades_history.db"))
    )

    def validate(self) -> None:
        """Validate critical configuration options.

        This method raises :class:`ValueError` when a required option is missing
        so that misconfiguration is detected early during start-up.
        """

        if not self.login:
            raise ValueError("MT5 login id must be provided via BOTA_LOGIN")
        if not self.password:
            raise ValueError("MT5 password must be provided via BOTA_PASSWORD")
        if not self.server:
            raise ValueError("MT5 server must be provided via BOTA_SERVER")
        if not self.symbols:
            raise ValueError("At least one trading symbol must be configured")


class TradeDatabase:
    """SQLite backed trade history storage."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        LOGGER.debug("Initialising SQLite database at %s", self.path)
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT,
                    symbol TEXT,
                    side TEXT,
                    price REAL,
                    volume REAL,
                    sl REAL,
                    tp REAL,
                    pnl REAL,
                    ticket INTEGER,
                    comment TEXT
                )
                """
            )
            conn.commit()

    def add_trade(self, record: Dict[str, Any]) -> None:
        LOGGER.debug("Persisting trade record for symbol=%s", record.get("symbol"))
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                """
                INSERT INTO trades (ts, symbol, side, price, volume, sl, tp, pnl, ticket, comment)
                VALUES (:ts, :symbol, :side, :price, :volume, :sl, :tp, :pnl, :ticket, :comment)
                """,
                record,
            )
            conn.commit()

    def recent_trades(self, limit: int = 200) -> List[Dict[str, Any]]:
        with sqlite3.connect(self.path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]


class TradingBot:
    """Encapsulates trading logic, MT5 interaction and the background loop."""

    def __init__(self, config: BotConfig, database: TradeDatabase) -> None:
        self.config = config
        self.database = database

        self.watchlist: List[str] = list(config.symbols)
        self.account_cache: Dict[str, Any] = {}
        self.signal_log: Deque[str] = deque(maxlen=50)
        self.last_message: str = ""

        self._running = threading.Event()
        self._shutdown = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="bot-loop", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------
    # MT5 helpers
    # ------------------------------------------------------------------
    def connect(self) -> None:
        """Initialise the MT5 connection and cache account information."""

        LOGGER.info("Connecting to MetaTrader 5 server '%s'", self.config.server)
        if not mt5.initialize(
            login=self.config.login,
            password=self.config.password,
            server=self.config.server,
        ):
            error = mt5.last_error()
            raise RuntimeError(f"MT5 init failed: {error}")

        account = mt5.account_info()
        self.account_cache = {
            "login": getattr(account, "login", self.config.login),
            "balance": getattr(account, "balance", None),
            "equity": getattr(account, "equity", None),
        }
        LOGGER.info("Connected to MT5 – account=%s", self.account_cache["login"])
        self._ensure_symbols_visible(self.watchlist)

    def shutdown(self) -> None:
        """Shut down the MT5 connection."""

        LOGGER.info("Shutting down MT5 connection")
        try:
            mt5.shutdown()
        except Exception:  # pragma: no cover - MT5 not available in tests
            LOGGER.exception("Failed to shutdown MT5 cleanly")

    def _ensure_symbols_visible(self, symbols: Iterable[str]) -> None:
        for symbol in symbols:
            info = mt5.symbol_info(symbol)
            if not info or not info.visible:
                LOGGER.debug("Selecting symbol %s", symbol)
                mt5.symbol_select(symbol, True)

    # ------------------------------------------------------------------
    # Public API used by the Flask application
    # ------------------------------------------------------------------
    def start(self) -> None:
        LOGGER.info("Starting trading bot loop")
        self._running.set()

    def stop(self) -> None:
        LOGGER.info("Stopping trading bot loop")
        self._running.clear()

    def is_running(self) -> bool:
        return self._running.is_set()

    def status(self) -> Dict[str, Any]:
        return {
            "running": self.is_running(),
            "last": self.last_message,
            "account": self.account_cache,
            "pos_total": self.total_positions(),
            "watchlist": list(self.watchlist),
        }

    def update_watchlist(self, symbols: Iterable[str]) -> None:
        new_symbols = [symbol.upper() for symbol in symbols if symbol]
        if not new_symbols:
            raise ValueError("Watchlist cannot be empty")
        self.watchlist[:] = new_symbols
        self._ensure_symbols_visible(self.watchlist)

    def update_risk(self, risk_usd: float) -> None:
        if risk_usd <= 0:
            raise ValueError("Risk per trade must be positive")
        LOGGER.info("Updating risk per trade: %.2f", risk_usd)
        self.config.risk_usd_per_trade = risk_usd

    def get_signal_log(self) -> List[str]:
        return list(self.signal_log)

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------
    def place_market_order(
        self,
        symbol: str,
        side: str,
        volume: float,
        comment: str,
        use_auto_levels: bool = True,
    ) -> Dict[str, Any]:
        symbol = symbol.upper()
        side = side.upper()
        LOGGER.info("Received manual order request: %s %s (%.2f)", side, symbol, volume)
        self._ensure_symbols_visible([symbol])

        sl, tp = (None, None)
        if use_auto_levels:
            df = self._get_rates(symbol, 200)
            if df is not None and len(df) > 50:
                sl, tp = self._compute_sl_tp(symbol, df, side)

        result = self._send_order(symbol, side, volume, sl, tp, comment=comment)
        success = hasattr(result, "retcode") and result.retcode == mt5.TRADE_RETCODE_DONE
        if success:
            tick = mt5.symbol_info_tick(symbol)
            price = tick.ask if side == "BUY" else tick.bid
            self.database.add_trade(
                {
                    "ts": datetime.utcnow().isoformat(),
                    "symbol": symbol,
                    "side": side,
                    "price": price,
                    "volume": volume,
                    "sl": sl or 0.0,
                    "tp": tp or 0.0,
                    "pnl": 0.0,
                    "ticket": getattr(result, "order", 0),
                    "comment": comment,
                }
            )
        return {"ok": success, "res": str(result)}

    def close_positions(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        positions = self._open_positions(symbol)
        closed = 0
        for pos in positions:
            symbol = pos.symbol
            side = "SELL" if pos.type == mt5.POSITION_TYPE_BUY else "BUY"
            volume = pos.volume
            LOGGER.info("Closing position %s via market %s", pos.ticket, side)
            self._send_order(symbol, side, volume, comment="close")
            closed += 1
        return {"closed": closed}

    def list_symbols(self, limit: int = 500) -> List[Dict[str, Any]]:
        result = []
        infos = mt5.symbols_get()
        for info in infos[:limit]:
            result.append({"name": info.name, "visible": info.visible, "path": info.path})
        return result

    # ------------------------------------------------------------------
    # Command parsing
    # ------------------------------------------------------------------
    def handle_command(self, text: str) -> Dict[str, Any]:
        command = _parse_command(text)
        LOGGER.debug("Handling chat command: %s", command)
        op = command.get("op")

        try:
            if op == "set_symbols":
                self.update_watchlist(command["symbols"])
                return {"ok": True, "watchlist": self.watchlist}
            if op == "market":
                return self.place_market_order(
                    command["symbol"],
                    command["side"],
                    command["volume"],
                    comment="chat",
                )
            if op == "close_all":
                return self.close_positions(command.get("symbol"))
            if op == "start":
                self.start()
                return {"ok": True, "running": True}
            if op == "stop":
                self.stop()
                return {"ok": True, "running": False}
            if op == "set_risk":
                self.update_risk(command["usd"])
                return {"ok": True, "risk_usd_per_trade": self.config.risk_usd_per_trade}
        except Exception as exc:  # pragma: no cover - interacts with MT5
            LOGGER.exception("Command failed: %s", exc)
            return {"ok": False, "error": str(exc)}

        return {"ok": False, "error": "unknown command", "echo": text}

    # ------------------------------------------------------------------
    # Background loop
    # ------------------------------------------------------------------
    def _run_loop(self) -> None:  # pragma: no cover - threaded loop
        LOGGER.debug("Background trading loop started")
        while not self._shutdown.is_set():
            try:
                if not self._running.is_set():
                    time.sleep(1)
                    continue

                for symbol in list(self.watchlist):
                    self._ensure_symbols_visible([symbol])
                    df = self._get_rates(symbol, 500)
                    if df is None or len(df) < (self.config.ema_slow + self.config.atr_length + 5):
                        self.last_message = f"{symbol}: waiting for data"
                        continue

                    signal = self._build_signal(df)
                    price = df["close"].iloc[-1]
                    timestamp = datetime.now().strftime("%H:%M:%S")
                    line = f"{timestamp} {symbol} {price:.2f} sig={signal}"
                    self.last_message = line
                    self.signal_log.append(line)

                    if signal in {"BUY", "SELL"} and self._can_trade(symbol):
                        sl, tp = self._compute_sl_tp(symbol, df, signal)
                        lot = self._lot_from_usd(symbol, self.config.risk_usd_per_trade, df)
                        result = self._send_order(symbol, signal, lot, sl, tp, comment="auto")
                        if hasattr(result, "retcode") and result.retcode == mt5.TRADE_RETCODE_DONE:
                            ticket = getattr(result, "order", 0)
                            self.database.add_trade(
                                {
                                    "ts": datetime.utcnow().isoformat(),
                                    "symbol": symbol,
                                    "side": signal,
                                    "price": price,
                                    "volume": lot,
                                    "sl": sl,
                                    "tp": tp,
                                    "pnl": 0.0,
                                    "ticket": ticket,
                                    "comment": "auto",
                                }
                            )
                            self.last_message = f"✅ {signal} {symbol} lot={lot} @ {price:.2f}"
                        else:
                            self.last_message = f"❌ order_send: {result}"
                time.sleep(self.config.loop_seconds)
            except Exception as exc:
                LOGGER.exception("Error in trading loop: %s", exc)
                self.last_message = f"LoopError: {exc}"
                time.sleep(2)

    # ------------------------------------------------------------------
    # Low level helpers (mostly mirror original script for parity)
    # ------------------------------------------------------------------
    def _get_rates(self, symbol: str, count: int = 500) -> Optional[pd.DataFrame]:
        now = datetime.utcnow()
        frm = now - timedelta(minutes=count + 5)
        rates = mt5.copy_rates_range(symbol, self.config.timeframe, frm, now)
        if rates is None or len(rates) == 0:
            return None
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s")
        return df

    @staticmethod
    def _ema(series: Iterable[float], window: int) -> pd.Series:
        return EMAIndicator(pd.Series(series), window=window).ema_indicator()

    @staticmethod
    def _rsi(series: Iterable[float], window: int) -> pd.Series:
        return RSIIndicator(pd.Series(series), window=window).rsi()

    @staticmethod
    def _atr(df: pd.DataFrame, window: int) -> pd.Series:
        indicator = AverageTrueRange(
            high=df["high"], low=df["low"], close=df["close"], window=window
        )
        return indicator.average_true_range()

    def _build_signal(self, df: pd.DataFrame) -> str:
        close = df["close"].values
        efast = self._ema(close, self.config.ema_fast).iloc[-1]
        eslow = self._ema(close, self.config.ema_slow).iloc[-1]
        rsi_val = self._rsi(close, self.config.rsi_length).iloc[-1]

        bull_eng = _is_bullish_engulfing(df)
        bear_eng = _is_bearish_engulfing(df)
        hammer = _is_hammer(df.iloc[-1])
        star = _is_shooting_star(df.iloc[-1])

        score_long = 0.0
        score_short = 0.0
        if efast > eslow:
            score_long += 0.35
        if efast < eslow:
            score_short += 0.35
        if rsi_val < 35:
            score_long += 0.25
        if rsi_val > 65:
            score_short += 0.25
        if bull_eng:
            score_long += 0.25
        if bear_eng:
            score_short += 0.25
        if hammer:
            score_long += 0.15
        if star:
            score_short += 0.15

        if score_long >= 0.6 and score_long > score_short:
            return "BUY"
        if score_short >= 0.6 and score_short > score_long:
            return "SELL"
        return "WAIT"

    def _compute_sl_tp(self, symbol: str, df: pd.DataFrame, side: str) -> Tuple[float, float]:
        atr_value = self._atr(df, self.config.atr_length).iloc[-1]
        price = df["close"].iloc[-1]
        sl = atr_value * self.config.sl_atr
        tp = atr_value * self.config.tp_atr
        if side.upper() == "BUY":
            return price - sl, price + tp
        return price + sl, price - tp

    def _open_positions(self, symbol: Optional[str] = None) -> List[Any]:
        positions = mt5.positions_get(symbol=symbol) if symbol else mt5.positions_get()
        return [] if positions is None else list(positions)

    def total_positions(self) -> int:
        return len(self._open_positions())

    def _can_trade(self, symbol: str) -> bool:
        if self.total_positions() >= self.config.max_positions_global:
            return False
        if len(self._open_positions(symbol)) >= self.config.max_positions_per_symbol:
            return False
        return True

    def _send_order(
        self,
        symbol: str,
        side: str,
        volume: float,
        sl: Optional[float] = None,
        tp: Optional[float] = None,
        comment: str = "bota",
    ) -> Any:
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return {"err": "no tick"}

        order_type = mt5.ORDER_TYPE_BUY if side.upper() == "BUY" else mt5.ORDER_TYPE_SELL
        price = tick.ask if order_type == mt5.ORDER_TYPE_BUY else tick.bid
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(volume),
            "type": order_type,
            "price": price,
            "deviation": 160,
            "magic": 51017,
            "comment": comment,
            "type_filling": mt5.ORDER_FILLING_IOC,
            "type_time": mt5.ORDER_TIME_GTC,
        }
        if sl is not None:
            request["sl"] = sl
        if tp is not None:
            request["tp"] = tp

        return mt5.order_send(request)

    def _lot_from_usd(self, symbol: str, risk_usd: float, df: pd.DataFrame) -> float:
        atr_value = self._atr(df, self.config.atr_length).iloc[-1]
        if atr_value <= 0:
            return 0.01
        base_lot = max(0.01, min(0.5, risk_usd / (atr_value * 10)))
        return round(base_lot, 2)

    def stop_loop(self) -> None:
        self._shutdown.set()
        self._running.clear()
        self._thread.join(timeout=5)


# ----------------------------------------------------------------------
# Utility helpers
# ----------------------------------------------------------------------
def _parse_command(text: str) -> Dict[str, Any]:
    text = text.strip().lower()

    match = re.match(r"set\s+symbols\s+(.+)", text)
    if match:
        raw = match.group(1).upper().replace(" ", "")
        symbols = [symbol for symbol in raw.split(",") if symbol]
        return {"op": "set_symbols", "symbols": symbols}

    match = re.match(r"(buy|sell)\s+([a-z0-9\._-]+)\s+([\d\.]+)", text)
    if match:
        side, symbol, volume = match.groups()
        return {
            "op": "market",
            "side": side.upper(),
            "symbol": symbol.upper(),
            "volume": float(volume),
        }

    if text == "close all":
        return {"op": "close_all", "symbol": None}

    match = re.match(r"close\s+([a-z0-9\._-]+)", text)
    if match:
        return {"op": "close_all", "symbol": match.group(1).upper()}

    if text == "start":
        return {"op": "start"}
    if text == "stop":
        return {"op": "stop"}

    match = re.match(r"set\s+risk\s+([\d\.]+)", text)
    if match:
        return {"op": "set_risk", "usd": float(match.group(1))}

    return {"op": "unknown", "text": text}


def _is_bullish_engulfing(df: pd.DataFrame) -> bool:
    if len(df) < 2:
        return False
    o1, c1 = df["open"].iloc[-2], df["close"].iloc[-2]
    o2, c2 = df["open"].iloc[-1], df["close"].iloc[-1]
    return (c1 < o1) and (c2 > o2) and (c2 > o1) and (o2 < c1)


def _is_bearish_engulfing(df: pd.DataFrame) -> bool:
    if len(df) < 2:
        return False
    o1, c1 = df["open"].iloc[-2], df["close"].iloc[-2]
    o2, c2 = df["open"].iloc[-1], df["close"].iloc[-1]
    return (c1 > o1) and (c2 < o2) and (c2 < o1) and (o2 > c1)


def _is_hammer(row: pd.Series) -> bool:
    o, c, h, l = row["open"], row["close"], row["high"], row["low"]
    body = abs(c - o) + 1e-9
    lower = min(o, c) - l
    upper = h - max(o, c)
    return (lower >= 2 * body) and (upper <= 0.3 * body)


def _is_shooting_star(row: pd.Series) -> bool:
    o, c, h, l = row["open"], row["close"], row["high"], row["low"]
    body = abs(c - o) + 1e-9
    upper = h - max(o, c)
    lower = min(o, c) - l
    return (upper >= 2 * body) and (lower <= 0.3 * body)


# ----------------------------------------------------------------------
# Flask application
# ----------------------------------------------------------------------
TEMPLATE = """
<html>
  <body style="background:#0b0b0b;color:#eee;font-family:Inter,Arial;line-height:1.4;margin:24px">
    <h2>BotA Dashboard</h2>
    <p>Status: <b style="color:{{ '#0f0' if running else '#f33' }}">{{ 'RUNNING' if running else 'STOPPED' }}</b></p>
    <p>Account: {{ account }}</p>
    <p>Watchlist: {{ watchlist }}</p>
    <p>Last: {{ last_msg }}</p>
    <p>
      <button onclick="fetch('/start',{method:'POST'}).then(()=>location.reload())">Start</button>
      <button onclick="fetch('/stop',{method:'POST'}).then(()=>location.reload())">Stop</button>
      <button onclick="fetch('/symbols').then(r=>r.json()).then(j=>alert(JSON.stringify(j.slice(0,200),null,2)))">List Symbols</button>
      <button onclick="fetch('/status').then(r=>r.json()).then(j=>alert(JSON.stringify(j,null,2)))">Status JSON</button>
      <button onclick="fetch('/history').then(r=>r.json()).then(j=>alert(JSON.stringify(j,null,2)))">History (last)</button>
    </p>
    <hr style="border-color:#333">
    <h3>Sofort-Trade</h3>
    <form onsubmit="sendOpen(event)" style="display:grid;grid-template-columns:150px 150px 150px 1fr;gap:8px;max-width:800px">
      <input id="sym" placeholder="Symbol z.B. XAUUSD" value="XAUUSD">
      <select id="side"><option>BUY</option><option>SELL</option></select>
      <input id="vol" placeholder="Lot z.B. 0.05" value="0.05">
      <input id="comment" placeholder="Kommentar" value="manual">
      <button>Order senden</button>
    </form>
    <script>
      async function sendOpen(e){
        e.preventDefault();
        const body = {
          symbol: document.getElementById('sym').value.trim(),
          side: document.getElementById('side').value.trim(),
          volume: parseFloat(document.getElementById('vol').value),
          comment: document.getElementById('comment').value.trim()
        };
        await fetch('/open',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
        alert('Gesendet!');
      }
    </script>
    <hr style="border-color:#333">
    <h3>Chat / Befehle</h3>
    <p>Beispiele: <code>buy xauusd 0.05</code> | <code>sell btcusd 0.02</code> | <code>set symbols XAUUSD,BTCUSD</code> | <code>close all</code> | <code>set risk 7</code> | <code>start</code>/<code>stop</code></p>
    <form onsubmit="sendCmd(event)" style="display:flex;gap:8px;max-width:900px">
      <input id="cmd" style="flex:1" placeholder="Befehl eingeben...">
      <button>Senden</button>
    </form>
    <script>
      async function sendCmd(e){
        e.preventDefault();
        const text = document.getElementById('cmd').value;
        const r = await fetch('/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});
        const j = await r.json();
        alert(JSON.stringify(j,null,2));
      }
    </script>
    <hr style="border-color:#333">
    <h3>Letzte Signale</h3>
    <div style="font-family:ui-monospace,Consolas,monospace">{{ signals_html|safe }}</div>
  </body>
</html>
"""


def create_app(bot: TradingBot) -> Flask:
    app = Flask(__name__)

    @app.get("/")
    def home() -> str:
        status = bot.status()
        return render_template_string(
            TEMPLATE,
            running=status["running"],
            last_msg=status["last"],
            account=status["account"],
            watchlist=status["watchlist"],
            signals_html="<br>".join(bot.get_signal_log()[-15:]),
        )

    @app.post("/start")
    def http_start() -> Any:
        bot.start()
        return jsonify({"ok": True})

    @app.post("/stop")
    def http_stop() -> Any:
        bot.stop()
        return jsonify({"ok": True})

    @app.get("/status")
    def http_status() -> Any:
        return jsonify(bot.status())

    @app.get("/history")
    def http_history() -> Any:
        return jsonify(bot.database.recent_trades())

    @app.get("/symbols")
    def http_symbols() -> Any:
        return jsonify(bot.list_symbols())

    @app.post("/open")
    def http_open() -> Any:
        payload = request.get_json(force=True)
        symbol = payload.get("symbol", "XAUUSD")
        side = payload.get("side", "BUY")
        volume = float(payload.get("volume", 0.05))
        comment = payload.get("comment", "manual")
        result = bot.place_market_order(symbol, side, volume, comment)
        return jsonify(result)

    @app.post("/close_all")
    def http_close_all() -> Any:
        payload = request.get_json(force=True, silent=True) or {}
        return jsonify(bot.close_positions(payload.get("symbol")))

    @app.post("/command")
    def http_command() -> Any:
        payload = request.get_json(force=True)
        text = payload.get("text", "")
        return jsonify(bot.handle_command(text))

    return app


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> None:  # pragma: no cover - CLI entry
    parser = argparse.ArgumentParser(description="BotA MT5 trading bot")
    parser.add_argument("--host", help="Flask host override")
    parser.add_argument("--port", type=int, help="Flask port override")
    parser.add_argument(
        "--log-level",
        default=os.getenv("BOTA_LOG_LEVEL", "INFO"),
        help="Python logging level (default: INFO)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    config = BotConfig()
    config.validate()

    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port

    database = TradeDatabase(config.database)
    bot = TradingBot(config, database)
    bot.connect()

    app = create_app(bot)
    LOGGER.info("Starting Flask server on %s:%s", config.host, config.port)
    try:
        app.run(host=config.host, port=config.port)
    finally:
        bot.stop_loop()
        bot.shutdown()


if __name__ == "__main__":  # pragma: no cover - CLI entry
    main()
