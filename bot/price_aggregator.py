from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from bot.market_scanner import BuffScanner, SkinbaronScanner, SkinportScanner
from config import Config
from utils.db import Database

if TYPE_CHECKING:
    pass

logger = logging.getLogger("cs2trader.aggregator")


@dataclass
class PriceEstimate:
    value_usd: float
    confidence: float
    sources_used: list[str]
    fetched_at: datetime = field(default_factory=datetime.utcnow)

    def is_reliable(self) -> bool:
        return self.confidence >= 0.4


class PriceAggregator:
    # Source reliability weights (higher = more trusted)
    _WEIGHTS = {"skinport": 3, "skinbaron": 2, "buff": 2}

    def __init__(self, db: Database, config: Config) -> None:
        self._db = db
        self._config = config
        self._skinport = SkinportScanner(config.skinport_api_key)
        self._skinbaron = SkinbaronScanner(config.skinbaron_api_key)
        self._buff = BuffScanner(
            session_cookie=config.buff_session_cookie,
            price_data_url=config.buff_price_data_url,
        )
        # Warm the Skinport cache on init
        self._skinport_bulk: dict[str, float] = {}

    def warm_cache(self) -> None:
        listings = self._skinport.get_listings()
        for l in listings:
            self._skinport_bulk[l.market_hash_name] = l.price_usd
            self._db.upsert_price_cache(l.market_hash_name, "skinport", l.price_usd)
        logger.info("Aggregator: warmed cache with %d Skinport prices", len(listings))

    def refresh_buff(self) -> None:
        self._buff.refresh_price_data()

    def clear_stale_cache(self) -> None:
        removed = self._db.clear_stale_cache(max_age_seconds=21600)
        logger.debug("Aggregator: cleared %d stale cache entries", removed)

    def get_fair_value(
        self, market_hash_name: str, force_refresh: bool = False
    ) -> PriceEstimate | None:
        if not force_refresh:
            cached = self._db.get_price_cache(market_hash_name, max_age_seconds=300)
            if len(cached) >= 2:
                return self._aggregate_rows(market_hash_name, cached)

        prices: dict[str, float] = {}

        sp_price = self._skinport_bulk.get(market_hash_name)
        if sp_price:
            prices["skinport"] = sp_price
        else:
            sp_listings = self._skinport.get_item_listings(market_hash_name)
            if sp_listings:
                prices["skinport"] = statistics.median(l.price_usd for l in sp_listings)

        if self._config.skinbaron_api_key:
            sb_listings = self._skinbaron.search_items(search=market_hash_name, limit=20)
            if sb_listings:
                prices["skinbaron"] = statistics.median(l.price_usd for l in sb_listings)

        buff_price = self._buff.get_price(market_hash_name)
        if buff_price:
            prices["buff"] = buff_price

        if not prices:
            return None

        for source, price in prices.items():
            self._db.upsert_price_cache(market_hash_name, source, price)

        return self._compute_estimate(market_hash_name, prices)

    def _aggregate_rows(self, market_hash_name: str, rows: list[dict]) -> PriceEstimate:
        prices = {r["source"]: r["price_usd"] for r in rows}
        return self._compute_estimate(market_hash_name, prices)

    def _compute_estimate(self, market_hash_name: str, prices: dict[str, float]) -> PriceEstimate:
        if not prices:
            return PriceEstimate(value_usd=0.0, confidence=0.0, sources_used=[])

        weighted_sum = 0.0
        weight_total = 0.0
        for source, price in prices.items():
            w = self._WEIGHTS.get(source, 1)
            weighted_sum += price * w
            weight_total += w

        value = weighted_sum / weight_total
        n = len(prices)
        confidence = min(1.0, n / 3.0)

        return PriceEstimate(
            value_usd=round(value, 2),
            confidence=confidence,
            sources_used=list(prices.keys()),
        )

    def is_underpriced(
        self, listing_price: float, market_hash_name: str
    ) -> tuple[bool, float, PriceEstimate | None]:
        estimate = self.get_fair_value(market_hash_name)
        if estimate is None or estimate.value_usd <= 0:
            return False, 0.0, None

        profit_ratio = (estimate.value_usd / listing_price) - 1.0
        threshold = (1.0 / self._config.min_profit_ratio) - 1.0
        return profit_ratio >= threshold, profit_ratio, estimate

    def get_bulk_fair_values(self, names: list[str]) -> dict[str, PriceEstimate]:
        result: dict[str, PriceEstimate] = {}
        for name in names:
            est = self.get_fair_value(name)
            if est:
                result[name] = est
        return result
