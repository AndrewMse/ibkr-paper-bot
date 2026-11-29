from __future__ import annotations

import datetime as dt

import pytest
from ib_async import OptionChain

from trading_bot.broker import contracts as ct
from trading_bot.config import FutureSpec, OptionUnderlyingSpec
from tests.conftest import FakeIB, make_future_details

TODAY = dt.date(2026, 7, 30)


@pytest.fixture
def spec() -> FutureSpec:
    return FutureSpec(
        symbol="MES",
        exchange="CME",
        multiplier="5",
        min_tick=0.25,
        roll_days_before_expiry=5,
    )


@pytest.fixture
def ib_with_chain() -> FakeIB:
    ib = FakeIB()
    ib.contract_details["MES"] = [
        # Deliberately out of order: resolution must not depend on IBKR's ordering.
        make_future_details("MES", dt.date(2026, 12, 18)),
        make_future_details("MES", dt.date(2026, 8, 3)),
        make_future_details("MES", dt.date(2026, 9, 18)),
    ]
    return ib


# -- expiry parsing --------------------------------------------------------


def test_parses_full_date() -> None:
    assert ct._parse_expiry("20260918") == dt.date(2026, 9, 18)


def test_month_only_expiry_resolves_to_month_end() -> None:
    # Month-end can only make us roll early, never late.
    assert ct._parse_expiry("202609") == dt.date(2026, 9, 30)


def test_december_month_only_does_not_overflow() -> None:
    assert ct._parse_expiry("202612") == dt.date(2026, 12, 31)


def test_unparseable_expiry_raises() -> None:
    with pytest.raises(ct.ContractResolutionError):
        ct._parse_expiry("nonsense")


def test_real_expiration_date_wins_over_contract_month() -> None:
    details = make_future_details("MES", dt.date(2026, 9, 18))
    details.contract.lastTradeDateOrContractMonth = "202609"
    assert ct.expiry_of(details) == dt.date(2026, 9, 18)


# -- chain and front month -------------------------------------------------


async def test_chain_is_sorted_by_expiry(ib_with_chain: FakeIB, spec: FutureSpec) -> None:
    chain = await ct.futures_chain(ib_with_chain, spec)
    assert [ct.expiry_of(d) for d in chain] == [
        dt.date(2026, 8, 3),
        dt.date(2026, 9, 18),
        dt.date(2026, 12, 18),
    ]


async def test_empty_chain_raises(spec: FutureSpec) -> None:
    with pytest.raises(ct.ContractResolutionError, match="no contracts found"):
        await ct.futures_chain(FakeIB(), spec)


async def test_front_month_picks_nearest_outside_roll_window(
    ib_with_chain: FakeIB, spec: FutureSpec
) -> None:
    """Aug 3 is 33 days out, comfortably clear of the 5-day roll window."""
    details = await ct.front_month(ib_with_chain, spec, today=dt.date(2026, 7, 1))
    assert ct.expiry_of(details) == dt.date(2026, 8, 3)


async def test_front_month_skips_a_contract_inside_the_roll_window(
    ib_with_chain: FakeIB, spec: FutureSpec
) -> None:
    """On Jul 30, Aug 3 is 4 days out -- inside the 5-day window, so skip it.

    Landing on a contract that is already due to be rolled would have the bot
    open a position and immediately roll it, paying the spread twice.
    """
    details = await ct.front_month(ib_with_chain, spec, today=TODAY)
    assert ct.expiry_of(details) == dt.date(2026, 9, 18)


async def test_roll_window_boundary_is_exclusive(
    ib_with_chain: FakeIB, spec: FutureSpec
) -> None:
    """Exactly `roll_days_before_expiry` out still counts as inside the window."""
    on_boundary = dt.date(2026, 8, 3) - dt.timedelta(days=spec.roll_days_before_expiry)
    details = await ct.front_month(ib_with_chain, spec, today=on_boundary)
    assert ct.expiry_of(details) == dt.date(2026, 9, 18)

    details = await ct.front_month(
        ib_with_chain, spec, today=on_boundary - dt.timedelta(days=1)
    )
    assert ct.expiry_of(details) == dt.date(2026, 8, 3)


async def test_front_month_raises_when_chain_is_exhausted(
    ib_with_chain: FakeIB, spec: FutureSpec
) -> None:
    with pytest.raises(ct.ContractResolutionError, match="no MES contract expires"):
        await ct.front_month(ib_with_chain, spec, today=dt.date(2027, 1, 1))


# -- spec verification -----------------------------------------------------


def test_matching_spec_reports_no_problems(spec: FutureSpec) -> None:
    details = make_future_details("MES", dt.date(2026, 9, 18), multiplier="5", min_tick=0.25)
    assert ct.check_contract_spec(spec, details) == []


def test_wrong_multiplier_is_caught(spec: FutureSpec) -> None:
    details = make_future_details("MES", dt.date(2026, 9, 18), multiplier="50")
    problems = ct.check_contract_spec(spec, details)
    assert len(problems) == 1
    assert "multiplier" in problems[0]


def test_wrong_min_tick_is_caught(spec: FutureSpec) -> None:
    details = make_future_details("MES", dt.date(2026, 9, 18), min_tick=0.01)
    problems = ct.check_contract_spec(spec, details)
    assert len(problems) == 1
    assert "min_tick" in problems[0]


def test_unset_spec_fields_are_not_checked() -> None:
    bare = FutureSpec(symbol="MES", exchange="CME")
    details = make_future_details("MES", dt.date(2026, 9, 18), multiplier="50")
    assert ct.check_contract_spec(bare, details) == []


# -- option chain selection ------------------------------------------------


def _chain(exchange: str, strikes: int, trading_class: str = "SPY") -> OptionChain:
    return OptionChain(
        exchange=exchange,
        underlyingConId=1,
        tradingClass=trading_class,
        multiplier="100",
        expirations=["20260918"],
        strikes=[float(i) for i in range(strikes)],
    )


def test_select_chain_prefers_configured_exchange() -> None:
    spec = OptionUnderlyingSpec(symbol="SPY", exchange="SMART", option_exchange="CBOE")
    chosen = ct.select_chain(spec, [_chain("SMART", 100), _chain("CBOE", 10)])
    assert chosen.exchange == "CBOE"


def test_select_chain_falls_back_to_the_widest_chain(caplog) -> None:
    spec = OptionUnderlyingSpec(symbol="SPY", exchange="SMART", option_exchange="NOPE")
    with caplog.at_level("WARNING"):
        chosen = ct.select_chain(spec, [_chain("SMART", 100), _chain("CBOE", 10)])
    assert chosen.exchange == "SMART"
    assert "no option chain for SPY on NOPE" in caplog.text


def test_select_chain_filters_by_trading_class() -> None:
    spec = OptionUnderlyingSpec(
        symbol="SPY", exchange="SMART", option_exchange="SMART", trading_class="SPYW"
    )
    chosen = ct.select_chain(
        spec, [_chain("SMART", 100, "SPY"), _chain("SMART", 10, "SPYW")]
    )
    assert chosen.tradingClass == "SPYW"


def test_underlying_contract_types() -> None:
    stk = ct.underlying_contract(OptionUnderlyingSpec(symbol="SPY", exchange="SMART"))
    ind = ct.underlying_contract(
        OptionUnderlyingSpec(symbol="SPX", sec_type="IND", exchange="CBOE")
    )
    fut = ct.underlying_contract(
        OptionUnderlyingSpec(symbol="MES", sec_type="FUT", exchange="CME")
    )
    assert (stk.secType, ind.secType, fut.secType) == ("STK", "IND", "FUT")
