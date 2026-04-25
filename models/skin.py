from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Condition(str, Enum):
    FACTORY_NEW = "FN"
    MINIMAL_WEAR = "MW"
    FIELD_TESTED = "FT"
    WELL_WORN = "WW"
    BATTLE_SCARRED = "BS"

    @classmethod
    def from_market_name(cls, name: str) -> "Condition | None":
        mapping = {
            "Factory New": cls.FACTORY_NEW,
            "Minimal Wear": cls.MINIMAL_WEAR,
            "Field-Tested": cls.FIELD_TESTED,
            "Well-Worn": cls.WELL_WORN,
            "Battle-Scarred": cls.BATTLE_SCARRED,
        }
        for key, val in mapping.items():
            if key in name:
                return val
        return None


class Rarity(str, Enum):
    CONSUMER = "consumer"
    INDUSTRIAL = "industrial"
    MIL_SPEC = "mil_spec"
    RESTRICTED = "restricted"
    CLASSIFIED = "classified"
    COVERT = "covert"
    CONTRABAND = "contraband"

    def next_tier(self) -> "Rarity | None":
        order = [
            Rarity.CONSUMER,
            Rarity.INDUSTRIAL,
            Rarity.MIL_SPEC,
            Rarity.RESTRICTED,
            Rarity.CLASSIFIED,
            Rarity.COVERT,
        ]
        try:
            idx = order.index(self)
            return order[idx + 1] if idx + 1 < len(order) else None
        except ValueError:
            return None

    def prev_tier(self) -> "Rarity | None":
        order = [
            Rarity.CONSUMER,
            Rarity.INDUSTRIAL,
            Rarity.MIL_SPEC,
            Rarity.RESTRICTED,
            Rarity.CLASSIFIED,
            Rarity.COVERT,
        ]
        try:
            idx = order.index(self)
            return order[idx - 1] if idx > 0 else None
        except ValueError:
            return None


@dataclass
class Skin:
    market_hash_name: str
    weapon: str = ""
    skin_name: str = ""
    condition: Condition | None = None
    rarity: Rarity | None = None
    stattrak: bool = False
    souvenir: bool = False
    float_value: float | None = None
    collection: str | None = None
    asset_id: str | None = None

    def __post_init__(self) -> None:
        if not self.condition and self.market_hash_name:
            self.condition = Condition.from_market_name(self.market_hash_name)
        if not self.weapon and self.market_hash_name:
            parts = self.market_hash_name.split(" | ")
            if parts:
                raw = parts[0].replace("StatTrak™ ", "").replace("Souvenir ", "")
                self.weapon = raw
        if "StatTrak" in self.market_hash_name:
            self.stattrak = True
        if "Souvenir" in self.market_hash_name:
            self.souvenir = True

    def to_dict(self) -> dict:
        return {
            "market_hash_name": self.market_hash_name,
            "weapon": self.weapon,
            "skin_name": self.skin_name,
            "condition": self.condition.value if self.condition else None,
            "rarity": self.rarity.value if self.rarity else None,
            "stattrak": self.stattrak,
            "souvenir": self.souvenir,
            "float_value": self.float_value,
            "collection": self.collection,
            "asset_id": self.asset_id,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Skin":
        return cls(
            market_hash_name=d["market_hash_name"],
            weapon=d.get("weapon", ""),
            skin_name=d.get("skin_name", ""),
            condition=Condition(d["condition"]) if d.get("condition") else None,
            rarity=Rarity(d["rarity"]) if d.get("rarity") else None,
            stattrak=d.get("stattrak", False),
            souvenir=d.get("souvenir", False),
            float_value=d.get("float_value"),
            collection=d.get("collection"),
            asset_id=d.get("asset_id"),
        )
