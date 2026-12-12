"""Command line entry point.

    tbot doctor    verify the environment, connection, permissions and data

Later phases add `run`, `dry-run`, `report` and `flatten`.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from trading_bot import __version__
from trading_bot.config import DEFAULT_CONFIG_PATH, BotConfig, load_config
from trading_bot.logging_setup import setup_logging


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tbot", description="IBKR paper-trading bot (futures and options)"
    )
    parser.add_argument("--version", action="version", version=f"tbot {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"path to the YAML config (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="override the configured log level",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "doctor",
        help="check interpreter, gateway, account, permissions and market data",
    )
    return parser


def _doctor(config: BotConfig) -> int:
    from trading_bot.diagnostics import run_doctor

    report = asyncio.run(run_doctor(config))
    print(report.render())
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    setup_logging(args.log_level or config.log_level, config.paths.log_dir)

    match args.command:
        case "doctor":
            return _doctor(config)
        case _:  # pragma: no cover - argparse rejects unknown commands
            raise AssertionError(f"unhandled command {args.command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
