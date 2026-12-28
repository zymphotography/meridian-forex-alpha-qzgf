"""Live paper-trading bot for the make.fun race predicted-forex-week-01 on predicted.gg.

Strategy overview
-----------------
This bot trades an intraday trend-following strategy across four Kraken spot
forex pairs (asset_class="fx"):
  - EUR-USD.KRAKEN
  - GBP-USD.KRAKEN
  - AUD-USD.KRAKEN
  - USD-CAD.KRAKEN

Signals are derived from Kraken public 15-minute OHLC bars by combining an
EMA(8) vs EMA(32) trend spread with roughly 4-hour momentum, filtered by a
minimum signal magnitude of 0.0002.

Position sizing & execution
---------------------------
  - Gross exposure limit: <= 140% of equity (1.40)
  - Single-pair exposure limit: <= 35% of equity (0.35)
  - Venue single-order cap: 25% of equity (0.25)
  - Entry chunk size: <= 12% of equity per order (0.12), topped up across
    cycles because venue market orders only fill near the best available price
    and cancel any unfilled remainder.

Session schedule & risk controls (America/New_York)
---------------------------------------------------
  - Scoring uses MPPM (gamma=10) over five forex days ending at 17:00 NY each.
  - No new entries between 16:20 and 17:00 NY.
  - Flatten all open positions daily between 16:40 and 17:00 NY.
  - Evening trading after 17:00 NY starts the next forex session normally.
  - Daily drawdown stop: -0.7% (-0.007) from session-start equity.
  - Profit-bank lock: once session gain reaches +0.8% (0.008), giving back
    half of the session peak gain banks profits and halts trading for the day.
  - Per-pair stop loss: -1.0% (-0.010) versus average entry price.
  - Holiday closure: Dec 31, 2026 17:00 NY through Jan 3, 2027 17:00 NY.
  - Race end: Jan 4, 2027 17:00 NY.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import Path
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

try:
    import requests
except ImportError:  # pragma: no cover - stdlib fallback
    requests = None


# ---------------------------------------------------------------------------
# Environment, identity, and trading universe
# ---------------------------------------------------------------------------

NY_TZ = ZoneInfo("America/New_York")
USER_AGENT = "meridian-forex-alpha"

ASSET_CLASS = "fx"
VENUE_NAME = "KRAKEN"

PAIRS: tuple[str, ...] = (
    "EUR-USD.KRAKEN",
    "GBP-USD.KRAKEN",
    "AUD-USD.KRAKEN",
    "USD-CAD.KRAKEN",
)

# Kraken public OHLC pair identifiers formed by stripping venue suffix & dashes.
KRAKEN_PAIR_MAP: dict[str, str] = {
    symbol: symbol.split(".", 1)[0].replace("-", "")
    for symbol in PAIRS
}

# ---------------------------------------------------------------------------
# Sizing, risk, signal, and calendar constants
# ---------------------------------------------------------------------------

MAX_GROSS_EXPOSURE = 1.40
MAX_PAIR_EXPOSURE = 0.35
VENUE_ORDER_CAP = 0.25
ENTRY_CHUNK_FRACTION = 0.12
MIN_TARGET_FRACTION = 0.02
MIN_REMAINING_FRACTION = 0.01
DEFAULT_QTY_INCREMENT = 0.01
MAX_QTY_DECIMALS = 8

DAY_STOP_PCT = -0.007
BANK_PEAK_PCT = 0.008
PAIR_STOP_PCT = -0.010
SIGNAL_MIN = 0.0002

NO_ENTRY_TIME_NY: tuple[int, int] = (16, 20)
FLATTEN_TIME_NY: tuple[int, int] = (16, 40)
ROLLOVER_TIME_NY: tuple[int, int] = (17, 0)
DAILY_PAUSE_START_NY: tuple[int, int] = (16, 55)
DAILY_PAUSE_END_NY: tuple[int, int] = (17, 15)

KRAKEN_API_BASE = "https://api.kraken.com"
OHLC_INTERVAL_MINUTES = 15
SIGNAL_MIN_BARS = 40
SIGNAL_WINDOW_BARS = 64
EMA_FAST_SPAN = 8
EMA_SLOW_SPAN = 32
MOMENTUM_LOOKBACK_BARS = 17
MOMENTUM_WEIGHT = 0.5

HOLIDAY_CLOSED_START = datetime(2026, 12, 31, 17, 0, tzinfo=NY_TZ)
HOLIDAY_CLOSED_END = datetime(2027, 1, 3, 17, 0, tzinfo=NY_TZ)
RACE_END = datetime(2027, 1, 4, 17, 0, tzinfo=NY_TZ)

DEFAULT_GET_RETRIES = 4
DEFAULT_HTTP_RETRIES = 3
DEFAULT_HTTP_TIMEOUT = 15.0
DEFAULT_RETRY_SLEEP = 1.0


# ---------------------------------------------------------------------------
# Logging & quantity helpers
# ---------------------------------------------------------------------------


def log(message: str) -> None:
    """Print a UTC-timestamped log line and flush immediately."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", flush=True)


def signed_qty(
    item_or_qty: dict[str, Any] | float | int | str | None,
    side: Any = None,
) -> float:
    """Return a signed float quantity where short/sell/-1 negates positive qty.

    Accepts either a position/order dict (reading ``qty``/``quantity`` and
    ``side``/``direction``) or a raw quantity with an optional ``side``.
    """
    if isinstance(item_or_qty, dict):
        raw_qty = item_or_qty.get("qty")
        if raw_qty in (None, ""):
            raw_qty = item_or_qty.get("quantity")
        if side is None:
            side = item_or_qty.get("side")
            if side is None or side == "":
                side = item_or_qty.get("direction")
    else:
        raw_qty = item_or_qty

    if raw_qty is None or raw_qty == "":
        return 0.0

    qty = float(raw_qty)
    if not math.isfinite(qty):
        return 0.0
    if qty > 0.0 and side is not None:
        normalized = str(side).strip().lower()
        if side == -1 or normalized in {"short", "sell", "-1", "-1.0"}:
            return -qty
    return qty


# ---------------------------------------------------------------------------
# HTTP JSON client (prefers requests when installed, falls back to urllib)
# ---------------------------------------------------------------------------


def _maybe_gunzip(raw: bytes, content_encoding: str = "") -> bytes:
    """Decompress gzipped payload bytes when header or magic bytes indicate gzip."""
    if not raw:
        return raw
    if "gzip" in content_encoding.lower() or raw.startswith(b"\x1f\x8b"):
        return gzip.decompress(raw)
    return raw


def _decode_json_body(raw: bytes) -> Any:
    """Decode UTF-8 JSON bytes, returning an empty dict for an empty body."""
    if not raw or not raw.strip():
        return {}
    return json.loads(raw.decode("utf-8"))


def _http_json_requests(
    url: str,
    method: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> Any:
    """Perform a single HTTP JSON request using the requests library."""
    resp = requests.request(
        method=method,
        url=url,
        headers=headers,
        data=body,
        timeout=timeout,
    )
    # requests transparently decompresses Content-Encoding: gzip, so only
    # gunzip manually if raw bytes still carry the gzip magic header.
    raw = resp.content
    if raw.startswith(b"\x1f\x8b"):
        raw = gzip.decompress(raw)
    if resp.status_code >= 400:
        detail = raw.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {resp.status_code} {method} {url}: {detail}")
    return _decode_json_body(raw)


def _http_json_urllib(
    url: str,
    method: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> Any:
    """Perform a single HTTP JSON request using urllib from the stdlib."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            encoding = resp.headers.get("Content-Encoding", "")
            raw = _maybe_gunzip(raw, encoding)
            return _decode_json_body(raw)
    except urllib.error.HTTPError as exc:
        err_raw = exc.read()
        err_encoding = exc.headers.get("Content-Encoding", "") if exc.headers else ""
        try:
            err_raw = _maybe_gunzip(err_raw, err_encoding)
        except OSError:
            pass
        detail = err_raw.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code} {method} {url}: {detail}") from exc


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    bearer_token: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
    retries: int | None = None,
    retry_sleep: float = DEFAULT_RETRY_SLEEP,
) -> Any:
    """Execute an HTTP request expecting JSON with gzip compression and retries.

    HTTP error responses (4xx/5xx) fail immediately with RuntimeError without
    retrying. Network/transport/decode errors are retried with linear backoff.
    GET defaults to 4 attempts; other methods default to 3 unless overridden.
    """
    method_upper = method.upper()
    if retries is None:
        attempts = DEFAULT_GET_RETRIES if method_upper == "GET" else DEFAULT_HTTP_RETRIES
    else:
        attempts = max(1, int(retries))

    req_headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "gzip",
    }
    if bearer_token:
        req_headers["Authorization"] = f"Bearer {bearer_token}"

    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    if headers:
        req_headers.update(headers)

    retryable_errors: tuple[type[BaseException], ...] = (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        gzip.BadGzipFile,
        json.JSONDecodeError,
        ValueError,
    )
    if requests is not None:
        retryable_errors = retryable_errors + (requests.RequestException,)

    last_err: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            if requests is not None:
                return _http_json_requests(url, method_upper, req_headers, body, timeout)
            return _http_json_urllib(url, method_upper, req_headers, body, timeout)
        except RuntimeError:
            # HTTP 4xx/5xx responses are surfaced as RuntimeError and never retried.
            raise
        except retryable_errors as exc:
            last_err = exc
            if attempt >= attempts:
                break
            time.sleep(retry_sleep * attempt)

    raise RuntimeError(
        f"HTTP request failed after {attempts} attempts ({method_upper} {url}): {last_err}"
    ) from last_err


# ---------------------------------------------------------------------------
# Venue REST API client
# ---------------------------------------------------------------------------


def _index_items_by_symbol(response: Any) -> dict[str, dict[str, Any]]:
    """Extract an 'items' collection (or bare list) into a symbol-keyed dict."""
    items = response.get("items", []) if isinstance(response, dict) else response
    indexed: dict[str, dict[str, Any]] = {}
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, dict) and entry.get("symbol"):
                indexed[str(entry["symbol"])] = entry
    return indexed


class VenueClient:
    """Thin REST wrapper for the predicted.gg / make.fun trading venue."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def account(self) -> dict[str, Any]:
        """GET /v1/account."""
        data = http_json(
            self._url("/v1/account"),
            method="GET",
            bearer_token=self.api_key,
            timeout=self.timeout,
            retries=DEFAULT_GET_RETRIES,
        )
        return data if isinstance(data, dict) else {}

    def positions(self) -> dict[str, dict[str, Any]]:
        """GET /v1/positions indexed by symbol."""
        data = http_json(
            self._url("/v1/positions"),
            method="GET",
            bearer_token=self.api_key,
            timeout=self.timeout,
            retries=DEFAULT_GET_RETRIES,
        )
        return _index_items_by_symbol(data)

    def instruments(
        self,
        *,
        asset_class: str = ASSET_CLASS,
        venue: str = VENUE_NAME,
        limit: int = 10,
    ) -> dict[str, dict[str, Any]]:
        """GET /v1/instruments?asset_class=fx&venue=KRAKEN&limit=10 indexed by symbol."""
        query = urllib.parse.urlencode(
            {
                "asset_class": asset_class,
                "venue": venue,
                "limit": limit,
            }
        )
        data = http_json(
            self._url(f"/v1/instruments?{query}"),
            method="GET",
            bearer_token=self.api_key,
            timeout=self.timeout,
            retries=DEFAULT_GET_RETRIES,
        )
        return _index_items_by_symbol(data)

    def order(self, order_payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/orders with retries=1 only to avoid duplicate execution."""
        data = http_json(
            self._url("/v1/orders"),
            method="POST",
            payload=order_payload,
            bearer_token=self.api_key,
            timeout=self.timeout,
            retries=1,
        )
        return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Kraken public market data (15m OHLC & assetVersion=1 Ticker)
# ---------------------------------------------------------------------------


def kraken_ohlc_closes(
    symbol: str,
    *,
    interval: int = OHLC_INTERVAL_MINUTES,
    api_base: str = KRAKEN_API_BASE,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> list[float]:
    """Fetch Kraken public OHLC rows for a pair and return positive closes (idx 4)."""
    kraken_pair = KRAKEN_PAIR_MAP.get(symbol, symbol.split(".", 1)[0].replace("-", ""))
    query = urllib.parse.urlencode({"pair": kraken_pair, "interval": interval})
    url = f"{api_base.rstrip('/')}/0/public/OHLC?{query}"
    data = http_json(url, method="GET", timeout=timeout, retries=DEFAULT_GET_RETRIES)

    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected Kraken OHLC payload for {symbol}: {type(data).__name__}")
    errors = data.get("error")
    if errors:
        raise RuntimeError(f"Kraken OHLC error for {symbol}: {errors}")

    result = data.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"Missing Kraken OHLC result for {symbol}")

    rows: list[Any] | None = None
    for key, value in result.items():
        if key != "last" and isinstance(value, list):
            rows = value
            break
    if rows is None:
        raise RuntimeError(f"No OHLC rows returned for {symbol}")

    closes: list[float] = []
    for row in rows:
        if isinstance(row, (list, tuple)) and len(row) > 4:
            close_price = float(row[4])
            if close_price > 0.0:
                closes.append(close_price)
    return closes


def kraken_ticker_mids(
    pairs: Sequence[str] = PAIRS,
    *,
    api_base: str = KRAKEN_API_BASE,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> dict[str, float]:
    """Fetch Kraken public Ticker (assetVersion=1) and return mid prices by symbol.

    Ticker result keys are expected in ``BASE/QUOTE`` format (e.g. ``EUR/USD``);
    each mid price is computed from the first ask (``a[0]``) and bid (``b[0]``).
    """
    kraken_pairs: list[str] = []
    reverse_lookup: dict[str, str] = {}
    for symbol in pairs:
        base_quote = symbol.split(".", 1)[0].upper()
        slash_key = base_quote.replace("-", "/")
        compact_key = KRAKEN_PAIR_MAP.get(symbol, base_quote.replace("-", ""))
        kraken_pairs.append(compact_key)
        reverse_lookup[slash_key] = symbol
        reverse_lookup[compact_key.upper()] = symbol

    pair_param = ",".join(kraken_pairs)
    url = f"{api_base.rstrip('/')}/0/public/Ticker?pair={pair_param}&assetVersion=1"
    data = http_json(url, method="GET", timeout=timeout, retries=DEFAULT_GET_RETRIES)

    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected Kraken Ticker payload: {type(data).__name__}")
    errors = data.get("error")
    if errors:
        raise RuntimeError(f"Kraken Ticker error: {errors}")

    result = data.get("result")
    if not isinstance(result, dict):
        raise RuntimeError("Missing Kraken Ticker result")

    mids: dict[str, float] = {}
    for raw_key, entry in result.items():
        if not isinstance(entry, dict):
            continue
        key_upper = str(raw_key).upper()
        canonical = reverse_lookup.get(key_upper) or reverse_lookup.get(key_upper.replace("/", ""))
        if not canonical:
            continue
        ask_list = entry.get("a")
        bid_list = entry.get("b")
        if (
            isinstance(ask_list, (list, tuple))
            and isinstance(bid_list, (list, tuple))
            and ask_list
            and bid_list
        ):
            ask = float(ask_list[0])
            bid = float(bid_list[0])
            if ask > 0.0 and bid > 0.0:
                mids[canonical] = 0.5 * (ask + bid)
    return mids


# ---------------------------------------------------------------------------
# Signal & FX unit valuation
# ---------------------------------------------------------------------------


def ema(values: Sequence[float], span: int) -> float:
    """Compute the final Exponential Moving Average value for the given span."""
    if span <= 0:
        raise ValueError(f"EMA span must be positive, got {span}")
    if not values:
        raise ValueError("Cannot compute EMA of an empty sequence")
    alpha = 2.0 / (span + 1.0)
    current = float(values[0])
    for value in values[1:]:
        current = alpha * float(value) + (1.0 - alpha) * current
    return current


def compute_signal(
    closes: Sequence[float],
    *,
    threshold: float = SIGNAL_MIN,
) -> dict[str, Any]:
    """Compute intraday trend direction, strength, and last close from 15m closes.

    Returns flat (direction=0, strength=0.0) when fewer than 40 closes are
    available. Uses the last 64 closes for EMA(8)/EMA(32) gap and 17-bar
    momentum: ``score = gap + 0.5 * momentum``.
    """
    last = float(closes[-1]) if closes else 0.0
    if len(closes) < SIGNAL_MIN_BARS:
        return {
            "direction": 0,
            "strength": 0.0,
            "last": last,
            "score": 0.0,
            "gap": 0.0,
            "momentum": 0.0,
        }

    window = [float(c) for c in closes[-SIGNAL_WINDOW_BARS:]]
    last = window[-1]
    ema_fast = ema(window, EMA_FAST_SPAN)
    ema_slow = ema(window, EMA_SLOW_SPAN)
    if ema_slow <= 0.0:
        return {
            "direction": 0,
            "strength": 0.0,
            "last": last,
            "score": 0.0,
            "gap": 0.0,
            "momentum": 0.0,
        }

    gap = (ema_fast - ema_slow) / ema_slow
    ref_price = window[-MOMENTUM_LOOKBACK_BARS]
    momentum = (last - ref_price) / ref_price if ref_price > 0.0 else 0.0
    score = gap + MOMENTUM_WEIGHT * momentum

    if score >= threshold:
        direction = 1
        strength = abs(score)
    elif score <= -threshold:
        direction = -1
        strength = abs(score)
    else:
        direction = 0
        strength = 0.0

    return {
        "direction": direction,
        "strength": strength,
        "last": last,
        "score": score,
        "gap": gap,
        "momentum": momentum,
    }


def unit_usd_value(symbol: str, price: float) -> float:
    """Return USD notional value of 1 base unit: quote USD -> price, base USD -> 1.0."""
    pair = symbol.split(".", 1)[0].upper().replace("/", "-")
    parts = pair.split("-")
    if len(parts) != 2:
        raise ValueError(f"Unrecognized FX symbol format: {symbol!r}")
    base, quote = parts
    if quote == "USD":
        return float(price)
    if base == "USD":
        return 1.0
    raise ValueError(f"Unsupported non-USD FX symbol: {symbol!r}")


# ---------------------------------------------------------------------------
# Forex session calendar & market open checks (America/New_York)
# ---------------------------------------------------------------------------


def _to_ny(now: datetime | None = None) -> datetime:
    """Convert an optional datetime to timezone-aware America/New_York time."""
    if now is None:
        return datetime.now(NY_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).astimezone(NY_TZ)
    return now.astimezone(NY_TZ)


def session_key(now: datetime | None = None) -> str:
    """Return YYYY-MM-DD forex session key; rolls to next date at 17:00 NY."""
    dt_ny = _to_ny(now)
    session_date = dt_ny.date()
    if (dt_ny.hour, dt_ny.minute) >= ROLLOVER_TIME_NY:
        session_date = session_date + timedelta(days=1)
    return session_date.isoformat()


def market_open_status(now: datetime | None = None) -> tuple[bool, str]:
    """Check whether FX trading is currently open, returning (is_open, reason).

    Closed during holiday closure, all day Saturday, Friday at/after 17:00 NY,
    Sunday before 17:00 NY, and the daily 16:55-17:15 NY rollover pause.
    """
    dt_ny = _to_ny(now)
    hm = (dt_ny.hour, dt_ny.minute)

    if HOLIDAY_CLOSED_START <= dt_ny < HOLIDAY_CLOSED_END:
        return False, "holiday_closed"

    weekday = dt_ny.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    if weekday == 5:
        return False, "saturday_closed"
    if weekday == 4 and hm >= ROLLOVER_TIME_NY:
        return False, "friday_after_17_closed"
    if weekday == 6 and hm < ROLLOVER_TIME_NY:
        return False, "sunday_before_17_closed"
    if DAILY_PAUSE_START_NY <= hm < DAILY_PAUSE_END_NY:
        return False, "daily_rollover_pause"

    return True, "open"


def is_market_open(now: datetime | None = None) -> bool:
    """Return True when FX market is open under holiday, weekend, and pause rules."""
    return market_open_status(now)[0]


# ---------------------------------------------------------------------------
# Persistent bot state
# ---------------------------------------------------------------------------


class State:
    """Persistent JSON state for order tag counters and per-session tracking."""

    def __init__(self, path: str | os.PathLike[str] = "bot-state.json") -> None:
        self.path = Path(path)
        self.counter: int = int(time.time())
        self.sessions: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        """Load state from disk, tolerating missing, empty, or malformed files."""
        if not self.path.exists():
            return
        try:
            raw = self.path.read_text(encoding="utf-8")
            if not raw.strip():
                return
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            log(f"STATE_LOAD_WARN path={self.path} err={exc}")
            return

        if not isinstance(data, dict):
            return

        raw_counter = data.get("counter")
        if raw_counter is not None:
            try:
                self.counter = int(raw_counter)
            except (TypeError, ValueError):
                pass

        raw_sessions = data.get("sessions")
        if isinstance(raw_sessions, dict):
            cleaned: dict[str, dict[str, Any]] = {}
            for key, rec in raw_sessions.items():
                if isinstance(rec, dict):
                    cleaned[str(key)] = rec
            self.sessions = cleaned

    def save(self) -> None:
        """Atomically persist state to disk via temp file + fsync + replace."""
        parent = self.path.parent
        if parent and str(parent) not in {"", "."}:
            parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "counter": int(self.counter),
            "sessions": self.sessions,
        }
        tmp_path = self.path.with_name(f".{self.path.name}.tmp.{os.getpid()}")
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

    def next_tag(self, commit8: str) -> str:
        """Increment and persist counter before order submission: mf1.<commit8>.<counter>."""
        self.counter += 1
        self.save()
        tag_commit = (commit8 or "00000000")[:8]
        return f"mf1.{tag_commit}.{self.counter}"

    def session(self, key: str, start_equity: float) -> dict[str, Any]:
        """Return (or initialize) the session state dict for the given session key."""
        rec = self.sessions.get(key)
        created_or_fixed = False
        if not isinstance(rec, dict):
            rec = {
                "start_equity": float(start_equity),
                "peak": 0.0,
                "halted": "",
                "stopped_pairs": [],
            }
            self.sessions[key] = rec
            created_or_fixed = True
        else:
            if "start_equity" not in rec or not isinstance(rec["start_equity"], (int, float)):
                rec["start_equity"] = float(start_equity)
                created_or_fixed = True
            if "peak" not in rec or not isinstance(rec["peak"], (int, float)):
                rec["peak"] = 0.0
                created_or_fixed = True
            if "halted" not in rec or not isinstance(rec["halted"], str):
                rec["halted"] = ""
                created_or_fixed = True
            if "stopped_pairs" not in rec or not isinstance(rec["stopped_pairs"], list):
                rec["stopped_pairs"] = []
                created_or_fixed = True
        if created_or_fixed:
            self.save()
        return rec


# ---------------------------------------------------------------------------
# Portfolio targeting & execution bot
# ---------------------------------------------------------------------------


def _decimals_from_step(step_dec: Decimal) -> int:
    """Derive fractional decimal places from a quantity step, capped at 8."""
    normalized = step_dec.normalize()
    exponent = normalized.as_tuple().exponent
    if isinstance(exponent, int) and exponent < 0:
        return min(MAX_QTY_DECIMALS, -exponent)
    return 0


def _floor_order_qty(qty: float, step: float, min_qty: float) -> str | None:
    """Floor qty to step increment and format string; return None if below minimum."""
    if qty <= 0.0:
        return None
    eff_step = step if step > 0.0 else DEFAULT_QTY_INCREMENT
    eff_min = min_qty if min_qty > 0.0 else 0.0
    try:
        qty_dec = Decimal(str(qty))
        step_dec = Decimal(str(eff_step))
        min_dec = Decimal(str(eff_min))
    except InvalidOperation:
        return None

    if step_dec <= 0:
        step_dec = Decimal(str(DEFAULT_QTY_INCREMENT))

    steps = (qty_dec / step_dec).to_integral_value(rounding=ROUND_FLOOR)
    floored = steps * step_dec
    floor_threshold = max(min_dec, step_dec)
    if floored < floor_threshold:
        return None

    decimals = _decimals_from_step(step_dec)
    quant = Decimal(1) if decimals == 0 else Decimal(10) ** -decimals
    formatted_dec = floored.quantize(quant, rounding=ROUND_FLOOR)
    if formatted_dec < floor_threshold:
        return None
    return f"{formatted_dec:.{decimals}f}"


def compute_targets(
    equity: float,
    signals: dict[str, dict[str, Any]],
    prices: dict[str, float] | None = None,
    *,
    stopped_pairs: Iterable[str] = (),
    gross_cap: float = MAX_GROSS_EXPOSURE,
    pair_cap: float = MAX_PAIR_EXPOSURE,
    min_target_fraction: float = MIN_TARGET_FRACTION,
) -> dict[str, dict[str, Any]]:
    """Allocate gross notional budget across active signals ranked by strength.

    Stopped pairs are excluded. Each pair receives ``min(pair_cap * equity,
    remaining_budget)`` and allocations below ``min_target_fraction * equity``
    (2% of equity) are skipped. Returns ``{symbol: {direction, notional, price}}``.
    """
    if equity <= 0.0:
        return {}

    stopped = set(stopped_pairs)
    price_map = prices or {}

    candidates: list[tuple[str, float, int, float]] = []
    for symbol, sig in signals.items():
        if symbol in stopped or not isinstance(sig, dict):
            continue
        direction = int(sig.get("direction", 0))
        strength = float(sig.get("strength", 0.0))
        if direction == 0 or strength <= 0.0:
            continue
        price = float(price_map.get(symbol) or sig.get("last") or 0.0)
        if price <= 0.0:
            continue
        candidates.append((symbol, strength, direction, price))

    candidates.sort(key=lambda item: (-item[1], item[0]))

    budget = equity * gross_cap
    max_pair_notional = equity * pair_cap
    min_notional = equity * min_target_fraction

    targets: dict[str, dict[str, Any]] = {}
    for symbol, _strength, direction, price in candidates:
        notional = min(max_pair_notional, budget)
        if notional < min_notional:
            continue
        budget -= notional
        targets[symbol] = {
            "direction": direction,
            "notional": float(notional),
            "price": float(price),
        }
    return targets


class Bot:
    """Order execution and position management controller."""

    def __init__(
        self,
        venue: VenueClient,
        commit8: str,
        state: State,
        *,
        dry_run: bool = False,
    ) -> None:
        self.venue = venue
        self.commit8 = (commit8 or "00000000")[:8]
        self.state = state
        self.dry_run = bool(dry_run)
        self.instruments: dict[str, dict[str, Any]] = {}

    def send_order(
        self,
        symbol: str,
        side: str,
        qty: float,
        *,
        reason: str = "",
    ) -> bool:
        """Validate, quantize, tag, and submit a market FX order (or log if dry_run)."""
        if qty <= 0.0:
            return False

        side_norm = str(side).strip().lower()
        if side_norm not in {"buy", "sell"}:
            raise ValueError(f"Invalid order side: {side!r}")

        inst = self.instruments.get(symbol, {})
        raw_step = inst.get("qty_increment")
        raw_min = inst.get("min_qty")
        step = float(raw_step) if raw_step not in (None, "") else DEFAULT_QTY_INCREMENT
        min_qty = float(raw_min) if raw_min not in (None, "") else 0.0

        qty_str = _floor_order_qty(qty, step, min_qty)
        if qty_str is None:
            return False

        client_order_id = self.state.next_tag(self.commit8)
        payload: dict[str, Any] = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side_norm,
            "type": "market",
            "qty": qty_str,
            "time_in_force": "gtc",
        }

        suffix = f" reason={reason}" if reason else ""
        if self.dry_run:
            log(f"DRY_RUN order {symbol} {side_norm} qty={qty_str} cid={client_order_id}{suffix}")
            return True

        try:
            resp = self.venue.order(payload)
        except Exception as exc:
            log(f"ORDER_REFUSED {symbol} {side_norm} qty={qty_str} cid={client_order_id}{suffix} err={exc}")
            return False

        status = str(resp.get("status") or resp.get("state") or "unknown")
        filled = resp.get("filled_qty", resp.get("filled", resp.get("executed_qty", 0)))
        log(
            f"ORDER {symbol} {side_norm} qty={qty_str} cid={client_order_id} "
            f"status={status} filled={filled}{suffix}"
        )
        if status.lower() in {"rejected", "refused", "failed", "error"}:
            return False
        return True

    def close_pair(
        self,
        symbol: str,
        position: dict[str, Any] | float | None,
        *,
        reason: str = "close",
    ) -> bool:
        """Close an open position using signed qty: sell longs, buy shorts for abs(qty)."""
        sq = signed_qty(position)
        if sq == 0.0:
            return False
        side = "sell" if sq > 0.0 else "buy"
        return self.send_order(symbol, side, abs(sq), reason=reason)

    def flatten_all(
        self,
        positions: dict[str, dict[str, Any]],
        *,
        reason: str = "flatten",
    ) -> int:
        """Close every open pair present in positions; returns count of close orders sent."""
        closed_count = 0
        for symbol in sorted(positions.keys()):
            if self.close_pair(symbol, positions[symbol], reason=reason):
                closed_count += 1
        return closed_count

    def compute_targets(
        self,
        equity: float,
        signals: dict[str, dict[str, Any]],
        prices: dict[str, float] | None = None,
        *,
        stopped_pairs: Iterable[str] = (),
        gross_cap: float = MAX_GROSS_EXPOSURE,
        pair_cap: float = MAX_PAIR_EXPOSURE,
        min_target_fraction: float = MIN_TARGET_FRACTION,
    ) -> dict[str, dict[str, Any]]:
        """Compute ranked target notional allocations via module-level compute_targets."""
        return compute_targets(
            equity,
            signals,
            prices,
            stopped_pairs=stopped_pairs,
            gross_cap=gross_cap,
            pair_cap=pair_cap,
            min_target_fraction=min_target_fraction,
        )

    @staticmethod
    def _extract_equity(account: dict[str, Any]) -> float:
        """Extract positive account equity float from /v1/account payload."""
        for field in ("equity", "net_equity", "total_equity", "portfolio_value"):
            raw = account.get(field)
            if raw not in (None, ""):
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    pass
        return 0.0

    @staticmethod
    def _extract_avg_cost(position: dict[str, Any]) -> float:
        """Extract positive average entry price from avg_cost/avg_entry_price/entry_price."""
        for field in ("avg_cost", "avg_entry_price", "entry_price"):
            raw = position.get(field)
            if raw not in (None, ""):
                try:
                    val = float(raw)
                    if val > 0.0:
                        return val
                except (TypeError, ValueError):
                    pass
        return 0.0

    def step(self, now: datetime | None = None) -> None:
        """Run one trading decision cycle."""
        dt_ny = _to_ny(now)
        hm = (dt_ny.hour, dt_ny.minute)

        acct = self.venue.account()
        equity = self._extract_equity(acct)
        if equity <= 0.0:
            log(f"SKIP non-positive equity={equity} ny={dt_ny.isoformat()}")
            return

        positions = self.venue.positions()

        if not self.instruments:
            try:
                self.instruments = self.venue.instruments()
            except Exception as exc:
                log(f"INSTRUMENTS_WARN err={exc}")

        skey = session_key(dt_ny)
        sess = self.state.session(skey, equity)
        start_eq = float(sess.get("start_equity") or equity)
        day_pnl = (equity - start_eq) / start_eq if start_eq > 0.0 else 0.0
        peak = float(sess.get("peak", 0.0))
        if day_pnl > peak:
            peak = day_pnl
            sess["peak"] = peak
            self.state.save()

        open_signed: dict[str, float] = {}
        for sym, pos in sorted(positions.items()):
            sq = signed_qty(pos)
            if sq != 0.0:
                open_signed[sym] = sq

        open_text = (
            " ".join(f"{sym}={qty:g}" for sym, qty in open_signed.items())
            if open_signed
            else "flat"
        )
        log(
            f"STEP ny={dt_ny.strftime('%Y-%m-%d %H:%M:%S')} session={skey} "
            f"equity={equity:.2f} pnl={day_pnl:+.4%} peak={peak:+.4%} "
            f"halted={sess['halted'] or 'none'} open=[{open_text}]"
        )

        # 1. Race end -> flatten and stop trading.
        if dt_ny >= RACE_END:
            log("RACE_END flattening all open positions")
            if open_signed:
                self.flatten_all(positions, reason="race_end")
            return

        # 2. Market closed (holiday / weekend / 16:55-17:15 pause) -> hold.
        is_open, open_reason = market_open_status(dt_ny)
        if not is_open:
            log(f"MARKET_CLOSED reason={open_reason} holding")
            return

        # 3. Session drawdown day stop (-0.7%) -> halt & flatten.
        if not sess["halted"] and day_pnl <= DAY_STOP_PCT:
            sess["halted"] = "day_stop"
            self.state.save()
            log(f"DAY_STOP pnl={day_pnl:+.4%} <= {DAY_STOP_PCT:+.4%} halting and flattening")
            if open_signed:
                self.flatten_all(positions, reason="day_stop")
            return

        # 4. Profit-bank trailing lock (+0.8% peak, give back half) -> halt & flatten.
        if not sess["halted"] and peak >= BANK_PEAK_PCT and day_pnl <= 0.5 * peak:
            sess["halted"] = "profit_bank"
            self.state.save()
            log(
                f"PROFIT_BANK peak={peak:+.4%} pnl={day_pnl:+.4%} <= {0.5 * peak:+.4%} "
                f"halting and flattening"
            )
            if open_signed:
                self.flatten_all(positions, reason="profit_bank")
            return

        # 5. Daily flatten ONLY inside 16:40 <= time < 17:00 NY (never evening >= 17:00).
        if FLATTEN_TIME_NY <= hm < ROLLOVER_TIME_NY:
            if not sess["halted"]:
                sess["halted"] = "flattened"
                self.state.save()
            log("DAILY_FLATTEN window 16:40-17:00 NY flattening")
            if open_signed:
                self.flatten_all(positions, reason="daily_flatten")
            return

        # 6. Already halted session -> ensure flat (retry flatten if still open) and return.
        if sess["halted"]:
            log(f"SESSION_HALTED reason={sess['halted']}")
            if open_signed:
                self.flatten_all(positions, reason=f"halted:{sess['halted']}")
            return

        # 7. Per-pair stops (-1.0% vs average entry) using Kraken mids with mark_price fallback.
        try:
            mids = kraken_ticker_mids(PAIRS)
        except Exception as exc:
            log(f"TICKER_WARN err={exc}")
            mids = {}

        closed_this_cycle: set[str] = set()
        stopped_changed = False
        for sym, pos in sorted(positions.items()):
            sq = signed_qty(pos)
            if sq == 0.0:
                continue
            if sym in sess["stopped_pairs"]:
                log(f"PAIR_STOP_RETRY {sym} qty={sq:g}")
                self.close_pair(sym, pos, reason="pair_stop_retry")
                closed_this_cycle.add(sym)
                continue
            mark = float(mids.get(sym) or 0.0)
            if mark <= 0.0:
                for mark_field in ("mark_price", "current_price"):
                    raw_mark = pos.get(mark_field)
                    if raw_mark not in (None, ""):
                        try:
                            val = float(raw_mark)
                            if val > 0.0:
                                mark = val
                                break
                        except (TypeError, ValueError):
                            pass
            avg_cost = self._extract_avg_cost(pos)
            if mark <= 0.0 or avg_cost <= 0.0:
                continue

            direction = 1.0 if sq > 0.0 else -1.0
            signed_ret = direction * (mark - avg_cost) / avg_cost
            if signed_ret <= PAIR_STOP_PCT:
                log(
                    f"PAIR_STOP {sym} ret={signed_ret:+.4%} <= {PAIR_STOP_PCT:+.4%} "
                    f"mark={mark:.6f} avg_cost={avg_cost:.6f}"
                )
                self.close_pair(sym, pos, reason="pair_stop")
                closed_this_cycle.add(sym)
                if sym not in sess["stopped_pairs"]:
                    sess["stopped_pairs"].append(sym)
                    stopped_changed = True
        if stopped_changed:
            self.state.save()

        # 8. No-entry window ONLY inside 16:20 <= time < 17:00 NY (evening >= 17:00 trades normally).
        if NO_ENTRY_TIME_NY <= hm < ROLLOVER_TIME_NY:
            log("NO_ENTRY window 16:20-17:00 NY skipping new entries")
            return

        # 9. Compute signals from Kraken 15m OHLC and allocate targets.
        signals: dict[str, dict[str, Any]] = {}
        for sym in PAIRS:
            try:
                closes = kraken_ohlc_closes(sym)
                signals[sym] = compute_signal(closes)
            except Exception as exc:
                log(f"OHLC_WARN {sym} err={exc}")

        targets = self.compute_targets(
            equity,
            signals,
            mids,
            stopped_pairs=sess["stopped_pairs"],
        )

        # Pass 1: Close flat-signal and direction-flip positions first (flips wait next cycle).
        for sym in PAIRS:
            if sym in closed_this_cycle or sym not in signals:
                continue
            pos = positions.get(sym)
            sq = signed_qty(pos) if pos is not None else 0.0
            if sq == 0.0:
                continue
            curr_dir = 1 if sq > 0.0 else -1
            target = targets.get(sym)
            if target is None or signals[sym]["direction"] == 0:
                log(f"FLAT_CLOSE {sym} qty={sq:g}")
                self.close_pair(sym, pos, reason="flat_signal")
                closed_this_cycle.add(sym)
            elif curr_dir != target["direction"]:
                log(f"FLIP_CLOSE {sym} curr={curr_dir} target={target['direction']} waiting next cycle")
                self.close_pair(sym, pos, reason="signal_flip")
                closed_this_cycle.add(sym)

        # Pass 2: Enter or top-up target positions in chunked orders.
        for sym, target in targets.items():
            if sym in closed_this_cycle or sym not in signals:
                continue
            pos = positions.get(sym)
            sq = signed_qty(pos) if pos is not None else 0.0
            price = float(target["price"])
            unit_val = unit_usd_value(sym, price)
            if unit_val <= 0.0:
                continue

            current_notional = abs(sq) * unit_val
            remaining = float(target["notional"]) - current_notional
            if remaining < equity * MIN_REMAINING_FRACTION:
                continue

            chunk_notional = min(
                remaining,
                equity * ENTRY_CHUNK_FRACTION,
                equity * VENUE_ORDER_CAP,
            )
            order_qty = chunk_notional / unit_val
            side = "buy" if target["direction"] > 0 else "sell"
            reason = "top_up" if sq != 0.0 else "entry"
            self.send_order(sym, side, order_qty, reason=reason)


# ---------------------------------------------------------------------------
# Dry-run preview & CLI entrypoint
# ---------------------------------------------------------------------------

DEFAULT_API_URL = "https://api.predicted.gg"
DEFAULT_POLL_SECONDS = 60
MIN_POLL_SECONDS = 15
DRY_RUN_EQUITY = 100000.0
_COMMIT8_RE = re.compile(r"^[0-9a-fA-F]{8}$")


def run_dry_run(equity: float = DRY_RUN_EQUITY) -> dict[str, Any]:
    """Fetch public Kraken mids/signals and display planned targets, chunks, and fills.

    Never submits any venue orders.
    """
    dt_ny = _to_ny()
    log(
        f"DRY_RUN_PREVIEW equity={equity:.2f} ny={dt_ny.strftime('%Y-%m-%d %H:%M:%S')} "
        f"session={session_key(dt_ny)} market_open={is_market_open(dt_ny)}"
    )

    try:
        mids = kraken_ticker_mids(PAIRS)
    except Exception as exc:
        log(f"TICKER_WARN err={exc}")
        mids = {}

    signals: dict[str, dict[str, Any]] = {}
    for sym in PAIRS:
        try:
            closes = kraken_ohlc_closes(sym)
            signals[sym] = compute_signal(closes)
        except Exception as exc:
            log(f"OHLC_WARN {sym} err={exc}")

    targets = compute_targets(equity, signals, mids)

    gross_cap_usd = equity * MAX_GROSS_EXPOSURE
    pair_cap_usd = equity * MAX_PAIR_EXPOSURE
    chunk_cap_usd = equity * ENTRY_CHUNK_FRACTION
    venue_cap_usd = equity * VENUE_ORDER_CAP

    print(
        f"Caps (equity=${equity:,.2f}): "
        f"gross={MAX_GROSS_EXPOSURE:.0%} (${gross_cap_usd:,.2f}), "
        f"pair={MAX_PAIR_EXPOSURE:.0%} (${pair_cap_usd:,.2f}), "
        f"chunk={ENTRY_CHUNK_FRACTION:.0%} (${chunk_cap_usd:,.2f}), "
        f"venue_order={VENUE_ORDER_CAP:.0%} (${venue_cap_usd:,.2f})"
    )

    for sym in PAIRS:
        sig = signals.get(sym)
        mid = mids.get(sym)
        if sig is None:
            print(f"  {sym}: signal=UNAVAILABLE mid={mid}")
            continue
        dir_label = {1: "LONG", -1: "SHORT", 0: "FLAT"}[sig["direction"]]
        mid_str = f"{mid:.5f}" if mid else f"{sig['last']:.5f} (last)"
        print(
            f"  {sym}: {dir_label:<5} score={sig['score']:+.6f} "
            f"gap={sig['gap']:+.6f} mom={sig['momentum']:+.6f} mid={mid_str}"
        )

    total_notional = 0.0
    total_chunks = 0
    total_fills = 0
    plan: dict[str, dict[str, Any]] = {}

    if targets:
        print("Planned targets:")
        for sym, target in targets.items():
            notional = float(target["notional"])
            price = float(target["price"])
            direction = int(target["direction"])
            side_label = "LONG" if direction > 0 else "SHORT"
            chunks = max(1, math.ceil(notional / chunk_cap_usd))
            fills = chunks + 1  # entry chunks + 1 exit fill
            total_notional += notional
            total_chunks += chunks
            total_fills += fills
            plan[sym] = {
                "direction": direction,
                "notional": notional,
                "price": price,
                "chunks": chunks,
                "fills": fills,
            }
            print(
                f"  {sym}: {side_label:<5} notional=${notional:,.2f} "
                f"({notional / equity:.1%}) @ {price:.5f} -> "
                f"chunks={chunks}, planned_fills={fills} (chunks+exit)"
            )
    else:
        print("Planned targets: none (all signals flat or unavailable)")

    print(
        f"Summary: planned_gross=${total_notional:,.2f} ({total_notional / equity:.1%}), "
        f"planned_entry_chunks={total_chunks}, planned_fills={total_fills} — "
        f"NO ORDERS SENT (dry-run)."
    )
    return {
        "equity": equity,
        "mids": mids,
        "signals": signals,
        "targets": plan,
        "planned_gross": total_notional,
        "planned_chunks": total_chunks,
        "planned_fills": total_fills,
    }


def _resolve_base_url() -> str:
    """Resolve venue API base URL from PREDICTED_API_URL or CT_API_URL."""
    raw = (
        os.environ.get("PREDICTED_API_URL")
        or os.environ.get("CT_API_URL")
        or DEFAULT_API_URL
    ).strip()
    if not raw:
        raw = DEFAULT_API_URL
    if "://" not in raw:
        raw = f"https://{raw}"
    return raw.rstrip("/")


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for dry-run preview and live trading loop."""
    parser = argparse.ArgumentParser(
        description="Meridian Forex Alpha live paper-trading bot for predicted-forex-week-01."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch Kraken mids/signals on $100,000 simulated equity and print planned fills without sending orders.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.dry_run:
        run_dry_run(DRY_RUN_EQUITY)
        return

    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        log("CONFIG_ERROR missing required environment variable CT_API_KEY")
        raise SystemExit(1)

    commit8 = (
        os.environ.get("COMMIT8")
        or os.environ.get("RACE_COMMIT8")
        or ""
    ).strip()
    if not _COMMIT8_RE.match(commit8):
        log(
            "CONFIG_ERROR COMMIT8 or RACE_COMMIT8 must be exactly 8 hex characters "
            f"(got {commit8!r})"
        )
        raise SystemExit(1)
    commit8 = commit8.lower()

    base_url = _resolve_base_url()
    default_state_path = Path(__file__).resolve().parent / "bot-state.json"
    state_file = os.environ.get("STATE_FILE", "").strip() or str(default_state_path)
    dry_run_env = os.environ.get("DRY_RUN", "").strip().lower() in {"1", "true", "yes"}

    raw_poll = (
        os.environ.get("POLL_SECONDS")
        or os.environ.get("POLL_INTERVAL")
        or str(DEFAULT_POLL_SECONDS)
    ).strip()
    try:
        poll_seconds = max(MIN_POLL_SECONDS, int(float(raw_poll)))
    except ValueError:
        poll_seconds = DEFAULT_POLL_SECONDS

    venue = VenueClient(base_url, api_key=api_key)
    state = State(state_file)
    trader = Bot(venue, commit8, state, dry_run=dry_run_env)

    log(
        f"START base_url={base_url} commit8={commit8} state={state_file} "
        f"dry_run={dry_run_env} poll_s={poll_seconds}"
    )

    exit_deadline = RACE_END + timedelta(hours=1)
    while True:
        try:
            trader.step()
        except KeyboardInterrupt:
            log("STOP received KeyboardInterrupt")
            break
        except Exception as exc:
            log(f"STEP_ERROR err={exc}")

        if _to_ny() >= exit_deadline:
            log(f"EXIT past race end + 1h ({exit_deadline.isoformat()})")
            break

        try:
            time.sleep(poll_seconds)
        except KeyboardInterrupt:
            log("STOP received KeyboardInterrupt during sleep")
            break


if __name__ == "__main__":
    main()
