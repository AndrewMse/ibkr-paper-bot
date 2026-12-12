"""`tbot doctor` -- verify everything the bot needs before it is asked to trade.

The expensive failures in a paper-trading setup are environmental, not logical:
the Gateway is not running, the API is disabled, the account is the wrong one,
or -- most commonly -- market data is delayed because the paper account inherits
subscriptions from a live account that has none. All of that is cheap to detect
and miserable to debug from inside a running strategy, so it is checked up front
and reported as a list of concrete, fixable findings.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import enum
import math
import sys
from collections import defaultdict
from typing import Any

from ib_async import IB, Contract

from trading_bot import __version__
from trading_bot.broker import contracts as ct
from trading_bot.broker.gateway import Gateway, GatewayConnectionError, PaperAccountGuardError
from trading_bot.config import PAPER_ACCOUNT_PREFIX, BotConfig

MIN_PYTHON = (3, 14)

# IBKR market data types (see reqMarketDataType).
MDT_LIVE, MDT_FROZEN, MDT_DELAYED, MDT_DELAYED_FROZEN = 1, 2, 3, 4
MDT_NAMES = {
    MDT_LIVE: "live",
    MDT_FROZEN: "frozen",
    MDT_DELAYED: "delayed",
    MDT_DELAYED_FROZEN: "delayed-frozen",
}

# Error codes that mean "you are not entitled to this data".
NOT_SUBSCRIBED_CODES = {354, 10089, 10091}
# Codes that mean "substituting delayed data for live".
DELAYED_SUBSTITUTION_CODES = {10167, 10168}
# Informational codes that are not failures.
BENIGN_CODES = {2104, 2106, 2107, 2108, 2119, 2158}

# How long to wait for a first quote before deciding none is coming.
QUOTE_SETTLE_SECONDS = 6.0


class Status(enum.StrEnum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    SKIP = "SKIP"


_SYMBOLS = {
    Status.PASS: "✓",
    Status.WARN: "!",
    Status.FAIL: "✗",
    Status.SKIP: "-",
}


@dataclasses.dataclass(slots=True)
class Check:
    name: str
    status: Status
    detail: str
    hint: str | None = None


@dataclasses.dataclass(slots=True)
class Report:
    checks: list[Check] = dataclasses.field(default_factory=list)

    def add(
        self, name: str, status: Status, detail: str, hint: str | None = None
    ) -> Check:
        check = Check(name, status, detail, hint)
        self.checks.append(check)
        return check

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.status is Status.FAIL]

    @property
    def warned(self) -> list[Check]:
        return [c for c in self.checks if c.status is Status.WARN]

    @property
    def ok(self) -> bool:
        return not self.failed

    def render(self) -> str:
        width = max((len(c.name) for c in self.checks), default=0)
        lines = ["", "  IBKR paper trading bot -- preflight", ""]
        for check in self.checks:
            lines.append(
                f"  {_SYMBOLS[check.status]} {check.status.value:<4} "
                f"{check.name:<{width}}  {check.detail}"
            )
            if check.hint:
                # Align hint text with the detail column: 2 indent + symbol +
                # space + 4 status + space + name width + 2 separator.
                indent = " " * (width + 11)
                for hint_line in check.hint.splitlines():
                    lines.append(f"{indent}{hint_line}".rstrip())
        lines.append("")
        if self.failed:
            lines.append(
                f"  {len(self.failed)} check(s) failed, "
                f"{len(self.warned)} warning(s). Not ready to trade."
            )
        elif self.warned:
            lines.append(
                f"  All checks passed with {len(self.warned)} warning(s). "
                f"Review them before running unattended."
            )
        else:
            lines.append("  All checks passed.")
        lines.append("")
        return "\n".join(lines)


def _is_valid(value: float | None) -> bool:
    return value is not None and not math.isnan(value)


def _first_price(ticker: Any) -> tuple[str, float] | None:
    for field in ("bid", "ask", "last", "close", "markPrice"):
        value = getattr(ticker, field, None)
        if _is_valid(value):
            return field, float(value)
    return None


class ErrorCollector:
    """Captures IBKR error messages so checks can explain *why* data is missing."""

    def __init__(self, ib: IB) -> None:
        self.ib = ib
        self.by_conid: dict[int, list[tuple[int, str]]] = defaultdict(list)
        self.general: list[tuple[int, str]] = []

    def __enter__(self) -> ErrorCollector:
        self.ib.errorEvent += self._on_error
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.ib.errorEvent -= self._on_error

    def _on_error(
        self, reqId: int, code: int, message: str, contract: Contract | None
    ) -> None:
        if code in BENIGN_CODES:
            return
        if contract is not None and contract.conId:
            self.by_conid[contract.conId].append((code, message))
        else:
            self.general.append((code, message))

    def codes_for(self, conid: int) -> set[int]:
        return {code for code, _ in self.by_conid.get(conid, [])}

    def messages_for(self, conid: int) -> list[str]:
        return [f"[{code}] {msg}" for code, msg in self.by_conid.get(conid, [])]


class Doctor:
    """Runs the preflight checks and accumulates a `Report`."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.report = Report()

    async def run(self) -> Report:
        self._check_interpreter()
        self._check_library()

        gateway = Gateway(self.config.connection)
        try:
            await gateway.connect()
        except PaperAccountGuardError as exc:
            self.report.add(
                "paper account guard",
                Status.FAIL,
                str(exc).splitlines()[0],
                hint="\n".join(str(exc).splitlines()[1:]) or None,
            )
            return self.report
        except GatewayConnectionError as exc:
            message, _, hint = str(exc).partition("\n")
            self.report.add("gateway connection", Status.FAIL, message, hint or None)
            return self.report

        self.report.add(
            "gateway connection",
            Status.PASS,
            f"{self.config.connection.host}:{self.config.connection.port} "
            f"(server v{gateway.ib.client.serverVersion()})",
        )
        self.report.add(
            "paper account guard",
            Status.PASS,
            f"account(s) {', '.join(gateway.accounts)} carry the "
            f"{PAPER_ACCOUNT_PREFIX!r} paper prefix",
        )

        try:
            with ErrorCollector(gateway.ib) as errors:
                await self._check_account_summary(gateway)
                futures = await self._check_futures(gateway)
                await self._check_option_chains(gateway)
                await self._check_market_data(gateway, futures, errors)
        finally:
            gateway.disconnect()

        return self.report

    # -- local checks ------------------------------------------------------

    def _check_interpreter(self) -> None:
        version = ".".join(str(p) for p in sys.version_info[:3])
        if sys.version_info[:2] >= MIN_PYTHON:
            self.report.add("python interpreter", Status.PASS, f"{version} at {sys.executable}")
        else:
            self.report.add(
                "python interpreter",
                Status.FAIL,
                f"{version} is below the required {'.'.join(map(str, MIN_PYTHON))}",
                hint="Recreate the venv: python3.14 -m venv .venv",
            )

    def _check_library(self) -> None:
        try:
            import ib_async
        except ImportError as exc:  # pragma: no cover - the venv installs it
            self.report.add("ib_async", Status.FAIL, str(exc), hint="pip install ib_async")
            return
        self.report.add(
            "ib_async",
            Status.PASS,
            f"{ib_async.__version__} (trading_bot {__version__})",
        )

    # -- account -----------------------------------------------------------

    async def _check_account_summary(self, gateway: Gateway) -> None:
        try:
            values = await gateway.ib.accountSummaryAsync()
        except Exception as exc:  # noqa: BLE001 - surfaced as a check, not a crash
            self.report.add("account summary", Status.FAIL, f"request failed: {exc}")
            return

        wanted = (
            "NetLiquidation",
            "AvailableFunds",
            "BuyingPower",
            "FullInitMarginReq",
            "FullMaintMarginReq",
        )
        summary = {v.tag: v for v in values if v.tag in wanted}
        if not summary:
            self.report.add(
                "account summary", Status.WARN, "no account values returned yet"
            )
            return

        detail = "  ".join(
            f"{tag}={float(summary[tag].value):,.0f} {summary[tag].currency}"
            for tag in wanted
            if tag in summary
        )
        net_liq = float(summary["NetLiquidation"].value) if "NetLiquidation" in summary else 0.0
        status = Status.PASS if net_liq > 0 else Status.WARN
        hint = (
            None
            if net_liq > 0
            else "Paper account has no equity. Reset its balance in Client Portal."
        )
        self.report.add("account summary", status, detail, hint)

    # -- instruments -------------------------------------------------------

    async def _check_futures(self, gateway: Gateway) -> dict[str, Contract]:
        resolved: dict[str, Contract] = {}
        for spec in self.config.instruments.futures:
            name = f"future {spec.symbol}"
            try:
                details = await ct.front_month(gateway.ib, spec)
            except ct.ContractResolutionError as exc:
                self.report.add(name, Status.FAIL, str(exc))
                continue
            except Exception as exc:  # noqa: BLE001
                self.report.add(name, Status.FAIL, f"resolution failed: {exc}")
                continue

            contract = details.contract
            resolved[spec.symbol] = contract
            expiry = ct.expiry_of(details)
            detail = (
                f"front month {contract.localSymbol} exp {expiry} "
                f"conId={contract.conId} mult={contract.multiplier} "
                f"tick={details.minTick}"
            )
            problems = ct.check_contract_spec(spec, details)
            if problems:
                self.report.add(
                    name,
                    Status.FAIL,
                    detail,
                    hint="config disagrees with IBKR -- " + "; ".join(problems),
                )
            else:
                self.report.add(name, Status.PASS, detail)
        return resolved

    async def _check_option_chains(self, gateway: Gateway) -> None:
        for spec in self.config.instruments.option_underlyings:
            name = f"options {spec.symbol}"
            try:
                underlying = await ct.qualify_underlying(gateway.ib, spec)
                chains = await ct.option_chains(gateway.ib, spec, underlying)
            except ct.ContractResolutionError as exc:
                self.report.add(name, Status.FAIL, str(exc))
                continue
            except Exception as exc:  # noqa: BLE001
                self.report.add(name, Status.FAIL, f"chain lookup failed: {exc}")
                continue

            chain = ct.select_chain(spec, chains)
            if not chain.expirations or not chain.strikes:
                self.report.add(
                    name,
                    Status.FAIL,
                    f"chain on {chain.exchange} is empty",
                    hint="Usually means the account lacks options permissions.",
                )
                continue
            self.report.add(
                name,
                Status.PASS,
                f"{len(chain.expirations)} expirations, {len(chain.strikes)} strikes "
                f"on {chain.exchange} (class {chain.tradingClass}, "
                f"mult {chain.multiplier}); nearest {min(chain.expirations)}",
            )

    # -- market data -------------------------------------------------------

    async def _check_market_data(
        self,
        gateway: Gateway,
        futures: dict[str, Contract],
        errors: ErrorCollector,
    ) -> None:
        """Determine, per instrument, whether live data actually arrives.

        This is the check that most often decides whether the project can
        proceed: a paper account inherits its subscriptions from the live
        account, and without them IBKR serves 15-minute delayed data, which no
        live execution loop can use.
        """
        if not futures:
            self.report.add(
                "market data", Status.SKIP, "no futures resolved to test data on"
            )
            return

        gateway.ib.reqMarketDataType(MDT_LIVE)
        tickers = {
            symbol: gateway.ib.reqMktData(contract, "", False, False)
            for symbol, contract in futures.items()
        }
        try:
            await asyncio.sleep(QUOTE_SETTLE_SECONDS)
            for symbol, ticker in tickers.items():
                await self._report_data_for(gateway, symbol, ticker, errors)
        finally:
            for contract in futures.values():
                with contextlib.suppress(Exception):
                    gateway.ib.cancelMktData(contract)

    async def _report_data_for(
        self, gateway: Gateway, symbol: str, ticker: Any, errors: ErrorCollector
    ) -> None:
        name = f"market data {symbol}"
        conid = ticker.contract.conId
        codes = errors.codes_for(conid)
        quote = _first_price(ticker)
        mdt_name = MDT_NAMES.get(ticker.marketDataType, str(ticker.marketDataType))

        if codes & NOT_SUBSCRIBED_CODES:
            self.report.add(
                name,
                Status.FAIL,
                "not subscribed to live data for this product",
                hint=(
                    "\n".join(errors.messages_for(conid))
                    + "\nPaper accounts inherit subscriptions from the live "
                    "account. Subscribe in Client Portal > Settings > Market "
                    "Data Subscriptions (requires a funded live account)."
                ),
            )
            return

        if codes & DELAYED_SUBSTITUTION_CODES or ticker.marketDataType in (
            MDT_DELAYED,
            MDT_DELAYED_FROZEN,
        ):
            self.report.add(
                name,
                Status.FAIL,
                f"receiving {mdt_name} data, not live",
                hint=(
                    "15-minute delayed data cannot drive a live execution loop. "
                    "Subscribe to the exchange bundle for this product."
                ),
            )
            return

        if quote is not None:
            field, price = quote
            self.report.add(
                name,
                Status.PASS,
                f"{mdt_name} quote received ({field}={price:g})",
            )
            return

        # No quote and no error. Almost always a closed market -- confirm by
        # asking for history, which proves the data path works either way.
        history_ok = await self._history_available(gateway, ticker.contract)
        if history_ok:
            self.report.add(
                name,
                Status.WARN,
                "no streaming quote (market likely closed); historical data works",
                hint="Re-run during the session to confirm live streaming quotes.",
            )
        else:
            self.report.add(
                name,
                Status.FAIL,
                "no streaming quote and no historical data",
                hint="\n".join(errors.messages_for(conid))
                or "Check trading permissions and market data subscriptions.",
            )

    async def _history_available(self, gateway: Gateway, contract: Contract) -> bool:
        try:
            bars = await gateway.ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr="1 D",
                barSizeSetting="1 hour",
                whatToShow="TRADES",
                useRTH=False,
                timeout=20,
            )
        except Exception:  # noqa: BLE001 - absence of history is the answer
            return False
        return bool(bars)


async def run_doctor(config: BotConfig) -> Report:
    return await Doctor(config).run()
