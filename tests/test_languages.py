from __future__ import annotations

from app import languages, templates_text

PROFILE = {
    "full_name": "Erika Mustermann",
    "aliases": ["Erika Musterfrau"],
    "emails": ["erika@example.de"],
    "phones": ["+49 30 1234567"],
    "addresses": ["Musterstraße 1, 10115 Berlin"],
    "city": "Berlin",
    "date_of_birth": "1985-04-12",
    "disclose_dob": True,
    "language": "de",
}


def test_domain_country_detection():
    assert languages.language_from_domain("amazon.de") == "de"
    assert languages.language_from_domain("https://shop.example.at/konto") == "de"
    assert languages.language_from_domain("https://www.example.ch/") == "de"
    assert languages.language_from_domain("expy.jp") == "ja"
    assert languages.language_from_domain("https://shop.example.co.jp/profile") == "ja"
    assert languages.language_from_domain("support@example.jp") == "ja"
    assert languages.language_from_domain("trip.com") == ""


def test_short_text_language_detection():
    assert languages.detect_text_language("ご注文ありがとうございます") == "ja"
    assert languages.detect_text_language("Ihre Bestellung wurde versandt") == "de"
    assert languages.detect_text_language("Rechnung für Ihre Bestellung") == "de"
    assert languages.detect_text_language("Welcome to Spotify. Confirm your account") == "en"
    assert languages.detect_text_language("Your order confirmation") == "en"
    assert languages.detect_text_language("Example Service 123") == ""


def test_broker_language_selection():
    assert languages.language_for_broker({"email_languages": ["de", "en"]}) == "de"
    assert languages.language_for_broker({"email_languages": ["en"]}) == "en"
    assert languages.language_for_broker({"email_languages": ["ja", "en"]}) == "ja"
    # Brokers that only list unsupported languages fall back to English.
    assert languages.language_for_broker({"email_languages": ["fr"]}) == "en"
    # Without an explicit email language, website/email TLD and HQ decide.
    assert languages.language_for_broker({"email_languages": [], "website": "https://example.jp"}) == "ja"
    assert languages.language_for_broker({"email_languages": [], "website": "https://example.de"}) == "de"
    assert languages.language_for_broker({"email_languages": [], "headquarters": "JP"}) == "ja"


def test_site_language_priority():
    assert languages.language_for_site("example.jp", declared="en", text="Hello there", fallback="de") == "ja"
    assert languages.language_for_site("example.com", declared="ja-JP", text="Hello", fallback="de") == "ja"
    assert languages.language_for_site("example.com", text="Ihre Bestellung wurde versandt", fallback="en") == "de"
    assert languages.language_for_site("example.com", text="Welcome to your account", fallback="de") == "en"
    assert languages.language_for_site("example.com", text="Example 123", fallback="ja") == "ja"


def test_japanese_broker_letter():
    broker = {
        "id": "example-jp",
        "name": "Example株式会社",
        "email_languages": ["ja"],
        "identifiers": ["name", "address", "birthDate"],
        "categories": [],
    }
    letter = templates_text.broker_request(PROFILE, broker, reply_email="erika@example.de")
    assert letter["language"] == "ja"
    assert "個人データの消去請求（GDPR第17条）" in letter["subject"]
    body = letter["body"]
    assert "ご担当者様" in body
    assert "Example株式会社" in body
    assert "（GDPR）第17条" in body
    assert "GDPR第21条2項" in body
    assert "GDPR第19条" in body
    assert "- 氏名: Erika Mustermann" in body
    assert "- 旧氏名・別表記: Erika Musterfrau" in body
    assert "- 住所: Musterstraße 1, 10115 Berlin" in body
    assert "- メールアドレス: erika@example.de" in body
    assert "- 生年月日: 1985-04-12" in body
    assert "GDPR第17条（消去）" in letter["legal_basis"]

    forced_en = templates_text.broker_request(PROFILE, broker, language="en")
    assert forced_en["language"] == "en"
    assert "Request for erasure of personal data under Article 17 GDPR" in forced_en["subject"]
    assert "- Name: Erika Mustermann" in forced_en["body"]


def test_japanese_custom_account_and_followup_letters():
    custom = templates_text.custom_request(
        PROFILE,
        site_name="Example",
        url="https://example.jp/profile/erika",
        language="ja",
        reply_email="erika@example.de",
    )
    assert custom["language"] == "ja"
    assert "https://example.jp/profile/erika" in custom["body"]
    assert "- 対象URL: https://example.jp/profile/erika" in custom["body"]

    account = templates_text.account_deletion_request(
        PROFILE,
        service_name="Expy",
        domain="expy.jp",
        language="ja",
        account_emails=["erika@example.jp"],
    )
    assert "アカウント削除および個人データの消去請求" in account["subject"]
    assert "Expy（expy.jp）" in account["body"]
    assert "- アカウントのメールアドレス: erika@example.de, erika@example.jp" in account["body"]
    assert "契約解除・アカウント削除" in account["legal_basis"]

    followup = templates_text.followup_body(PROFILE, "Expy", "2026-12-01T10:00:00+00:00", "ja")
    assert "2026-12-01" in followup
    assert "GDPR第12条3項" in followup
    assert "Expy" in followup
    assert templates_text.followup_subject("ja", "アカウント削除") == "督促：アカウント削除"
    assert templates_text.followup_subject("de", "Antrag") == "Erinnerung: Antrag"
    assert templates_text.followup_subject("en", "Request") == "Reminder: Request"
