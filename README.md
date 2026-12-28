# Meridian Forex Alpha

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/zymphotography/meridian-forex-alpha-qzgf/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/zymphotography/meridian-forex-alpha-qzgf/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)](https://predicted.gg/races/predicted-forex-week-01)

![Meridian Forex Alpha](cover.png)

## Overview

**Meridian Forex Alpha** is a live paper-trading foreign-exchange bot built from scratch in Python 3 (standard library only, with optional `requests` acceleration and `urllib` fallback) for the **make.fun** competition **`predicted-forex-week-01`** on [predicted.gg](https://predicted.gg).

The race is scored under **MPPM (`gamma=10`)** across five forex trading sessions ending at `17:00 America/New_York` each day, running through `Jan 4, 2027 17:00 NY` (with New Year holiday closure from `Dec 31, 2026 17:00 NY` to `Jan 3, 2027 17:00 NY`).

## Strategy

- **Universe (`asset_class="fx"`, venue `KRAKEN`)**:
  - `EUR-USD.KRAKEN` (`EURUSD`)
  - `GBP-USD.KRAKEN` (`GBPUSD`)
  - `AUD-USD.KRAKEN` (`AUDUSD`)
  - `USD-CAD.KRAKEN` (`USDCAD`)
- **Signal**: Kraken public 15-minute OHLC closes. Returns flat with fewer than 40 bars; otherwise takes the trailing 64 closes and combines the relative `EMA(8)` vs `EMA(32)` gap with `0.5 ×` 17-bar (~4h) momentum (`score = gap + 0.5 * momentum`). Signals activate at `|score| >= 0.0002`.
- **Exposure & Chunked Execution (`140 / 35 / 12`)**:
  - **140%** maximum gross exposure across active pairs (`1.40 × equity`).
  - **35%** maximum single-pair exposure (`0.35 × equity`), allocated by descending signal strength (skipping allocations `< 2%` of equity).
  - **12%** maximum entry chunk per order (`0.12 × equity`, well inside the **25%** venue single-order cap), topped up across subsequent polling cycles because venue market orders fill only near the best available price and cancel any unfilled remainder. Remaining deltas `< 1%` of equity are skipped.
  - Direction flips close the existing position first and wait for the next cycle before entering the opposite side.

## Risk Controls

| Control | Threshold | Action |
| --- | --- | --- |
| Daily drawdown stop | **-0.7%** vs session-start equity | Halts session (`day_stop`) and flattens all open pairs |
| Profit-bank lock | **+0.8%** session peak, then give back half (`pnl <= 0.5 × peak`) | Halts session (`profit_bank`) and flattens all open pairs |
| Per-pair stop loss | **-1.0%** signed return vs average entry price | Closes the pair and persists it in `stopped_pairs` for the session |
| Gross exposure cap | **140%** of equity | Caps total target notional across ranked pairs |
| Single-pair cap | **35%** of equity | Caps per-pair target notional |
| Entry chunk / venue cap | **12%** chunk / **25%** venue cap | Limits each market order and tops up over cycles |

## Session & Flatten Windows (`America/New_York`)

| Window | NY Local Time | Behavior |
| --- | --- | --- |
| No new entries | `16:20 – 17:00` | Per-pair stops stay active; no new entries or top-ups |
| Daily flatten | `16:40 – 17:00` | Halts ending session (`flattened`) and flattens all positions |
| Daily rollover pause | `16:55 – 17:15` | Market pause around rollover spreads; holds without trading |
| Evening session | After `17:00` | Session key advances (`date + 1`); trades normally once pause ends at `17:15` |
| Weekend closure | Fri `17:00` – Sun `17:00` | Market closed; holds |
| Holiday closure | Dec 31 `17:00` – Jan 3 `17:00` | Market closed; holds |
| Race end | Jan 4 `17:00` | Flattens all open positions; main loop exits at race end + 1h (`18:00 NY`) |

## Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `CT_API_KEY` | Live loop | — | Bearer token for venue REST authentication |
| `COMMIT8` or `RACE_COMMIT8` | Live loop | — | Exact 8-character hex commit prefix for order tags |
| `PREDICTED_API_URL` or `CT_API_URL` | No | `https://api.predicted.gg` | Venue API base URL |
| `STATE_FILE` | No | `bot-state.json` (beside `bot.py`) | Atomic persistent state file path |
| `DRY_RUN` | No | `0` | Set to `1` to run the loop without submitting venue orders |
| `POLL_SECONDS` | No | `60` | Loop sleep interval in seconds (clamped to minimum `15`) |

## Order Tagging

Every order carries a unique `client_order_id` formatted as:

```text
mf1.<commit8>.<counter>
```

The monotonic counter initializes to the current Unix epoch integer and is incremented and atomically persisted to `STATE_FILE` **before** each order submission.

## Usage

### 1. Public-data dry-run preview (no API key, no orders sent)

```bash
python bot.py --dry-run
```

Fetches live Kraken public mids and 15-minute OHLC signals, sizes targets against `$100,000` simulated equity, and prints exposure caps, entry chunk counts (`ceil(notional / 12% equity)`), and planned fills (`chunks + exit`).

### 2. Loop dry-run (reads live account/positions, logs orders only)

```bash
DRY_RUN=1 CT_API_KEY=your_key COMMIT8=a1b2c3d4 python bot.py
```

### 3. Live paper-trading run

```bash
CT_API_KEY=your_key COMMIT8=a1b2c3d4 python bot.py
```

### 4. Publish `PREDICTED.json` artifact

```bash
python main.py
```

Copies `PREDICTED.json` (from beside `main.py` or the current working directory) byte-for-byte to `/output/PREDICTED.json` atomically with mode `0644`.
