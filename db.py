"""
SQLite persistence layer for RE+Volt Charging rentals.
Stores every active, returned, and 24h-buyout rental in rentals.db so data
survives server restarts and can be exported to CSV for venue payouts.
"""

import os
import sqlite3
from typing import Any, Dict, List, Optional

DB_PATH = os.getenv("REVOLT_DB_PATH", os.path.join(os.path.dirname(__file__), "rentals.db"))


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rentals (
                rental_id TEXT PRIMARY KEY,
                station_id TEXT NOT NULL,
                slot TEXT NOT NULL,
                battery_id TEXT NOT NULL,
                started_at REAL NOT NULL,
                returned_at REAL,
                returned_slot TEXT,
                deposit_hold_cents INTEGER NOT NULL,
                final_fee_cents INTEGER,
                stripe_payment_intent_id TEXT NOT NULL,
                stripe_captured INTEGER DEFAULT 0,
                stripe_error TEXT,
                status TEXT NOT NULL DEFAULT 'active'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS locations (
                machine_id TEXT PRIMARY KEY,
                venue_name TEXT NOT NULL,
                rev_share_pct REAL NOT NULL DEFAULT 0.0
            )
            """
        )
        conn.commit()


def create_rental_record(rental: Dict[str, Any]) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO rentals (
                rental_id, station_id, slot, battery_id, started_at,
                deposit_hold_cents, stripe_payment_intent_id, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active')
            """,
            (
                rental["rental_id"],
                rental["station_id"],
                rental["slot"],
                rental["battery_id"],
                rental["started_at"],
                rental["deposit_hold_cents"],
                rental["stripe_payment_intent_id"],
            ),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS locations (
                machine_id TEXT PRIMARY KEY,
                venue_name TEXT NOT NULL,
                rev_share_pct REAL NOT NULL DEFAULT 0.0
            )
            """
        )
        conn.commit()


def get_active_rental_by_battery(battery_id: str) -> Optional[Dict[str, Any]]:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM rentals WHERE battery_id = ? AND status = 'active' ORDER BY started_at DESC LIMIT 1",
            (battery_id,),
        ).fetchone()
        return dict(row) if row else None


def get_overdue_active_rentals(cutoff_ts: float) -> List[Dict[str, Any]]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM rentals WHERE status = 'active' AND started_at <= ?",
            (cutoff_ts,),
        ).fetchall()
        return [dict(r) for r in rows]


def close_rental_record(
    rental_id: str,
    status: str,
    returned_at: float,
    returned_slot: Optional[str],
    final_fee_cents: int,
    stripe_captured: bool,
    stripe_error: Optional[str] = None,
) -> None:
    with _conn() as conn:
        conn.execute(
            """
            UPDATE rentals
            SET status = ?, returned_at = ?, returned_slot = ?,
                final_fee_cents = ?, stripe_captured = ?, stripe_error = ?
            WHERE rental_id = ?
            """,
            (
                status,
                returned_at,
                returned_slot,
                final_fee_cents,
                1 if stripe_captured else 0,
                stripe_error,
                rental_id,
            ),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS locations (
                machine_id TEXT PRIMARY KEY,
                venue_name TEXT NOT NULL,
                rev_share_pct REAL NOT NULL DEFAULT 0.0
            )
            """
        )
        conn.commit()


def list_rentals(limit: int = 100) -> List[Dict[str, Any]]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM rentals ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_location(machine_id: str, venue_name: str, rev_share_pct: float = 0.0) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO locations (machine_id, venue_name, rev_share_pct)
            VALUES (?, ?, ?)
            ON CONFLICT(machine_id) DO UPDATE SET
                venue_name = excluded.venue_name,
                rev_share_pct = excluded.rev_share_pct
            """,
            (machine_id.strip(), venue_name.strip(), float(rev_share_pct)),
        )
        conn.commit()


def list_locations() -> Dict[str, Dict[str, Any]]:
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM locations ORDER BY venue_name ASC").fetchall()
        return {r["machine_id"]: dict(r) for r in rows}
