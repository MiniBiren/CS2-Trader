from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Generator

from models.trade_offer import OfferStatus, TradeOffer


class Database:
    def __init__(self, path: str = "trades.db") -> None:
        self.path = str(Path(path).resolve())
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> None:
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    @contextmanager
    def _cursor(self) -> Generator[sqlite3.Cursor, None, None]:
        if not self._conn:
            self.connect()
        cur = self._conn.cursor()  # type: ignore[union-attr]
        try:
            yield cur
            self._conn.commit()  # type: ignore[union-attr]
        except Exception:
            self._conn.rollback()  # type: ignore[union-attr]
            raise
        finally:
            cur.close()

    def initialize_schema(self) -> None:
        with self._cursor() as cur:
            cur.executescript("""
                CREATE TABLE IF NOT EXISTS price_cache (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    market_hash_name TEXT NOT NULL,
                    source           TEXT NOT NULL,
                    price_usd        REAL NOT NULL,
                    quantity         INTEGER DEFAULT 1,
                    fetched_at       TEXT NOT NULL,
                    UNIQUE(market_hash_name, source)
                );

                CREATE TABLE IF NOT EXISTS trades (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    offer_id         TEXT UNIQUE NOT NULL,
                    partner_steam_id TEXT NOT NULL,
                    direction        TEXT NOT NULL,
                    status           TEXT NOT NULL,
                    our_items        TEXT NOT NULL,
                    their_items      TEXT NOT NULL,
                    our_value_usd    REAL NOT NULL,
                    their_value_usd  REAL NOT NULL,
                    profit_usd       REAL,
                    message          TEXT DEFAULT '',
                    created_at       TEXT NOT NULL,
                    resolved_at      TEXT,
                    claude_used      INTEGER DEFAULT 0,
                    claude_reasoning TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS tradeup_plans (
                    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_skin          TEXT NOT NULL,
                    target_rarity        TEXT NOT NULL,
                    input_skins          TEXT NOT NULL,
                    total_cost_usd       REAL NOT NULL,
                    expected_value_usd   REAL NOT NULL,
                    expected_profit_usd  REAL NOT NULL,
                    probability          REAL NOT NULL,
                    status               TEXT DEFAULT 'pending',
                    user_requested       INTEGER DEFAULT 0,
                    deadline_utc         TEXT,
                    created_at           TEXT NOT NULL,
                    completed_at         TEXT
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    offer_id   TEXT,
                    event_type TEXT NOT NULL,
                    sent_at    TEXT NOT NULL,
                    message_id INTEGER
                );
            """)

    # ── Price cache ──────────────────────────────────────────────────────────

    def upsert_price_cache(
        self,
        market_hash_name: str,
        source: str,
        price_usd: float,
        quantity: int = 1,
        fetched_at: datetime | None = None,
    ) -> None:
        ts = (fetched_at or datetime.utcnow()).isoformat()
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO price_cache (market_hash_name, source, price_usd, quantity, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(market_hash_name, source) DO UPDATE SET
                    price_usd  = excluded.price_usd,
                    quantity   = excluded.quantity,
                    fetched_at = excluded.fetched_at
                """,
                (market_hash_name, source, price_usd, quantity, ts),
            )

    def get_price_cache(
        self, market_hash_name: str, max_age_seconds: int = 300
    ) -> list[dict]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT source, price_usd, quantity, fetched_at
                FROM price_cache
                WHERE market_hash_name = ?
                  AND (strftime('%s','now') - strftime('%s', fetched_at)) < ?
                """,
                (market_hash_name, max_age_seconds),
            )
            return [dict(row) for row in cur.fetchall()]

    def clear_stale_cache(self, max_age_seconds: int = 21600) -> int:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM price_cache WHERE (strftime('%s','now') - strftime('%s', fetched_at)) > ?",
                (max_age_seconds,),
            )
            return cur.rowcount

    # ── Trades ───────────────────────────────────────────────────────────────

    def insert_trade(self, offer: TradeOffer) -> None:
        d = offer.to_dict()
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT OR IGNORE INTO trades
                    (offer_id, partner_steam_id, direction, status,
                     our_items, their_items, our_value_usd, their_value_usd,
                     profit_usd, message, created_at, resolved_at,
                     claude_used, claude_reasoning)
                VALUES
                    (:offer_id, :partner_steam_id, :direction, :status,
                     :our_items, :their_items, :our_value_usd, :their_value_usd,
                     :profit_usd, :message, :created_at, :resolved_at,
                     :claude_used, :claude_reasoning)
                """,
                d,
            )

    def update_trade_status(
        self,
        offer_id: str,
        status: OfferStatus,
        resolved_at: datetime | None = None,
        profit_usd: float | None = None,
        claude_used: bool | None = None,
        claude_reasoning: str | None = None,
    ) -> None:
        fields = ["status = ?"]
        params: list = [status.value]
        if resolved_at is not None:
            fields.append("resolved_at = ?")
            params.append(resolved_at.isoformat())
        if profit_usd is not None:
            fields.append("profit_usd = ?")
            params.append(profit_usd)
        if claude_used is not None:
            fields.append("claude_used = ?")
            params.append(int(claude_used))
        if claude_reasoning is not None:
            fields.append("claude_reasoning = ?")
            params.append(claude_reasoning)
        params.append(offer_id)
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE trades SET {', '.join(fields)} WHERE offer_id = ?", params
            )

    def get_seen_offer_ids(self) -> set[str]:
        with self._cursor() as cur:
            cur.execute("SELECT offer_id FROM trades")
            return {row["offer_id"] for row in cur.fetchall()}

    def get_trade_history(self, limit: int = 100) -> list[dict]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM trades ORDER BY created_at DESC LIMIT ?", (limit,)
            )
            return [dict(row) for row in cur.fetchall()]

    def get_profit_summary(self, since: datetime) -> dict:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) as total_trades,
                    SUM(CASE WHEN status='accepted' THEN 1 ELSE 0 END) as accepted,
                    SUM(CASE WHEN status='declined' THEN 1 ELSE 0 END) as declined,
                    COALESCE(SUM(CASE WHEN status='accepted' THEN profit_usd ELSE 0 END), 0) as total_profit_usd
                FROM trades
                WHERE created_at >= ?
                """,
                (since.isoformat(),),
            )
            return dict(cur.fetchone())

    # ── Trade-up plans ────────────────────────────────────────────────────────

    def insert_tradeup_plan(self, plan: dict) -> int:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO tradeup_plans
                    (target_skin, target_rarity, input_skins, total_cost_usd,
                     expected_value_usd, expected_profit_usd, probability,
                     status, user_requested, deadline_utc, created_at)
                VALUES
                    (:target_skin, :target_rarity, :input_skins, :total_cost_usd,
                     :expected_value_usd, :expected_profit_usd, :probability,
                     :status, :user_requested, :deadline_utc, :created_at)
                """,
                plan,
            )
            return cur.lastrowid  # type: ignore[return-value]

    def update_tradeup_plan_status(
        self, plan_id: int, status: str, completed_at: datetime | None = None
    ) -> None:
        with self._cursor() as cur:
            if completed_at:
                cur.execute(
                    "UPDATE tradeup_plans SET status=?, completed_at=? WHERE id=?",
                    (status, completed_at.isoformat(), plan_id),
                )
            else:
                cur.execute(
                    "UPDATE tradeup_plans SET status=? WHERE id=?",
                    (status, plan_id),
                )

    def get_pending_tradeup_plans(self) -> list[dict]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM tradeup_plans WHERE status IN ('pending','executing') ORDER BY expected_profit_usd DESC"
            )
            return [dict(row) for row in cur.fetchall()]

    def count_active_tradeup_plans(self) -> int:
        with self._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM tradeup_plans WHERE status IN ('pending','executing')"
            )
            return cur.fetchone()[0]

    # ── Notifications ─────────────────────────────────────────────────────────

    def has_notification_been_sent(self, offer_id: str, event_type: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM notifications WHERE offer_id=? AND event_type=?",
                (offer_id, event_type),
            )
            return cur.fetchone() is not None

    def record_notification(
        self, offer_id: str | None, event_type: str, message_id: int | None = None
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO notifications (offer_id, event_type, sent_at, message_id) VALUES (?,?,?,?)",
                (offer_id, event_type, datetime.utcnow().isoformat(), message_id),
            )
