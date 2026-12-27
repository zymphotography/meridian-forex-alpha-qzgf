"""Meridian Forex Alpha: intraday Kraken forex trend bot for predicted-forex-week-01.

Standard library only. Runs on the entrant's own infrastructure against
https://api.predicted.gg; prices come from Kraken's public API (no key).

Strategy (parameters after substitute review, pending true four-review):
  - Universe: EUR-USD, GBP-USD, AUD-USD, USD-CAD (all .KRAKEN, asset_class fx)
  - Signal: 15-minute Kraken OHLC, EMA(8) vs EMA(32) plus 4h momentum
  - Gross exposure <= 100% of equity, single pair <= 30%
  - Entries are chunked (<= 12% of equity per order, hard cap 25%) and topped
    up over successive cycles, because a market order only fills the size
    shown near the best price and the remainder is cancelled. Four pairs
    chunked this way plus their exits give well over the 10-fill gate.
  - Flat every day before 16:40 New York time; nothing is held overnight,
    so no overnight financing and no weekend/holiday gap exposure.
  - Day stop -0.5% of session-start equity; if the session peak reaches
    +0.4% and then gives back half of it, bank the rest and stop for the day.
  - Per-pair stop -0.8% versus average entry price.
  - Every order is tagged client_order_id = mf1.<commit8>.<n> with the
    counter persisted to the state file before the order is sent.

Environment:
  CT_API_KEY        agent API key (not needed for --dry-run-once)
  COMMIT8           first 8 hex chars of the submitted commit (or RACE_COMMIT8)
  PREDICTED_API_URL default https://api.predicted.gg (CT_API_URL also accepted)
  STATE_FILE        default bot-state.json next to this file
  POLL_INTERVAL_SEC default 60
  DRY_RUN           1 = log orders instead of sending them
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
USER_AGENT = "meridian-forex-alpha"
ASSET_CLASS = "fx"
PAIRS = ["EUR-USD.KRAKEN", "GBP-USD.KRAKEN", "AUD-USD.KRAKEN", "USD-CAD.KRAKEN"]
KRAKEN_PAIR = {p: p.split(".")[0].replace("-", "") for p in PAIRS}

MAX_GROSS_FRAC = 1.00          # total notional <= 100% of equity
MAX_PAIR_FRAC = 0.30           # single pair <= 30% of equity
MAX_ORDER_FRAC = 0.25          # venue rule: one order opens/adds <= 25%
CHUNK_FRAC = 0.12              # our entry chunk, well under the venue cap
DAY_STOP_FRAC = -0.005         # -0.5% session stop
BANK_PEAK_FRAC = 0.004         # +0.4% peak arms profit banking
PAIR_STOP_FRAC = -0.008        # -0.8% per-pair stop
SIGNAL_MIN = 0.0002            # EMA gap must exceed 2bp to trade
FLATTEN_AT = (16, 40)          # New York time, flat before the 17:00 cut
NO_ENTRY_AFTER = (16, 20)      # stop opening new risk after this NY time
# Race holiday closure: Thu Dec 31 17:00 NY to Sun Jan 3 17:00 NY.
CLOSED_FROM = datetime(2026, 12, 31, 17, 0, tzinfo=NY)
CLOSED_UNTIL = datetime(2027, 1, 3, 17, 0, tzinfo=NY)
RACE_END = datetime(2027, 1, 4, 17, 0, tzinfo=NY)


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url: str, *, api_key: str = "", payload: dict | None = None,
              method: str | None = None, retries: int = 3) -> Any:
    """JSON over HTTPS with retries; the venue edge sometimes truncates a
    chunked response, and a fresh attempt normally succeeds."""
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Accept-Encoding": "identity"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = Request(url, data=data, headers=headers,
                          method=method or ("POST" if data else "GET"))
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except HTTPError as exc:
            body = exc.read().decode(errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
        except (URLError, OSError, ValueError) as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"request failed after {retries} tries: {url}: {last}")


class Venue:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = api_key

    def account(self) -> dict:
        return http_json(f"{self.base}/v1/account", api_key=self.key)

    def positions(self) -> dict[str, dict]:
        doc = http_json(f"{self.base}/v1/positions", api_key=self.key)
        return {str(i["symbol"]): i for i in doc.get("items", [])}

    def instruments(self) -> dict[str, dict]:
        doc = http_json(f"{self.base}/v1/instruments?asset_class=fx&venue=KRAKEN&limit=10",
                        api_key=self.key)
        return {str(i["symbol"]): i for i in doc.get("items", [])}

    def order(self, payload: dict) -> dict:
        # Never retry an order POST blindly: the client_order_id is the
        # idempotency key, but a truncated response may still have filled.
        return http_json(f"{self.base}/v1/orders", api_key=self.key,
                         payload=payload, retries=1)


def kraken_closes(pair: str, interval: int = 15) -> list[float]:
    doc = http_json(
        f"https://api.kraken.com/0/public/OHLC?pair={KRAKEN_PAIR[pair]}&interval={interval}")
    if doc.get("error"):
        raise RuntimeError(f"Kraken OHLC {pair}: {doc['error']}")
    for key, rows in (doc.get("result") or {}).items():
        if key == "last":
            continue
        return [float(r[4]) for r in rows if float(r[4]) > 0]
    raise RuntimeError(f"Kraken OHLC {pair}: no rows")


def kraken_mids() -> dict[str, float]:
    query = ",".join(KRAKEN_PAIR[p] for p in PAIRS)
    doc = http_json(f"https://api.kraken.com/0/public/Ticker?assetVersion=1&pair={query}")
    if doc.get("error"):
        raise RuntimeError(f"Kraken Ticker: {doc['error']}")
    out: dict[str, float] = {}
    for pair in PAIRS:
        base, quote = pair.split(".")[0].split("-")
        tick = (doc.get("result") or {}).get(f"{base}/{quote}")
        if tick:
            ask, bid = float(tick["a"][0]), float(tick["b"][0])
            if ask > 0 and bid > 0:
                out[pair] = (ask + bid) / 2.0
    return out


def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1 - k)
    return acc


def signal(pair: str) -> tuple[int, float, float]:
    """Return (direction -1/0/+1, strength, last close) from 15m candles."""
    closes = kraken_closes(pair)
    if len(closes) < 40:
        return 0, 0.0, closes[-1] if closes else 0.0
    fast, slow = ema(closes[-64:], 8), ema(closes[-64:], 32)
    gap = (fast - slow) / slow
    momentum = closes[-1] / closes[-17] - 1.0   # roughly 4 hours of 15m bars
    score = gap + 0.5 * momentum
    if score > SIGNAL_MIN:
        return 1, abs(score), closes[-1]
    if score < -SIGNAL_MIN:
        return -1, abs(score), closes[-1]
    return 0, abs(score), closes[-1]


def unit_value_usd(pair: str, price: float) -> float:
    """USD value of one unit of base currency."""
    base, quote = pair.split(".")[0].split("-")
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    raise RuntimeError(f"{pair} has no USD side")


def session_key(now_ny: datetime) -> str:
    """Forex trading day ends 17:00 NY; after that the next day has begun."""
    day = now_ny.date()
    if (now_ny.hour, now_ny.minute) >= (17, 0):
        day += timedelta(days=1)
    return day.isoformat()


def market_open(now_ny: datetime) -> bool:
    if CLOSED_FROM <= now_ny < CLOSED_UNTIL:
        return False
    wd = now_ny.weekday()  # Mon=0 .. Sun=6
    if wd == 5:
        return False
    if wd == 4 and (now_ny.hour, now_ny.minute) >= (17, 0):
        return False
    if wd == 6 and (now_ny.hour, now_ny.minute) < (17, 0):
        return False
    if (16, 55) <= (now_ny.hour, now_ny.minute) < (17, 15):
        return False  # daily rollover pause
    return True


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"counter": int(time.time()), "sessions": {}}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict) and "counter" in loaded:
                    self.data = loaded
            except (ValueError, OSError):
                log(f"state file unreadable, starting fresh: {path}")

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n")
        os.replace(tmp, self.path)

    def next_tag(self, commit8: str) -> str:
        self.data["counter"] = int(self.data["counter"]) + 1
        self.save()  # persist before sending so a crash never reuses a tag
        return f"mf1.{commit8}.{self.data['counter']}"

    def session(self, key: str, equity: float) -> dict:
        sess = self.data["sessions"].setdefault(
            key, {"start_equity": equity, "peak_frac": 0.0,
                  "halted": "", "stopped_pairs": []})
        return sess


class Bot:
    def __init__(self, venue: Venue, commit8: str, state: State, dry_run: bool) -> None:
        self.venue = venue
        self.commit8 = commit8
        self.state = state
        self.dry_run = dry_run
        self.instruments: dict[str, dict] = {}

    def send(self, pair: str, side: str, qty: float, why: str) -> bool:
        if qty <= 0:
            return False
        inst = self.instruments.get(pair, {})
        step = float(inst.get("qty_increment") or 0.01)
        min_qty = float(inst.get("min_qty") or 0)
        qty = math.floor(qty / step) * step
        if qty < max(min_qty, step):
            log(f"{pair} skip {why}: qty {qty} below min {min_qty}")
            return False
        decimals = max(0, min(8, -int(math.floor(math.log10(step))))) if step < 1 else 0
        payload = {
            "client_order_id": self.state.next_tag(self.commit8),
            "symbol": pair,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "qty": f"{qty:.{decimals}f}",
            "time_in_force": "gtc",
        }
        if self.dry_run:
            log(f"DRY {side} {payload['qty']} {pair} ({why}) id={payload['client_order_id']}")
            return True
        try:
            accepted = self.venue.order(payload)
        except RuntimeError as exc:
            log(f"{pair} order refused ({why}): {exc}")
            return False
        order = accepted.get("order") or {}
        log(f"{side} {payload['qty']} {pair} ({why}) id={payload['client_order_id']} "
            f"status={order.get('status', 'accepted')} filled={order.get('filled_qty', '?')}")
        return True

    def close_pair(self, pair: str, pos: dict, why: str) -> None:
        qty = float(pos.get("qty") or 0)
        if qty == 0:
            return
        self.send(pair, "sell" if qty > 0 else "buy", abs(qty), why)

    def flatten(self, positions: dict[str, dict], why: str) -> None:
        for pair in PAIRS:
            if pair in positions:
                self.close_pair(pair, positions[pair], why)

    def targets(self, equity: float, stopped: set[str]) -> dict[str, tuple[int, float, float]]:
        """pair -> (direction, target notional USD, price), gross-capped."""
        ranked = []
        for pair in PAIRS:
            if pair in stopped:
                continue
            direction, strength, price = signal(pair)
            log(f"signal {pair} dir={direction} strength={strength:.5f} price={price}")
            if direction != 0 and price > 0:
                ranked.append((strength, pair, direction, price))
        ranked.sort(reverse=True)
        out: dict[str, tuple[int, float, float]] = {}
        budget = equity * MAX_GROSS_FRAC
        for _strength, pair, direction, price in ranked:
            notional = min(equity * MAX_PAIR_FRAC, budget)
            if notional < equity * 0.02:
                break
            out[pair] = (direction, notional, price)
            budget -= notional
        return out

    def step(self) -> None:
        now_ny = datetime.now(NY)
        account = self.venue.account()
        equity = float(account.get("equity") or 0)
        if equity <= 0:
            raise RuntimeError("equity unavailable")
        positions = self.venue.positions()
        if not self.instruments:
            try:
                self.instruments = self.venue.instruments()
            except RuntimeError as exc:
                log(f"instruments unavailable, using defaults: {exc}")

        key = session_key(now_ny)
        sess = self.state.session(key, equity)
        pnl_frac = equity / float(sess["start_equity"]) - 1.0
        sess["peak_frac"] = max(float(sess["peak_frac"]), pnl_frac)
        self.state.save()
        log(f"session {key} equity={equity:.2f} pnl={pnl_frac:+.4%} "
            f"peak={float(sess['peak_frac']):+.4%} halted={sess['halted'] or '-'} "
            f"open={[p for p in PAIRS if float(positions.get(p, {}).get('qty') or 0) != 0]}")

        if now_ny >= RACE_END:
            self.flatten(positions, "race end")
            return
        if not market_open(now_ny):
            log("market closed / rollover pause; holding")
            return

        # Session-level exits first: they override every entry decision.
        if pnl_frac <= DAY_STOP_FRAC and not sess["halted"]:
            sess["halted"] = "day_stop"
            self.state.save()
            self.flatten(positions, "day stop -0.5%")
            return
        if (float(sess["peak_frac"]) >= BANK_PEAK_FRAC
                and pnl_frac <= float(sess["peak_frac"]) / 2 and not sess["halted"]):
            sess["halted"] = "banked"
            self.state.save()
            self.flatten(positions, "banked half of peak")
            return
        if (now_ny.hour, now_ny.minute) >= FLATTEN_AT:
            if not sess["halted"]:
                sess["halted"] = "flattened"
                self.state.save()
            self.flatten(positions, "16:40 NY flatten")
            return
        if sess["halted"]:
            self.flatten(positions, f"halted:{sess['halted']}")
            return

        # Per-pair stops versus average entry.
        mids = kraken_mids()
        stopped = set(sess.get("stopped_pairs") or [])
        for pair in PAIRS:
            pos = positions.get(pair)
            if not pos:
                continue
            qty = float(pos.get("qty") or 0)
            avg = float(pos.get("avg_cost") or 0)
            mark = mids.get(pair) or float(pos.get("mark_price") or 0)
            if qty == 0 or avg <= 0 or mark <= 0:
                continue
            ret = (mark / avg - 1.0) * (1 if qty > 0 else -1)
            if ret <= PAIR_STOP_FRAC:
                log(f"{pair} pair stop: return {ret:+.4%}")
                self.close_pair(pair, pos, "pair stop -0.8%")
                stopped.add(pair)
                positions.pop(pair, None)
        sess["stopped_pairs"] = sorted(stopped)
        self.state.save()

        if (now_ny.hour, now_ny.minute) >= NO_ENTRY_AFTER:
            log("past 16:20 NY; no new entries")
            return

        targets = self.targets(equity, stopped)
        for pair in PAIRS:
            pos = positions.get(pair)
            qty = float(pos.get("qty") or 0) if pos else 0.0
            target = targets.get(pair)
            if target is None:
                if qty != 0:
                    self.close_pair(pair, pos, "signal flat")
                continue
            direction, notional, price = target
            if qty != 0 and (qty > 0) != (direction > 0):
                self.close_pair(pair, pos, "signal flip")
                continue  # enter the other way next cycle, once flat
            unit = unit_value_usd(pair, price)
            current = abs(qty) * unit
            remaining = notional - current
            if remaining < equity * 0.01:
                continue
            chunk = min(remaining, equity * CHUNK_FRAC, equity * MAX_ORDER_FRAC)
            side = "buy" if direction > 0 else "sell"
            self.send(pair, side, chunk / unit,
                      f"top-up toward {notional / equity:.0%} of equity")


def dry_run_once() -> int:
    mids = kraken_mids()
    equity = 100_000.0
    ranked = []
    for pair in PAIRS:
        direction, strength, price = signal(pair)
        print(f"{pair}: mid={mids.get(pair)} close={price} direction={direction} "
              f"strength={strength:.5f}")
        if direction != 0:
            ranked.append((strength, pair, direction))
    ranked.sort(reverse=True)
    budget = equity * MAX_GROSS_FRAC
    fills = 0
    for _s, pair, direction in ranked:
        notional = min(equity * MAX_PAIR_FRAC, budget)
        if notional < equity * 0.02:
            break
        budget -= notional
        chunks = math.ceil(notional / (equity * CHUNK_FRAC))
        fills += chunks + 1  # entry chunks plus the daily flatten exit
        print(f"target {pair}: {'long' if direction > 0 else 'short'} "
              f"${notional:,.0f} ({notional / equity:.0%} of equity) "
              f"in {chunks} chunk(s) of <= {CHUNK_FRAC:.0%}")
    print(f"gross cap {MAX_GROSS_FRAC:.0%}, pair cap {MAX_PAIR_FRAC:.0%}, "
          f"planned fills today if signals hold: {fills} (gate: >= 10 over the race)")
    print("dry-run only: no orders sent, no API key used")
    return 0


def main(argv: list[str]) -> int:
    if "--dry-run-once" in argv:
        return dry_run_once()
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = (os.environ.get("COMMIT8") or os.environ.get("RACE_COMMIT8") or "").strip().lower()[:8]
    if not api_key:
        print("CT_API_KEY is required (or use --dry-run-once)", file=sys.stderr)
        return 2
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        print("COMMIT8 must be the first 8 hex chars of the submitted commit", file=sys.stderr)
        return 2
    base = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg")
    state_path = Path(os.environ.get("STATE_FILE") or Path(__file__).with_name("bot-state.json"))
    bot = Bot(Venue(base, api_key), commit8, State(state_path),
              dry_run=os.environ.get("DRY_RUN") == "1")
    poll = max(15, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    log(f"Meridian Forex Alpha starting commit8={commit8} dry_run={bot.dry_run} poll={poll}s")
    while True:
        try:
            bot.step()
        except Exception as exc:  # keep the loop alive across venue hiccups
            log(f"cycle error: {exc}")
        if datetime.now(NY) >= RACE_END + timedelta(hours=1):
            log("race window over; exiting")
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
