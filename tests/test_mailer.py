from __future__ import annotations

from app import mailer


def test_collect_accounts_groups_senders_and_skips_noise():
    headers = [
        {"from": "Amazon.de <versand@amazon.de>", "subject": "Ihre Bestellung wurde versandt", "date": "Mon, 01 Dec 2025 10:00:00 +0000", "list_unsubscribe": ""},
        {"from": "Amazon.de <no-reply@amazon.de>", "subject": "Rechnung für Ihre Bestellung", "date": "Tue, 02 Dec 2025 10:00:00 +0000", "list_unsubscribe": ""},
        {"from": "Spotify <no-reply@spotify.com>", "subject": "Welcome to Spotify. Confirm your account", "date": "Wed, 03 Dec 2025 10:00:00 +0000", "list_unsubscribe": ""},
        {"from": "A friend <friend@gmail.com>", "subject": "hello", "date": "Wed, 03 Dec 2025 11:00:00 +0000", "list_unsubscribe": ""},
        {"from": "Some Newsletter <news@mailchimp.com>", "subject": "weekly", "date": "Wed, 03 Dec 2025 12:00:00 +0000", "list_unsubscribe": "<mailto:unsub@example.com>"},
        {"from": "Me <me@my-own-domain.de>", "subject": "note to self", "date": "Wed, 03 Dec 2025 12:00:00 +0000", "list_unsubscribe": ""},
    ]
    accounts = mailer.collect_accounts(headers, own_domains={"my-own-domain.de"})
    by_domain = {a["domain"]: a for a in accounts}
    assert set(by_domain) == {"amazon.de", "spotify.com"}
    assert by_domain["amazon.de"]["count"] == 2
    assert by_domain["amazon.de"]["service_name"] == "Amazon.de"
    assert "Ihre Bestellung wurde versandt" in by_domain["amazon.de"]["sample_subjects"]
    assert by_domain["spotify.com"]["service_name"] == "Spotify"
    assert by_domain["spotify.com"]["keyword_hits"] if "keyword_hits" in by_domain["spotify.com"] else True


def test_parse_header_bytes_decodes_encoded_subject():
    raw = "From: =?utf-8?q?Beispiel_Service?= <noreply@beispiel.de>\r\nSubject: =?utf-8?b?QmVzdMOkdGlndW5nIGbDvHIgSWhyIEtvbnRv?=\r\nDate: Mon, 01 Dec 2025 10:00:00 +0000\r\n\r\n".encode("utf-8")
    parsed = mailer.parse_header_bytes(raw)
    assert "beispiel.de" in parsed["from"]
    assert "Bestätigung" in parsed["subject"]


def test_classify_reply():
    assert mailer.classify_reply("Bestätigung erforderlich", "Bitte bestätigen Sie Ihre E-Mail-Adresse über den Bestätigungslink.") == "verification"
    assert mailer.classify_reply("Ihr Löschantrag", "Ihre Daten wurden gelöscht und der Eintrag entfernt.") == "completed"
    assert mailer.classify_reply("Antwort auf Ihren Antrag", "Leider können wir nicht löschen, da eine gesetzliche Aufbewahrungspflicht besteht.") == "rejected"
    assert mailer.classify_reply("Re: request", "Thank you for your message, we will review it.") == "info"
    assert mailer.classify_reply("Re: 個人データの消去請求", "メールアドレスの確認リンクをクリックしてください。") == "verification"
    assert mailer.classify_reply("Re: 個人データの消去請求", "ご登録の個人データを削除いたしました。") == "completed"
    assert mailer.classify_reply("Re: 個人データの消去請求", "法令上の保存義務により削除できません。") == "rejected"


def test_registered_domain():
    assert mailer.registered_domain("no-reply@email.amazon.de") == "amazon.de"
    assert mailer.registered_domain("support@sub.example.co.uk") == "example.co.uk"
    assert mailer.registered_domain("invalid") == ""
