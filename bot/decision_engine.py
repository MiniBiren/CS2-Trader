from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import anthropic

from bot.price_aggregator import PriceAggregator, PriceEstimate
from config import Config
from models.trade_offer import TradeOffer

logger = logging.getLogger("cs2trader.engine")

# ── Tool definition forced for structured output ──────────────────────────────

_DECIDE_TOOL = {
    "name": "make_trade_decision",
    "description": "Make a final trading decision with confidence score and reasoning.",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["buy", "skip", "accept", "decline", "counter"],
                "description": "The action to take",
            },
            "confidence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "description": "Confidence in the decision (0=very unsure, 1=certain)",
            },
            "reasoning": {
                "type": "string",
                "maxLength": 500,
                "description": "Brief reasoning for the decision",
            },
            "counter_message": {
                "type": "string",
                "maxLength": 300,
                "description": "Counter-offer message to send (only when action=counter)",
            },
        },
        "required": ["action", "confidence", "reasoning"],
    },
}


# ── Result dataclasses ────────────────────────────────────────────────────────


@dataclass
class BuyDecision:
    action: str  # 'buy' | 'skip'
    profit_ratio: float
    reasoning: str
    claude_used: bool = False
    listing_id: str = ""
    source: str = ""


@dataclass
class OfferDecision:
    action: str  # 'accept' | 'decline' | 'counter'
    profit_usd: float
    reasoning: str
    counter_message: str = ""
    claude_used: bool = False


@dataclass
class ClaudeDecision:
    action: str
    confidence: float
    reasoning: str
    counter_message: str = ""


# ── Engine ────────────────────────────────────────────────────────────────────


class DecisionEngine:
    def __init__(self, config: Config, aggregator: PriceAggregator) -> None:
        self._config = config
        self._aggregator = aggregator
        self._claude = anthropic.Anthropic(api_key=config.anthropic_api_key)
        self._hourly_claude_calls: list[datetime] = []

    # ── Claude budget ─────────────────────────────────────────────────────────

    def _can_call_claude(self) -> bool:
        cutoff = datetime.utcnow() - timedelta(hours=1)
        self._hourly_claude_calls = [t for t in self._hourly_claude_calls if t > cutoff]
        return len(self._hourly_claude_calls) < self._config.max_claude_calls_per_hour

    def _record_claude_call(self) -> None:
        self._hourly_claude_calls.append(datetime.utcnow())

    # ── Buy decision ──────────────────────────────────────────────────────────

    def evaluate_buy_opportunity(
        self,
        market_hash_name: str,
        listing_price_usd: float,
        source: str,
        listing_id: str = "",
    ) -> BuyDecision:
        if listing_price_usd > self._config.max_buy_price_usd:
            return BuyDecision(
                action="skip",
                profit_ratio=0.0,
                reasoning=f"Price ${listing_price_usd:.2f} exceeds hard cap ${self._config.max_buy_price_usd:.2f}",
                source=source,
                listing_id=listing_id,
            )

        estimate = self._aggregator.get_fair_value(market_hash_name)
        if estimate is None or estimate.value_usd <= 0:
            return BuyDecision(
                action="skip",
                profit_ratio=0.0,
                reasoning="No price data available",
                source=source,
                listing_id=listing_id,
            )

        if estimate.confidence < 0.4:
            return BuyDecision(
                action="skip",
                profit_ratio=0.0,
                reasoning=f"Insufficient price confidence ({estimate.confidence:.2f})",
                source=source,
                listing_id=listing_id,
            )

        profit_ratio = (estimate.value_usd / listing_price_usd) - 1.0

        # Clear buy: profit >= threshold
        if profit_ratio >= (1.0 / self._config.min_profit_ratio) - 1.0:
            return BuyDecision(
                action="buy",
                profit_ratio=profit_ratio,
                reasoning=f"Profit {profit_ratio:.1%} >= target. Fair value ${estimate.value_usd:.2f}, listing ${listing_price_usd:.2f}",
                source=source,
                listing_id=listing_id,
            )

        # Borderline: 8–10% profit → consult Claude
        if profit_ratio >= 0.08:
            return self._claude_buy_decision(
                market_hash_name, listing_price_usd, estimate, profit_ratio, source, listing_id
            )

        return BuyDecision(
            action="skip",
            profit_ratio=profit_ratio,
            reasoning=f"Profit {profit_ratio:.1%} below 8% minimum",
            source=source,
            listing_id=listing_id,
        )

    def _claude_buy_decision(
        self,
        market_hash_name: str,
        listing_price: float,
        estimate: PriceEstimate,
        profit_ratio: float,
        source: str,
        listing_id: str,
    ) -> BuyDecision:
        if not self._can_call_claude():
            logger.warning("Claude hourly budget exhausted, skipping borderline buy")
            return BuyDecision(
                action="skip",
                profit_ratio=profit_ratio,
                reasoning="Claude budget exhausted; skipping borderline case",
                source=source,
                listing_id=listing_id,
            )

        context = (
            f"Skin: {market_hash_name}\n"
            f"Listing price: ${listing_price:.2f} (source: {source})\n"
            f"Fair value estimate: ${estimate.value_usd:.2f} "
            f"(confidence {estimate.confidence:.2f}, sources: {', '.join(estimate.sources_used)})\n"
            f"Calculated profit margin: {profit_ratio:.1%}\n"
            f"Min profit target: {(1.0/self._config.min_profit_ratio)-1.0:.1%}\n"
            f"Max buy cap: ${self._config.max_buy_price_usd:.2f}\n"
        )
        decision = self._call_claude(context, allowed_actions=["buy", "skip"])
        self._record_claude_call()

        action = decision.action if decision.confidence >= 0.7 else "skip"
        return BuyDecision(
            action=action,
            profit_ratio=profit_ratio,
            reasoning=decision.reasoning,
            claude_used=True,
            source=source,
            listing_id=listing_id,
        )

    # ── Incoming offer decision ───────────────────────────────────────────────

    def evaluate_incoming_offer(self, offer: TradeOffer) -> OfferDecision:
        profit_usd = offer.their_value_usd - offer.our_value_usd

        if offer.our_value_usd <= 0 and offer.their_value_usd <= 0:
            return self._claude_offer_decision(offer, 0.0, "Both sides have unknown value")

        profit_ratio = offer.profit_ratio

        # Clear accept
        if profit_ratio >= (1.0 / self._config.min_profit_ratio) - 1.0:
            return OfferDecision(
                action="accept",
                profit_usd=profit_usd,
                reasoning=f"Profitable: +${profit_usd:.2f} ({profit_ratio:.1%})",
            )

        # Clear decline: losing more than 5%
        if profit_ratio < -0.05:
            return OfferDecision(
                action="decline",
                profit_usd=profit_usd,
                reasoning=f"Unfavorable: {profit_ratio:.1%} loss",
            )

        # Borderline or offer has a message (potential negotiation)
        reason = (
            "Borderline profit margin"
            if not offer.message
            else f"Offer has message: '{offer.message[:80]}'"
        )
        return self._claude_offer_decision(offer, profit_usd, reason)

    def _claude_offer_decision(
        self, offer: TradeOffer, profit_usd: float, reason: str
    ) -> OfferDecision:
        if not self._can_call_claude():
            logger.warning("Claude budget exhausted; declining borderline offer")
            return OfferDecision(
                action="decline",
                profit_usd=profit_usd,
                reasoning="Claude budget exhausted; declining borderline offer",
            )

        our_items = ", ".join(s.market_hash_name for s in offer.our_items) or "nothing"
        their_items = ", ".join(s.market_hash_name for s in offer.their_items) or "nothing"

        context = (
            f"Incoming trade offer from Steam ID {offer.partner_steam_id}\n"
            f"They want from us: {our_items} (our value: ${offer.our_value_usd:.2f})\n"
            f"They offer in return: {their_items} (their value: ${offer.their_value_usd:.2f})\n"
            f"Net profit if accepted: ${profit_usd:.2f} ({offer.profit_ratio:.1%})\n"
            f"Trade message: '{offer.message}'\n"
            f"Reason for Claude review: {reason}\n"
            f"Min profit target: {(1.0/self._config.min_profit_ratio)-1.0:.1%}\n"
        )
        decision = self._call_claude(context, allowed_actions=["accept", "decline", "counter"])
        self._record_claude_call()

        action = decision.action if decision.confidence >= 0.7 else "decline"
        return OfferDecision(
            action=action,
            profit_usd=profit_usd,
            reasoning=decision.reasoning,
            counter_message=decision.counter_message,
            claude_used=True,
        )

    # ── Negotiation message drafting ──────────────────────────────────────────

    def draft_negotiation_message(self, offer: TradeOffer, target_price_usd: float) -> str:
        if not self._can_call_claude():
            return f"Hi! Could you do ${target_price_usd:.2f}? That would make a fair deal."

        their_items = ", ".join(s.market_hash_name for s in offer.their_items) or "items"
        context = (
            f"Draft a short, polite trade negotiation message (max 200 characters).\n"
            f"We are a CS2 trading bot. The partner offered: {their_items}.\n"
            f"We want to counter-offer at a value of ${target_price_usd:.2f}.\n"
            f"Be friendly and professional. No emojis.\n"
        )

        try:
            response = self._claude.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=100,
                messages=[{"role": "user", "content": context}],
            )
            self._record_claude_call()
            text = response.content[0].text.strip()
            return text[:200]
        except Exception as exc:
            logger.error("Claude negotiation draft failed: %s", exc)
            return f"Hi! Would you consider ${target_price_usd:.2f} for a fair trade?"

    # ── Core Claude call ──────────────────────────────────────────────────────

    def _call_claude(self, context: str, allowed_actions: list[str]) -> ClaudeDecision:
        system = (
            "You are an autonomous CS2 skin trading bot. "
            "You make precise, profit-oriented decisions. "
            "Use the make_trade_decision tool to return your decision. "
            "Be conservative — only approve when genuinely profitable."
        )
        try:
            response = self._claude.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=512,
                system=system,
                tools=[_DECIDE_TOOL],  # type: ignore[list-item]
                tool_choice={"type": "tool", "name": "make_trade_decision"},
                messages=[{"role": "user", "content": context}],
            )
            for block in response.content:
                if block.type == "tool_use" and block.name == "make_trade_decision":
                    inp = block.input
                    action = inp.get("action", "skip")
                    if action not in allowed_actions:
                        action = allowed_actions[-1]
                    return ClaudeDecision(
                        action=action,
                        confidence=float(inp.get("confidence", 0.5)),
                        reasoning=inp.get("reasoning", ""),
                        counter_message=inp.get("counter_message", ""),
                    )
        except Exception as exc:
            logger.error("Claude API call failed: %s", exc)

        return ClaudeDecision(
            action=allowed_actions[-1],
            confidence=0.0,
            reasoning="Claude call failed; using safe default",
        )
