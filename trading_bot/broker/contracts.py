"""Contract resolution for futures and options.

Futures are quoted continuously but traded per expiry month. Everything that
reaches the exchange must be a concrete `Future` with a real expiry -- a
`ContFuture` is for indicators and history only, and is never sent as an order.
This module is the only place allowed to turn a config symbol into something
tradable.

Phase 0 covers resolution and qualification; roll scheduling (volume/open-interest
crossover, days-before-expiry) lands in Phase 1 on top of `futures_chain`.
"""

from __future__ import annotations

import datetime as dt
import logging

from ib_async import IB, Contract, ContractDetails, Future, Index, OptionChain, Stock

from trading_bot.config import FutureSpec, OptionUnderlyingSpec

log = logging.getLogger(__name__)


class ContractResolutionError(RuntimeError):
    """Raised when a configured instrument cannot be resolved to a real contract."""


def _parse_expiry(value: str) -> dt.date:
    """IBKR returns YYYYMMDD, or YYYYMM for some contract-month fields."""
    value = value.strip()
    try:
        if len(value) == 8:
            return dt.datetime.strptime(value, "%Y%m%d").date()
        if len(value) == 6:
            # Month-only: treat as the last day of that month, which is never
            # later than the real expiry, so it can only make us roll early,
            # never late.
            year, month = int(value[:4]), int(value[4:])
            next_month = dt.date(year + month // 12, month % 12 + 1, 1)
            return next_month - dt.timedelta(days=1)
    except ValueError as exc:
        raise ContractResolutionError(f"unparseable expiry {value!r}: {exc}") from exc
    raise ContractResolutionError(f"unparseable expiry {value!r}")


def expiry_of(details: ContractDetails) -> dt.date:
    """Best available expiry date for a futures contract.

    `realExpirationDate` accounts for contracts whose last trade date differs
    from expiry; fall back to the contract month when it is absent.
    """
    raw = details.realExpirationDate or details.contract.lastTradeDateOrContractMonth
    return _parse_expiry(raw)


async def futures_chain(ib: IB, spec: FutureSpec) -> list[ContractDetails]:
    """All listed months for a futures root, nearest expiry first."""
    template = Future(
        symbol=spec.symbol,
        exchange=spec.exchange,
        currency=spec.currency,
    )
    if spec.trading_class:
        template.tradingClass = spec.trading_class

    details = await ib.reqContractDetailsAsync(template)
    if not details:
        raise ContractResolutionError(
            f"no contracts found for future {spec.symbol} on {spec.exchange}. "
            f"Check the symbol, the exchange, and that the account has "
            f"futures trading permissions for it."
        )
    return sorted(details, key=expiry_of)


async def front_month(
    ib: IB,
    spec: FutureSpec,
    *,
    today: dt.date | None = None,
    min_days_to_expiry: int | None = None,
) -> ContractDetails:
    """The contract the bot should currently be trading.

    Skips any month expiring within `min_days_to_expiry` (defaults to the
    spec's roll window), so callers never land on a contract that is already
    due to be rolled out of.
    """
    today = today or dt.date.today()
    threshold = (
        spec.roll_days_before_expiry
        if min_days_to_expiry is None
        else min_days_to_expiry
    )
    chain = await futures_chain(ib, spec)
    for details in chain:
        if (expiry_of(details) - today).days > threshold:
            return details
    raise ContractResolutionError(
        f"no {spec.symbol} contract expires more than {threshold} days from "
        f"{today}; the listed chain ends at {expiry_of(chain[-1])}."
    )


def check_contract_spec(spec: FutureSpec, details: ContractDetails) -> list[str]:
    """Compare configured contract facts against what IBKR reports.

    A wrong multiplier mis-sizes every position it touches without ever raising,
    so the config is verified rather than trusted. Returns human-readable
    mismatches; an empty list means the config agrees with the exchange.
    """
    problems: list[str] = []
    if spec.multiplier and spec.multiplier != details.contract.multiplier:
        problems.append(
            f"multiplier: config {spec.multiplier!r} != IBKR "
            f"{details.contract.multiplier!r}"
        )
    if spec.min_tick is not None and details.minTick and (
        abs(spec.min_tick - details.minTick) > 1e-12
    ):
        problems.append(f"min_tick: config {spec.min_tick} != IBKR {details.minTick}")
    return problems


def underlying_contract(spec: OptionUnderlyingSpec) -> Contract:
    """Build the unqualified underlying contract for an option chain."""
    match spec.sec_type:
        case "STK":
            return Stock(spec.symbol, spec.exchange, spec.currency)
        case "IND":
            return Index(spec.symbol, spec.exchange, spec.currency)
        case "FUT":
            contract = Future(
                symbol=spec.symbol, exchange=spec.exchange, currency=spec.currency
            )
            if spec.trading_class:
                contract.tradingClass = spec.trading_class
            return contract
        case _:  # pragma: no cover - pydantic constrains sec_type
            raise ContractResolutionError(f"unsupported sec_type {spec.sec_type!r}")


async def qualify_underlying(ib: IB, spec: OptionUnderlyingSpec) -> Contract:
    """Resolve an option underlying to a contract with a conId."""
    contract = underlying_contract(spec)
    if spec.sec_type == "FUT":
        # A futures underlying has many months; qualification would be ambiguous,
        # so resolve the nearest listed month explicitly.
        details = sorted(await ib.reqContractDetailsAsync(contract), key=expiry_of)
        if not details:
            raise ContractResolutionError(
                f"no futures contract found for option underlying {spec.symbol}"
            )
        return details[0].contract

    qualified = await ib.qualifyContractsAsync(contract)
    resolved = [c for c in qualified if c is not None]
    if not resolved:
        raise ContractResolutionError(
            f"could not qualify option underlying {spec.symbol} "
            f"({spec.sec_type} on {spec.exchange})"
        )
    return resolved[0]  # type: ignore[return-value]


async def option_chains(
    ib: IB, spec: OptionUnderlyingSpec, underlying: Contract
) -> list[OptionChain]:
    """Fetch the option chain definitions for a qualified underlying."""
    chains = await ib.reqSecDefOptParamsAsync(
        underlyingSymbol=underlying.symbol,
        # Only futures options need the exchange here; equities/indices pass "".
        futFopExchange=spec.exchange if spec.sec_type == "FUT" else "",
        underlyingSecType=spec.sec_type,
        underlyingConId=underlying.conId,
    )
    if not chains:
        raise ContractResolutionError(
            f"no option chain returned for {spec.symbol}. The account may lack "
            f"options trading permissions for this product."
        )
    return chains


def select_chain(
    spec: OptionUnderlyingSpec, chains: list[OptionChain]
) -> OptionChain:
    """Pick the chain matching the configured listing exchange and trading class."""
    candidates = chains
    if spec.trading_class:
        by_class = [c for c in candidates if c.tradingClass == spec.trading_class]
        candidates = by_class or candidates
    for chain in candidates:
        if chain.exchange == spec.option_exchange:
            return chain
    # Fall back to the chain with the most strikes, which is the primary listing
    # in practice, but say so rather than silently substituting.
    fallback = max(candidates, key=lambda c: len(c.strikes))
    log.warning(
        "no option chain for %s on %s; using %s instead",
        spec.symbol,
        spec.option_exchange,
        fallback.exchange,
    )
    return fallback
