from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import CATALOG_DIR

DE_JURISDICTIONS = {"DE"}


def _pick_text(value: Any, language: str = "en") -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get(language) or value.get("en") or value.get("de") or next(iter(value.values()), "")
    return ""


def _normalize(raw: dict[str, Any]) -> dict[str, Any]:
    removal = raw.get("removal") or {}
    jurisdictions = [str(j).upper() for j in (raw.get("jurisdictions") or [])]
    email = (removal.get("email") or "").strip()
    email_languages = [str(lang).lower() for lang in (removal.get("emailLanguages") or [])]
    if "de" in email_languages:
        preferred_language = "de"
    elif "ja" in email_languages:
        preferred_language = "ja"
    elif "en" in email_languages or not email_languages:
        preferred_language = "en"
    else:
        preferred_language = email_languages[0]
    form_url = removal.get("formUrl") or None
    automation = raw.get("automation") or ("email" if email else "assisted")
    in_de = "DE" in jurisdictions
    in_eu = "EU" in jurisdictions or in_de
    return {
        "id": raw["id"],
        "name": raw.get("name") or raw["id"],
        "legal_name": raw.get("legalName") or "",
        "website": raw.get("website") or "",
        "categories": raw.get("categories") or [],
        "audience": raw.get("audience") or "consumers",
        "jurisdictions": jurisdictions,
        "headquarters": raw.get("headquarters") or "",
        "summary": _pick_text(raw.get("summary"), "en"),
        "summary_de": _pick_text(raw.get("summary"), "de"),
        "data_categories": raw.get("dataCategories") or [],
        "email": email,
        "email_languages": email_languages,
        "preferred_language": preferred_language,
        "form_url": form_url,
        "postal": removal.get("postal") or "",
        "identifiers": removal.get("identifiers") or [],
        "optional_identifiers": removal.get("optionalIdentifiers") or [],
        "agents": removal.get("agents") or "unclear",
        "identity_check": removal.get("identityCheck") or "unknown",
        "notes": _pick_text(removal.get("notes"), "en"),
        "notes_de": _pick_text(removal.get("notes"), "de"),
        "automation": automation,
        "status": raw.get("status") or "active",
        "sources": raw.get("sources") or [],
        "verified_at": raw.get("verifiedAt") or "",
        "in_de": in_de,
        "in_eu": in_eu,
        "relevance": 0 if in_de else (1 if in_eu else 3),
        "has_email": bool(email),
        "is_credit": "credit-bureau" in (raw.get("categories") or []),
    }


@lru_cache(maxsize=4)
def _load_catalog(directory: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    brokers: dict[str, dict[str, Any]] = {}
    categories: set[str] = set()
    for path in sorted(Path(directory).glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        broker = _normalize(raw)
        brokers[broker["id"]] = broker
        categories.update(broker["categories"])
    return brokers, sorted(categories)


def all_brokers() -> list[dict[str, Any]]:
    brokers, _ = _load_catalog(str(CATALOG_DIR))
    return sorted(brokers.values(), key=lambda b: (b["relevance"], b["name"].lower()))


def get_broker(broker_id: str) -> dict[str, Any] | None:
    brokers, _ = _load_catalog(str(CATALOG_DIR))
    return brokers.get(broker_id)


def all_categories() -> list[str]:
    _, categories = _load_catalog(str(CATALOG_DIR))
    return list(categories)


def filter_brokers(
    *,
    query: str = "",
    scope: str = "de",
    category: str = "",
    automation: str = "",
    email_only: bool = False,
    include_credit: bool = True,
    exclude_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    q = query.strip().lower()
    exclude_ids = exclude_ids or set()
    results: list[dict[str, Any]] = []
    for broker in all_brokers():
        if broker["status"] != "active":
            continue
        if broker["id"] in exclude_ids:
            continue
        if scope == "de" and not broker["in_eu"]:
            continue
        if scope == "de_only" and not broker["in_de"]:
            continue
        if scope == "email" and not broker["has_email"]:
            continue
        if category and category not in broker["categories"]:
            continue
        if automation and broker["automation"] != automation:
            continue
        if email_only and not broker["has_email"]:
            continue
        if not include_credit and broker["is_credit"]:
            continue
        if q:
            haystack = " ".join(
                [
                    broker["name"],
                    broker["legal_name"],
                    broker["id"],
                    broker["website"],
                    broker["summary"],
                    broker["summary_de"],
                    " ".join(broker["categories"]),
                    " ".join(broker["jurisdictions"]),
                ]
            ).lower()
            if q not in haystack:
                continue
        results.append(broker)
    return results


def catalog_stats() -> dict[str, int]:
    brokers = all_brokers()
    active = [b for b in brokers if b["status"] == "active"]
    return {
        "total": len(active),
        "eu": sum(1 for b in active if b["in_eu"]),
        "de": sum(1 for b in active if b["in_de"]),
        "email_all": sum(1 for b in active if b["has_email"]),
        "email_eu": sum(1 for b in active if b["in_eu"] and b["has_email"]),
        "email_de": sum(1 for b in active if b["in_de"] and b["has_email"]),
    }
