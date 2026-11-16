"""Configuration model for the bot.

The config is a plain YAML file validated by pydantic. There are no secrets
here: IBKR API access is authorised by the logged-in Gateway session, not by a
key the bot holds. A handful of connection fields accept environment overrides
so a session can be pointed at a different Gateway without editing the file.

Note that nothing in this module can turn the paper-account guard off. That is
deliberate -- see `trading_bot.broker.gateway`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# IBKR listens on a different port for paper and live, and the distinction is
# made at the Gateway/TWS level rather than by anything we send. Refusing the
# live ports outright is the cheapest of the several guards in this codebase.
PAPER_PORTS: frozenset[int] = frozenset({7497, 4002})  # TWS paper, Gateway paper
LIVE_PORTS: frozenset[int] = frozenset({7496, 4001})  # TWS live, Gateway live

# Paper accounts issued by IBKR are prefixed "DU"; live accounts are "U".
PAPER_ACCOUNT_PREFIX = "DU"


class StrictModel(BaseModel):
    """Reject unknown keys, so a typo in YAML fails loudly instead of silently."""

    model_config = ConfigDict(extra="forbid")


class ConnectionConfig(StrictModel):
    host: str = "127.0.0.1"
    port: int = 4002
    client_id: int = 11
    timeout: float = 15.0
    # Reconnect policy. IB Gateway restarts itself once a day, so a long-running
    # session must expect to lose the socket at a predictable time.
    reconnect_initial_delay: float = 2.0
    reconnect_max_delay: float = 60.0
    reconnect_max_attempts: int = 0  # 0 = retry forever

    @field_validator("port")
    @classmethod
    def _reject_live_port(cls, port: int) -> int:
        if port in LIVE_PORTS:
            raise ValueError(
                f"port {port} is an IBKR live-trading port. This bot only "
                f"connects to paper accounts; use one of {sorted(PAPER_PORTS)}."
            )
        return port

    @field_validator("client_id")
    @classmethod
    def _positive_client_id(cls, client_id: int) -> int:
        if client_id < 0:
            raise ValueError("client_id must be >= 0")
        return client_id


class FutureSpec(StrictModel):
    """A futures market the bot may trade.

    `symbol` is the IBKR root (ES, NQ, CL...), not a continuous-contract alias.
    The concrete month is resolved at runtime; see `broker/contracts.py`.
    """

    symbol: str
    exchange: str
    currency: str = "USD"
    # Asserted against reqContractDetails at startup rather than trusted. A wrong
    # multiplier silently mis-sizes every position, so it is checked, not assumed.
    multiplier: str | None = None
    min_tick: float | None = None
    trading_class: str | None = None
    # Roll rules. Whichever fires first wins.
    roll_days_before_expiry: int = 5
    roll_on_volume_crossover: bool = True

    @field_validator("symbol", "exchange")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip().upper()


class OptionUnderlyingSpec(StrictModel):
    """An underlying whose option chain the bot may trade."""

    symbol: str
    sec_type: Literal["STK", "IND", "FUT"] = "STK"
    exchange: str
    currency: str = "USD"
    # The exchange options are listed on, which is rarely the underlying's own
    # exchange (SPY trades on ARCA; its options are SMART-routed to OPRA venues).
    option_exchange: str = "SMART"
    trading_class: str | None = None
    multiplier: str | None = None

    @field_validator("symbol", "exchange", "option_exchange")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip().upper()


class InstrumentsConfig(StrictModel):
    futures: list[FutureSpec] = Field(default_factory=list)
    option_underlyings: list[OptionUnderlyingSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _at_least_one(self) -> InstrumentsConfig:
        if not self.futures and not self.option_underlyings:
            raise ValueError(
                "configure at least one future or option underlying under `instruments`"
            )
        return self

    @model_validator(mode="after")
    def _unique_symbols(self) -> InstrumentsConfig:
        for label, symbols in (
            ("futures", [f.symbol for f in self.futures]),
            ("option_underlyings", [u.symbol for u in self.option_underlyings]),
        ):
            duplicates = {s for s in symbols if symbols.count(s) > 1}
            if duplicates:
                raise ValueError(f"duplicate {label} symbols: {sorted(duplicates)}")
        return self


class RiskConfig(StrictModel):
    """Limits enforced before any order is transmitted.

    Fractions are of net liquidation value unless stated otherwise. Margin --
    not notional -- is the binding constraint for futures and short options, so
    the primary exposure limit is expressed as margin utilisation.
    """

    max_margin_utilization: float = Field(default=0.35, gt=0.0, le=1.0)
    max_gross_notional_multiple: float = Field(default=4.0, gt=0.0)
    max_positions_per_underlying: int = Field(default=4, gt=0)
    max_open_orders: int = Field(default=20, gt=0)
    daily_loss_limit: float = Field(default=0.02, gt=0.0, le=1.0)
    trailing_drawdown_limit: float = Field(default=0.06, gt=0.0, le=1.0)
    max_orders_per_minute: int = Field(default=20, gt=0)
    # No orders are sent on a quote older than this. A stale quote is the most
    # common way a bot fires into a market that has already moved.
    max_quote_age_seconds: float = Field(default=5.0, gt=0.0)
    # Options within this many days of expiry force an explicit close/roll
    # decision instead of being allowed to expire or assign silently.
    option_expiry_action_days: int = Field(default=2, ge=0)


class PathsConfig(StrictModel):
    journal: Path = Path("data/journal.sqlite")
    log_dir: Path = Path("logs")

    @field_validator("journal", "log_dir", mode="before")
    @classmethod
    def _expand(cls, value: Any) -> Any:
        if isinstance(value, str):
            return Path(value).expanduser()
        return value


class BotConfig(StrictModel):
    connection: ConnectionConfig = Field(default_factory=ConnectionConfig)
    instruments: InstrumentsConfig
    risk: RiskConfig = Field(default_factory=RiskConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    log_level: str = "INFO"

    @field_validator("log_level")
    @classmethod
    def _known_level(cls, level: str) -> str:
        level = level.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"unknown log level {level!r}")
        return level


DEFAULT_CONFIG_PATH = Path("config/bot.yaml")

# Environment overrides, applied after the YAML is read. Only connection fields
# are overridable: everything else is a trading decision that belongs in a file
# under version control, not in a shell variable.
_ENV_OVERRIDES: dict[str, tuple[str, type]] = {
    "TB_IB_HOST": ("host", str),
    "TB_IB_PORT": ("port", int),
    "TB_IB_CLIENT_ID": ("client_id", int),
}


def _apply_env_overrides(raw: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    connection = dict(raw.get("connection") or {})
    for var, (field, caster) in _ENV_OVERRIDES.items():
        if (value := env.get(var)) is None:
            continue
        try:
            connection[field] = caster(value)
        except ValueError as exc:
            raise ValueError(f"{var}={value!r} is not a valid {caster.__name__}") from exc
    if connection:
        raw = {**raw, "connection": connection}
    return raw


def load_config(
    path: Path | str = DEFAULT_CONFIG_PATH,
    env: dict[str, str] | None = None,
) -> BotConfig:
    """Read and validate the YAML config, applying environment overrides."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(
            f"config file not found: {path}\n"
            f"Copy config/bot.example.yaml to {path} and edit it."
        )
    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")
    raw = _apply_env_overrides(raw, os.environ if env is None else env)
    return BotConfig.model_validate(raw)
