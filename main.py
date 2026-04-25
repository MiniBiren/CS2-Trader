from __future__ import annotations

import asyncio
import logging
import os
import sys

import schedule

# Windows asyncio fix for python-telegram-bot compatibility
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from config import Config
from bot.steam_client import SteamSession, SteamLoginError
from bot.market_scanner import BuffScanner
from bot.price_aggregator import PriceAggregator
from bot.decision_engine import DecisionEngine
from bot.trade_manager import TradeManager
from bot.tradeup_planner import TradeUpPlanner
from bot.telegram_notifier import TelegramNotifier
from utils.logger import setup_logger
from utils.db import Database


def _schedule_sync(fn, *args):
    """Wrap a sync callable so schedule can call it; logs exceptions."""
    def wrapper():
        try:
            fn(*args)
        except Exception as exc:
            logging.getLogger("cs2trader").error("Scheduled task %s failed: %s", fn.__name__, exc)
    return wrapper


async def _run_schedule(loop: asyncio.AbstractEventLoop) -> None:
    """Run the schedule loop in a background thread-like manner."""
    while True:
        await loop.run_in_executor(None, schedule.run_pending)
        await asyncio.sleep(1)


async def main() -> None:
    # ── Bootstrap ─────────────────────────────────────────────────────────────
    config = Config.from_env()
    log_level = getattr(logging, config.log_level.upper(), logging.INFO)
    logger = setup_logger(log_file=config.log_file, level=log_level)
    logger.info("CS2 Trader starting up...")

    db = Database(config.db_path)
    db.connect()
    db.initialize_schema()

    # ── Steam ─────────────────────────────────────────────────────────────────
    steam = SteamSession(config)
    try:
        steam.login()
    except SteamLoginError as exc:
        logger.critical("Cannot start: %s", exc)
        sys.exit(1)

    # ── Components ────────────────────────────────────────────────────────────
    notifier = TelegramNotifier(config.telegram_bot_token, config.telegram_chat_id, db)
    aggregator = PriceAggregator(db, config)
    engine = DecisionEngine(config, aggregator)
    trade_manager = TradeManager(steam, engine, aggregator, notifier, db, config)
    tradeup_planner = TradeUpPlanner(aggregator, db, notifier, config)

    # ── Warm caches ───────────────────────────────────────────────────────────
    logger.info("Warming price caches...")
    await asyncio.get_event_loop().run_in_executor(None, aggregator.warm_cache)
    await asyncio.get_event_loop().run_in_executor(None, aggregator.refresh_buff)

    # ── Schedule recurring tasks ──────────────────────────────────────────────
    schedule.every(config.scan_interval_seconds).seconds.do(
        _schedule_sync(trade_manager.scan_and_buy)
    )
    schedule.every(config.trade_check_interval_seconds).seconds.do(
        _schedule_sync(trade_manager.process_incoming_offers)
    )
    schedule.every(20).minutes.do(
        _schedule_sync(steam.refresh_session)
    )
    schedule.every(config.tradeup_scan_interval_seconds).seconds.do(
        _schedule_sync(tradeup_planner.discover_profitable_contracts)
    )
    schedule.every(6).hours.do(
        _schedule_sync(aggregator.clear_stale_cache)
    )
    schedule.every(6).hours.do(
        _schedule_sync(aggregator.refresh_buff)
    )

    logger.info("All tasks scheduled.")

    # ── Telegram application ──────────────────────────────────────────────────
    tg_app = notifier.build_application(trade_manager, tradeup_planner)

    await notifier.notify_status("CS2 Trader Bot started successfully. Type /status for info.")

    # Run schedule loop and Telegram polling concurrently
    loop = asyncio.get_event_loop()
    await asyncio.gather(
        _run_schedule(loop),
        tg_app.run_polling(close_loop=False),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.getLogger("cs2trader").info("Bot stopped by user.")
