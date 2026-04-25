from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from telegram import Bot, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from utils.db import Database

if TYPE_CHECKING:
    from bot.trade_manager import TradeManager
    from bot.tradeup_planner import TradeUpPlan
    from models.trade_offer import TradeOffer

logger = logging.getLogger("cs2trader.telegram")


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, db: Database) -> None:
        self._token = token
        self._chat_id = chat_id
        self._db = db
        self._bot = Bot(token=token)
        self._app: Application | None = None
        self._paused = False

    # ── Notification senders ──────────────────────────────────────────────────

    async def send_message(self, text: str) -> int | None:
        try:
            msg = await self._bot.send_message(
                chat_id=self._chat_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN,
            )
            return msg.message_id
        except Exception as exc:
            logger.error("Telegram send failed: %s", exc)
            return None

    async def notify_new_offer(self, offer: "TradeOffer") -> None:
        if self._db.has_notification_been_sent(offer.offer_id, "new_offer"):
            return

        our = ", ".join(s.market_hash_name for s in offer.our_items) or "nothing"
        their = ", ".join(s.market_hash_name for s in offer.their_items) or "nothing"
        direction = "INCOMING" if offer.direction.value == "incoming" else "OUTGOING"

        text = (
            f"🔔 *New {direction} Trade Offer*\n"
            f"Partner: `{offer.partner_steam_id}`\n"
            f"They give us: {_esc(their)}\n"
            f"We give them: {_esc(our)}\n"
            f"Our value: `${offer.our_value_usd:.2f}` | Their value: `${offer.their_value_usd:.2f}`\n"
            f"Est. profit: `{offer.profit_usd:+.2f}` ({offer.profit_ratio:+.1%})\n"
            f"Offer ID: `{offer.offer_id}`"
        )
        if offer.message:
            text += f"\nMessage: _{_esc(offer.message[:100])}_"

        msg_id = await self.send_message(text)
        self._db.record_notification(offer.offer_id, "new_offer", msg_id)

    async def notify_offer_accepted(self, offer: "TradeOffer") -> None:
        if self._db.has_notification_been_sent(offer.offer_id, "accepted"):
            return

        their = ", ".join(s.market_hash_name for s in offer.their_items) or "items"
        text = (
            f"✅ *Trade Accepted*\n"
            f"Items: {_esc(their)}\n"
            f"Profit: `${offer.profit_usd:+.2f}` ({offer.profit_ratio:+.1%})\n"
            f"Claude used: {'Yes' if offer.claude_used else 'No'}\n"
            f"Offer ID: `{offer.offer_id}`"
        )
        if offer.claude_used and offer.claude_reasoning:
            text += f"\nReasoning: _{_esc(offer.claude_reasoning[:150])}_"

        msg_id = await self.send_message(text)
        self._db.record_notification(offer.offer_id, "accepted", msg_id)

    async def notify_offer_declined(self, offer: "TradeOffer", reason: str) -> None:
        if self._db.has_notification_been_sent(offer.offer_id, "declined"):
            return

        their = ", ".join(s.market_hash_name for s in offer.their_items) or "items"
        text = (
            f"❌ *Trade Declined*\n"
            f"Items: {_esc(their)}\n"
            f"Reason: _{_esc(reason[:200])}_\n"
            f"Offer ID: `{offer.offer_id}`"
        )
        msg_id = await self.send_message(text)
        self._db.record_notification(offer.offer_id, "declined", msg_id)

    async def notify_tradeup_plan(self, plan: "TradeUpPlan") -> None:
        inputs = "\n".join(
            f"  • {skin.market_hash_name} @ ${price:.2f} ({src})"
            for skin, price, src in plan.input_skins[:5]
        )
        if len(plan.input_skins) > 5:
            inputs += f"\n  ... and {len(plan.input_skins) - 5} more"

        text = (
            f"🔄 *Trade-Up Opportunity*\n"
            f"Target: *{_esc(plan.target_skin.market_hash_name)}*\n"
            f"Input cost: `${plan.total_cost_usd:.2f}` (10 skins)\n"
            f"Expected value: `${plan.expected_value_usd:.2f}`\n"
            f"Expected profit: `${plan.expected_profit_usd:+.2f}` ({plan.expected_profit_usd / plan.total_cost_usd:.1%})\n"
            f"Target probability: `{plan.probability:.1%}`\n"
            f"Deadline estimate: {_esc(plan.deadline_estimate)}\n"
            f"Inputs:\n{inputs}\n"
            f"⚠️ Execute the trade-up manually in-game when inputs are ready."
        )
        msg_id = await self.send_message(text)
        plan_id_str = str(plan.plan_id) if plan.plan_id else "tradeup"
        self._db.record_notification(plan_id_str, "tradeup_ready", msg_id)

    async def notify_error(self, component: str, error: str) -> None:
        text = (
            f"⚠️ *Bot Error*\n"
            f"Component: `{component}`\n"
            f"Error: `{_esc(str(error)[:200])}`\n"
            f"Time: `{datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC`"
        )
        await self.send_message(text)

    async def notify_status(self, status_text: str) -> None:
        await self.send_message(f"ℹ️ {status_text}")

    # ── Telegram command listener ─────────────────────────────────────────────

    def build_application(
        self,
        trade_manager: "TradeManager | None" = None,
        tradeup_planner=None,
    ) -> Application:
        self._trade_manager = trade_manager
        self._tradeup_planner = tradeup_planner

        app = Application.builder().token(self._token).build()
        app.add_handler(CommandHandler("start", self._cmd_start))
        app.add_handler(CommandHandler("status", self._cmd_status))
        app.add_handler(CommandHandler("history", self._cmd_history))
        app.add_handler(CommandHandler("tradeup", self._cmd_tradeup))
        app.add_handler(CommandHandler("pause", self._cmd_pause))
        app.add_handler(CommandHandler("resume", self._cmd_resume))
        app.add_handler(CommandHandler("budget", self._cmd_budget))
        self._app = app
        return app

    async def _cmd_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(  # type: ignore[union-attr]
            "CS2 Trader Bot is running.\n\n"
            "Commands:\n"
            "/status — Health & 24h profit\n"
            "/history [N] — Last N trades\n"
            "/tradeup <skin name> — Plan a trade-up\n"
            "/pause — Pause scanning\n"
            "/resume — Resume scanning\n"
            "/budget — Current budget info"
        )

    async def _cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        from datetime import timedelta
        since = datetime.utcnow() - timedelta(hours=24)
        summary = self._db.get_profit_summary(since)
        text = (
            f"*Bot Status*\n"
            f"Scanning: {'⏸ Paused' if self._paused else '▶️ Running'}\n"
            f"Last 24h:\n"
            f"  Trades: {summary['total_trades']}\n"
            f"  Accepted: {summary['accepted']}\n"
            f"  Declined: {summary['declined']}\n"
            f"  Profit: `${summary['total_profit_usd']:.2f}`"
        )
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)  # type: ignore[union-attr]

    async def _cmd_history(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        n = 10
        if ctx.args:
            try:
                n = int(ctx.args[0])
            except ValueError:
                pass
        trades = self._db.get_trade_history(limit=min(n, 20))
        if not trades:
            await update.message.reply_text("No trades yet.")  # type: ignore[union-attr]
            return
        lines = []
        for t in trades:
            status_icon = {"accepted": "✅", "declined": "❌", "pending": "⏳"}.get(t["status"], "❓")
            lines.append(f"{status_icon} `{t['offer_id'][:8]}` {t['direction']} — ${t.get('profit_usd') or 0:.2f}")
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)  # type: ignore[union-attr]

    async def _cmd_tradeup(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not ctx.args:
            await update.message.reply_text("Usage: /tradeup <skin name>\nExample: /tradeup AK-47 | Fire Serpent (Factory New)")  # type: ignore[union-attr]
            return
        skin_name = " ".join(ctx.args)
        await update.message.reply_text(f"Planning trade-up for: {skin_name}...")  # type: ignore[union-attr]
        if self._tradeup_planner:
            import asyncio
            loop = asyncio.get_event_loop()
            plan = await loop.run_in_executor(None, self._tradeup_planner.plan_for_target, skin_name)
            if plan:
                await self.notify_tradeup_plan(plan)
            else:
                await update.message.reply_text(f"No profitable trade-up found for: {skin_name}")  # type: ignore[union-attr]
        else:
            await update.message.reply_text("Trade-up planner not available.")  # type: ignore[union-attr]

    async def _cmd_pause(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        self._paused = True
        await update.message.reply_text("⏸ Bot scanning paused.")  # type: ignore[union-attr]

    async def _cmd_resume(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        self._paused = False
        await update.message.reply_text("▶️ Bot scanning resumed.")  # type: ignore[union-attr]

    async def _cmd_budget(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(  # type: ignore[union-attr]
            f"Max buy per item: `${self._config.max_buy_price_usd:.2f}`",
            parse_mode=ParseMode.MARKDOWN,
        )

    @property
    def is_paused(self) -> bool:
        return self._paused


def _esc(text: str) -> str:
    """Escape Markdown special chars for Telegram."""
    for ch in r"_*[]()~`>#+-=|{}.!":
        text = text.replace(ch, f"\\{ch}")
    return text
