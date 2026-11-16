"""Shared fixtures. No test in this suite touches the network."""

from __future__ import annotations

import datetime as dt

import pytest
from ib_async import ContractDetails, Future

from trading_bot.config import BotConfig


class FakeEvent:
    """Minimal stand-in for an eventkit Event."""

    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def emit(self, *args) -> None:
        for handler in list(self.handlers):
            handler(*args)


class FakeClient:
    def serverVersion(self) -> int:  # noqa: N802 - mirrors the ib_async API
        return 178


class FakeIB:
    """Stands in for `ib_async.IB` so guard logic can be tested offline."""

    def __init__(self, accounts: list[str] | None = None, connect_error: Exception | None = None):
        self._accounts = accounts if accounts is not None else ["DU1234567"]
        self._connect_error = connect_error
        self._connected = False
        self.client = FakeClient()
        self.disconnectedEvent = FakeEvent()
        self.errorEvent = FakeEvent()
        self.disconnect_calls = 0
        self.contract_details: dict[str, list[ContractDetails]] = {}

    async def connectAsync(self, **kwargs):  # noqa: N802
        if self._connect_error:
            raise self._connect_error
        self._connected = True

    def managedAccounts(self) -> list[str]:  # noqa: N802
        return list(self._accounts)

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self._connected = False

    def isConnected(self) -> bool:  # noqa: N802
        return self._connected

    async def reqContractDetailsAsync(self, contract):  # noqa: N802
        return self.contract_details.get(contract.symbol, [])


def make_future_details(
    symbol: str,
    expiry: dt.date,
    *,
    exchange: str = "CME",
    multiplier: str = "5",
    min_tick: float = 0.25,
    con_id: int | None = None,
) -> ContractDetails:
    """Build a ContractDetails as IBKR would return it, without a connection."""
    contract = Future(
        symbol=symbol,
        lastTradeDateOrContractMonth=expiry.strftime("%Y%m%d"),
        exchange=exchange,
        currency="USD",
        multiplier=multiplier,
    )
    contract.conId = con_id if con_id is not None else abs(hash((symbol, expiry))) % 10**8
    contract.localSymbol = f"{symbol}{expiry:%b%y}".upper()
    details = ContractDetails(contract=contract)
    details.minTick = min_tick
    details.realExpirationDate = expiry.strftime("%Y%m%d")
    return details


@pytest.fixture
def config_dict() -> dict:
    return {
        "connection": {"port": 4002, "client_id": 11},
        "instruments": {
            "futures": [
                {
                    "symbol": "MES",
                    "exchange": "CME",
                    "multiplier": "5",
                    "min_tick": 0.25,
                }
            ],
            "option_underlyings": [
                {"symbol": "SPY", "sec_type": "STK", "exchange": "SMART"}
            ],
        },
    }


@pytest.fixture
def config(config_dict: dict) -> BotConfig:
    return BotConfig.model_validate(config_dict)
