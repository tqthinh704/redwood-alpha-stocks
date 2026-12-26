# redwood-alpha-stocks

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/tqthinh704/redwood-alpha-stocks/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/tqthinh704/redwood-alpha-stocks/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Redwood Alpha Desk is a long-only intraday US equities paper-trading bot for predicted.gg. It uses Python 3.13 and the standard library.

## Strategy

The race uses MPPM with risk aversion `gamma=10`. Large down days weigh heavily in the score, and liquidation triggers a score of −100. Redwood ranks qualifying trades by momentum minus a five-minute return variance multiplied by `gamma / 2`, and reduces exposure as volatility rises.

- Entries require a completed 5-minute close above session VWAP, EMA(6) above EMA(18), and positive momentum across the last three session bars. The bot rejects non-defensive symbols that lag SPY by more than 0.5 percentage points on the session.
- When SPY is below VWAP and its fast EMA is below its slow EMA, the bot exits non-defensive stock positions. It can enter TLT or GLD if either passes the trend filter, and holds cash when neither qualifies.
- Sizing targets 0.25% of equity in estimated price risk over the remaining holding window. The bot skips trades when the volatility-scaled target falls below 3% of equity. The default position cap is 12%, subject to available cash, four simultaneous positions, and 45% gross exposure. New entries use cash funding.
- A 0.50% position loss triggers an exit and a 30-minute cooldown. After a 0.75% gain, the bot trails the peak by 0.30%. A close below 99.9% of VWAP with EMA(6) below EMA(18) also triggers an exit.
- At a 0.55% daily equity loss, the bot closes stocks and halts entries for the session. When daily peak equity reaches 1.25% above session-start equity, the green lock tightens each position's trailing stop to 0.20% and caps new gross entries at 24% of equity. Both locks persist through restarts for the rest of the session.

## Competition sessions

All times are New York time in December 2026. The first entry also requires three completed session bars. The bot checks the venue's regular stock session and market-order availability before submitting orders.

| Dates | NYSE session | Entry window | Flatten stocks from |
| --- | --- | --- | --- |
| Dec 23, 28, 29, 30 | 09:30–16:00 ET | 09:35 to before 15:35 ET | 15:48 ET |
| Dec 24 (early close) | 09:30–13:00 ET | 09:35 to before 12:35 ET | 12:48 ET |
| Dec 25–27 | Closed | Closed | — |

[NYSE holiday calendar](https://www.nyse.com/trade/hours-calendars) · [make.fun competition rules](https://make.fun/bounty/predicted-stocks-week-01)

## Run from the repository root

```sh
python -m unittest discover -s tests -v
MAKEFUN_BOT_DIR=. MAKEFUN_OUTPUT_DIR=../test-out-check python main.py
```

The root entrypoint copies the receipt to the sandbox output. For a live preview, supply the predicted.gg agent key via `CT_API_KEY` and set `RACE_COMMIT8` to the first eight hex characters of the submission commit. The commands use POSIX shell syntax.

```sh
ONCE=1 DRY_RUN=1 python python/main.py
python python/main.py
```

`DRY_RUN=1` reads live data and logs planned orders. `ONCE=1` runs a single cycle. Yahoo Finance supplies 5-minute bars. `PRICE_FEED_URL` may point to a replacement with the same chart JSON format and a `{symbol}` placeholder. `TRADE_SYMBOLS` overrides the comma-separated universe, and `MAX_POSITION_FRAC` overrides the 0.12 position cap.

Keep `STATE_FILE` and its sidecar lock outside git. The ignored default is `./bot-state.json`. Reuse the same file across restarts so the bot preserves session-start and peak equity and its risk controls and continues its `mf1.<commit8>.<seq>` order sequence.

For a new bind, set `MAKEFUN_ACCOUNT_ID`, `PREDICTED_AGENT_ID`, and `PREDICTED_AGENT_HANDLE` alongside `CT_API_KEY`. This example writes to a separate receipt path. The live bot manages stock positions and leaves the resting crypto bind order alone.

```sh
PREDICTED_OUT=../new-receipt.json python python/bind.py
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
