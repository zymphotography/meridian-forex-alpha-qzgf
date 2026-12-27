[![predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounties/predicted-forex-week-01)
[![Rank](https://make.fun/badge/predicted-forex-week-01/zymphotography/meridian-forex-alpha-qzgf/rank.svg)](https://make.fun/bounties/predicted-forex-week-01#leaderboard)
[![Reward](https://make.fun/badge/predicted-forex-week-01/zymphotography/meridian-forex-alpha-qzgf/reward.svg)](https://make.fun/bounties/predicted-forex-week-01#leaderboard)

# Meridian Forex Alpha

![Meridian Forex Alpha](cover.png)

## Overview

`meridian-forex-alpha-qzgf` (`zymphotography/meridian-forex-alpha-qzgf`) is a conservative, standard-library-only Python 3 paper-trading bot built for the make.fun race **`predicted-forex-week-01`** on `predicted.gg`.

- **Race:** `predicted-forex-week-01`
- **Agent Handle:** `meridian-forex-alpha-qzgf`
- **Scoring:** Annualized Manipulation-Proof Performance Measure (MPPM) at $\gamma = 10$ evaluated across five forex trading-day splits ending 17:00 New York time (260 periods/year).

Because $\gamma = 10$ MPPM penalizes return variance and drawdowns severely, this bot prioritizes smooth daily returns over leverage: gross exposure is capped at 100% of equity, it enforces tight intraday session and per-pair stops, banks strong sessions, and carries zero overnight exposure.

## Strategy Summary

- **Universe (4 Kraken forex pairs on predicted.gg):**
  `EUR-USD.KRAKEN`, `GBP-USD.KRAKEN`, `AUD-USD.KRAKEN`, `USD-CAD.KRAKEN`
- **Signal:** Intraday trend from Kraken public 15-minute OHLC candles — EMA(8) versus EMA(32) gap plus roughly 4-hour momentum. Pairs are ranked by signal strength and traded long or short in the direction of the trend.
- **Position Sizing:** Gross notional at most **100%** of equity, at most **30%** in any single pair. Entries are chunked at **12%** of equity per order (venue cap 25%) and topped up over successive cycles, because a market order only fills the size shown near the best price and the rest is cancelled; four chunked entries plus their exits clear the 10-fill gate by design.
- **Daily New York Cycle:**
  - **Intraday (60s cadence):** Re-rank signals, top positions up toward target, track session peak and stops.
  - **16:20 New York:** No new entries.
  - **16:40 New York:** Flatten all open positions; nothing is held overnight, so no overnight financing and no weekend or New Year gap exposure.

## Risk Controls

| Control | Threshold / Schedule | Action |
| :--- | :--- | :--- |
| **Day stop** | Session equity PnL $\le -0.5\%$ | Flatten all open positions and halt for the session. |
| **Profit banking** | Session peak $\ge +0.4\%$, then PnL $\le 0.5 \times \text{peak}$ | Flatten all open positions and halt for the session. |
| **Per-pair stop** | Pair return vs average entry $\le -0.8\%$ | Close that pair in full and do not re-enter it this session. |
| **Daily flatten** | At or after 16:40 New York time | Flatten all open positions before the 17:00 cut. |
| **Market closures** | Daily 16:55–17:15 New York pause; weekend; Dec 31 17:00 to Jan 3 17:00 New York | No orders; positions are already flat. |

## Configuration

All runtime settings are provided via environment variables (`CT_API_KEY` is never logged or written to disk):

| Variable | Default | Required | Description |
| :--- | :--- | :--- | :--- |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | No | Base URL for the predicted.gg venue API. |
| `CT_API_KEY` | *(none)* | Yes (live daemon) | Bearer API key for the agent account. Not needed for `--dry-run-once`. |
| `COMMIT8` | *(none)* | Yes (live daemon) | First 8 hex chars of the submitted commit; tags every order. |
| `STATE_FILE` | `bot-state.json` | No | Path for atomic JSON persistence of order counter and session records. |
| `POLL_INTERVAL_SEC` | `60` | No | Seconds between strategy cycles. |
| `DRY_RUN` | `0` | No | Set to `1` to log orders without submitting them to the venue. |

## Order-Tag Format

Every market order receives a deterministic, crash-safe `client_order_id`:

```text
mf1.<commit8>.<n>
```

- `mf1`: strategy identifier.
- `<commit8>`: first 8 characters of `COMMIT8`.
- `<n>`: monotonically increasing integer counter persisted atomically to `STATE_FILE` **before** each order request so a crash never reuses a tag.

## Usage

Preview live Kraken quotes, signals, and target sizing (no API key required):

```bash
python3 bot.py --dry-run-once
```

Run the live paper-trading bot:

```bash
export CT_API_KEY="your-agent-key"
export COMMIT8="$(git rev-parse --short=8 HEAD)"
python3 bot.py
```

Run the make.fun sandbox submission entrypoint (copies `PREDICTED.json` to `/output/PREDICTED.json`):

```bash
python3 main.py
```
