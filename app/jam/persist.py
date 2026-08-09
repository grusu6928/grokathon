"""Optional Postgres durability for jam runtime snapshots."""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

log = logging.getLogger("feeder.jam.persist")


def _dsn() -> str | None:
    from app.config import get_settings

    s = get_settings()
    if s.feeder_fixture_mode:
        return None
    raw = (s.db_connection_string or "").strip()
    return raw or None


def _connect():
    dsn = _dsn()
    if not dsn:
        return None
    try:
        import psycopg
        from psycopg.rows import dict_row
        from app.db import _normalize_dsn

        region = os.environ.get("SUPABASE_REGION")
        pref = os.environ.get("SUPABASE_PROJECT_REF")
        dsn_n = _normalize_dsn(dsn, region=region, project_ref=pref)
        return psycopg.connect(
            dsn_n, row_factory=dict_row, prepare_threshold=None, connect_timeout=10
        )
    except Exception as e:
        log.warning("jam persist connect failed: %s", e)
        return None


def ensure_runtime_table() -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jam_runtime (
                  jam_id text primary key,
                  token_hash text not null,
                  payload jsonb not null default '{}'::jsonb,
                  status text not null default 'active',
                  updated_at timestamptz not null default now()
                )
                """
            )
        return True
    except Exception as e:
        log.warning("ensure jam_runtime failed: %s", e)
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def save_jam_snapshot(
    jam_id: str,
    token_hash: str,
    payload: dict[str, Any],
    *,
    status: str = "active",
) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO jam_runtime (jam_id, token_hash, payload, status, updated_at)
                VALUES (%(jam_id)s, %(token_hash)s, %(payload)s::jsonb, %(status)s, now())
                ON CONFLICT (jam_id) DO UPDATE SET
                  token_hash = EXCLUDED.token_hash,
                  payload = EXCLUDED.payload,
                  status = EXCLUDED.status,
                  updated_at = now()
                """,
                {
                    "jam_id": jam_id,
                    "token_hash": token_hash,
                    "payload": json.dumps(payload),
                    "status": status,
                },
            )
    except Exception as e:
        log.warning("save jam snapshot %s failed: %s", jam_id, e)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def load_jam_snapshot(jam_id: str) -> Optional[dict[str, Any]]:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn:
            row = conn.execute(
                "SELECT jam_id, token_hash, payload, status FROM jam_runtime WHERE jam_id = %s",
                (jam_id,),
            ).fetchone()
        if not row:
            return None
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        return {
            "jam_id": row["jam_id"],
            "token_hash": row["token_hash"],
            "status": row.get("status") or "active",
            "payload": payload,
        }
    except Exception as e:
        log.warning("load jam snapshot %s failed: %s", jam_id, e)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def list_active_jam_ids(limit: int = 50) -> list[str]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn:
            rows = conn.execute(
                """
                SELECT jam_id FROM jam_runtime
                WHERE status = 'active'
                ORDER BY updated_at DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [r["jam_id"] for r in rows if r.get("jam_id")]
    except Exception:
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass
