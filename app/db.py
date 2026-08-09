"""Postgres catalog via direct connection string (no Supabase service role).

Uses ``DB_CONNECTION_STRING`` / ``DATABASE_URL`` with psycopg + pgvector.
Falls back to in-memory fixtures when unset or ``FEEDER_FIXTURE_MODE=1``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.config import Settings, get_settings
from app.sources.catalog import content_hash, load_fixture_catalog

log = logging.getLogger("feeder.db")

_SCHEMA_CANDIDATES = [
    Path(__file__).resolve().parents[1] / "migrations_0001_init.sql",
    Path(__file__).resolve().parents[2]
    / "grokathon-shared"
    / "SCHEMA"
    / "0001_init.sql",
]


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_dsn(dsn: str, *, region: str | None = None, project_ref: str | None = None) -> str:
    """Normalize DSN and rewrite Supabase *direct* (IPv6-only) hosts to the IPv4 pooler.

    Direct:  postgresql://postgres:PASS@db.PROJECT.supabase.co:5432/postgres
    Pooler:  postgresql://postgres.PROJECT:PASS@aws-0-REGION.pooler.supabase.com:5432/postgres

    Session-mode pooler (port 5432) is preferred for migrations + psycopg.
    """
    from urllib.parse import quote_plus, unquote, urlparse, urlunparse

    dsn = dsn.strip()
    u = urlparse(dsn)
    host = (u.hostname or "").lower()

    # Already on pooler — ensure sslmode
    if "pooler.supabase.com" in host:
        if "sslmode=" not in dsn:
            dsn = dsn + ("&" if "?" in dsn else "?") + "sslmode=require"
        return dsn

    # Rewrite db.PROJECT.supabase.co → IPv4 pooler when region known
    m = re.match(r"^db\.([a-z0-9]+)\.supabase\.co$", host or "")
    if m:
        ref = project_ref or m.group(1)
        reg = region or os.environ.get("SUPABASE_REGION") or ""
        if reg:
            password = unquote(u.password or "")
            user = f"postgres.{ref}"
            # Session mode (5432) — works with prepared statements / DDL
            port = 5432
            new_host = f"aws-0-{reg}.pooler.supabase.com"
            netloc = f"{user}:{quote_plus(password)}@{new_host}:{port}"
            dsn = urlunparse(("postgresql", netloc, "/postgres", "", "sslmode=require", ""))
            log.info("rewrote Supabase direct host to IPv4 pooler %s", new_host)
            return dsn
        else:
            log.warning(
                "Supabase direct host %s is IPv6-only; set SUPABASE_REGION "
                "(e.g. ca-central-1) or paste the Session pooler URI from the dashboard",
                host,
            )

    if "sslmode=" not in dsn and ("supabase.co" in dsn or "amazonaws.com" in dsn):
        dsn = dsn + ("&" if "?" in dsn else "?") + "sslmode=require"
    return dsn


def _vec_literal(emb: list[float] | None) -> str | None:
    if not emb:
        return None
    return "[" + ",".join(f"{float(x):.8g}" for x in emb) + "]"


def _row_to_item(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize a DB row into a FeedItem-shaped dict for the TUI/API."""
    out = dict(row)
    # psycopg may return datetime
    ca = out.get("created_at")
    if hasattr(ca, "isoformat"):
        out["created_at"] = ca.isoformat().replace("+00:00", "Z")
    # jsonb already dict
    for key in ("media", "provenance", "engagement"):
        val = out.get(key)
        if isinstance(val, str):
            try:
                out[key] = json.loads(val)
            except json.JSONDecodeError:
                pass
    # embedding may be string or list
    emb = out.get("embedding")
    if isinstance(emb, str) and emb.startswith("["):
        try:
            out["embedding"] = json.loads(emb)
        except json.JSONDecodeError:
            out["embedding"] = None

    prov = out.get("provenance") if isinstance(out.get("provenance"), dict) else {}
    if "ai_generated" not in out:
        out["ai_generated"] = bool(prov.get("ai_generated"))

    # Reconstruct fields the narrow DB schema does not store as columns.
    st = out.get("source_type") or "x_post"
    out.setdefault("kind", st)
    body = out.get("body_md") or out.get("title") or ""
    out.setdefault("text", body)

    # author — packed into provenance on upsert, else derive from author_id
    author = out.get("author") if isinstance(out.get("author"), dict) else None
    if not author:
        packed = prov.get("author") if isinstance(prov.get("author"), dict) else {}
        handle = (
            (packed.get("handle") or "")
            or str(prov.get("author_handle") or "").lstrip("@")
            or str(out.get("author_id") or "user").removeprefix("x:")
        )
        out["author"] = {
            "handle": handle.lstrip("@"),
            "display_name": packed.get("display_name") or handle.lstrip("@"),
            "avatar_url": packed.get("avatar_url") or prov.get("avatar_url"),
            "verified": bool(packed.get("verified")),
        }

    # x meta — packed or rebuilt from provenance urls / x_post_id
    xmeta = out.get("x") if isinstance(out.get("x"), dict) else None
    if not xmeta or not (xmeta.get("url") or xmeta.get("post_id")):
        packed_x = prov.get("x") if isinstance(prov.get("x"), dict) else {}
        pid = packed_x.get("post_id") or prov.get("x_post_id")
        url = packed_x.get("url")
        if not url:
            urls = prov.get("urls") or []
            url = urls[0] if urls else None
        if not url and pid:
            handle = (out.get("author") or {}).get("handle") or "i"
            url = f"https://x.com/{handle}/status/{pid}"
        out["x"] = {"post_id": pid, "url": url}

    # media: prefer list shape for TUI
    media = out.get("media")
    if isinstance(media, list):
        out["media"] = media
    elif isinstance(media, dict):
        if media.get("kind") == "list" and isinstance(media.get("items"), list):
            out["media"] = media["items"]
        elif media.get("items") and isinstance(media["items"], list):
            out["media"] = media["items"]
        elif media.get("kind") and media.get("kind") not in ("none", "list"):
            out["media"] = [media]
        else:
            pm = prov.get("media")
            out["media"] = pm if isinstance(pm, list) else []
    elif media is None:
        pm = prov.get("media")
        out["media"] = pm if isinstance(pm, list) else []
    else:
        out["media"] = []

    # reason chips
    if not out.get("reason_chips"):
        chips = []
        if st == "x_post":
            chips.append("From X")
        elif st == "synthetic_post":
            chips.append("AI")
        elif st == "user_post":
            chips.append("Shared post")
        out["reason_chips"] = chips
        feed = out.get("feed") if isinstance(out.get("feed"), dict) else {}
        feed = dict(feed)
        feed.setdefault("reason_chips", list(chips))
        out["feed"] = feed

    return out


class FeedStore:
    """Catalog store: Postgres via DSN, else process-local fixtures."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._dsn: str | None = None
        self._mem: list[dict[str, Any]] = []
        self._impressions: list[dict[str, Any]] = []
        self._feedback: list[dict[str, Any]] = []

        use_pg = (
            self.settings.has_postgres
            and not self.settings.feeder_fixture_mode
        )
        if use_pg:
            try:
                region = getattr(self.settings, "supabase_region", None) or os.environ.get(
                    "SUPABASE_REGION"
                )
                pref = getattr(self.settings, "supabase_project_ref", None) or os.environ.get(
                    "SUPABASE_PROJECT_REF"
                )
                self._dsn = _normalize_dsn(
                    self.settings.db_connection_string or "",
                    region=region,
                    project_ref=pref,
                )
                self._connect_and_prepare()
                log.info("FeedStore: postgres connected dsn_host=%s", _dsn_host(self._dsn))
                return
            except Exception as e:
                log.warning("postgres init failed, falling back to memory catalog: %s", e)
                self._dsn = None

        self._mem = [dict(x) for x in load_fixture_catalog()]
        log.info("FeedStore: memory catalog mode (%d items)", len(self._mem))

    @property
    def using_memory(self) -> bool:
        return self._dsn is None

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        assert self._dsn
        # prepare_threshold=None: safer with poolers (session still ok; txn mode needs it)
        return psycopg.connect(
            self._dsn,
            row_factory=dict_row,
            prepare_threshold=None,
            connect_timeout=15,
        )


    def _connect_and_prepare(self) -> None:
        """Open connection, ensure schema. Do NOT auto-seed fixtures into Postgres.

        Empty catalog is fine — session-shaped X/synth fills it on real queries.
        Auto-seeding oauth/TUI fixtures made every wipe look "warmed" with junk.
        """
        with self._connect() as conn:
            conn.execute("SELECT 1")
            self._ensure_schema(conn)
            conn.commit()
            n = conn.execute("SELECT count(*) AS c FROM feed_items").fetchone()
            count = int((n or {}).get("c") or 0)
            log.info("FeedStore: feed_items count=%s (no auto-seed)", count)

    def _ensure_schema(self, conn) -> None:
        exists = conn.execute(
            """
            SELECT EXISTS (
              SELECT 1 FROM information_schema.tables
              WHERE table_schema = 'public' AND table_name = 'feed_items'
            ) AS e
            """
        ).fetchone()
        if exists and exists.get("e"):
            # ensure vector extension at least
            try:
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            except Exception:
                pass
            # Relax legacy check so synthetic_post / user_post are allowed
            try:
                conn.execute(
                    "ALTER TABLE feed_items DROP CONSTRAINT IF EXISTS feed_items_source_type_check"
                )
                conn.execute(
                    """
                    ALTER TABLE feed_items ADD CONSTRAINT feed_items_source_type_check
                    CHECK (source_type = ANY (ARRAY[
                      'x_post','synthetic_post','user_post',
                      'digest','explainer_video','voice_brief','activity','compose_cta'
                    ]))
                    """
                )
            except Exception as e:
                log.warning("source_type constraint update skipped: %s", e)
            return
        sql_path = next((p for p in _SCHEMA_CANDIDATES if p.is_file()), None)
        if not sql_path:
            raise RuntimeError("schema SQL not found; cannot init postgres")
        sql = sql_path.read_text()
        conn.execute(sql)
        log.info("FeedStore: applied schema from %s", sql_path.name)

    def _seed_fixtures(self, conn) -> None:
        from psycopg.types.json import Jsonb

        for it in load_fixture_catalog():
            h = it.get("content_hash") or content_hash(
                it.get("title") or "", it.get("body_md") or ""
            )
            conn.execute(
                """
                INSERT INTO feed_items (
                  id, user_id, author_id, workspace_key, source_type,
                  title, body_md, media, provenance, content_hash,
                  topic_key, quality_score, engagement
                ) VALUES (
                  %(id)s, %(user_id)s, %(author_id)s, %(workspace_key)s, %(source_type)s,
                  %(title)s, %(body_md)s, %(media)s, %(provenance)s, %(content_hash)s,
                  %(topic_key)s, %(quality_score)s, %(engagement)s
                )
                ON CONFLICT (content_hash) DO NOTHING
                """,
                {
                    "id": it.get("id") or str(uuid.uuid4()),
                    "user_id": it.get("user_id"),
                    "author_id": it.get("author_id"),
                    "workspace_key": it.get("workspace_key"),
                    "source_type": it["source_type"],
                    "title": it["title"],
                    "body_md": it.get("body_md") or "",
                    "media": Jsonb(it.get("media") or {}),
                    "provenance": Jsonb(it.get("provenance") or {"ai_generated": False}),
                    "content_hash": h,
                    "topic_key": it.get("topic_key"),
                    "quality_score": it.get("quality_score") or 0.5,
                    "engagement": Jsonb(it.get("engagement") or {}),
                },
            )

    def list_catalog(self, limit: int = 200) -> list[dict[str, Any]]:
        if self._dsn is None:
            return list(self._mem)[:limit]
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, user_id, author_id, workspace_key, source_type,
                           title, body_md, media, provenance, content_hash,
                           topic_key, embedding::text AS embedding,
                           quality_score, engagement, created_at
                    FROM feed_items
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (limit,),
                ).fetchall()
            return [_row_to_item(dict(r)) for r in rows]
        except Exception as e:
            log.warning("list_catalog failed: %s", e)
            if not self._mem:
                self._mem = [dict(x) for x in load_fixture_catalog()]
            return list(self._mem)[:limit]

    def upsert_item(self, item: dict[str, Any]) -> dict[str, Any]:
        row = dict(item)
        row.setdefault("id", str(uuid.uuid4()))
        row.setdefault("created_at", _now())
        if not row.get("content_hash"):
            row["content_hash"] = content_hash(
                row.get("title") or "", row.get("body_md") or ""
            )
        emb = row.pop("embedding", None)
        score = row.pop("score", None)
        chips = row.pop("reason_chips", None)
        row.pop("store_count", None)

        # Pack author / x / media list into provenance so round-trips survive
        # the narrow feed_items column set.
        prov = dict(row.get("provenance") or {})
        if isinstance(row.get("author"), dict):
            prov["author"] = row["author"]
            if row["author"].get("handle"):
                prov.setdefault("author_handle", f"@{row['author']['handle'].lstrip('@')}")
            if row["author"].get("avatar_url"):
                prov.setdefault("avatar_url", row["author"]["avatar_url"])
        if isinstance(row.get("x"), dict):
            prov["x"] = row["x"]
            if row["x"].get("post_id"):
                prov.setdefault("x_post_id", row["x"]["post_id"])
            if row["x"].get("url"):
                urls = list(prov.get("urls") or [])
                if row["x"]["url"] not in urls:
                    urls.insert(0, row["x"]["url"])
                prov["urls"] = urls
        media = row.get("media")
        if isinstance(media, list) and media:
            prov["media"] = media
            # DB column is jsonb object historically — store list under items
            row["media"] = {"kind": "list", "items": media}
        elif isinstance(media, dict) and media.get("kind") not in (None, "none", ""):
            prov.setdefault("media", [media])
        row["provenance"] = prov

        if self._dsn is None:
            for existing in self._mem:
                if existing.get("content_hash") == row["content_hash"]:
                    return existing
            self._mem.insert(0, row)
            if score is not None:
                row["score"] = score
            if chips is not None:
                row["reason_chips"] = chips
            return row

        try:
            from psycopg.types.json import Jsonb

            vec = _vec_literal(emb if isinstance(emb, list) else None)
            with self._connect() as conn:
                result = conn.execute(
                    """
                    INSERT INTO feed_items (
                      id, user_id, author_id, workspace_key, source_type,
                      title, body_md, media, provenance, content_hash,
                      topic_key, embedding, quality_score, engagement
                    ) VALUES (
                      %(id)s, %(user_id)s, %(author_id)s, %(workspace_key)s, %(source_type)s,
                      %(title)s, %(body_md)s, %(media)s, %(provenance)s, %(content_hash)s,
                      %(topic_key)s, %(embedding)s::vector, %(quality_score)s, %(engagement)s
                    )
                    ON CONFLICT (content_hash) DO UPDATE SET
                      title = EXCLUDED.title,
                      body_md = EXCLUDED.body_md,
                      media = EXCLUDED.media,
                      provenance = EXCLUDED.provenance,
                      quality_score = EXCLUDED.quality_score,
                      embedding = COALESCE(EXCLUDED.embedding, feed_items.embedding),
                      engagement = feed_items.engagement || EXCLUDED.engagement
                    RETURNING id, user_id, author_id, workspace_key, source_type,
                              title, body_md, media, provenance, content_hash,
                              topic_key, embedding::text AS embedding,
                              quality_score, engagement, created_at
                    """,
                    {
                        "id": row["id"],
                        "user_id": row.get("user_id"),
                        "author_id": row.get("author_id"),
                        "workspace_key": row.get("workspace_key"),
                        "source_type": row["source_type"],
                        "title": row["title"],
                        "body_md": row.get("body_md") or "",
                        "media": Jsonb(row.get("media") or {}),
                        "provenance": Jsonb(
                            row.get("provenance") or {"ai_generated": False}
                        ),
                        "content_hash": row["content_hash"],
                        "topic_key": row.get("topic_key"),
                        "embedding": vec,
                        "quality_score": row.get("quality_score") or 0.5,
                        "engagement": Jsonb(row.get("engagement") or {}),
                    },
                ).fetchone()
                conn.commit()
            data = _row_to_item(dict(result)) if result else row
            if score is not None:
                data["score"] = score
            if chips is not None:
                data["reason_chips"] = chips
            return data
        except Exception as e:
            log.warning("upsert_item failed: %s", e)
            self._mem.insert(0, row)
            return row

    def log_impressions(
        self,
        user_id: str,
        query_id: str,
        items: list[dict[str, Any]],
    ) -> None:
        rows = [
            {
                "user_id": user_id,
                "item_id": it.get("id"),
                "query_id": query_id,
                "position": pos,
            }
            for pos, it in enumerate(items)
            if it.get("id")
        ]
        if not rows:
            return
        if self._dsn is None:
            for r in rows:
                r["created_at"] = _now()
            self._impressions.extend(rows)
            return
        try:
            with self._connect() as conn:
                for r in rows:
                    conn.execute(
                        """
                        INSERT INTO impressions (user_id, item_id, query_id, position)
                        VALUES (%(user_id)s, %(item_id)s::uuid, %(query_id)s::uuid, %(position)s)
                        """,
                        r,
                    )
                conn.commit()
        except Exception as e:
            log.warning("log_impressions failed: %s", e)
            self._impressions.extend(rows)

    def log_feedback(self, user_id: str, item_id: str, action: str) -> None:
        row = {"user_id": user_id, "item_id": item_id, "action": action}
        if self._dsn is None:
            row["created_at"] = _now()
            self._feedback.append(row)
            if action == "store":
                for it in self._mem:
                    if it.get("id") == item_id:
                        eng = dict(it.get("engagement") or {})
                        eng["store_count"] = int(eng.get("store_count") or 0) + 1
                        it["engagement"] = eng
            return
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO feedback (user_id, item_id, action)
                    VALUES (%(user_id)s, %(item_id)s::uuid, %(action)s)
                    """,
                    row,
                )
                if action == "store":
                    conn.execute(
                        """
                        UPDATE feed_items
                        SET engagement = jsonb_set(
                          COALESCE(engagement, '{}'::jsonb),
                          '{store_count}',
                          to_jsonb(COALESCE((engagement->>'store_count')::int, 0) + 1)
                        )
                        WHERE id = %s::uuid
                        """,
                        (item_id,),
                    )
                conn.commit()
        except Exception as e:
            log.warning("log_feedback failed: %s", e)

    def recent_seen_ids(self, user_id: str, limit: int = 50) -> set[str]:
        if self._dsn is None:
            ids = [
                r["item_id"]
                for r in reversed(self._impressions)
                if r.get("user_id") == user_id and r.get("item_id")
            ]
            return set(ids[:limit])
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT item_id::text AS item_id
                    FROM impressions
                    WHERE user_id = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (user_id, limit),
                ).fetchall()
            return {r["item_id"] for r in rows if r.get("item_id")}
        except Exception:
            return set()

    def clear_catalog(self) -> dict[str, int]:
        """Wipe feed_items (+ cascaded impressions/feedback). Safe reset.

        Does not drop schema. Use when catalog is poisoned by default-term noise.
        """
        if self._dsn is None:
            n = len(self._mem)
            self._mem.clear()
            self._impressions.clear()
            self._feedback.clear()
            return {"feed_items": n, "mode": "memory"}
        try:
            with self._connect() as conn:
                # impressions/feedback cascade on feed_items delete
                before = conn.execute("SELECT count(*) AS c FROM feed_items").fetchone()
                n = int((before or {}).get("c") or 0)
                conn.execute("DELETE FROM feed_items")
                # leftover fingerprints are harmless but clear for a clean slate
                try:
                    conn.execute("DELETE FROM query_fingerprints")
                except Exception:
                    pass
                conn.commit()
            log.info("clear_catalog deleted feed_items=%s", n)
            return {"feed_items": n, "mode": "postgres"}
        except Exception as e:
            log.exception("clear_catalog failed")
            raise RuntimeError(f"clear_catalog failed: {e}") from e



def _dsn_host(dsn: str) -> str:
    from urllib.parse import urlparse

    return urlparse(dsn).hostname or "?"



_store: FeedStore | None = None


def get_store() -> FeedStore:
    global _store
    if _store is None:
        _store = FeedStore()
    return _store


def reset_store() -> None:
    """Test helper."""
    global _store
    _store = None
