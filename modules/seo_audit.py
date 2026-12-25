"""Etsy SEO listing auditor: title, tags, prohibited terms, and trademark risk scan."""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Any

from modules.trademark import load_risk_words

logger = logging.getLogger("etsy_guard.seo_audit")

MAX_TITLE_LENGTH = 140
FRONT_WINDOW = 40
TARGET_TAG_COUNT = 13
MAX_TAG_LENGTH = 20

# Common Etsy policy / prohibited / restricted claims to flag
PROHIBITED_TERMS: list[tuple[str, str]] = [
    ("replica", "Counterfeit/replica goods violate Etsy's Intellectual Property & Handmade policies."),
    ("knockoff", "Imitation/knockoff terms trigger automated IP policy takedowns."),
    ("counterfeit", "Counterfeit items are strictly prohibited on Etsy."),
    ("cures cancer", "Unsubstantiated medical/disease cure claims violate Etsy & FDA policies."),
    ("treats anxiety", "Medical treatment claims are restricted on Etsy."),
    ("fda approved", "Do not claim FDA approval unless verified and legally permitted."),
    ("inspired by", "Using 'inspired by <brand>' still triggers trademark infringement claims on Etsy."),
]

STOP_WORDS = {
    "a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to", "with",
}


def _tokenize_words(text: str) -> list[str]:
    """Extract lowercase alphanumeric words from text."""
    return re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)?", text.lower())


def audit_seo_listing(
    title: str,
    tags: list[str],
    description: str = "",
) -> dict[str, Any]:
    """Audit an Etsy listing's title, 13 tags, and description for SEO quality and IP risks.

    Args:
        title: Listing title (Etsy max 140 characters).
        tags: List of listing tags (Etsy allows up to 13 tags, max 20 chars each).
        description: Full listing description text.

    Returns:
        Dictionary with 0-100 health_score, detailed findings, risk hits, and recommendations.
    """
    score = 100
    issues: list[dict[str, str]] = []
    recommendations: list[str] = []

    clean_title = (title or "").strip()
    title_len = len(clean_title)

    # --- 1. Title Length & Front 40 Characters Check ---
    if not clean_title:
        score -= 30
        issues.append({"area": "title", "severity": "HIGH", "message": "Title is empty."})
        recommendations.append("Write a descriptive title (80–140 characters) with your primary keyword in the first 40 characters.")
    else:
        if title_len > MAX_TITLE_LENGTH:
            score -= 15
            issues.append({
                "area": "title",
                "severity": "HIGH",
                "message": f"Title is {title_len} characters, exceeding Etsy's {MAX_TITLE_LENGTH}-character limit.",
            })
            recommendations.append(f"Trim title by {title_len - MAX_TITLE_LENGTH} characters to stay within 140 characters.")
        elif title_len < 40:
            score -= 10
            issues.append({
                "area": "title",
                "severity": "MEDIUM",
                "message": f"Title is short ({title_len} chars). You are leaving valuable search keywords unused.",
            })
            recommendations.append("Expand title to 80–135 characters using natural buyer search phrases.")

        first_40 = clean_title[:FRONT_WINDOW]
        front_words = [w for w in _tokenize_words(first_40) if w not in STOP_WORDS and len(w) > 1]
        front_counts = Counter(front_words)
        repeated_front = [w for w, c in front_counts.items() if c > 1]
        if repeated_front:
            score -= 10
            issues.append({
                "area": "title_first_40",
                "severity": "MEDIUM",
                "message": f"Repeated keywords in the first 40 characters: {', '.join(repeated_front)}.",
            })
            recommendations.append(
                "Avoid repeating words in the first 40 characters (the snippet shown in Etsy search results)."
            )

        # Check all-caps shouting
        alpha_chars = [c for c in clean_title if c.isalpha()]
        if alpha_chars and sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars) > 0.7:
            score -= 5
            issues.append({
                "area": "title",
                "severity": "LOW",
                "message": "Title is mostly ALL CAPS, which reduces click-through readability.",
            })
            recommendations.append("Use Title Case instead of ALL CAPS.")

    # --- 2. Tags Audit (13 tags, max 20 chars, non-empty, non-duplicate) ---
    raw_tags = tags if isinstance(tags, list) else []
    empty_tags = [i for i, t in enumerate(raw_tags) if not str(t).strip()]
    cleaned_tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    tag_count = len(cleaned_tags)

    if empty_tags:
        score -= min(10, len(empty_tags) * 3)
        issues.append({
            "area": "tags",
            "severity": "MEDIUM",
            "message": f"Found {len(empty_tags)} empty tag slot(s).",
        })

    if tag_count < TARGET_TAG_COUNT:
        missing = TARGET_TAG_COUNT - tag_count
        score -= min(15, missing * 2)
        issues.append({
            "area": "tags",
            "severity": "MEDIUM",
            "message": f"Only {tag_count}/{TARGET_TAG_COUNT} tags used ({missing} unused slots).",
        })
        recommendations.append(f"Fill all {TARGET_TAG_COUNT} tag slots with multi-word buyer search phrases.")
    elif tag_count > TARGET_TAG_COUNT:
        score -= 10
        issues.append({
            "area": "tags",
            "severity": "HIGH",
            "message": f"{tag_count} tags provided, exceeding Etsy's maximum of {TARGET_TAG_COUNT}.",
        })
        recommendations.append(f"Remove {tag_count - TARGET_TAG_COUNT} tags to fit Etsy's 13-tag limit.")

    overlong_tags = [t for t in cleaned_tags if len(t) > MAX_TAG_LENGTH]
    if overlong_tags:
        score -= min(15, len(overlong_tags) * 5)
        issues.append({
            "area": "tags",
            "severity": "HIGH",
            "message": f"{len(overlong_tags)} tag(s) exceed 20 characters: {', '.join(overlong_tags)}.",
        })
        recommendations.append("Shorten tags over 20 characters so Etsy accepts them without truncation.")

    lower_tags = [t.lower() for t in cleaned_tags]
    tag_counts = Counter(lower_tags)
    duplicate_tags = [t for t, c in tag_counts.items() if c > 1]
    if duplicate_tags:
        score -= min(15, len(duplicate_tags) * 5)
        issues.append({
            "area": "tags",
            "severity": "MEDIUM",
            "message": f"Duplicate tags detected: {', '.join(duplicate_tags)}.",
        })
        recommendations.append("Replace duplicate tags with distinct synonyms, occasions, or recipient keywords.")

    single_word_tags = [t for t in cleaned_tags if " " not in t]
    if cleaned_tags and len(single_word_tags) > max(4, len(cleaned_tags) // 2):
        score -= 5
        issues.append({
            "area": "tags",
            "severity": "LOW",
            "message": f"{len(single_word_tags)}/{len(cleaned_tags)} tags are single words.",
        })
        recommendations.append("Use multi-word long-tail phrases (e.g., 'linen baby romper') instead of single words.")

    # --- 3. High-Risk Trademark & Prohibited Words Scan ---
    combined_text = "\n".join([clean_title, " ".join(cleaned_tags), description or ""])
    combined_lower = combined_text.lower()

    risk_words = load_risk_words()
    trademark_hits: list[dict[str, Any]] = []
    for entry in risk_words:
        term = str(entry.get("term", "")).strip().lower()
        if not term:
            continue
        pattern = r"\b" + re.escape(term) + r"s?\b"
        if re.search(pattern, combined_lower):
            trademark_hits.append({
                "term": entry.get("term"),
                "risk_level": entry.get("risk_level", "HIGH"),
                "safe_alternative": entry.get("safe_alternative", ""),
                "note": entry.get("note", ""),
            })

    if trademark_hits:
        score -= min(35, len(trademark_hits) * 15)
        terms_str = ", ".join(h["term"] for h in trademark_hits)
        issues.append({
            "area": "trademark_risk",
            "severity": "HIGH",
            "message": f"High-risk trademarked term(s) detected in listing: {terms_str}.",
        })
        for hit in trademark_hits:
            alt = hit["safe_alternative"] or "a generic descriptive term"
            recommendations.append(f"Replace '{hit['term']}' with '{alt}' to reduce IP takedown risk.")

    prohibited_hits: list[dict[str, str]] = []
    for phrase, reason in PROHIBITED_TERMS:
        pattern = r"\b" + re.escape(phrase) + r"\b"
        if re.search(pattern, combined_lower):
            prohibited_hits.append({"term": phrase, "reason": reason})

    if prohibited_hits:
        score -= min(30, len(prohibited_hits) * 15)
        issues.append({
            "area": "policy_risk",
            "severity": "HIGH",
            "message": "Policy-restricted phrase(s) detected: " + ", ".join(p["term"] for p in prohibited_hits),
        })
        for p in prohibited_hits:
            recommendations.append(f"Remove '{p['term']}': {p['reason']}")

    health_score = max(0, min(100, score))

    if health_score >= 85:
        grade = "A"
    elif health_score >= 70:
        grade = "B"
    elif health_score >= 50:
        grade = "C"
    else:
        grade = "D"

    logger.debug("SEO audit complete: score=%d issues=%d tm_hits=%d", health_score, len(issues), len(trademark_hits))

    return {
        "health_score": health_score,
        "grade": grade,
        "title_analysis": {
            "length": title_len,
            "max_length": MAX_TITLE_LENGTH,
            "first_40_chars": clean_title[:FRONT_WINDOW],
        },
        "tags_analysis": {
            "valid_count": tag_count,
            "target_count": TARGET_TAG_COUNT,
            "overlong_tags": overlong_tags,
            "duplicate_tags": duplicate_tags,
            "single_word_count": len(single_word_tags),
        },
        "trademark_hits": trademark_hits,
        "prohibited_hits": prohibited_hits,
        "issues": issues,
        "recommendations": recommendations,
    }
