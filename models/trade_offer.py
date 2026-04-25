from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from models.skin import Skin


class OfferDirection(str, Enum):
    OUTGOING = "outgoing"
    INCOMING = "incoming"


class OfferStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    COUNTERED = "countered"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


@dataclass
class TradeOffer:
    offer_id: str
    partner_steam_id: str
    direction: OfferDirection
    status: OfferStatus
    our_items: list[Skin] = field(default_factory=list)
    their_items: list[Skin] = field(default_factory=list)
    our_value_usd: float = 0.0
    their_value_usd: float = 0.0
    message: str = ""
    created_at: datetime = field(default_factory=datetime.utcnow)
    resolved_at: datetime | None = None
    claude_used: bool = False
    claude_reasoning: str = ""

    @property
    def profit_usd(self) -> float:
        return self.their_value_usd - self.our_value_usd

    @property
    def profit_ratio(self) -> float:
        if self.our_value_usd <= 0:
            return 0.0
        return self.profit_usd / self.our_value_usd

    def to_dict(self) -> dict:
        return {
            "offer_id": self.offer_id,
            "partner_steam_id": self.partner_steam_id,
            "direction": self.direction.value,
            "status": self.status.value,
            "our_items": json.dumps([s.market_hash_name for s in self.our_items]),
            "their_items": json.dumps([s.market_hash_name for s in self.their_items]),
            "our_value_usd": self.our_value_usd,
            "their_value_usd": self.their_value_usd,
            "profit_usd": self.profit_usd,
            "message": self.message,
            "created_at": self.created_at.isoformat(),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "claude_used": int(self.claude_used),
            "claude_reasoning": self.claude_reasoning,
        }
