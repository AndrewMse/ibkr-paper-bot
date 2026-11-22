"""IB Gateway connection management and the paper-account guard.

The guard is the single most important thing in this file. It is enforced in
three independent places, none of which is configurable:

1. `ConnectionConfig` refuses to validate a known live port (config.py).
2. `Gateway.connect` re-checks the port before opening the socket.
3. After connecting, every managed account must carry the paper prefix, or the
   connection is torn down before anything else is allowed to run.

Check 3 is the authoritative one -- a custom port tells you nothing, but the
account id comes from IBKR. There is deliberately no flag to bypass any of them.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Self

from ib_async import IB

from trading_bot.config import (
    LIVE_PORTS,
    PAPER_ACCOUNT_PREFIX,
    PAPER_PORTS,
    ConnectionConfig,
)

log = logging.getLogger(__name__)


class PaperAccountGuardError(RuntimeError):
    """Raised when the bot is pointed at anything other than a paper account."""


class GatewayConnectionError(RuntimeError):
    """Raised when the Gateway cannot be reached or refuses the connection."""


def assert_paper_port(port: int) -> None:
    """Refuse the well-known live ports before a socket is ever opened."""
    if port in LIVE_PORTS:
        raise PaperAccountGuardError(
            f"port {port} is an IBKR live-trading port; refusing to connect. "
            f"Paper ports are {sorted(PAPER_PORTS)}."
        )
    if port not in PAPER_PORTS:
        # A non-standard port is not proof of anything either way, so this is a
        # warning rather than a refusal. The account check below is the real gate.
        log.warning(
            "port %d is not a standard IBKR paper port %s; relying on the "
            "account-id check to confirm this is a paper session",
            port,
            sorted(PAPER_PORTS),
        )


def assert_paper_accounts(accounts: list[str]) -> None:
    """Every account visible on this connection must be a paper account."""
    if not accounts:
        raise PaperAccountGuardError(
            "Gateway reported no managed accounts. Cannot confirm this is a "
            "paper session, so refusing to continue."
        )
    live = [a for a in accounts if not a.upper().startswith(PAPER_ACCOUNT_PREFIX)]
    if live:
        raise PaperAccountGuardError(
            f"account(s) {live} do not carry the paper prefix "
            f"{PAPER_ACCOUNT_PREFIX!r}. This bot never trades live accounts. "
            f"Log the Gateway into your paper account and retry."
        )


class Gateway:
    """Owns the `IB` client: connection, reconnection, and the paper guard.

    Use as an async context manager:

        async with Gateway(cfg.connection) as gw:
            summary = await gw.ib.accountSummaryAsync()
    """

    def __init__(self, config: ConnectionConfig) -> None:
        self.config = config
        self.ib = IB()
        self._disconnect_logged = False
        self.ib.disconnectedEvent += self._on_disconnected

    # -- lifecycle ---------------------------------------------------------

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.disconnect()

    async def connect(self) -> None:
        """Connect once and enforce the guard. Raises rather than retrying."""
        cfg = self.config
        assert_paper_port(cfg.port)

        log.info(
            "connecting to IB Gateway at %s:%d (clientId=%d)",
            cfg.host,
            cfg.port,
            cfg.client_id,
        )
        try:
            await self.ib.connectAsync(
                host=cfg.host,
                port=cfg.port,
                clientId=cfg.client_id,
                timeout=cfg.timeout,
            )
        except (TimeoutError, OSError, ConnectionError) as exc:
            raise GatewayConnectionError(
                f"could not reach IB Gateway at {cfg.host}:{cfg.port}: {exc}\n"
                f"Is the Gateway running, is the API enabled "
                f"(Configure > API > Settings), and is clientId "
                f"{cfg.client_id} free?"
            ) from exc

        accounts = self.ib.managedAccounts()
        try:
            assert_paper_accounts(accounts)
        except PaperAccountGuardError:
            # Tear the socket down before the exception escapes, so a guard
            # failure can never leave a usable live connection behind.
            self.ib.disconnect()
            raise

        self._disconnect_logged = False
        log.info(
            "connected to paper account(s) %s (server version %s)",
            ", ".join(accounts),
            self.ib.client.serverVersion(),
        )

    async def connect_with_retry(self) -> None:
        """Connect, retrying with exponential backoff on transport failures.

        A guard failure is never retried -- it is a configuration error and
        retrying it would only spam a live Gateway with connection attempts.
        """
        cfg = self.config
        delay = cfg.reconnect_initial_delay
        attempt = 0
        while True:
            attempt += 1
            try:
                await self.connect()
                return
            except PaperAccountGuardError:
                raise
            except GatewayConnectionError as exc:
                if cfg.reconnect_max_attempts and attempt >= cfg.reconnect_max_attempts:
                    raise
                log.warning(
                    "connect attempt %d failed (%s); retrying in %.1fs",
                    attempt,
                    exc.__cause__ or exc,
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, cfg.reconnect_max_delay)

    def disconnect(self) -> None:
        if self.ib.isConnected():
            log.info("disconnecting from IB Gateway")
        self.ib.disconnect()

    # -- state -------------------------------------------------------------

    @property
    def accounts(self) -> list[str]:
        return self.ib.managedAccounts()

    @property
    def account(self) -> str:
        """The single account to trade.

        Multiple managed accounts would make every unqualified account request
        ambiguous, so that case is rejected rather than guessed at.
        """
        accounts = self.accounts
        if len(accounts) != 1:
            raise PaperAccountGuardError(
                f"expected exactly one managed account, got {accounts}. "
                f"Set the account explicitly before trading."
            )
        return accounts[0]

    def is_connected(self) -> bool:
        return self.ib.isConnected()

    def _on_disconnected(self) -> None:
        if not self._disconnect_logged:
            self._disconnect_logged = True
            log.warning("IB Gateway connection lost")
