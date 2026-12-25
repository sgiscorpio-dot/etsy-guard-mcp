"""Storage layer for trademark caching, daily usage tracking, and Creem API keys.

Uses SQLite when `libsqlite3` is available (local dev, Docker, VPS) and automatically
falls back to a thread-safe JSON file store on minimal distroless runtimes (such as
Cloud Run `--no-build` base images without `libsqlite3.so.0`).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import sqlite3

    HAS_SQLITE = True
except ImportError:
    sqlite3 = None  # type: ignore[assignment]
    HAS_SQLITE = False

logger = logging.getLogger("etsy_guard.db")

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "etsy_guard.db"
_JSON_LOCK = threading.Lock()


def get_db_path() -> Path:
    """Return the configured database file path."""
    env_path = os.getenv("DB_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return DEFAULT_DB_PATH


def _resolve_path(db_path: Path | str | None = None) -> Path:
    return Path(db_path) if db_path is not None else get_db_path()


# ---------------------------------------------------------------------------
# Pure-Python JSON Fallback Store (used when libsqlite3 is unavailable)
# ---------------------------------------------------------------------------


def _json_store_path(db_path: Path | str | None = None) -> Path:
    base = _resolve_path(db_path)
    return base if base.suffix == ".json" else base.with_suffix(base.suffix + ".json")


def _load_json_store(db_path: Path | str | None = None) -> dict[str, Any]:
    path = _json_store_path(db_path)
    if not path.exists():
        return {"trademark_cache": {}, "usage_log": {}, "api_keys": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("trademark_cache", {})
            data.setdefault("usage_log", {})
            data.setdefault("api_keys", {})
            return data
    except Exception as exc:
        logger.warning("Failed to load JSON store at %s: %s", path, exc)
    return {"trademark_cache": {}, "usage_log": {}, "api_keys": {}}


def _save_json_store(data: dict[str, Any], db_path: Path | str | None = None) -> None:
    path = _json_store_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# SQLite Connection & Initialization
# ---------------------------------------------------------------------------


def get_connection(db_path: Path | str | None = None) -> Any:
    """Open a SQLite connection with row_factory enabled."""
    if not HAS_SQLITE:
        raise RuntimeError("sqlite3 is not available in this runtime environment.")
    path = _resolve_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path | str | None = None) -> None:
    """Initialize required tables (SQLite) or JSON backing store (fallback)."""
    if not HAS_SQLITE:
        with _JSON_LOCK:
            path = _json_store_path(db_path)
            if not path.exists():
                _save_json_store({"trademark_cache": {}, "usage_log": {}, "api_keys": {}}, db_path)
        logger.info("JSON fallback store initialized at %s (libsqlite3 unavailable)", _json_store_path(db_path))
        return

    with get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trademark_cache (
                keyword TEXT PRIMARY KEY,
                result_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_log (
                user_key TEXT NOT NULL,
                date_str TEXT NOT NULL,
                call_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_key, date_str)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                api_key TEXT PRIMARY KEY,
                creem_subscription_id TEXT,
                customer_email TEXT,
                plan TEXT NOT NULL DEFAULT 'pro',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_api_keys_creem_sub_id
            ON api_keys (creem_subscription_id)
            """
        )
        conn.commit()
    logger.info("SQLite database initialized at %s", db_path or get_db_path())


# ---------------------------------------------------------------------------
# Trademark Cache Helpers
# ---------------------------------------------------------------------------


def get_cached_trademark(
    keyword: str,
    ttl_days: int | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return cached trademark result if present and within TTL."""
    normalized = keyword.strip().lower()
    if ttl_days is None:
        ttl_days = int(os.getenv("TRADEMARK_CACHE_DAYS", "30"))

    if not HAS_SQLITE:
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            entry = store["trademark_cache"].get(normalized)
        if not entry:
            return None
        updated_str = entry.get("updated_at", "")
        result_obj = entry.get("result")
        try:
            updated_at = datetime.fromisoformat(updated_str)
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        if datetime.now(timezone.utc) - updated_at > timedelta(days=ttl_days):
            return None
        return result_obj if isinstance(result_obj, dict) else None

    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT result_json, updated_at FROM trademark_cache WHERE keyword = ?",
            (normalized,),
        ).fetchone()

    if row is None:
        return None

    try:
        updated_at = datetime.fromisoformat(row["updated_at"])
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
    except ValueError:
        logger.warning("Invalid updated_at timestamp for cached keyword '%s'", normalized)
        return None

    if datetime.now(timezone.utc) - updated_at > timedelta(days=ttl_days):
        logger.debug("Cache expired for keyword '%s'", normalized)
        return None

    try:
        return json.loads(row["result_json"])
    except json.JSONDecodeError:
        logger.warning("Corrupted cache JSON for keyword '%s'", normalized)
        return None


def set_cached_trademark(
    keyword: str,
    result: dict[str, Any],
    db_path: Path | str | None = None,
) -> None:
    """Upsert a trademark lookup result in the cache."""
    normalized = keyword.strip().lower()
    now_iso = datetime.now(timezone.utc).isoformat()

    if not HAS_SQLITE:
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            store["trademark_cache"][normalized] = {"result": result, "updated_at": now_iso}
            _save_json_store(store, db_path)
        return

    payload = json.dumps(result, ensure_ascii=False)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO trademark_cache (keyword, result_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(keyword) DO UPDATE SET
                result_json = excluded.result_json,
                updated_at = excluded.updated_at
            """,
            (normalized, payload, now_iso),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Daily Usage Log Helpers
# ---------------------------------------------------------------------------


def increment_usage(
    user_key: str,
    date_str: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    """Atomically increment and return daily call count for a user_key."""
    if date_str is None:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if not HAS_SQLITE:
        key = f"{user_key}::{date_str}"
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            count = int(store["usage_log"].get(key, 0)) + 1
            store["usage_log"][key] = count
            _save_json_store(store, db_path)
            return count

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO usage_log (user_key, date_str, call_count)
            VALUES (?, ?, 1)
            ON CONFLICT(user_key, date_str) DO UPDATE SET
                call_count = usage_log.call_count + 1
            """,
            (user_key, date_str),
        )
        row = conn.execute(
            "SELECT call_count FROM usage_log WHERE user_key = ? AND date_str = ?",
            (user_key, date_str),
        ).fetchone()
        conn.commit()

    return int(row["call_count"]) if row else 1


def get_usage_count(
    user_key: str,
    date_str: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    """Return current daily call count for a user_key."""
    if date_str is None:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if not HAS_SQLITE:
        key = f"{user_key}::{date_str}"
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            return int(store["usage_log"].get(key, 0))

    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT call_count FROM usage_log WHERE user_key = ? AND date_str = ?",
            (user_key, date_str),
        ).fetchone()

    return int(row["call_count"]) if row else 0


# ---------------------------------------------------------------------------
# API Keys Helpers (Creem Billing)
# ---------------------------------------------------------------------------


def upsert_api_key(
    api_key: str,
    creem_subscription_id: str | None = None,
    customer_email: str | None = None,
    plan: str = "pro",
    status: str = "active",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Insert or update an API key record in the api_keys table."""
    now_iso = datetime.now(timezone.utc).isoformat()

    if not HAS_SQLITE:
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            existing = store["api_keys"].get(api_key) or {}
            record = {
                "api_key": api_key,
                "creem_subscription_id": creem_subscription_id or existing.get("creem_subscription_id"),
                "customer_email": customer_email or existing.get("customer_email"),
                "plan": plan,
                "status": status,
                "created_at": existing.get("created_at") or now_iso,
                "updated_at": now_iso,
            }
            store["api_keys"][api_key] = record
            _save_json_store(store, db_path)
            return dict(record)

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO api_keys (
                api_key, creem_subscription_id, customer_email, plan, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(api_key) DO UPDATE SET
                creem_subscription_id = COALESCE(excluded.creem_subscription_id, api_keys.creem_subscription_id),
                customer_email = COALESCE(excluded.customer_email, api_keys.customer_email),
                plan = excluded.plan,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (api_key, creem_subscription_id, customer_email, plan, status, now_iso, now_iso),
        )
        row = conn.execute(
            "SELECT * FROM api_keys WHERE api_key = ?",
            (api_key,),
        ).fetchone()
        conn.commit()
    return dict(row) if row else {}


def get_api_key_record(
    api_key: str,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Fetch an API key record by api_key."""
    if not HAS_SQLITE:
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            rec = store["api_keys"].get(api_key)
            return dict(rec) if isinstance(rec, dict) else None

    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE api_key = ?",
            (api_key,),
        ).fetchone()
    return dict(row) if row else None


def get_api_key_by_subscription(
    creem_subscription_id: str,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Fetch an API key record by Creem subscription ID."""
    if not HAS_SQLITE:
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            matches = [
                rec
                for rec in store["api_keys"].values()
                if isinstance(rec, dict) and rec.get("creem_subscription_id") == creem_subscription_id
            ]
        if not matches:
            return None
        matches.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return dict(matches[0])

    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE creem_subscription_id = ? ORDER BY created_at DESC LIMIT 1",
            (creem_subscription_id,),
        ).fetchone()
    return dict(row) if row else None


def set_subscription_keys_status(
    creem_subscription_id: str,
    status: str,
    db_path: Path | str | None = None,
) -> int:
    """Update status for all API keys associated with a Creem subscription ID."""
    now_iso = datetime.now(timezone.utc).isoformat()

    if not HAS_SQLITE:
        count = 0
        with _JSON_LOCK:
            store = _load_json_store(db_path)
            for rec in store["api_keys"].values():
                if isinstance(rec, dict) and rec.get("creem_subscription_id") == creem_subscription_id:
                    rec["status"] = status
                    rec["updated_at"] = now_iso
                    count += 1
            if count:
                _save_json_store(store, db_path)
        return count

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE api_keys
            SET status = ?, updated_at = ?
            WHERE creem_subscription_id = ?
            """,
            (status, now_iso, creem_subscription_id),
        )
        conn.commit()
        return int(cursor.rowcount)
