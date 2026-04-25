from __future__ import annotations

import base64
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from config import Config

logger = logging.getLogger("cs2trader.market")


def _b64_auth(api_key: str) -> str:
    return "Basic " + base64.b64encode(f"{api_key}:".encode()).decode()


class MarketListing:
    __slots__ = ("market_hash_name", "price_usd", "quantity", "source", "listing_id", "float_value", "fetched_at")

    def __init__(
        self,
        market_hash_name: str,
        price_usd: float,
        source: str,
        quantity: int = 1,
        listing_id: str = "",
        float_value: float | None = None,
    ) -> None:
        self.market_hash_name = market_hash_name
        self.price_usd = price_usd
        self.source = source
        self.quantity = quantity
        self.listing_id = listing_id
        self.float_value = float_value
        self.fetched_at = datetime.utcnow()

    def __repr__(self) -> str:
        return f"<{self.source} {self.market_hash_name} ${self.price_usd:.2f}>"


class SkinportScanner:
    BASE_URL = "https://api.skinport.com/v1"
    _cache: list[MarketListing] = []
    _cache_ts: datetime | None = None

    def __init__(self, api_key: str, currency: str = "USD") -> None:
        self._api_key = api_key
        self._currency = currency
        self._enabled = bool(api_key)

    def get_listings(self, tradable_only: bool = False) -> list[MarketListing]:
        if not self._enabled:
            logger.debug("Skinport: no API key configured, skipping")
            return []

        now = datetime.utcnow()
        if self._cache_ts and (now - self._cache_ts) < timedelta(seconds=55):
            return self._cache

        try:
            with httpx.Client(timeout=30) as client:
                resp = client.get(
                    f"{self.BASE_URL}/items",
                    headers={"Authorization": _b64_auth(self._api_key)},
                    params={"currency": self._currency, "tradable": int(tradable_only)},
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.error("Skinport fetch failed: %s", exc)
            return self._cache

        listings: list[MarketListing] = []
        for item in data:
            price = item.get("min_price") or item.get("suggested_price")
            if price is None:
                continue
            listings.append(
                MarketListing(
                    market_hash_name=item["market_hash_name"],
                    price_usd=float(price),
                    source="skinport",
                    quantity=item.get("quantity", 1),
                )
            )

        self._cache = listings
        self._cache_ts = now
        logger.info("Skinport: fetched %d listings", len(listings))
        return listings

    def get_item_listings(self, market_hash_name: str) -> list[MarketListing]:
        if not self._enabled:
            return []
        try:
            with httpx.Client(timeout=30) as client:
                resp = client.get(
                    f"{self.BASE_URL}/items/sales",
                    headers={"Authorization": _b64_auth(self._api_key)},
                    params={"market_hash_name": market_hash_name, "currency": self._currency},
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.error("Skinport item fetch failed: %s", exc)
            return []

        results = []
        for sale in data.get("sales", []):
            results.append(
                MarketListing(
                    market_hash_name=market_hash_name,
                    price_usd=float(sale["price"]),
                    source="skinport",
                    float_value=sale.get("floatValue"),
                )
            )
        return results


class SkinbaronScanner:
    BASE_URL = "https://api.skinbaron.de"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key
        self._enabled = bool(api_key)
        self._last_call = 0.0

    def _post(self, endpoint: str, body: dict) -> dict | None:
        elapsed = time.time() - self._last_call
        if elapsed < 6.5:
            time.sleep(6.5 - elapsed)
        self._last_call = time.time()

        try:
            with httpx.Client(timeout=30) as client:
                resp = client.post(
                    f"{self.BASE_URL}/{endpoint}",
                    json=body,
                    headers={"X-Api-Key": self._api_key, "Content-Type": "application/json"},
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            logger.error("Skinbaron %s failed: %s", endpoint, exc)
            return None

    def search_items(
        self,
        search: str = "",
        min_price: float = 0.0,
        max_price: float = 9999.0,
        limit: int = 100,
    ) -> list[MarketListing]:
        if not self._enabled:
            logger.debug("Skinbaron: no API key configured, skipping")
            return []

        data = self._post(
            "getSales",
            {
                "apikey": self._api_key,
                "search": search,
                "min": min_price,
                "max": max_price,
                "listLimit": limit,
            },
        )
        if not data:
            return []

        results = []
        for item in data.get("sales", []):
            name = item.get("market_name", "")
            price = item.get("price")
            if not name or price is None:
                continue
            results.append(
                MarketListing(
                    market_hash_name=name,
                    price_usd=float(price),
                    source="skinbaron",
                    listing_id=str(item.get("saleId", "")),
                )
            )
        logger.info("Skinbaron: fetched %d listings for '%s'", len(results), search)
        return results

    def buy_item(self, sale_id: str, price: float) -> bool:
        data = self._post("buyItem", {"apikey": self._api_key, "saleId": sale_id, "price": price})
        if data and data.get("success"):
            logger.info("Skinbaron: purchased item %s at $%.2f", sale_id, price)
            return True
        logger.warning("Skinbaron: purchase failed for %s", sale_id)
        return False


class BuffScanner:
    """
    Buff163 has no public API. Prices come from community JSON snapshots.
    Fallback: authenticated session scraping (fragile, use sparingly).
    """

    def __init__(
        self,
        session_cookie: str = "",
        price_data_url: str = "",
        price_data_path: str = "data/buff_prices.json",
    ) -> None:
        self._session_cookie = session_cookie
        self._price_data_url = price_data_url
        self._price_data_path = Path(price_data_path)
        self._prices: dict[str, float] = {}
        self._loaded_at: datetime | None = None
        self._load_local()

    def _load_local(self) -> None:
        if not self._price_data_path.exists():
            return
        try:
            age = datetime.utcnow() - datetime.utcfromtimestamp(self._price_data_path.stat().st_mtime)
            if age > timedelta(hours=7):
                logger.debug("Buff price data is stale (%.1f hours old)", age.total_seconds() / 3600)
            data = json.loads(self._price_data_path.read_text(encoding="utf-8"))
            self._prices = {k: float(v) for k, v in data.items() if isinstance(v, (int, float, str))}
            self._loaded_at = datetime.utcnow()
            logger.info("Buff: loaded %d prices from local snapshot", len(self._prices))
        except Exception as exc:
            logger.warning("Buff: could not load price data: %s", exc)

    def refresh_price_data(self) -> bool:
        if not self._price_data_url:
            logger.debug("Buff: no price data URL configured")
            return False
        try:
            with httpx.Client(timeout=60) as client:
                resp = client.get(self._price_data_url)
                resp.raise_for_status()
                data = resp.json()
            self._price_data_path.parent.mkdir(parents=True, exist_ok=True)
            self._price_data_path.write_text(json.dumps(data), encoding="utf-8")
            self._prices = {k: float(v) for k, v in data.items() if isinstance(v, (int, float, str))}
            self._loaded_at = datetime.utcnow()
            logger.info("Buff: refreshed %d prices from %s", len(self._prices), self._price_data_url)
            return True
        except Exception as exc:
            logger.error("Buff: price data refresh failed: %s", exc)
            return False

    def get_price(self, market_hash_name: str) -> float | None:
        if not self._prices and self._price_data_path.exists():
            self._load_local()
        if self._loaded_at and (datetime.utcnow() - self._loaded_at) > timedelta(hours=7):
            self.refresh_price_data()
        return self._prices.get(market_hash_name)

    def get_listing(self, market_hash_name: str) -> MarketListing | None:
        price = self.get_price(market_hash_name)
        if price is None:
            return None
        return MarketListing(
            market_hash_name=market_hash_name,
            price_usd=price,
            source="buff",
        )
