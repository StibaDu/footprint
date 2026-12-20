from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

SUPPORTED_LANGUAGES = ("de", "en", "ja")
LANGUAGE_LABELS = {"de": "German", "en": "English", "ja": "Japanese"}

GERMAN_TLDS = ("de", "at", "ch", "li")
JAPAN_TLDS = ("jp",)

KANA_RE = re.compile(r"[\u3040-\u30ff]")
TOKEN_RE = re.compile(r"[a-zäöüß]+")

# Distinctive words for a lightweight language hint when the target has no
# country-code domain and no declared page language. Used only for subjects,
# page titles and snippets; the user can always rewrite a draft.
GERMAN_WORDS = frozenset(
    """
    aber alle allen als auch auf aus bei bitte das dass dem den der deren des dich die dies diese
    diesem diesen dieser dieses dir du durch ein eine einem einen einer eines er es eure euer für
    gegen habe haben hat ihre ihr ihrem ihren ihrer ihres ihnen ist kein keine keinen können konto
    kontos löschen bestellung rechnung versandt wurde wurden willkommen sehr geehrte geehrter wir
    sie sind nicht und von vom vor zum zur über datenschutz personenbezogene personenbezogenen
    auskunft antrag nachricht kündigung schließen entfernen gespeichert dein deine deinem deinen
    deiner neue neues neuen neuer dokument dokumente verfügbar einzahlung zahlung erhalten sendung
    paket lieferung vertrag mahnung aktualisierung benachrichtigung bestätigen bestätigung daten
    angaben termin antwort anfrage angebot gutschein versand zugestellt abholung sicherheit passwort
    """.split()
)

ENGLISH_WORDS = frozenset(
    """
    about account and are been but can confirm confirmation data delete deleted email for from has
    have hello here how into our please privacy record records request right the their them there
    these this want welcome will with would you your yours order orders shipping security alert
    sign new message subscription update available notification verify verification password team
    support received thanks thank happy
    """.split()
)


def normalize_language(value: str | None, default: str = "") -> str:
    """Map a language or locale tag to de/en/ja, or return *default*."""
    raw = (value or "").strip().lower().replace("_", "-")
    if not raw:
        return default
    if raw.startswith("de"):
        return "de"
    if raw.startswith("ja") or raw.startswith("jp"):
        return "ja"
    if raw.startswith("en"):
        return "en"
    return default


def _hostname(value: str) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw and "/" not in raw:
        raw = raw.rsplit("@", 1)[-1]
    elif "://" in raw:
        raw = urlparse(raw).hostname or ""
    else:
        raw = raw.split("/", 1)[0]
        if raw.count(":") == 1:
            raw = raw.split(":", 1)[0]
    return raw.strip(".")


def language_from_domain(value: str) -> str:
    """Infer de/ja from a country-code domain; return "" for generic domains."""
    host = _hostname(value)
    if not host or "." not in host:
        return ""
    for suffix in JAPAN_TLDS:
        if host == suffix or host.endswith("." + suffix):
            return "ja"
    for suffix in GERMAN_TLDS:
        if host == suffix or host.endswith("." + suffix):
            return "de"
    return ""


def detect_text_language(text: str) -> str:
    """Detect German, English or Japanese from short headers/titles/snippets.

    Returns "" when the text does not contain a strong signal.
    """
    if not text:
        return ""
    if KANA_RE.search(text):
        return "ja"
    lowered = text.lower()
    tokens = TOKEN_RE.findall(lowered)
    if not tokens:
        return ""
    german_tokens = [token for token in tokens if token in GERMAN_WORDS]
    english_tokens = [token for token in tokens if token in ENGLISH_WORDS]
    german = len(german_tokens)
    english = len(english_tokens)
    if any(char in lowered for char in "äöüß"):
        german += 1
    if german >= 2 and german > english:
        return "de"
    if english >= 2 and english > german:
        return "en"
    if german == 1 and english == 0 and (
        any(char in lowered for char in "äöüß") or any(len(token) >= 5 for token in german_tokens)
    ):
        return "de"
    if english == 1 and german == 0 and any(len(token) >= 5 for token in english_tokens):
        return "en"
    return ""


def language_for_broker(broker: dict[str, Any]) -> str:
    """Pick the letter language for a catalog broker.

    email_languages in the catalog is authoritative. German wins when offered
    alongside English (matching the previous catalog behaviour), then Japanese,
    then English. Brokers that only list other languages get English.
    """
    email_languages = [str(item).strip().lower() for item in (broker.get("email_languages") or [])]
    if "de" in email_languages:
        return "de"
    if "ja" in email_languages:
        return "ja"
    if "en" in email_languages:
        return "en"
    preferred = normalize_language(str(broker.get("preferred_language") or ""), "")
    if preferred and not email_languages:
        return preferred
    for value in (broker.get("website"), broker.get("email")):
        detected = language_from_domain(str(value or ""))
        if detected:
            return detected
    headquarters = str(broker.get("headquarters") or "").strip().upper()
    if headquarters == "JP":
        return "ja"
    if headquarters in {"DE", "AT", "CH"}:
        return "de"
    return "en"


def language_for_site(
    domain_or_url: str,
    *,
    declared: str = "",
    text: str = "",
    fallback: str = "en",
) -> str:
    """Pick a letter language for an account or custom website.

    Order: country-code domain (.jp / .de, .at, .ch, .li), declared page
    language, short-text heuristic, then the profile fallback language.
    """
    detected = language_from_domain(domain_or_url)
    if detected:
        return detected
    detected = normalize_language(declared, "")
    if detected:
        return detected
    detected = detect_text_language(text)
    if detected:
        return detected
    return normalize_language(fallback, "en")
