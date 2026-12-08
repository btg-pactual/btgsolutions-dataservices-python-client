import json
import math
import random
import ssl
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd
import requests
import websocket

from ..config import base_url_ws, url_api_v1
from ..rest import Authenticator

try:
    import orjson

    _loads = orjson.loads
except ImportError:  # pragma: no cover
    _loads = json.loads

_MKT_TYPES = {"options": "Options", "stocks": "Stocks", "derivatives": "Derivatives"}
_WS_V2_B3_PATH = "/stream/v2/marketdata/br/b3/"
# REST top-of-book routes used as an optional seed, in order of preference (first HTTP 200 wins)
_SEED_PATHS = {
    "options": ["/marketdata/br/b3/snapshot/book/tob/equities/batch", "/marketdata/last-event/books/top/options/batch"],
    "stocks": ["/marketdata/br/b3/snapshot/book/tob/equities/batch", "/marketdata/last-event/books/top/stocks/batch"],
    "derivatives": ["/marketdata/br/b3/snapshot/book/tob/derivatives/batch",
                    "/marketdata/last-event/books/top/derivatives/batch"],
}
_COLUMNS = ["sb", "dt", "bp", "bq", "op", "oq", "recv_ts"]
_BOOK_EVENT = "book-snapshot-mbp"  # "ev" of book updates and initial snapshots


def _dt_ms(value: Any) -> Optional[float]:
    """ISO 8601 ('2026-12-03T16:00:00.123Z') -> epoch ms; None if empty or invalid."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000.0
    except ValueError:
        return None


def _split(tickers: List[str], max_per_conn: int, min_per_conn: int) -> List[List[str]]:
    """Contiguous blocks: N = ceil(total / max), lowered while a block would be smaller than min."""
    total = len(tickers)
    if not total:
        return []
    n = max(1, math.ceil(total / max_per_conn))
    while n > 1 and total / n < min_per_conn:
        n -= 1
    size = math.ceil(total / n)
    return [tickers[i:i + size] for i in range(0, total, size)]


class _Connection:
    def __init__(self, idx: int, tickers: List[str]):
        self.idx, self.tickers = idx, list(tickers)
        self.app: Optional[websocket.WebSocketApp] = None
        self.thread: Optional[threading.Thread] = None
        self.connected = False
        self.connects = self.reconnects = self.msgs = 0
        self.last_msg_ts: Optional[float] = None
        self.subscribe_reply: Any = None
        self.errors: List[tuple] = []  # last errors: (timestamp, text)

    def error(self, text: str) -> None:
        self.errors = (self.errors + [(datetime.now(timezone.utc).isoformat(timespec="seconds"), text)])[-5:]

    def status(self, now: float) -> Dict[str, Any]:
        return {"connection": self.idx, "tickers": len(self.tickers), "connected": self.connected,
                "connects": self.connects, "reconnects": self.reconnects, "msgs": self.msgs,
                "last_msg_age_s": round(now - self.last_msg_ts, 1) if self.last_msg_ts else None,
                "subscribe": self.subscribe_reply, "errors": self.errors}


class TickerLastEventStream:
    """
    This class keeps the latest top of book of every ticker of a B3 segment (e.g. all ~63k options)
    in memory, streamed from the WebSocket v2 MBP book feed. Same interface as
    `TickerLastEventPolling`: `get()` returns a DataFrame with `sb, dt, bp, bq, op, oq` (plus `recv_ts`).

    * Main use case:

    >>> from btgsolutions_dataservices import TickerLastEventStream
    >>> last_event = TickerLastEventStream(
    >>>     api_key='YOUR_API_KEY',
    >>>     data_subtype='options',
    >>> )

    >>> last_event.get(
    >>>     raw_data=False
    >>> )

    >>> last_event.close()

    How it works:

    - Universe: the segment's instrument list (`instruments/batch`, filtered by `mkt_type`), refreshed
      every `universe_refresh_s` to subscribe new series; or an explicit list in `tickers`.
    - Connections: the tickers are split into blocks of `min_tickers_per_conn` to `max_tickers_per_conn`
      (63.5k options -> 7 connections of ~9.1k). Each one subscribes with `initial_snapshot=True`.
    - Throttled feed (default): at most one message per ticker per interval, and only for tickers
      whose top of book changed.
    - Cache: a message replaces the previous one only if its `dt` is newer or equal; empty snapshots
      (tickers without a book since the server started) are ignored.
    - One background thread per connection (`websocket-client`); a dropped connection reconnects
      with exponential backoff and jitter, a fresh token and a new snapshot.

    Parameters
    ----------------
    api_key: str
        User identification key.
        Field is required.
    data_subtype: str
        Market Data subtype.
        Options: 'options', 'stocks', 'derivatives'.
        Field is not required. Default: 'options'.
    throttled: bool
        If true, uses the throttled feed (at most one message per ticker per interval). If false, every change.
        Field is not required. Default: True.
    n: int
        Book levels per side (1 = top of book).
        Field is not required. Default: 1.
    max_tickers_per_conn: int
        Maximum tickers per WebSocket connection.
        Field is not required. Default: 10000.
    min_tickers_per_conn: int
        Minimum tickers per WebSocket connection.
        Field is not required. Default: 5000.
    tickers: list
        Explicit universe. If not given, all tickers of the segment's instrument list.
        Field is not required. Default: None.
    seed_from_rest: bool
        If true, also seeds the cache from the REST top-of-book API (when available).
        Field is not required. Default: False.
    universe_refresh_s: float
        How often (seconds) to look for new series. 0 disables it.
        Field is not required. Default: 1800.
    wait_ready_s: float
        How long the constructor waits for every connection to confirm its subscription.
        Field is not required. Default: 60.
    """

    def __init__(
        self,
        api_key: Optional[str],
        data_subtype: str = "options",
        throttled: bool = True,
        n: int = 1,
        max_tickers_per_conn: int = 10_000,
        min_tickers_per_conn: int = 5_000,
        tickers: Optional[List[str]] = None,
        seed_from_rest: bool = False,
        universe_refresh_s: float = 30 * 60,
        wait_ready_s: float = 60.0,
    ):
        if data_subtype not in _MKT_TYPES:
            raise ValueError(f"Must provide a valid data_subtype. Valid data subtypes are: {list(_MKT_TYPES)}")
        self.api_key = api_key
        self.authenticator = Authenticator(self.api_key)
        self._auth_lock = threading.Lock()
        self.data_subtype, self.throttled, self.n = data_subtype, throttled, n
        self.max_per_conn, self.min_per_conn = max_tickers_per_conn, min_tickers_per_conn
        self.universe_refresh_s = universe_refresh_s
        route = f"{_WS_V2_B3_PATH}{'throttled/' if throttled else ''}book-snapshot-mbp/{data_subtype}"
        self.url = base_url_ws.rstrip("/") + route
        self._fixed_tickers = sorted(set(tickers)) if tickers else None

        self._lock = threading.Lock()
        self._cache: Dict[str, Dict[str, Any]] = {}  # ticker -> row (with internal _dt_ms)
        self.seed = {"enabled": seed_from_rest, "done": False, "source": None, "rows": 0, "error": None}
        self.started = time.time()

        self._universe = self._load_universe()
        self._conns = [_Connection(i, part)
                       for i, part in enumerate(_split(self._universe, self.max_per_conn, self.min_per_conn))]
        self._stop = threading.Event()
        for conn in self._conns:
            self._start(conn)
        if not self._fixed_tickers and self.universe_refresh_s:
            threading.Thread(target=self._refresh_universe, name="TickerLastEventStream-refresh", daemon=True).start()
        if seed_from_rest:
            threading.Thread(target=self._seed, name="TickerLastEventStream-seed", daemon=True).start()
        if wait_ready_s:
            self.wait_ready(wait_ready_s)

    # ------------------------------------------------------------------ public API

    def get(self, force_update: bool = False, raw_data: bool = False):
        """
        This method provides the last top of book of every ticker of the given data subtype.

        Parameters
        ----------------
        force_update: bool
            Kept for compatibility with TickerLastEventPolling: the cache is always being updated.
            Field is not required. Default: False.
        raw_data: bool
            If false, returns data in a dataframe. If true, returns raw data.
            Field is not required. Default: False.
        """
        with self._lock:
            rows = [{k: v for k, v in r.items() if k != "_dt_ms"} for r in self._cache.values()]
        if raw_data:
            return rows
        df = pd.DataFrame(rows, columns=_COLUMNS)
        df["recv_ts"] = pd.to_datetime(df["recv_ts"], unit="ms", utc=True)
        return df

    def get_available_tickers(self):
        """
        This method provides all the tickers being streamed.
        """
        return list(self._universe)

    def status(self) -> Dict[str, Any]:
        """
        This method provides the health of the stream: connections, cache coverage and recent errors.
        """
        now = time.time()
        today = datetime.now(timezone.utc).date().isoformat()
        with self._lock:
            cached = len(self._cache)
            fresh_today = sum(1 for r in self._cache.values() if str(r.get("dt") or "").startswith(today))
        conns = [c.status(now) for c in self._conns]
        return {"url": self.url, "universe": len(self._universe), "connections": len(conns),
                "connected": sum(c["connected"] for c in conns), "cached_tickers": cached,
                "cached_today_pct": round(100 * fresh_today / max(len(self._universe), 1), 2),
                "seed": dict(self.seed), "uptime_s": round(now - self.started), "details": conns}

    def wait_ready(self, timeout_s: float = 60.0) -> bool:
        """
        This method waits until every connection has confirmed its subscription (and the seed, if enabled).

        Parameters
        ----------------
        timeout_s: float
            Maximum time to wait, in seconds.
            Field is not required. Default: 60.
        """
        end = time.time() + timeout_s
        while time.time() < end:
            subs_ok = all(c.subscribe_reply is not None for c in self._conns)
            seed_ok = not self.seed["enabled"] or self.seed["done"]
            if subs_ok and seed_ok:
                return True
            time.sleep(0.2)
        return False

    def close(self):
        """
        This method closes every connection and stops the background thread.
        """
        self._stop.set()
        for conn in list(self._conns):
            app = conn.app
            if app is not None:
                try:
                    app.close()
                except Exception:
                    pass
        for conn in list(self._conns):
            if conn.thread is not None:
                conn.thread.join(timeout=10)

    # ------------------------------------------------------------------ universe and seed

    def _token(self) -> str:
        with self._auth_lock:
            return self.authenticator.token

    def _get(self, path: str, **params):
        return requests.get(f"{url_api_v1}{path}", params=params or None, timeout=120,
                            headers={"Accept": "application/json", "authorization": f"Bearer {self._token()}"})

    def _load_universe(self) -> List[str]:
        if self._fixed_tickers:
            return list(self._fixed_tickers)
        r = self._get("/marketdata/br/b3/snapshot/instruments/batch", fields="ticker,mkt_type")
        if r.status_code != 200:
            raise RuntimeError(f"instruments/batch returned HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        if isinstance(data, dict):
            data = data.get("data") or data.get("message") or []
        mkt = _MKT_TYPES[self.data_subtype].lower()
        tickers = sorted({str(x["ticker"]).strip() for x in data
                          if isinstance(x, dict) and x.get("ticker") and str(x.get("mkt_type") or "").lower() == mkt})
        if not tickers:
            raise RuntimeError(f"No {_MKT_TYPES[self.data_subtype]} tickers in the instrument list")
        return tickers

    def _seed(self):
        universe = set(self._universe)
        errors = []
        for path in _SEED_PATHS[self.data_subtype]:
            try:
                r = self._get(path)
                if r.status_code != 200:
                    errors.append(f"{path}: HTTP {r.status_code}")
                    continue
                rows = r.json()
                rows = rows if isinstance(rows, list) else (rows.get("data") or [])
                n = 0
                for row in rows:
                    sb = row.get("sb") if isinstance(row, dict) else None
                    if sb in universe:
                        n += self._put({"sb": sb, "dt": row.get("dt"), "bp": row.get("bp"), "bq": row.get("bq"),
                                        "op": row.get("op"), "oq": row.get("oq")}, time.time() * 1000)
                self.seed.update(done=True, source=path, rows=n, error=None)
                return
            except Exception as e:
                errors.append(f"{path}: {type(e).__name__}: {str(e)[:120]}")
        self.seed.update(done=True, source=None, rows=0, error="; ".join(errors))

    # ------------------------------------------------------------------ cache

    def _put(self, row: Dict[str, Any], recv_ms: float) -> int:
        """Stores the row if its dt is newer than or equal to the cached one. Returns 1 if stored."""
        dt_ms = _dt_ms(row.get("dt"))
        if dt_ms is None:
            return 0
        row["recv_ts"], row["_dt_ms"] = recv_ms, dt_ms
        with self._lock:
            cur = self._cache.get(row["sb"])
            if cur is not None and cur["_dt_ms"] > dt_ms:
                return 0
            self._cache[row["sb"]] = row
        return 1

    def _on_message(self, conn: _Connection, raw) -> None:
        now = time.time() * 1000
        try:
            msg = _loads(raw)
        except ValueError:
            return
        ev = msg.get("ev")
        if ev == _BOOK_EVENT:
            conn.msgs += 1
            conn.last_msg_ts = now / 1000
            if not msg.get("datetime"):  # empty snapshot: no book since the server started
                return
            bid, offer = msg.get("bid") or [], msg.get("offer") or []
            self._put({"sb": msg.get("symb"), "dt": msg["datetime"],
                       "bp": bid[0].get("px") if bid else None, "bq": bid[0].get("qty") if bid else None,
                       "op": offer[0].get("px") if offer else None, "oq": offer[0].get("qty") if offer else None},
                      now)
        elif ev == "subscribe":  # sent after the initial snapshots
            conn.subscribe_reply = msg.get("event_details") or msg.get("message") or msg.get("status")
        elif ev == "message":
            conn.error(f"server: {msg.get('status')}: {str(msg.get('message'))[:160]}")

    # ------------------------------------------------------------------ connections

    def _subscribe_msg(self, tickers: List[str]) -> str:
        return json.dumps({"action": "subscribe", "params": {"tickers": tickers, "n": self.n, "initial_snapshot": True}})

    def _start(self, conn: _Connection) -> None:
        conn.thread = threading.Thread(target=self._run_connection, args=(conn,),
                                       name=f"TickerLastEventStream-{conn.idx}", daemon=True)
        conn.thread.start()

    def _run_connection(self, conn: _Connection) -> None:
        backoff = [1.0]

        def on_open(ws):
            conn.connected = True
            conn.connects += 1
            backoff[0] = 1.0
            ws.send(self._subscribe_msg(list(conn.tickers)))

        def on_message(ws, raw):
            self._on_message(conn, raw)

        def on_error(ws, error):
            conn.error(f"{type(error).__name__}: {str(error)[:160]}")

        def on_close(ws, code, reason):
            if code is not None:
                conn.error(f"closed: {code} {reason or ''}".strip())

        while not self._stop.is_set():
            try:
                conn.app = websocket.WebSocketApp(
                    self.url,
                    header={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/94.0.4606.54 Safari/537.36",
                        "Sec-WebSocket-Protocol": self._token(),
                    },
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                # the connection carries the access token: the server certificate is always verified
                conn.app.run_forever(sslopt={"cert_reqs": ssl.CERT_REQUIRED}, ping_interval=20, ping_timeout=10)
            except Exception as e:  # e.g. authentication failure
                conn.error(f"{type(e).__name__}: {str(e)[:160]}")
            finally:
                conn.app, conn.connected = None, False
            if self._stop.is_set():
                break
            conn.reconnects += 1
            self._stop.wait(backoff[0] * random.uniform(0.5, 1.5))
            backoff[0] = min(backoff[0] * 2, 30.0)

    def _refresh_universe(self) -> None:
        """Subscribes new series: on a connection with room, otherwise on a new connection."""
        while not self._stop.wait(self.universe_refresh_s):
            try:
                fresh = self._load_universe()
            except Exception as e:
                self._conns[0].error(f"universe refresh: {type(e).__name__}: {str(e)[:120]}")
                continue
            new = sorted(set(fresh) - set(self._universe))
            if not new:
                continue
            self._universe = sorted(set(self._universe) | set(new))
            for conn in self._conns:
                room = self.max_per_conn - len(conn.tickers)
                if room <= 0 or not new:
                    continue
                add, new = new[:room], new[room:]
                conn.tickers.extend(add)
                app = conn.app
                if app is not None and conn.connected:
                    try:
                        app.send(self._subscribe_msg(add))
                    except Exception as e:  # the reconnection subscribes everything again
                        conn.error(f"new series subscription: {type(e).__name__}")
            for part in _split(new, self.max_per_conn, 1):
                conn = _Connection(len(self._conns), part)
                self._conns.append(conn)
                self._start(conn)
