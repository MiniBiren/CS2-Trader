from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _require(key: str) -> str:
    val = os.getenv(key, "").strip()
    if not val:
        raise ValueError(
            f"Missing required config: {key}\n"
            f"Copy .env.example to .env and fill in your values."
        )
    return val


def _optional(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _float(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, str(default)))
    except ValueError:
        return default


def _int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        return default


@dataclass
class Config:
    # Steam
    steam_username: str
    steam_password: str
    steam_shared_secret: str
    steam_identity_secret: str
    steam_api_key: str

    # Markets
    skinport_api_key: str
    skinbaron_api_key: str
    buff_session_cookie: str
    buff_price_data_url: str

    # Telegram
    telegram_bot_token: str
    telegram_chat_id: str

    # Claude
    anthropic_api_key: str

    # Trading rules
    min_profit_ratio: float = 0.90
    max_buy_price_usd: float = 500.0
    max_claude_calls_per_hour: int = 20
    max_concurrent_tradeup_plans: int = 5

    # Intervals
    scan_interval_seconds: int = 60
    trade_check_interval_seconds: int = 30
    tradeup_scan_interval_seconds: int = 3600

    # Misc
    log_level: str = "INFO"
    log_file: str = "cs2trader.log"
    db_path: str = "trades.db"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            steam_username=_require("STEAM_USERNAME"),
            steam_password=_require("STEAM_PASSWORD"),
            steam_shared_secret=_require("STEAM_SHARED_SECRET"),
            steam_identity_secret=_require("STEAM_IDENTITY_SECRET"),
            steam_api_key=_require("STEAM_API_KEY"),
            skinport_api_key=_optional("SKINPORT_API_KEY"),
            skinbaron_api_key=_optional("SKINBARON_API_KEY"),
            buff_session_cookie=_optional("BUFF_SESSION_COOKIE"),
            buff_price_data_url=_optional("BUFF_PRICE_DATA_URL"),
            telegram_bot_token=_require("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_require("TELEGRAM_CHAT_ID"),
            anthropic_api_key=_require("ANTHROPIC_API_KEY"),
            min_profit_ratio=_float("MIN_PROFIT_RATIO", 0.90),
            max_buy_price_usd=_float("MAX_BUY_PRICE_USD", 500.0),
            max_claude_calls_per_hour=_int("MAX_CLAUDE_CALLS_PER_HOUR", 20),
            max_concurrent_tradeup_plans=_int("MAX_CONCURRENT_TRADEUP_PLANS", 5),
            scan_interval_seconds=_int("SCAN_INTERVAL_SECONDS", 60),
            trade_check_interval_seconds=_int("TRADE_CHECK_INTERVAL_SECONDS", 30),
            tradeup_scan_interval_seconds=_int("TRADEUP_SCAN_INTERVAL_SECONDS", 3600),
            log_level=_optional("LOG_LEVEL", "INFO"),
            log_file=_optional("LOG_FILE", "cs2trader.log"),
            db_path=_optional("DB_PATH", "trades.db"),
        )
