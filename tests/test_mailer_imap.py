from __future__ import annotations

from app import mailer

MAIL_CONFIG = {
    "email": "privacy.requests@example.de",
    "password": "secret",
    "imap_host": "imap.example.de",
    "imap_port": 993,
    "imap_ssl": True,
    "smtp_host": "smtp.example.de",
    "smtp_port": 465,
    "smtp_security": "ssl",
}


class FakeIMAP:
    def __init__(self, header_messages=None, full_messages=None):
        self.header_messages = header_messages or []
        self.full_messages = full_messages or []
        self.calls = []
        self.selected = None

    def select(self, mailbox="INBOX", readonly=False):
        self.selected = (mailbox, readonly)
        return "OK", [b"1"]

    def uid(self, command, *args):
        self.calls.append((command, args))
        if command == "search":
            joined = " ".join(str(a) for a in args)
            if "FROM" in joined:
                return "OK", [b"2"]
            return "OK", [b"1 2"]
        if command == "fetch":
            fetch_args = " ".join(str(a) for a in args)
            if "HEADER.FIELDS" in fetch_args:
                data = []
                for index, raw in enumerate(self.header_messages, start=1):
                    data.append((f"{index} (UID {index} BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {{{len(raw)}}}".encode(), raw))
                    data.append(b")")
                return "OK", data
            data = []
            for raw in self.full_messages:
                data.append((f"1 (UID 1 BODY[] {{{len(raw)}}}".encode(), raw))
                data.append(b")")
            return "OK", data
        return "OK", [b""]

    def logout(self):
        return "BYE", [b""]


def test_scan_mailbox_reads_only_headers(monkeypatch):
    headers = [
        "From: Amazon.de <versand@amazon.de>\r\nSubject: Ihre Bestellung\r\nDate: Mon, 01 Dec 2025 10:00:00 +0000\r\n\r\n".encode(),
        "From: Spotify <no-reply@spotify.com>\r\nSubject: Welcome to Spotify\r\nDate: Tue, 02 Dec 2025 10:00:00 +0000\r\n\r\n".encode(),
    ]
    fake = FakeIMAP(header_messages=headers)
    monkeypatch.setattr(mailer, "_imap_connect", lambda cfg: fake)
    logs = []
    result = mailer.scan_mailbox(MAIL_CONFIG, months=12, progress=logs.append)
    assert result["messages_found"] == 2
    assert result["messages_scanned"] == 2
    assert {a["domain"] for a in result["accounts"]} == {"amazon.de", "spotify.com"}
    assert fake.selected == ("INBOX", True)
    fetch_calls = [args for command, args in fake.calls if command == "fetch"]
    assert fetch_calls and "BODY.PEEK[HEADER.FIELDS" in " ".join(str(a) for a in fetch_calls[0])
    assert any("Processed 2 / 2" in line for line in logs)


def test_sync_replies_fetches_and_classifies(monkeypatch):
    raw = (
        "From: Datenschutz <datenschutz@11880.com>\r\n"
        "To: privacy.requests@example.de\r\n"
        "Subject: =?utf-8?b?QmVzdMOkdGlndW5nIGVyZm9yZGVybGljaA==?=\r\n"
        "Date: Mon, 22 Dec 2025 09:00:00 +0000\r\n"
        "Message-ID: <reply-abc@11880.com>\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        "Bitte bestätigen Sie Ihre E-Mail-Adresse über den Bestätigungslink."
    ).encode("utf-8")
    fake = FakeIMAP(full_messages=[raw])
    monkeypatch.setattr(mailer, "_imap_connect", lambda cfg: fake)
    active = [{"id": 7, "recipient_email": "datenschutz.solutions@11880.com", "sent_at": "2025-12-20T10:00:00+00:00"}]
    replies = mailer.sync_replies(MAIL_CONFIG, active, progress=lambda _m: None)
    assert len(replies) == 1
    reply = replies[0]
    assert reply["request_id"] == 7
    assert reply["from_addr"] == "datenschutz@11880.com"
    assert "Bestätigung" in reply["subject"]
    assert reply["classification"] == "verification"
    assert "Bestätigungslink" in reply["body"]
    assert reply["message_id"] == "<reply-abc@11880.com>"
    assert fake.selected == ("INBOX", True)
    fetch_call = [args for command, args in fake.calls if command == "fetch"][0]
    assert "BODY.PEEK[]" in " ".join(str(a) for a in fetch_call)
