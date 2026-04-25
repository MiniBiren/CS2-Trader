from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from bot.decision_engine import DecisionEngine
from bot.market_scanner import SkinportScanner, SkinbaronScanner
from bot.price_aggregator import PriceAggregator
from bot.steam_client import SteamSession
from bot.telegram_notifier import TelegramNotifier
from config import Config
from models.skin import Skin
from models.trade_offer import OfferDirection, OfferStatus, TradeOffer
from utils.db import Database

logger = logging.getLogger("cs2trader.trade_manager")


class TradeManager:
    def __init__(
        self,
        steam: SteamSession,
        engine: DecisionEngine,
        aggregator: PriceAggregator,
        notifier: TelegramNotifier,
        db: Database,
        config: Config,
    ) -> None:
        self._steam = steam
        self._engine = engine
        self._aggregator = aggregator
        self._notifier = notifier
        self._db = db
        self._config = config

    # ── Market scanning and buying ────────────────────────────────────────────

    def scan_and_buy(self) -> None:
        if self._notifier.is_paused:
            logger.debug("Scan skipped: bot is paused")
            return

        logger.info("Starting market scan...")
        self._aggregator.warm_cache()

        sp_scanner = SkinportScanner(self._config.skinport_api_key)
        listings = sp_scanner.get_listings()

        bought = 0
        for listing in listings:
            decision = self._engine.evaluate_buy_opportunity(
                market_hash_name=listing.market_hash_name,
                listing_price_usd=listing.price_usd,
                source=listing.source,
                listing_id=listing.listing_id,
            )
            if decision.action == "buy":
                success = self._execute_market_purchase(listing, decision.reasoning)
                if success:
                    bought += 1

        logger.info("Scan complete. Purchased: %d items", bought)

    def _execute_market_purchase(self, listing, reasoning: str) -> bool:
        logger.info(
            "Buying %s at $%.2f from %s (reason: %s)",
            listing.market_hash_name, listing.price_usd, listing.source, reasoning
        )
        # Skinport / Skinbaron purchases go through their checkout APIs, not Steam trade offers.
        # The bot calls the market's own buy endpoint.
        if listing.source == "skinbaron" and listing.listing_id:
            from bot.market_scanner import SkinbaronScanner
            sb = SkinbaronScanner(self._config.skinbaron_api_key)
            success = sb.buy_item(listing.listing_id, listing.price_usd)
            if success:
                asyncio.create_task(
                    self._notifier.send_message(
                        f"🛒 *Purchased* {listing.market_hash_name} at `${listing.price_usd:.2f}` from Skinbaron"
                    )
                )
            return success

        if listing.source == "skinport":
            # Skinport purchases require checkout flow via their website API
            # POST https://skinport.com/api/checkout — requires browser session
            # For now, alert the user to buy manually
            logger.info(
                "Skinport buy alert: %s at $%.2f (listing_id: %s)",
                listing.market_hash_name, listing.price_usd, listing.listing_id
            )
            asyncio.create_task(
                self._notifier.send_message(
                    f"💡 *Buy Opportunity on Skinport*\n"
                    f"Item: {listing.market_hash_name}\n"
                    f"Price: `${listing.price_usd:.2f}`\n"
                    f"Reason: {reasoning[:200]}"
                )
            )
            return False

        return False

    # ── Incoming trade offer processing ──────────────────────────────────────

    def process_incoming_offers(self) -> None:
        if self._notifier.is_paused:
            logger.debug("Offer check skipped: bot is paused")
            return

        logger.debug("Checking incoming trade offers...")
        try:
            raw = self._steam.get_trade_offers(active_only=True)
        except Exception as exc:
            logger.error("Failed to fetch trade offers: %s", exc)
            return

        seen_ids = self._db.get_seen_offer_ids()
        incoming = raw.get("trade_offers_received", [])

        for raw_offer in incoming:
            offer_id = str(raw_offer.get("tradeofferid", ""))
            if not offer_id or offer_id in seen_ids:
                continue
            self._handle_incoming_offer(raw_offer)

        # Update status of known outgoing offers
        self._sync_outgoing_offers(raw.get("trade_offers_sent", []))

    def _handle_incoming_offer(self, raw: dict[str, Any]) -> None:
        offer = self._build_trade_offer(raw, OfferDirection.INCOMING)
        self._db.insert_trade(offer)

        asyncio.create_task(self._notifier.notify_new_offer(offer))

        decision = self._engine.evaluate_incoming_offer(offer)
        logger.info(
            "Offer %s decision: %s (profit $%.2f, claude=%s)",
            offer.offer_id, decision.action, decision.profit_usd, decision.claude_used
        )

        if decision.action == "accept":
            success = self._steam.accept_trade_offer(offer.offer_id)
            status = OfferStatus.ACCEPTED if success else OfferStatus.PENDING
            offer.status = status
            offer.resolved_at = datetime.utcnow() if success else None
            self._db.update_trade_status(
                offer.offer_id,
                status,
                resolved_at=offer.resolved_at,
                profit_usd=decision.profit_usd,
                claude_used=decision.claude_used,
                claude_reasoning=decision.reasoning,
            )
            if success:
                offer.claude_used = decision.claude_used
                offer.claude_reasoning = decision.reasoning
                asyncio.create_task(self._notifier.notify_offer_accepted(offer))

        elif decision.action == "counter":
            counter_msg = decision.counter_message or self._engine.draft_negotiation_message(
                offer, offer.their_value_usd * 0.95
            )
            # Decline the original and send a new counter offer
            self._steam.decline_trade_offer(offer.offer_id)
            # Send back a counter message via Steam chat (trade message only, no counter offer API in steampy)
            # We send a fresh offer with swapped items instead
            logger.info("Counter-offer for %s: %s", offer.offer_id, counter_msg[:80])
            self._db.update_trade_status(
                offer.offer_id, OfferStatus.COUNTERED,
                resolved_at=datetime.utcnow(),
                claude_used=decision.claude_used,
                claude_reasoning=decision.reasoning,
            )

        else:  # decline
            success = self._steam.decline_trade_offer(offer.offer_id)
            offer.status = OfferStatus.DECLINED
            offer.resolved_at = datetime.utcnow()
            self._db.update_trade_status(
                offer.offer_id,
                OfferStatus.DECLINED,
                resolved_at=offer.resolved_at,
                claude_used=decision.claude_used,
                claude_reasoning=decision.reasoning,
            )
            asyncio.create_task(
                self._notifier.notify_offer_declined(offer, decision.reasoning)
            )

    def _sync_outgoing_offers(self, sent_offers: list[dict]) -> None:
        seen_ids = self._db.get_seen_offer_ids()
        status_map = {1: OfferStatus.PENDING, 2: OfferStatus.ACCEPTED, 3: OfferStatus.DECLINED, 5: OfferStatus.EXPIRED, 6: OfferStatus.CANCELLED}
        for raw in sent_offers:
            offer_id = str(raw.get("tradeofferid", ""))
            if not offer_id or offer_id not in seen_ids:
                continue
            raw_status = raw.get("trade_offer_state", 1)
            status = status_map.get(raw_status, OfferStatus.PENDING)
            if status != OfferStatus.PENDING:
                self._db.update_trade_status(offer_id, status, resolved_at=datetime.utcnow())
                logger.info("Outgoing offer %s updated to %s", offer_id, status.value)

    def _build_trade_offer(self, raw: dict, direction: OfferDirection) -> TradeOffer:
        offer_id = str(raw.get("tradeofferid", ""))
        partner = str(raw.get("accountid_other", ""))

        our_assets = raw.get("items_to_give", [])
        their_assets = raw.get("items_to_receive", [])

        our_skins = [Skin(market_hash_name=a.get("market_hash_name", a.get("name", "Unknown")), asset_id=str(a.get("assetid", ""))) for a in our_assets]
        their_skins = [Skin(market_hash_name=a.get("market_hash_name", a.get("name", "Unknown")), asset_id=str(a.get("assetid", ""))) for a in their_assets]

        our_value = sum(
            (self._aggregator.get_fair_value(s.market_hash_name) or type("E", (), {"value_usd": 0})()).value_usd
            for s in our_skins
        )
        their_value = sum(
            (self._aggregator.get_fair_value(s.market_hash_name) or type("E", (), {"value_usd": 0})()).value_usd
            for s in their_skins
        )

        return TradeOffer(
            offer_id=offer_id,
            partner_steam_id=partner,
            direction=direction,
            status=OfferStatus.PENDING,
            our_items=our_skins,
            their_items=their_skins,
            our_value_usd=our_value,
            their_value_usd=their_value,
            message=raw.get("message", ""),
            created_at=datetime.utcnow(),
        )

    def send_trade_offer_to(
        self,
        partner_steam_id: str,
        my_asset_ids: list[str],
        their_asset_ids: list[str],
        message: str = "",
        partner_trade_url: str = "",
    ) -> str | None:
        try:
            offer_id = self._steam.send_trade_offer(
                partner_steam_id=partner_steam_id,
                my_asset_ids=my_asset_ids,
                their_asset_ids=their_asset_ids,
                message=message,
                partner_trade_url=partner_trade_url,
            )
            return offer_id
        except Exception as exc:
            logger.error("Failed to send trade offer to %s: %s", partner_steam_id, exc)
            return None
