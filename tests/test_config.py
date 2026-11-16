from __future__ import annotations

import pytest
from pydantic import ValidationError

from trading_bot.config import (
    LIVE_PORTS,
    BotConfig,
    ConnectionConfig,
    load_config,
)


@pytest.mark.parametrize("port", sorted(LIVE_PORTS))
def test_live_ports_are_rejected(port: int) -> None:
    with pytest.raises(ValidationError, match="live-trading port"):
        ConnectionConfig(port=port)


def test_paper_port_is_accepted() -> None:
    assert ConnectionConfig(port=4002).port == 4002


def test_unknown_keys_are_rejected(config_dict: dict) -> None:
    config_dict["connection"]["prot"] = 4002  # typo for "port"
    with pytest.raises(ValidationError):
        BotConfig.model_validate(config_dict)


def test_symbols_are_normalised(config: BotConfig) -> None:
    assert config.instruments.futures[0].symbol == "MES"
    assert config.instruments.futures[0].exchange == "CME"


def test_duplicate_symbols_are_rejected(config_dict: dict) -> None:
    config_dict["instruments"]["futures"].append(
        {"symbol": "mes", "exchange": "CME"}  # same root, different case
    )
    with pytest.raises(ValidationError, match="duplicate futures symbols"):
        BotConfig.model_validate(config_dict)


def test_empty_instruments_are_rejected() -> None:
    with pytest.raises(ValidationError, match="at least one future"):
        BotConfig.model_validate({"instruments": {}})


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_margin_utilization", 1.5),
        ("daily_loss_limit", 0.0),
        ("max_quote_age_seconds", -1.0),
        ("max_positions_per_underlying", 0),
    ],
)
def test_risk_limits_must_be_sane(config_dict: dict, field: str, value: float) -> None:
    config_dict["risk"] = {field: value}
    with pytest.raises(ValidationError):
        BotConfig.model_validate(config_dict)


def test_env_overrides_connection(tmp_path, config_dict: dict) -> None:
    import yaml

    path = tmp_path / "bot.yaml"
    path.write_text(yaml.safe_dump(config_dict))

    config = load_config(path, env={"TB_IB_HOST": "10.0.0.5", "TB_IB_PORT": "7497"})
    assert config.connection.host == "10.0.0.5"
    assert config.connection.port == 7497
    # Unset overrides leave the file's value alone.
    assert config.connection.client_id == 11


def test_env_override_cannot_select_a_live_port(tmp_path, config_dict: dict) -> None:
    import yaml

    path = tmp_path / "bot.yaml"
    path.write_text(yaml.safe_dump(config_dict))

    with pytest.raises(ValidationError, match="live-trading port"):
        load_config(path, env={"TB_IB_PORT": "4001"})


def test_missing_config_file_explains_itself(tmp_path) -> None:
    with pytest.raises(FileNotFoundError, match="bot.example.yaml"):
        load_config(tmp_path / "nope.yaml")


def test_example_config_is_valid() -> None:
    """The shipped example must always load, or onboarding starts broken."""
    config = load_config("config/bot.example.yaml", env={})
    assert config.connection.port == 4002
    assert [f.symbol for f in config.instruments.futures] == ["MES", "MNQ"]
