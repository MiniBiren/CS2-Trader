from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from bot.price_aggregator import PriceAggregator
from bot.telegram_notifier import TelegramNotifier
from config import Config
from models.skin import Rarity, Skin
from utils.db import Database

logger = logging.getLogger("cs2trader.tradeup")

COLLECTIONS_PATH = Path(__file__).parent.parent / "data" / "collections.json"


@dataclass
class TradeUpPlan:
    plan_id: int | None
    target_skin: Skin
    input_skins: list[tuple[Skin, float, str]]  # (skin, price_usd, source)
    total_cost_usd: float
    expected_value_usd: float
    expected_profit_usd: float
    probability: float
    deadline_estimate: str
    user_requested: bool
    status: str = "pending"


class TradeUpPlanner:
    def __init__(
        self,
        aggregator: PriceAggregator,
        db: Database,
        notifier: TelegramNotifier,
        config: Config,
    ) -> None:
        self._aggregator = aggregator
        self._db = db
        self._notifier = notifier
        self._config = config
        self._collections: dict[str, dict] = {}
        self._load_collections()

    def _load_collections(self) -> None:
        if not COLLECTIONS_PATH.exists():
            logger.warning("collections.json not found at %s", COLLECTIONS_PATH)
            return
        try:
            raw = json.loads(COLLECTIONS_PATH.read_text(encoding="utf-8"))
            self._collections = {k: v for k, v in raw.items() if not k.startswith("_")}
            logger.info("Loaded %d skins from collections.json", len(self._collections))
        except Exception as exc:
            logger.error("Failed to load collections.json: %s", exc)

    # ── User-requested mode ───────────────────────────────────────────────────

    def plan_for_target(self, target_skin_name: str) -> TradeUpPlan | None:
        target_data = self._find_skin_data(target_skin_name)
        if not target_data:
            logger.warning("Trade-up: skin '%s' not found in collections data", target_skin_name)
            return None

        target_rarity = Rarity(target_data["rarity"])
        input_rarity = target_rarity.prev_tier()
        if input_rarity is None:
            logger.warning("Trade-up: %s is the lowest rarity tier", target_skin_name)
            return None

        collection = target_data["collection"]
        target_skin = Skin(
            market_hash_name=target_skin_name,
            collection=collection,
            rarity=target_rarity,
        )

        # Find candidate input skins (same rarity - 1 tier, from ANY collection)
        candidates = self._get_skins_by_rarity(input_rarity)
        if not candidates:
            logger.warning("No input skins found for rarity %s", input_rarity.value)
            return None

        # Prefer same-collection inputs to maximise probability
        same_collection = [s for s in candidates if self._collections.get(s, {}).get("collection") == collection]
        other_collection = [s for s in candidates if s not in same_collection]

        # Price the candidates
        priced: list[tuple[str, float, str]] = []
        for name in same_collection + other_collection:
            est = self._aggregator.get_fair_value(name)
            if est and est.value_usd > 0:
                source = est.sources_used[0] if est.sources_used else "unknown"
                priced.append((name, est.value_usd, source))

        if not priced:
            logger.warning("Trade-up: no priced input skins available")
            return None

        # Build cheapest 10-input combination (duplicates allowed, favour same-collection)
        inputs = self._build_cheapest_inputs(priced, same_collection, target_collection=collection)

        total_cost = sum(p for _, p, _ in inputs)
        ev, probability = self._compute_ev(inputs, target_skin, input_rarity)

        if ev <= 0:
            return None

        profit = ev - total_cost
        if profit / total_cost < (1.0 / self._config.min_profit_ratio) - 1.0:
            logger.info(
                "Trade-up for %s: EV $%.2f, cost $%.2f, profit %.1f%% — below threshold",
                target_skin_name, ev, total_cost, profit / total_cost * 100
            )
            return None

        deadline = self._estimate_deadline(inputs)
        input_skins = [(Skin(market_hash_name=n, collection=self._collections.get(n, {}).get("collection"), rarity=input_rarity), p, s) for n, p, s in inputs]

        plan = TradeUpPlan(
            plan_id=None,
            target_skin=target_skin,
            input_skins=input_skins,
            total_cost_usd=total_cost,
            expected_value_usd=round(ev, 2),
            expected_profit_usd=round(profit, 2),
            probability=round(probability, 4),
            deadline_estimate=deadline,
            user_requested=True,
        )

        plan_record = {
            "target_skin": target_skin_name,
            "target_rarity": target_rarity.value,
            "input_skins": json.dumps([(n, p, s) for n, p, s in inputs]),
            "total_cost_usd": total_cost,
            "expected_value_usd": ev,
            "expected_profit_usd": profit,
            "probability": probability,
            "status": "pending",
            "user_requested": 1,
            "deadline_utc": None,
            "created_at": datetime.utcnow().isoformat(),
        }
        plan.plan_id = self._db.insert_tradeup_plan(plan_record)

        logger.info(
            "Trade-up plan created: %s, cost $%.2f, EV $%.2f, profit $%.2f",
            target_skin_name, total_cost, ev, profit
        )
        return plan

    # ── Autonomous discovery ──────────────────────────────────────────────────

    def discover_profitable_contracts(self) -> list[TradeUpPlan]:
        if self._db.count_active_tradeup_plans() >= self._config.max_concurrent_tradeup_plans:
            logger.debug("Max active trade-up plans reached, skipping discovery")
            return []

        logger.info("Scanning for profitable trade-up contracts...")
        found: list[TradeUpPlan] = []

        rarity_tiers = [Rarity.CONSUMER, Rarity.INDUSTRIAL, Rarity.MIL_SPEC, Rarity.RESTRICTED, Rarity.CLASSIFIED]

        for input_rarity in rarity_tiers:
            output_rarity = input_rarity.next_tier()
            if not output_rarity:
                continue

            outputs = self._get_skins_by_rarity(output_rarity)
            inputs = self._get_skins_by_rarity(input_rarity)
            if not outputs or not inputs:
                continue

            # Group by collection
            collections: dict[str, list[str]] = {}
            for name in outputs:
                col = self._collections.get(name, {}).get("collection", "")
                if col:
                    collections.setdefault(col, []).append(name)

            for col, output_skins in list(collections.items())[:10]:
                input_candidates = [n for n in inputs if self._collections.get(n, {}).get("collection") == col]
                if len(input_candidates) < 1:
                    continue

                priced: list[tuple[str, float, str]] = []
                for name in input_candidates:
                    est = self._aggregator.get_fair_value(name)
                    if est and est.value_usd > 0:
                        priced.append((name, est.value_usd, est.sources_used[0] if est.sources_used else "unknown"))

                if not priced:
                    continue

                combo = self._build_cheapest_inputs(priced, input_candidates, target_collection=col)
                total_cost = sum(p for _, p, _ in combo)

                for output_name in output_skins:
                    output_data = self._collections.get(output_name, {})
                    target_skin = Skin(market_hash_name=output_name, collection=col, rarity=output_rarity)
                    ev, prob = self._compute_ev(combo, target_skin, input_rarity)
                    if ev <= 0:
                        continue
                    profit = ev - total_cost
                    if total_cost > 0 and profit / total_cost >= (1.0 / self._config.min_profit_ratio) - 1.0:
                        input_skins = [
                            (Skin(market_hash_name=n, collection=self._collections.get(n, {}).get("collection"), rarity=input_rarity), p, s)
                            for n, p, s in combo
                        ]
                        plan = TradeUpPlan(
                            plan_id=None,
                            target_skin=target_skin,
                            input_skins=input_skins,
                            total_cost_usd=total_cost,
                            expected_value_usd=round(ev, 2),
                            expected_profit_usd=round(profit, 2),
                            probability=round(prob, 4),
                            deadline_estimate=self._estimate_deadline(combo),
                            user_requested=False,
                        )
                        found.append(plan)

        found.sort(key=lambda p: p.expected_profit_usd, reverse=True)
        top = found[:5]

        for plan in top:
            record = {
                "target_skin": plan.target_skin.market_hash_name,
                "target_rarity": plan.target_skin.rarity.value if plan.target_skin.rarity else "",
                "input_skins": json.dumps([(s.market_hash_name, p, src) for s, p, src in plan.input_skins]),
                "total_cost_usd": plan.total_cost_usd,
                "expected_value_usd": plan.expected_value_usd,
                "expected_profit_usd": plan.expected_profit_usd,
                "probability": plan.probability,
                "status": "pending",
                "user_requested": 0,
                "deadline_utc": None,
                "created_at": datetime.utcnow().isoformat(),
            }
            plan.plan_id = self._db.insert_tradeup_plan(record)

        logger.info("Discovered %d profitable trade-up contracts", len(top))
        return top

    # ── Math helpers ──────────────────────────────────────────────────────────

    def _compute_ev(
        self,
        inputs: list[tuple[str, float, str]],
        target_skin: Skin,
        input_rarity: Rarity,
    ) -> tuple[float, float]:
        target_collection = target_skin.collection or ""
        if not target_collection:
            return 0.0, 0.0

        output_rarity = target_skin.rarity
        all_outputs = [
            name for name in self._collections
            if (
                self._collections[name].get("rarity") == (output_rarity.value if output_rarity else "")
                and self._collections[name].get("collection") == target_collection
            )
        ]

        if not all_outputs:
            return 0.0, 0.0

        inputs_from_target_collection = sum(
            1 for name, _, _ in inputs
            if self._collections.get(name, {}).get("collection") == target_collection
        )
        k = inputs_from_target_collection
        n_outputs = len(all_outputs)

        p_target = (k / 10.0) * (1.0 / n_outputs)

        ev = 0.0
        for output_name in all_outputs:
            est = self._aggregator.get_fair_value(output_name)
            price = est.value_usd if est else 0.0
            p_this = (k / 10.0) * (1.0 / n_outputs)
            ev += p_this * price

        return ev, p_target

    def _build_cheapest_inputs(
        self,
        priced: list[tuple[str, float, str]],
        preferred: list[str],
        target_collection: str = "",
        n: int = 10,
    ) -> list[tuple[str, float, str]]:
        priced_sorted = sorted(priced, key=lambda x: (0 if x[0] in preferred else 1, x[1]))
        result: list[tuple[str, float, str]] = []
        while len(result) < n:
            if priced_sorted:
                result.append(priced_sorted[0])
                if len(result) < n and len(priced_sorted) == 1:
                    # allow duplicates of cheapest
                    pass
                elif len(priced_sorted) > 1:
                    priced_sorted = priced_sorted[1:] + [priced_sorted[0]]
            else:
                break
        return result[:n]

    def _estimate_deadline(self, inputs: list[tuple[str, float, str]]) -> str:
        counts: dict[str, int] = {}
        for name, _, _ in inputs:
            counts[name] = counts.get(name, 0) + 1
        # Heuristic: assume 1 unit available per listing, 1 new listing per 2 hours
        max_needed = max(counts.values()) if counts else 1
        hours = max_needed * 2
        if hours <= 2:
            return "~2 hours"
        if hours <= 6:
            return f"~{hours} hours"
        return f"~{hours // 24 + 1} day(s)"

    def _get_skins_by_rarity(self, rarity: Rarity) -> list[str]:
        return [
            name for name, data in self._collections.items()
            if data.get("rarity") == rarity.value
        ]

    def _find_skin_data(self, skin_name: str) -> dict | None:
        if skin_name in self._collections:
            return self._collections[skin_name]
        lower = skin_name.lower()
        for name, data in self._collections.items():
            if name.lower() == lower:
                return data
        return None
