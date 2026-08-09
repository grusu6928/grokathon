"""Postgres catalog via direct connection string (no Supabase service role).

Uses ``DB_CONNECTION_STRING`` / ``DATABASE_URL`` with psycopg + pgvector.
Falls back to in-memory fixtures when unset or ``FEEDER_FIXTURE_MODE=1``.

Connection strategy:
  - Small process-local pool (default 4) so heartbeats/queries don't open a
    fresh TCP session per call (Supabase session pooler caps ~15 clients).
  - Prefer transaction-mode pooler port 6543 when on *.pooler.supabase.com.
  - touch_session is debounced in-process (default 20s).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Any, Iterator, Optional

from app.config import Settings, get_settings
from app.sources.catalog import content_hash, load_fixture_catalog

log = logging.getLogger("feeder.db")

# App-side pool. Was 4 and leaked slots on error → permanent Empty after a few fails.
_POOL_SIZE = max(2, min(int(os.environ.get("FEEDER_DB_POOL_SIZE", "8")), 20))
_POOL_GET_TIMEOUT_S = float(os.environ.get("FEEDER_DB_POOL_TIMEOUT_S", "8"))
_TOUCH_DEBOUNCE_S = float(os.environ.get("FEEDER_TOUCH_DEBOUNCE_S", "20"))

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

    # Already on pooler — prefer transaction mode (6543) for multiplexed clients
    if "pooler.supabase.com" in host:
        # Session mode 5432 exhausts quickly (EMAXCONNSESSION pool_size≈15).
        # Transaction mode 6543 is safer for many short queries if not already set.
        prefer_txn = os.environ.get("FEEDER_DB_TXN_POOLER", "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        port = u.port or 5432
        if prefer_txn and port == 5432:
            password = unquote(u.password or "")
            user = u.username or "postgres"
            netloc = f"{user}:{quote_plus(password)}@{host}:6543"
            dsn = urlunparse(
                (u.scheme or "postgresql", netloc, u.path or "/postgres", "", "sslmode=require", "")
            )
            log.info("using Supabase transaction pooler :6543 host=%s", host)
        elif "sslmode=" not in dsn:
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
            # Transaction mode (6543) — multiplex short queries; prepare_threshold=None
            port = 6543
            new_host = f"aws-0-{reg}.pooler.supabase.com"
            netloc = f"{user}:{quote_plus(password)}@{new_host}:{port}"
            dsn = urlunparse(("postgresql", netloc, "/postgres", "", "sslmode=require", ""))
            log.info("rewrote Supabase direct host to IPv4 txn pooler %s:6543", new_host)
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


class _ConnPool:
    """Tiny blocking connection pool (no extra deps).

    Critical: every borrowed conn must either return via put() or discard()
    so _created never leaks. A leak of all slots → permanent queue.Empty
    (logged as blank ``failed: ``) until process restart.
    """

    def __init__(self, factory, *, maxsize: int = 8) -> None:
        self._factory = factory
        self._max = max(1, maxsize)
        self._q: Queue = Queue(maxsize=self._max)
        self._created = 0
        self._lock = threading.Lock()

    def stats(self) -> str:
        with self._lock:
            return f"created={self._created}/{self._max} idle={self._q.qsize()}"

    def get(self, timeout: float = 8.0):
        try:
            return self._q.get_nowait()
        except Empty:
            pass
        with self._lock:
            if self._created < self._max:
                self._created += 1
                try:
                    return self._factory()
                except Exception:
                    self._created -= 1
                    raise
        try:
            return self._q.get(timeout=timeout)
        except Empty as e:
            # Re-raise with context — bare Empty has empty str(e)
            raise TimeoutError(
                f"db pool exhausted ({self.stats()}) wait>{timeout}s"
            ) from e

    def discard(self, conn) -> None:
        """Conn is dead — close and free a slot (must not leak _created)."""
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        with self._lock:
            self._created = max(0, self._created - 1)

    def put(self, conn) -> None:
        if conn is None:
            return
        try:
            closed = bool(getattr(conn, "closed", False))
        except Exception:
            closed = True
        if closed:
            # Already closed elsewhere — still free the slot
            with self._lock:
                self._created = max(0, self._created - 1)
            return
        try:
            conn.rollback()  # ensure IDLE before reuse
        except Exception:
            self.discard(conn)
            return
        try:
            self._q.put_nowait(conn)
        except Full:
            self.discard(conn)
        except Exception:
            self.discard(conn)

    def closeall(self) -> None:
        while True:
            try:
                c = self._q.get_nowait()
            except Empty:
                break
            try:
                c.close()
            except Exception:
                pass
        with self._lock:
            self._created = 0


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
        self._pool: _ConnPool | None = None
        self._mem: list[dict[str, Any]] = []
        self._impressions: list[dict[str, Any]] = []
        self._feedback: list[dict[str, Any]] = []
        self._touch_last: dict[str, float] = {}
        self._touch_lock = threading.Lock()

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
                self._pool = _ConnPool(self._new_conn, maxsize=_POOL_SIZE)
                self._connect_and_prepare()
                log.info(
                    "FeedStore: postgres connected dsn_host=%s pool=%d",
                    _dsn_host(self._dsn),
                    _POOL_SIZE,
                )
                return
            except Exception as e:
                log.warning("postgres init failed, falling back to memory catalog: %s", e)
                self._dsn = None
                self._pool = None

        self._mem = [dict(x) for x in load_fixture_catalog()]
        log.info("FeedStore: memory catalog mode (%d items)", len(self._mem))

    @property
    def using_memory(self) -> bool:
        return self._dsn is None

    def _new_conn(self):
        import psycopg
        from psycopg.rows import dict_row

        assert self._dsn
        # prepare_threshold=None required for transaction-mode poolers
        return psycopg.connect(
            self._dsn,
            row_factory=dict_row,
            prepare_threshold=None,
            connect_timeout=10,
        )

    def _connect(self):
        """Backward-compat: open a one-off connection (prefer checkout())."""
        return self._new_conn()

    @contextmanager
    def checkout(self) -> Iterator[Any]:
        """Borrow a pooled connection; always put() or discard() — never leak slots."""
        if self._pool is None:
            conn = self._new_conn()
            try:
                yield conn
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            return

        conn = self._pool.get(timeout=_POOL_GET_TIMEOUT_S)
        dead = False
        try:
            yield conn
            try:
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
        except Exception:
            dead = True
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            if dead:
                # Free slot — old code closed without decrementing _created (leak)
                self._pool.discard(conn)
            else:
                self._pool.put(conn)

    def _connect_and_prepare(self) -> None:
        """Open connection, ensure schema. Do NOT auto-seed fixtures into Postgres.

        Empty catalog is fine — session-shaped X/synth fills it on real queries.
        Auto-seeding oauth/TUI fixtures made every wipe look "warmed" with junk.
        """
        with self.checkout() as conn:
            conn.execute("SELECT 1")
            self._ensure_schema(conn)
            n = conn.execute("SELECT count(*) AS c FROM feed_items").fetchone()
            count = int((n or {}).get("c") or 0)
            log.info("FeedStore: feed_items count=%s (no auto-seed)", count)
            # Ensure social tables too
            self._ensure_feeder_schema(conn)

    def _ensure_schema(self, conn) -> None:
        """Legacy feed_items + query_fingerprints etc from migrations_0001_init.sql."""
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

    def _ensure_feeder_schema(self, conn) -> None:
        """Feeder social tables (users, sessions, moments) + feedback meta. Idempotent."""
        # The full DDL is in migrations_0001_init.sql (CREATE IF NOT EXISTS + indexes)
        # Re-execute the feeder section or run targeted IF NOT EXISTS here for safety.
        try:
            # Ensure tables exist via the migration SQL (safe because of IF NOT EXISTS)
            sql_path = next((p for p in _SCHEMA_CANDIDATES if p.is_file()), None)
            if sql_path:
                sql = sql_path.read_text()
                # Extract only the feeder part or just re-run full (idempotent)
                conn.execute(sql)
                log.info("FeedStore: ensured feeder schema (users/sessions/moments)")
            else:
                log.warning("No schema file, falling back to inline feeder DDL")
                for stmt in [
                    "CREATE TABLE IF NOT EXISTS feeder_users (id TEXT PRIMARY KEY, handle TEXT, device_ids JSONB DEFAULT '[]', mutes JSONB DEFAULT '[]', muted_authors JSONB DEFAULT '[]', boosts JSONB DEFAULT '[]', created_at TIMESTAMPTZ DEFAULT now())",
                    "CREATE INDEX IF NOT EXISTS feeder_users_handle_idx ON feeder_users (handle)",
                    "CREATE TABLE IF NOT EXISTS feeder_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, workspace_key TEXT, device_id TEXT, created_at TIMESTAMPTZ DEFAULT now(), last_seen_at TIMESTAMPTZ DEFAULT now())",
                    "CREATE INDEX IF NOT EXISTS feeder_sessions_user_id_idx ON feeder_sessions (user_id, last_seen_at DESC)",
                    "CREATE TABLE IF NOT EXISTS moments (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT, workspace_key TEXT, topic_tokens JSONB DEFAULT '[]', prompt_summary TEXT, embedding vector(1024), mutes JSONB DEFAULT '[]', updated_at TIMESTAMPTZ DEFAULT now())",
                    "CREATE INDEX IF NOT EXISTS moments_user_id_idx ON moments (user_id, updated_at DESC)",
                    "CREATE INDEX IF NOT EXISTS moments_embedding_hnsw ON moments USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)",
                    "ALTER TABLE IF EXISTS feedback ADD COLUMN IF NOT EXISTS meta JSONB DEFAULT '{}'::jsonb",
                ]:
                    conn.execute(stmt)
        except Exception as e:
            log.warning("feeder schema ensure skipped: %s", e)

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
            with self.checkout() as conn:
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
            pool_s = self._pool.stats() if self._pool else "nopool"
            log.warning(
                "list_catalog failed: %s: %s [%s]",
                type(e).__name__,
                e or repr(e),
                pool_s,
            )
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
            with self.checkout() as conn:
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
                # commit handled by checkout()
            data = _row_to_item(dict(result)) if result else row
            if score is not None:
                data["score"] = score
            if chips is not None:
                data["reason_chips"] = chips
            return data
        except Exception as e:
            pool_s = self._pool.stats() if self._pool else "nopool"
            log.warning(
                "upsert_item failed: %s: %s [%s]",
                type(e).__name__,
                e or repr(e),
                pool_s,
            )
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
            with self.checkout() as conn:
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
            with self.checkout() as conn:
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
            with self.checkout() as conn:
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
        """Wipe feed posts + related ranking/social noise for a clean run.

        Clears: feed_items, impressions/feedback (if present), query_fingerprints,
        moments (bad embeddings / stale cohort). Keeps feeder_users + sessions.
        Does not drop schema.
        """
        if self._dsn is None:
            n = len(self._mem)
            self._mem.clear()
            self._impressions.clear()
            self._feedback.clear()
            return {"feed_items": n, "mode": "memory"}
        stats: dict[str, Any] = {"mode": "postgres"}
        try:
            with self.checkout() as conn:
                def _table_exists(table: str) -> bool:
                    row = conn.execute(
                        """
                        SELECT EXISTS (
                          SELECT 1 FROM information_schema.tables
                          WHERE table_schema = 'public' AND table_name = %s
                        ) AS e
                        """,
                        (table,),
                    ).fetchone()
                    return bool(row and row.get("e"))

                def _del(table: str) -> int:
                    if not _table_exists(table):
                        return -1  # missing
                    row = conn.execute(f"SELECT count(*) AS c FROM {table}").fetchone()
                    n = int((row or {}).get("c") or 0)
                    conn.execute(f"DELETE FROM {table}")
                    return n

                for table in (
                    "feed_impressions",
                    "impressions",
                    "feed_feedback",
                    "feedback",
                    "feed_items",
                    "query_fingerprints",
                    "moments",
                ):
                    try:
                        deleted = _del(table)
                        if deleted >= 0:
                            stats[table] = deleted
                    except Exception as ex:
                        log.warning("clear_catalog skip %s: %s", table, ex)
                        try:
                            conn.rollback()
                        except Exception:
                            pass
            log.info("clear_catalog %s", stats)
            return stats  # type: ignore[return-value]
        except Exception as e:
            log.exception("clear_catalog failed")
            raise RuntimeError(f"clear_catalog failed: {e}") from e

    # -------------------------------------------------------------------------
    # Feeder social / session backend methods
    # -------------------------------------------------------------------------

    def upsert_user(self, user_id: str, device_id: Optional[str] = None, handle: Optional[str] = None) -> dict[str, Any]:
        """Ensure user row exists, update handle/device if provided."""
        if not user_id:
            user_id = str(uuid.uuid4())
        row = {
            "id": user_id,
            "handle": handle or user_id[:12],
            "device_ids": [device_id] if device_id else [],
        }
        if self._dsn is None:
            log.info("memory mode: upsert_user %s", user_id)
            return row
        try:
            from psycopg.types.json import Jsonb
            with self.checkout() as conn:
                conn.execute(
                    """
                    INSERT INTO feeder_users (id, handle, device_ids, created_at)
                    VALUES (%(id)s, %(handle)s, %(device_ids)s::jsonb, now())
                    ON CONFLICT (id) DO UPDATE SET
                      handle = COALESCE(EXCLUDED.handle, feeder_users.handle),
                      device_ids = (
                        SELECT jsonb_agg(DISTINCT elem)
                        FROM jsonb_array_elements(
                          feeder_users.device_ids || EXCLUDED.device_ids
                        ) AS elem
                      )
                    """,
                    {
                        "id": user_id,
                        "handle": row["handle"],
                        "device_ids": Jsonb(row["device_ids"]),
                    },
                )
                conn.commit()
            log.debug("upsert_user %s handle=%s", user_id, handle)
            return row
        except Exception as e:
            log.warning("upsert_user failed: %s", e)
            return row

    def upsert_session(self, session_id: str, user_id: str, workspace_key: Optional[str] = None, device_id: Optional[str] = None) -> dict[str, Any]:
        """Create or update session, ensure user exists."""
        self.upsert_user(user_id, device_id=device_id)
        if not session_id:
            session_id = str(uuid.uuid4())
        row = {
            "id": session_id,
            "user_id": user_id,
            "workspace_key": workspace_key,
            "device_id": device_id,
        }
        if self._dsn is None:
            log.info("memory mode: upsert_session %s for user %s", session_id, user_id)
            return row
        try:
            with self.checkout() as conn:
                conn.execute(
                    """
                    INSERT INTO feeder_sessions (id, user_id, workspace_key, device_id, created_at, last_seen_at)
                    VALUES (%(id)s, %(user_id)s, %(workspace_key)s, %(device_id)s, now(), now())
                    ON CONFLICT (id) DO UPDATE SET
                      last_seen_at = now(),
                      workspace_key = COALESCE(EXCLUDED.workspace_key, feeder_sessions.workspace_key),
                      device_id = COALESCE(EXCLUDED.device_id, feeder_sessions.device_id)
                    """,
                    row,
                )
                conn.commit()
            log.debug("upsert_session %s user=%s ws=%s", session_id, user_id, workspace_key)
            return row
        except Exception as e:
            log.warning("upsert_session failed: %s", e)
            return row

    def touch_session(self, session_id: str) -> bool:
        """Update last_seen_at. Debounced — heartbeats must not open a conn each tick."""
        if self._dsn is None:
            return True
        sid = str(session_id or "").strip()
        if not sid:
            return False
        now = time.monotonic()
        with self._touch_lock:
            last = self._touch_last.get(sid, 0.0)
            if now - last < _TOUCH_DEBOUNCE_S:
                return True  # recently touched; skip DB
            self._touch_last[sid] = now
            # Bound memory
            if len(self._touch_last) > 500:
                cutoff = now - _TOUCH_DEBOUNCE_S * 2
                self._touch_last = {k: v for k, v in self._touch_last.items() if v >= cutoff}
        try:
            with self.checkout() as conn:
                res = conn.execute(
                    "UPDATE feeder_sessions SET last_seen_at = now() WHERE id = %s",
                    (sid,),
                )
                return (res.rowcount or 0) > 0
        except Exception as e:
            pool_s = self._pool.stats() if self._pool else "nopool"
            log.warning(
                "touch_session failed: %s: %s [%s]",
                type(e).__name__,
                e or repr(e),
                pool_s,
            )
            return False

    def get_user_prefs(self, user_id: str) -> dict[str, Any]:
        """Return mutes, muted_authors, boosts for user."""
        if self._dsn is None:
            return {"mutes": [], "muted_authors": [], "boosts": []}
        try:
            with self.checkout() as conn:
                row = conn.execute(
                    """
                    SELECT mutes, muted_authors, boosts
                    FROM feeder_users WHERE id = %s
                    """,
                    (user_id,),
                ).fetchone()
                if row:
                    return {
                        "mutes": row.get("mutes") or [],
                        "muted_authors": row.get("muted_authors") or [],
                        "boosts": row.get("boosts") or [],
                    }
                return {"mutes": [], "muted_authors": [], "boosts": []}
        except Exception as e:
            log.warning("get_user_prefs failed: %s", e)
            return {"mutes": [], "muted_authors": [], "boosts": []}

    def add_mute_tokens(self, user_id: str, tokens: list[str]) -> None:
        """Append unique tokens to user's mutes."""
        if not tokens or self._dsn is None:
            return
        try:
            from psycopg.types.json import Jsonb
            with self.checkout() as conn:
                conn.execute(
                    """
                    INSERT INTO feeder_users (id, mutes)
                    VALUES (%s, %s::jsonb)
                    ON CONFLICT (id) DO UPDATE SET
                      mutes = (
                        SELECT jsonb_agg(DISTINCT elem)
                        FROM jsonb_array_elements(
                          feeder_users.mutes || EXCLUDED.mutes
                        ) AS elem
                      )
                    """,
                    (user_id, Jsonb(tokens)),
                )
                conn.commit()
            log.info("add_mute_tokens user=%s tokens=%s", user_id, tokens)
        except Exception as e:
            log.warning("add_mute_tokens failed: %s", e)

    def add_muted_author(self, user_id: str, handle: str) -> None:
        """Add author handle to muted_authors."""
        if not handle or self._dsn is None:
            return
        try:
            from psycopg.types.json import Jsonb
            with self.checkout() as conn:
                conn.execute(
                    """
                    INSERT INTO feeder_users (id, muted_authors)
                    VALUES (%s, %s::jsonb)
                    ON CONFLICT (id) DO UPDATE SET
                      muted_authors = (
                        SELECT jsonb_agg(DISTINCT elem)
                        FROM jsonb_array_elements(
                          feeder_users.muted_authors || EXCLUDED.muted_authors
                        ) AS elem
                      )
                    """,
                    (user_id, Jsonb([handle.lstrip("@")])),
                )
                conn.commit()
            log.info("add_muted_author user=%s handle=%s", user_id, handle)
        except Exception as e:
            log.warning("add_muted_author failed: %s", e)

    def upsert_moment(
        self,
        user_id: str,
        session_id: Optional[str] = None,
        workspace_key: Optional[str] = None,
        topic_tokens: list[str] | None = None,
        prompt_summary: Optional[str] = None,
        embedding: list[float] | None = None,
        mutes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Upsert live work moment for cohort matching."""
        if not user_id:
            return {}
        moment_id = f"mom-{user_id}-{session_id or 'global'}"[:60]
        row = {
            "id": moment_id,
            "user_id": user_id,
            "session_id": session_id,
            "workspace_key": workspace_key,
            "topic_tokens": topic_tokens or [],
            "prompt_summary": prompt_summary,
            "mutes": mutes or [],
        }
        if self._dsn is None:
            log.debug("memory upsert_moment for %s", user_id)
            return row
        try:
            from psycopg.types.json import Jsonb
            vec = _vec_literal(embedding)
            with self.checkout() as conn:
                conn.execute(
                    """
                    INSERT INTO moments (id, user_id, session_id, workspace_key, topic_tokens, prompt_summary, embedding, mutes, updated_at)
                    VALUES (%(id)s, %(user_id)s, %(session_id)s, %(workspace_key)s, %(topic_tokens)s::jsonb, %(prompt_summary)s, %(embedding)s::vector, %(mutes)s::jsonb, now())
                    ON CONFLICT (id) DO UPDATE SET
                      topic_tokens = EXCLUDED.topic_tokens,
                      prompt_summary = EXCLUDED.prompt_summary,
                      embedding = COALESCE(EXCLUDED.embedding, moments.embedding),
                      mutes = EXCLUDED.mutes,
                      updated_at = now()
                    """,
                    {
                        "id": moment_id,
                        "user_id": user_id,
                        "session_id": session_id,
                        "workspace_key": workspace_key,
                        "topic_tokens": Jsonb(row["topic_tokens"]),
                        "prompt_summary": prompt_summary or "",
                        "embedding": vec,
                        "mutes": Jsonb(row["mutes"]),
                    },
                )
                conn.commit()
            log.debug("upsert_moment id=%s user=%s tokens=%s", moment_id, user_id, len(row["topic_tokens"]))
            return row
        except Exception as e:
            log.warning("upsert_moment failed: %s", e)
            return row

    def find_similar_moments(
        self,
        embedding: list[float] | None = None,
        topic_tokens: list[str] | None = None,
        exclude_user_id: Optional[str] = None,
        limit: int = 8,
        max_age_hours: int = 6,
    ) -> list[dict[str, Any]]:
        """Find similar live moments for cohort. Prefer embedding cosine, fallback token overlap."""
        if self._dsn is None:
            return []
        try:
            with self.checkout() as conn:
                params = []
                sql = """
                    SELECT user_id, session_id, topic_tokens, prompt_summary,
                           (1 - (embedding <=> %s::vector)) as sim
                    FROM moments
                    WHERE updated_at > now() - (%s || ' hours')::interval
                """
                params.extend([_vec_literal(embedding) or "[0]", max_age_hours])
                if exclude_user_id:
                    sql += " AND user_id != %s"
                    params.append(exclude_user_id)
                sql += " ORDER BY embedding <=> %s::vector LIMIT %s"
                params.extend([_vec_literal(embedding) or "[0]", limit])
                rows = conn.execute(sql, params).fetchall()
                out = []
                for r in rows:
                    sim = float(r.get("sim") or 0.0)
                    if sim < 0.3 and topic_tokens:  # fallback token overlap
                        sim = self._token_overlap(r.get("topic_tokens") or [], topic_tokens)
                    out.append({
                        "user_id": r["user_id"],
                        "session_id": r.get("session_id"),
                        "topic_tokens": r.get("topic_tokens") or [],
                        "sim": round(sim, 3),
                    })
                return out[:limit]
        except Exception as e:
            log.warning("find_similar_moments failed: %s", e)
            return []

    def _token_overlap(self, a: list[str], b: list[str]) -> float:
        if not a or not b:
            return 0.0
        sa = set(str(t).lower() for t in a)
        sb = set(str(t).lower() for t in b)
        inter = len(sa & sb)
        return inter / max(len(sa | sb), 1)

    def items_engaged_by_users(
        self, user_ids: list[str], actions: list[str] | None = None, limit: int = 30, hours: int = 24
    ) -> list[dict[str, Any]]:
        """Items engaged by cohort users (from feedback + feed_items)."""
        if not user_ids:
            return []
        actions = actions or ["store", "context", "use"]
        if self._dsn is None:
            return []
        try:
            with self.checkout() as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT ON (fi.id)
                      fi.id, fi.title, fi.body_md, fi.provenance, fi.embedding,
                      fb.action, fb.meta
                    FROM feedback fb
                    JOIN feed_items fi ON fi.id = fb.item_id
                    WHERE fb.user_id = ANY(%s)
                      AND fb.action = ANY(%s)
                      AND fb.created_at > now() - (%s || ' hours')::interval
                    ORDER BY fi.id, fb.created_at DESC
                    LIMIT %s
                    """,
                    (user_ids, actions, hours, limit),
                ).fetchall()
                return [_row_to_item(dict(r)) for r in rows]
        except Exception as e:
            log.warning("items_engaged_by_users failed: %s", e)
            return []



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
