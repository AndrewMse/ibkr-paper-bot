# IBKR Paper Trading Bot — Futures & Options

A live execution loop that runs against an **Interactive Brokers paper account**.
It never trades real money: the bot refuses any account whose id does not start
with `DU`, and that check is not configurable.

The goal is an honest execution record — every signal, quote, order and fill is
journaled — so a strategy can be judged on what it actually did rather than on a
backtest curve.

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Environment, config, gateway + paper guard, `doctor` | **done** |
| 1 | Contract resolution, roll scheduling, market data | contracts partially done |
| 2 | Journal, position reconciliation | not started |
| 3 | Risk limits, `whatIf` margin checks, kill switch | not started |
| 4 | Engine, strategy ABC, reference strategy | not started |
| 5 | Fill-quality audit, daily report | not started |

## Setup

Requires Python 3.14 (`ib_async` needs ≥ 3.10; the repo pins 3.14).

```bash
python3.14 -m venv .venv && .venv/bin/pip install -e ".[analysis,dev]"
```

Then copy the example config and edit it:

```bash
cp config/bot.example.yaml config/bot.yaml
```

### IBKR side (manual, one time)

1. Install **IB Gateway** (preferred over TWS for headless running).
2. Enable the API: *Configure → Settings → API → Settings*. Check **Download
   open orders on connection**. Set Java heap to at least 4096 MB.
3. Request a **paper account** in Client Portal. Paper ids start with `DU`.
4. **Market data.** This is the real gate, not the code. Paper accounts inherit
   subscriptions from the live account; without them IBKR serves 15-minute
   delayed data, which no live loop can use. Subscribing needs a funded live
   account (~$500 maintained). For the default config that means a CME bundle
   for futures and OPRA for US equity options.

Run `tbot doctor` to find out which of these are actually in place.

## Usage

```bash
.venv/bin/tbot doctor
```

Checks the interpreter, the Gateway connection, the paper-account guard, the
account summary, contract resolution for every configured instrument, option
chain availability, and — most importantly — whether **live** market data
actually arrives for each instrument. Exits non-zero if anything fails.

## The paper-account guard

Enforced in three independent places, none of them configurable:

1. `ConnectionConfig` rejects the known live ports (4001, 7496) at config load.
2. `Gateway.connect` re-checks the port before opening a socket.
3. After connecting, every managed account must carry the `DU` prefix — or the
   socket is torn down before anything else runs.

Check 3 is authoritative: a port tells you nothing, but the account id comes
from IBKR. See [gateway.py](trading_bot/broker/gateway.py).

## Known limitations of IBKR paper fills

Per IBKR's own documentation, paper fills are optimistic, and this matters more
than any strategy detail:

- Fills simulate from **top of book only** — no deep book.
- Limit orders sometimes fill **better than the limit**, which essentially never
  happens live.
- Penny-increment US options do not receive penny fills.
- Combo trading is limited; stops and complex order types are always simulated.

Phase 5 therefore records the prevailing bid/ask at decision and fill time and
reports a realistic-fill counterfactual P&L next to the broker's number. Treat
the broker's own paper P&L as an upper bound, not a result.

## Layout

```
trading_bot/
  config.py          validated YAML config; rejects live ports
  cli.py             `tbot` entry point
  diagnostics.py     the `doctor` preflight checks
  logging_setup.py   console + rotating file logging
  broker/
    gateway.py       connection, reconnect, paper-account guard
    contracts.py     futures month resolution, option chain selection
tests/               offline; no test touches the network
```

## Tests

```bash
.venv/bin/python -m pytest
```

All tests run offline against a fake `IB` object.
