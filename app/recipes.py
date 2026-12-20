"""Experimental broker search recipes.

Only public search result pages are requested. If a site shows a CAPTCHA, blocks
automated access, or needs a login, the scanner reports that and stops.
"""

from __future__ import annotations

import re

BLOCK_MARKERS = (
    "just a moment",
    "nur einen moment",
    "nur einen augenblick",
    "zugriff verweigert",
    "access denied",
    "captcha",
    "are you a robot",
    "verify you are human",
    "cf-chl",
    "attention required",
    "checking your browser",
    "überprüfung ihres browsers",
    "ddos-guard",
)

RECIPES: dict[str, dict] = {
    "radaris-de": {
        "broker_id": "radaris-de",
        "search_url": "https://radaris.de/profile/name/?q={query_plus}",
        "link_regex": r"/person/",
        "skip_regex": r"/(control|privacy|datenschutz|impressum|login|agb|faq|support)(/|$|\?)",
        "requires_name": True,
        "max_results": 8,
    },
    "yasni-de": {
        "broker_id": "yasni-de",
        "search_url": "https://www.yasni.de/q/{query_plus}",
        "link_regex": r"yasni\.de/",
        "skip_regex": r"/(datenschutz|privacy|impressum|agb|login|faq|about|kontakt|werbung|preise|ich-bin|registrieren|anmelden)(/|$|\?)|action=|ich-bin",
        "requires_name": True,
        "max_results": 8,
    },
    "dastelefonbuch": {
        "broker_id": "dastelefonbuch",
        "search_url": "https://www.dastelefonbuch.de/Suche/{query_plus}",
        "link_regex": r"dastelefonbuch\.de/",
        "skip_regex": r"/(datenschutz|privacy|impressum|agb|login|faq|about|kontakt|werbung|preise|hilfe|suche)(/|$|\?)",
        "requires_name": True,
        "max_results": 8,
    },
}

NAME_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def name_tokens(full_name: str) -> list[str]:
    return [token for token in NAME_SPLIT_RE.split((full_name or "").lower()) if len(token) >= 2]
