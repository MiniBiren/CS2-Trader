from __future__ import annotations

import logging
import time
from typing import Any

from steampy.client import SteamClient
from steampy.models import GameOptions
from steampy.utils import get_key_value_from_url

from config import Config
from models.skin import Skin, Condition, Rarity

logger = logging.getLogger("cs2trader.steam")

GAME = GameOptions.CS


class SteamLoginError(Exception):
    pass


class SteamSession:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._client: SteamClient | None = None

    def login(self) -> None:
        logger.info("Logging into Steam as %s", self._config.steam_username)
        try:
            self._client = SteamClient(self._config.steam_api_key)
            self._client.login(
                self._config.steam_username,
                self._config.steam_password,
                self._config.steam_shared_secret,
            )
            logger.info("Steam login successful")
        except Exception as exc:
            raise SteamLoginError(f"Steam login failed: {exc}") from exc

    def refresh_session(self) -> None:
        if self._client is None:
            self.login()
            return
        try:
            self._client.login(
                self._config.steam_username,
                self._config.steam_password,
                self._config.steam_shared_secret,
            )
            logger.debug("Steam session refreshed")
        except Exception as exc:
            logger.warning("Session refresh failed, attempting re-login: %s", exc)
            self._client = None
            self._login_with_backoff()

    def _login_with_backoff(self) -> None:
        delays = [2, 4, 8, 16, 32]
        for attempt, delay in enumerate(delays, 1):
            try:
                self.login()
                return
            except SteamLoginError as exc:
                if attempt == len(delays):
                    raise
                logger.warning("Re-login attempt %d failed: %s. Retrying in %ds", attempt, exc, delay)
                time.sleep(delay)

    @property
    def client(self) -> SteamClient:
        if self._client is None or not self._client.is_session_alive():
            self._login_with_backoff()
        return self._client  # type: ignore[return-value]

    def get_my_steam_id(self) -> str:
        return self.client.get_steam_id()

    def get_my_inventory(self, app_id: int = 730) -> list[Skin]:
        raw = self.client.get_my_inventory(GAME)
        skins: list[Skin] = []
        for asset_id, item in raw.items():
            name = item.get("market_hash_name", "")
            if not name:
                continue
            skins.append(
                Skin(
                    market_hash_name=name,
                    asset_id=asset_id,
                )
            )
        return skins

    def get_trade_offers(self, active_only: bool = True) -> dict[str, Any]:
        merge = not active_only
        return self.client.get_trade_offers(merge=merge)

    def send_trade_offer(
        self,
        partner_steam_id: str,
        my_asset_ids: list[str],
        their_asset_ids: list[str],
        message: str = "",
        partner_trade_url: str = "",
    ) -> str:
        my_items = [{"appid": 730, "contextid": "2", "amount": 1, "assetid": aid} for aid in my_asset_ids]
        their_items = [{"appid": 730, "contextid": "2", "amount": 1, "assetid": aid} for aid in their_asset_ids]

        if partner_trade_url:
            token = get_key_value_from_url(partner_trade_url, "token", "")
        else:
            token = ""

        offer = self.client.make_offer(
            items_from_me=my_items,
            items_from_them=their_items,
            partner_steam_id=partner_steam_id,
            message=message,
            token=token,
        )
        offer_id = offer.get("tradeofferid", "")
        logger.info("Sent trade offer %s to %s", offer_id, partner_steam_id)
        return offer_id

    def accept_trade_offer(self, offer_id: str) -> bool:
        try:
            self.client.accept_trade_offer(offer_id)
            self.confirm_pending_trades()
            logger.info("Accepted trade offer %s", offer_id)
            return True
        except Exception as exc:
            logger.error("Failed to accept offer %s: %s", offer_id, exc)
            return False

    def decline_trade_offer(self, offer_id: str) -> bool:
        try:
            self.client.decline_trade_offer(offer_id)
            logger.info("Declined trade offer %s", offer_id)
            return True
        except Exception as exc:
            logger.error("Failed to decline offer %s: %s", offer_id, exc)
            return False

    def cancel_trade_offer(self, offer_id: str) -> bool:
        try:
            self.client.cancel_trade_offer(offer_id)
            logger.info("Cancelled trade offer %s", offer_id)
            return True
        except Exception as exc:
            logger.error("Failed to cancel offer %s: %s", offer_id, exc)
            return False

    def confirm_pending_trades(self) -> None:
        try:
            self.client.confirm_all_trades(self._config.steam_identity_secret)
            logger.debug("Confirmed all pending trades")
        except Exception as exc:
            logger.warning("Trade confirmation failed: %s", exc)

    def get_partner_trade_url(self, partner_steam_id: str) -> str | None:
        try:
            resp = self.client._session.get(
                f"https://steamcommunity.com/profiles/{partner_steam_id}/tradeoffers/privacy",
                timeout=10,
            )
            import re
            match = re.search(r"https://steamcommunity\.com/tradeoffer/new/\?partner=\d+&token=\w+", resp.text)
            return match.group(0) if match else None
        except Exception:
            return None

    def update_profile(self, persona_name: str | None = None, avatar_path: str | None = None) -> None:
        if persona_name:
            try:
                self.client._session.post(
                    "https://steamcommunity.com/profiles/{}/edit".format(self.get_my_steam_id()),
                    data={"sessionID": self.client._session.cookies.get("sessionid"), "type": "profileSave", "personaName": persona_name},
                    timeout=10,
                )
                logger.info("Updated persona name to: %s", persona_name)
            except Exception as exc:
                logger.warning("Failed to update profile: %s", exc)
