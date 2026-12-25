"""Trademark risk checker with private risk dictionary, SQLite cache, and external API adapter."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx

from db import get_cached_trademark, init_db, set_cached_trademark

logger = logging.getLogger("etsy_guard.trademark")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
RISK_WORDS_PATH = DATA_DIR / "risk_words.json"
RISK_WORDS_EXAMPLE_PATH = DATA_DIR / "risk_words.example.json"

DISCLAIMER = "Disclaimer: Automated preliminary check based on public records, not legal advice."


def load_risk_words(path: Path | None = None) -> list[dict[str, Any]]:
    """Load private risk words JSON, falling back to risk_words.example.json if absent."""
    if path is not None:
        target = path
    elif RISK_WORDS_PATH.exists():
        target = RISK_WORDS_PATH
    elif RISK_WORDS_EXAMPLE_PATH.exists():
        logger.warning(
            "Private risk_words.json not found; falling back to %s",
            RISK_WORDS_EXAMPLE_PATH.name,
        )
        target = RISK_WORDS_EXAMPLE_PATH
    else:
        return []

    with target.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else []


def _normalize_nice_class(nice_class: str | None) -> str | None:
    """Normalize a Nice classification code to 3-digit zero-padded form (e.g. '25' -> '025')."""
    if not nice_class:
        return None
    digits = re.sub(r"\D", "", str(nice_class))
    if not digits:
        return None
    return digits.zfill(3)


def _match_local_risk_words(
    keyword: str,
    risk_words: list[dict[str, Any]],
    nice_class: str | None = None,
) -> dict[str, Any] | None:
    """Check if keyword matches any entry in the private high-risk trademark dictionary."""
    kw_lower = keyword.strip().lower()
    norm_class = _normalize_nice_class(nice_class)

    for entry in risk_words:
        term = str(entry.get("term", "")).strip().lower()
        if not term:
            continue
        pattern = r"\b" + re.escape(term) + r"s?\b"
        if kw_lower == term or re.search(pattern, kw_lower):
            entry_class = _normalize_nice_class(entry.get("class_code"))
            class_match = norm_class is None or entry_class == norm_class
            return {
                "keyword": keyword,
                "risk_level": entry.get("risk_level", "HIGH"),
                "matched_term": entry.get("term"),
                "category": entry.get("category", ""),
                "class_code": entry.get("class_code", ""),
                "class_match": class_match,
                "note": entry.get("note", ""),
                "safe_alternative": entry.get("safe_alternative", ""),
                "source": "private_risk_dictionary",
            }
    return None


def _is_valid_reg_number(reg_num: Any) -> bool:
    """Return True if registration number is non-empty and not all zeros (e.g. '0000000')."""
    s = str(reg_num or "").strip()
    return bool(s) and bool(s.strip("0"))


def _status_activity_rank(record: dict[str, Any]) -> int:
    """Rank USPTO status: 2 = active registered, 1 = live/pending, 0 = dead/abandoned."""
    status_raw = str(record.get("currentStatusCode") or record.get("status") or "").strip().lower()
    if any(dead_kw in status_raw for dead_kw in ("dead", "abandon", "cancel", "expir")):
        return 0

    digits = re.sub(r"\D", "", status_raw)
    if digits:
        code = int(digits)
        # USPTO dead/abandoned/cancelled codes: 602 (abandoned), 710/711 (cancelled), 900+ (expired/dead)
        if code in {602, 710, 711} or code >= 900:
            return 0
        # 700-899: registered / renewed active marks
        if 700 <= code < 900:
            return 2
        # 600-699 (other than 602): live pending/published applications
        if 600 <= code < 700:
            return 1

    if _is_valid_reg_number(record.get("registrationNumber")):
        return 2
    if "live" in status_raw or "active" in status_raw or "register" in status_raw:
        return 2
    return 1


def _rank_goalie_match(
    record: dict[str, Any],
    keyword_norm: str,
    norm_class: str | None,
) -> tuple[int, int, int, int]:
    """Sort key (descending) prioritizing exact literal match, active status, and Nice class."""
    mark_literal = str(
        record.get("markLiteral") or record.get("wordmark") or record.get("mark") or ""
    ).strip().lower()
    exact_match = 1 if mark_literal == keyword_norm else 0
    activity = _status_activity_rank(record)
    has_reg = 1 if _is_valid_reg_number(record.get("registrationNumber")) else 0

    classes = record.get("internationalClasses") or []
    norm_classes = {_normalize_nice_class(c) for c in classes if _normalize_nice_class(c)}
    class_match = 1 if (norm_class and norm_class in norm_classes) else 0

    return (exact_match, activity, class_match, has_reg)


async def query_external_trademark_api(
    keyword: str,
    nice_class: str | None = None,
) -> dict[str, Any]:
    """Adapter for external USPTO / Goalie IP API lookup with graceful fallback when unconfigured."""
    api_key = os.getenv("TRADEMARK_API_KEY", "").strip()
    api_url = os.getenv("TRADEMARK_API_URL", "").strip()

    if not api_key or not api_url:
        logger.info(
            "TRADEMARK_API_KEY or TRADEMARK_API_URL not set; degrading to local fallback for '%s'",
            keyword,
        )
        return {
            "keyword": keyword,
            "risk_level": "UNVERIFIED",
            "matched_term": None,
            "class_code": _normalize_nice_class(nice_class) or "",
            "note": "Not in local high-risk dictionary; external USPTO API not configured.",
            "safe_alternative": "",
            "source": "local_fallback_unverified",
            "external_api_configured": False,
        }

    endpoint = api_url.rstrip("/")
    if not endpoint.endswith("/api/v1/trademarks/search"):
        endpoint = f"{endpoint}/api/v1/trademarks/search"

    norm_class = _normalize_nice_class(nice_class)
    body: dict[str, Any] = {
        "markLiteral": keyword,
        "page": 1,
        "pageSize": 25,
    }
    if norm_class:
        body["internationalClasses"] = [norm_class]

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(endpoint, json=body, headers=headers)
            response.raise_for_status()
            payload = response.json()

        matches = payload.get("data") or payload.get("results") or payload.get("trademarks") or []
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        total_matches = int(meta.get("total", len(matches)))

        if matches:
            keyword_norm = keyword.strip().lower()
            ranked = sorted(
                matches,
                key=lambda rec: _rank_goalie_match(rec, keyword_norm, norm_class),
                reverse=True,
            )
            top = ranked[0]
            wordmark = str(
                top.get("markLiteral") or top.get("wordmark") or top.get("mark") or keyword
            ).strip()
            owner = top.get("ownerName") or top.get("owner") or "Unknown"
            status_code = str(top.get("currentStatusCode") or top.get("status") or "UNKNOWN")
            reg_num = str(top.get("registrationNumber") or "").strip()
            if not _is_valid_reg_number(reg_num):
                reg_num = ""
            serial_num = str(top.get("serialNumber") or "")
            classes = top.get("internationalClasses") or []
            matched_class = ", ".join(str(c) for c in classes) if classes else (norm_class or "")

            activity_rank = _status_activity_rank(top)
            risk_level = "HIGH" if activity_rank >= 2 else ("MEDIUM" if activity_rank == 1 else "LOW")

            return {
                "keyword": keyword,
                "risk_level": risk_level,
                "matched_term": wordmark,
                "owner": owner,
                "serial_number": serial_num,
                "registration_number": reg_num,
                "status_code": status_code,
                "class_code": matched_class,
                "total_matches": total_matches,
                "note": (
                    f"USPTO match found via Goalie IP ({total_matches} record(s); "
                    f"top match: '{wordmark}', owner: {owner}, status: {status_code})."
                ),
                "safe_alternative": "Consider replacing with a descriptive, non-branded phrase.",
                "source": "external_trademark_api",
                "external_api_configured": True,
            }

        return {
            "keyword": keyword,
            "risk_level": "LOW",
            "matched_term": None,
            "class_code": norm_class or "",
            "total_matches": 0,
            "note": "No matching USPTO trademark records found via Goalie IP API.",
            "safe_alternative": "",
            "source": "external_trademark_api",
            "external_api_configured": True,
        }
    except Exception as exc:
        logger.warning("External trademark API lookup failed for '%s': %s", keyword, exc)
        return {
            "keyword": keyword,
            "risk_level": "UNKNOWN",
            "matched_term": None,
            "class_code": norm_class or "",
            "note": f"External trademark API lookup failed ({exc.__class__.__name__}); please verify manually on USPTO TSDR.",
            "safe_alternative": "",
            "source": "external_api_error_fallback",
            "external_api_configured": True,
        }


async def check_trademark_risk(
    keywords: list[str] | str,
    nice_class: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Check one or more listing keywords against local risk dictionary, SQLite cache, and external API.

    Args:
        keywords: List of keywords/phrases (or comma-separated string) to check.
        nice_class: Optional Nice classification code (e.g., '025' for apparel).
        db_path: Optional SQLite DB path override (primarily for testing).

    Returns:
        Structured trademark risk assessment with mandatory legal disclaimer.
    """
    init_db(db_path)

    if isinstance(keywords, str):
        raw_list = [k.strip() for k in keywords.split(",") if k.strip()]
    else:
        raw_list = []
        for item in keywords:
            for part in str(item).split(","):
                cleaned = part.strip()
                if cleaned:
                    raw_list.append(cleaned)

    if not raw_list:
        return {
            "overall_risk": "LOW",
            "nice_class": _normalize_nice_class(nice_class),
            "checked_count": 0,
            "high_risk_count": 0,
            "results": [],
            "disclaimer": DISCLAIMER,
        }

    risk_words = load_risk_words()
    norm_class = _normalize_nice_class(nice_class)
    results: list[dict[str, Any]] = []

    for kw in raw_list:
        # 1. Check private local risk dictionary first (zero cost, instant)
        local_hit = _match_local_risk_words(kw, risk_words, norm_class)
        if local_hit is not None:
            results.append(local_hit)
            continue

        # 2. Check 30-day SQLite cache
        cache_key = f"{kw.lower()}::{norm_class or 'ALL'}"
        cached = get_cached_trademark(cache_key, db_path=db_path)
        if cached is not None:
            cached_copy = dict(cached)
            cached_copy["from_cache"] = True
            results.append(cached_copy)
            continue

        # 3. Call external API adapter (gracefully degrades if unconfigured)
        api_result = await query_external_trademark_api(kw, norm_class)
        api_result["from_cache"] = False

        # Cache successful external API lookups (avoid caching transient network errors or unconfigured mocks)
        if api_result.get("source") == "external_trademark_api":
            set_cached_trademark(cache_key, api_result, db_path=db_path)

        results.append(api_result)

    risk_levels = {r.get("risk_level", "UNVERIFIED") for r in results}
    if "EXTREME" in risk_levels:
        overall_risk = "EXTREME"
    elif "HIGH" in risk_levels:
        overall_risk = "HIGH"
    elif "MEDIUM" in risk_levels:
        overall_risk = "MEDIUM"
    elif "UNVERIFIED" in risk_levels:
        overall_risk = "UNVERIFIED"
    elif "UNKNOWN" in risk_levels:
        overall_risk = "UNKNOWN"
    else:
        overall_risk = "LOW"

    high_risk_count = sum(1 for r in results if r.get("risk_level") in {"HIGH", "EXTREME"})

    return {
        "overall_risk": overall_risk,
        "nice_class": norm_class,
        "checked_count": len(results),
        "high_risk_count": high_risk_count,
        "results": results,
        "disclaimer": DISCLAIMER,
    }
