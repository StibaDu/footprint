from __future__ import annotations

import pytest

from app import scanner
from app.recipes import RECIPES

PROFILE = {
    "full_name": "Erika Mustermann",
    "aliases": [],
    "emails": ["erika@example.de"],
    "phones": ["+49 30 1234567"],
    "addresses": ["Musterstraße 1, 10115 Berlin"],
    "city": "Berlin",
    "language": "de",
}

HOME_HTML = """
<html><head><title>Erika Mustermann – Beispiel</title></head>
<body>
  <h1>Erika Mustermann</h1>
  <p>E-Mail: erika@example.de, Telefon: +49 30 1234567</p>
  <p>Anschrift: Musterstraße 1, 10115 Berlin</p>
  <a href="/datenschutz">Datenschutz</a>
  <a href="/impressum">Impressum</a>
</body></html>
"""

PRIVACY_HTML = """
<html><body>
  <h1>Datenschutz</h1>
  <p>Fragen zum Datenschutz: Datenschutzbeauftragter, datenschutz@beispiel.de</p>
  <p>Allgemeiner Kontakt: info@beispiel.de</p>
</body></html>
"""


def test_validate_public_url_blocks_local_addresses():
    with pytest.raises(scanner.FetchError):
        scanner.validate_public_url("http://127.0.0.1:8000/")
    with pytest.raises(scanner.FetchError):
        scanner.validate_public_url("http://[::1]/")
    with pytest.raises(scanner.FetchError):
        scanner.validate_public_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(scanner.FetchError):
        scanner.normalize_url("file:///etc/passwd")


def test_analyze_custom_url_discovers_contact(monkeypatch):
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if "datenschutz" in url:
            return ("https://beispiel.de/datenschutz", PRIVACY_HTML, "text/html")
        if "impressum" in url:
            return ("https://beispiel.de/impressum", "<html><body>Impressum info@beispiel.de</body></html>", "text/html")
        return ("https://beispiel.de/profil/erika", HOME_HTML, "text/html")

    monkeypatch.setattr(scanner, "safe_fetch", fake_fetch)
    result = scanner.analyze_custom_url("https://beispiel.de/profil/erika", PROFILE)
    assert result["fetch_error"] == ""
    assert result["page_title"] == "Erika Mustermann – Beispiel"
    assert set(result["matched"]) >= {"Name", "Email", "Phone", "Address"}
    assert result["contact_email"] == "datenschutz@beispiel.de"
    assert result["contact_page"].endswith("/datenschutz")
    assert "datenschutz@beispiel.de" in result["contact_candidates"]
    assert calls[0] == "https://beispiel.de/profil/erika"


def test_pick_best_email_prefers_privacy_role():
    emails = ["info@example.de", "privacy@example.de", "noreply@example.de"]
    assert scanner.pick_best_email(emails, "https://example.de") == "privacy@example.de"


def test_extract_recipe_results_filters_names_and_detects_blocks():
    html = """
    <html><body>
      <a href="/person/Erika/Mustermann/Berlin/12345">Erika Mustermann, Berlin</a>
      <a href="/person/Max/Mustermann/Hamburg/99999">Max Mustermann, Hamburg</a>
      <a href="/datenschutz">Datenschutz</a>
    </body></html>
    """
    results, blocked = scanner.extract_recipe_results(html, "https://radaris.de/person/Erika/Mustermann/", PROFILE, RECIPES["radaris-de"])
    assert blocked is False
    assert [r["url"] for r in results] == ["https://radaris.de/person/Erika/Mustermann/Berlin/12345"]

    blocked_results, blocked_flag = scanner.extract_recipe_results("<html><body>Just a moment...</body></html>", "https://example.de/", PROFILE, RECIPES["radaris-de"])
    assert blocked_results == []
    assert blocked_flag is True

    german_block = "<html><head><title>Nur einen Moment…</title></head><body>Überprüfung Ihres Browsers</body></html>"
    blocked_results, blocked_flag = scanner.extract_recipe_results(german_block, "https://www.dastelefonbuch.de/Suche/Erika+Mustermann", PROFILE, RECIPES["dastelefonbuch"])
    assert blocked_results == []
    assert blocked_flag is True

    yasni_html = """
    <html><body>
      <a href="http://www.yasni.de/ich-bin?name=Erika+Mustermann&wpci">Ich bin Erika Mustermann</a>
      <a href="https://www.yasni.de/erika+mustermann/person+information">Erika Mustermann – Person</a>
    </body></html>
    """
    results, blocked = scanner.extract_recipe_results(yasni_html, "https://www.yasni.de/erika+mustermann/person+information", PROFILE, RECIPES["yasni-de"])
    assert blocked is False
    assert [r["url"] for r in results] == ["https://www.yasni.de/erika+mustermann/person+information"]


def test_check_breaches_parses_xposedornot_response(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "ExposedBreaches": {
                    "breaches_details": [
                        {
                            "breach": "OlderBreach",
                            "xposed_data": "Email addresses;Passwords",
                            "xposed_records": 100,
                            "verified": "Yes",
                            "xposed_date": "2020",
                            "added": "2020-01-01T00:00:00+00:00",
                            "domain": "old.example",
                            "details": "Older breach.",
                            "password_risk": "high",
                            "industry": "Retail",
                        },
                        {
                            "breach": "NewerBreach",
                            "xposed_data": "Email addresses",
                            "xposed_records": "2500",
                            "verified": "No",
                            "xposed_date": "2025",
                            "added": "2025-05-01T00:00:00+00:00",
                            "domain": "new.example",
                            "details": "Newer breach.",
                            "password_risk": "unknown",
                            "industry": "Tech",
                        },
                    ]
                }
            }

    calls = {}

    def fake_get(url, headers=None, timeout=None):
        calls["url"] = url
        calls["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(scanner.httpx, "get", fake_get)
    breaches = scanner.check_breaches("erika@example.de")
    assert calls["url"] == "https://api.xposedornot.com/v1/breach-analytics?email=erika%40example.de"
    assert [b["Name"] for b in breaches] == ["NewerBreach", "OlderBreach"]
    newest = breaches[0]
    assert newest["PwnCount"] == 2500
    assert newest["DataClasses"] == ["Email addresses"]
    assert newest["IsVerified"] is False
    assert breaches[1]["IsVerified"] is True
    assert breaches[1]["Domain"] == "old.example"


def test_check_breaches_returns_empty_when_not_found(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {"ExposedBreaches": None, "BreachesSummary": {"site": ""}}

    monkeypatch.setattr(scanner.httpx, "get", lambda *a, **k: FakeResponse())
    assert scanner.check_breaches("nobody@example.de") == []


def test_analyze_custom_url_detects_declared_japanese_language(monkeypatch):
    html = """<html lang="ja"><head><title>プロフィール</title></head><body><h1>山田太郎</h1></body></html>"""
    monkeypatch.setattr(scanner, "safe_fetch", lambda url, **kwargs: (url, html, "text/html"))
    result = scanner.analyze_custom_url("https://example.com/profile", PROFILE)
    assert result["page_language"] == "ja"


def test_analyze_custom_url_detects_german_text_without_lang_attribute(monkeypatch):
    html = """<html><head><title>Erika Mustermann</title></head><body><p>Ihre Bestellung wurde versandt.</p></body></html>"""
    monkeypatch.setattr(scanner, "safe_fetch", lambda url, **kwargs: (url, html, "text/html"))
    result = scanner.analyze_custom_url("https://example.com/profile", PROFILE)
    assert result["page_language"] == "de"
