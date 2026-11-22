"""The paper-account guard is the one thing in this codebase that must never
regress, so it is tested from every angle: port, account prefix, empty account
list, and the teardown behaviour when the guard trips mid-connection.
"""

from __future__ import annotations

import pytest

from trading_bot.broker import gateway as gw
from trading_bot.config import LIVE_PORTS, PAPER_PORTS, ConnectionConfig
from tests.conftest import FakeIB


@pytest.fixture
def patched_ib(monkeypatch):
    """Install a FakeIB factory; the test controls what the fake reports."""

    holder: dict[str, FakeIB] = {}

    def install(**kwargs) -> FakeIB:
        fake = FakeIB(**kwargs)
        holder["fake"] = fake
        monkeypatch.setattr(gw, "IB", lambda: fake)
        return fake

    return install


# -- port checks -----------------------------------------------------------


@pytest.mark.parametrize("port", sorted(LIVE_PORTS))
def test_assert_paper_port_rejects_live(port: int) -> None:
    with pytest.raises(gw.PaperAccountGuardError, match="live-trading port"):
        gw.assert_paper_port(port)


@pytest.mark.parametrize("port", sorted(PAPER_PORTS))
def test_assert_paper_port_allows_paper(port: int) -> None:
    gw.assert_paper_port(port)


def test_nonstandard_port_warns_but_proceeds(caplog) -> None:
    with caplog.at_level("WARNING"):
        gw.assert_paper_port(5555)
    assert "not a standard IBKR paper port" in caplog.text


# -- account checks --------------------------------------------------------


def test_accounts_must_be_paper() -> None:
    with pytest.raises(gw.PaperAccountGuardError, match="do not carry the paper prefix"):
        gw.assert_paper_accounts(["U1234567"])


def test_mixed_accounts_are_rejected() -> None:
    with pytest.raises(gw.PaperAccountGuardError, match=r"\['U7654321'\]"):
        gw.assert_paper_accounts(["DU1234567", "U7654321"])


def test_empty_account_list_is_rejected() -> None:
    with pytest.raises(gw.PaperAccountGuardError, match="no managed accounts"):
        gw.assert_paper_accounts([])


def test_paper_accounts_pass() -> None:
    gw.assert_paper_accounts(["DU1234567"])


# -- connect() -------------------------------------------------------------


async def test_connect_succeeds_on_paper(patched_ib) -> None:
    patched_ib(accounts=["DU1234567"])
    gateway = gw.Gateway(ConnectionConfig(port=4002))
    await gateway.connect()
    assert gateway.account == "DU1234567"


async def test_connect_disconnects_when_guard_trips(patched_ib) -> None:
    """A guard failure must not leave a usable socket behind."""
    fake = patched_ib(accounts=["U1234567"])
    gateway = gw.Gateway(ConnectionConfig(port=4002))

    with pytest.raises(gw.PaperAccountGuardError):
        await gateway.connect()

    assert fake.disconnect_calls == 1
    assert not fake.isConnected()


async def test_connect_wraps_transport_errors(patched_ib) -> None:
    patched_ib(connect_error=TimeoutError("timed out"))
    gateway = gw.Gateway(ConnectionConfig(port=4002))

    with pytest.raises(gw.GatewayConnectionError, match="could not reach IB Gateway"):
        await gateway.connect()


async def test_retry_gives_up_after_max_attempts(patched_ib, monkeypatch) -> None:
    patched_ib(connect_error=ConnectionRefusedError("refused"))
    monkeypatch.setattr(gw.asyncio, "sleep", _no_sleep)
    config = ConnectionConfig(
        port=4002, reconnect_max_attempts=3, reconnect_initial_delay=0.0
    )
    gateway = gw.Gateway(config)

    with pytest.raises(gw.GatewayConnectionError):
        await gateway.connect_with_retry()


async def test_retry_never_retries_a_guard_failure(patched_ib, monkeypatch) -> None:
    """Retrying a guard failure would just hammer a live Gateway."""
    fake = patched_ib(accounts=["U1234567"])
    monkeypatch.setattr(gw.asyncio, "sleep", _no_sleep)
    gateway = gw.Gateway(ConnectionConfig(port=4002, reconnect_max_attempts=0))

    with pytest.raises(gw.PaperAccountGuardError):
        await gateway.connect_with_retry()

    assert fake.disconnect_calls == 1


async def test_multiple_accounts_refuse_to_guess(patched_ib) -> None:
    patched_ib(accounts=["DU1111111", "DU2222222"])
    gateway = gw.Gateway(ConnectionConfig(port=4002))
    await gateway.connect()

    with pytest.raises(gw.PaperAccountGuardError, match="exactly one managed account"):
        _ = gateway.account


async def test_context_manager_disconnects(patched_ib) -> None:
    fake = patched_ib(accounts=["DU1234567"])
    async with gw.Gateway(ConnectionConfig(port=4002)):
        pass
    assert fake.disconnect_calls == 1


async def _no_sleep(_seconds: float) -> None:
    return None
