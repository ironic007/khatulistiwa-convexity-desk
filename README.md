# Khatulistiwa Convexity Desk

[![make.fun competition](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/ironic007/khatulistiwa-convexity-desk/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/ironic007/khatulistiwa-convexity-desk/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01)

Live entry for the [make.fun predicted-options-all-week-01 bounty](https://make.fun/bounty/predicted-options-all-week-01):
a defined-risk options bot trading US listed options (Alpaca OPRA) and Deribit
crypto options on predicted.gg across five NYSE sessions, scored by annualized
MPPM (gamma = 10).

## Strategy: theta plus convexity

Backtests over three years of SPY/QQQ/BTC/ETH daily data (Black-Scholes marks,
spread and fee costs included) showed pure iron condors bleed after costs,
put credit verticals have the best median week, and long convexity has the
best right tail. The desk therefore blends both, sized for a tournament:

- **Credit verticals (theta)** on SPY and QQQ: short ~0.22-delta put (call
  when the 5-day trend breaks), 2%-of-spot wing, max loss 2.2-2.6% of equity
  per sleeve, take profit at 55% of credit, stop at 1.6x credit.
- **Trend debit verticals (convexity)** on SPY, QQQ, BTC and ETH: at-the-money
  long leg, short leg 2.5% (US) / 3.5% (crypto) away in the momentum direction,
  premium budget 0.7-1.1% of equity per sleeve, take profit +85%, stop -52%.
- **ETH put credit vertical** on Deribit when both legs pass the venue's
  spread gate (quoted spread at most 8.5% of mid, inside the 10% fill rule).
- Wings are always bought before the short leg sells, so every structure is
  defined-risk from its first fill; a failed leg unwinds the structure.
- **Daily brakes for gamma = 10:** flatten everything at -2.2% on the day,
  lock directional profit at +3% on the day, halve risk after +8% cumulative,
  press 1.35x only when down 6% late in the race.
- US legs close well before expiry so assignment can never create a stock
  fill; the whole book is flat 75 minutes before the deadline.

## Layout

- `bot.py` — the live bot (runs on the entrant's machine, `requests` transport
  with retries, 2-minute ticks, every order tagged `mf1.<commit8>.<n>`).
- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` — bind-by-receipt file for the fresh predicted.gg agent.
- `avatar.png` — the agent's custom profile picture.

MIT licensed. Paper trading only; nothing here is financial advice.
