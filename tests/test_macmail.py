from __future__ import annotations

import sqlite3
import types
from datetime import datetime, timedelta, timezone

import pytest

from app import macmail

ACCOUNT_UUID = "AAAA1111-2222-3333-4444-555566667777"


def build_fake_mail_home(home):
    index_dir = home / "Library" / "Mail" / "V10" / "MailData"
    index_dir.mkdir(parents=True)
    index = sqlite3.connect(index_dir / "Envelope Index")
    index.executescript(
        """
        CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);
        CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY, address TEXT, comment TEXT);
        CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
        CREATE TABLE messages (
            ROWID INTEGER PRIMARY KEY, message_id INTEGER, global_message_id INTEGER,
            sender INTEGER, subject INTEGER, date_received INTEGER, mailbox INTEGER,
            deleted INTEGER DEFAULT 0
        );
        """
    )
    index.execute("INSERT INTO mailboxes(ROWID, url) VALUES (1, ?)", (f"imap://{ACCOUNT_UUID}/INBOX",))
    index.execute("INSERT INTO mailboxes(ROWID, url) VALUES (2, ?)", (f"imap://{ACCOUNT_UUID}/Sent",))
    index.execute("INSERT INTO addresses(ROWID, address, comment) VALUES (1, 'service@shop-example.de', 'Example Shop')")
    index.execute("INSERT INTO subjects(ROWID, subject) VALUES (1, 'Your order confirmation')")
    now = datetime.now(timezone.utc)
    recent = int((now - timedelta(days=2)).timestamp())
    old = int((now - timedelta(days=500)).timestamp())
    index.execute(
        "INSERT INTO messages(ROWID, message_id, global_message_id, sender, subject, date_received, mailbox, deleted) VALUES (1, 10, 100, 1, 1, ?, 1, 0)",
        (recent,),
    )
    index.execute(
        "INSERT INTO messages(ROWID, message_id, global_message_id, sender, subject, date_received, mailbox, deleted) VALUES (2, 11, 101, 1, 1, ?, 2, 0)",
        (recent,),
    )
    index.execute(
        "INSERT INTO messages(ROWID, message_id, global_message_id, sender, subject, date_received, mailbox, deleted) VALUES (3, 12, 102, 1, 1, ?, 1, 0)",
        (old,),
    )
    index.commit()
    index.close()

    payload = (
        "From: Example Shop <service@shop-example.de>\r\n"
        "To: erika@example.de\r\n"
        "Subject: Re: Request for erasure\r\n"
        "Date: Mon, 14 Dec 2026 10:00:00 +0000\r\n"
        "Message-ID: <reply-1@shop-example.de>\r\n"
        "In-Reply-To: <orig-1@example.de>\r\n"
        "\r\n"
        "Wir haben Ihre Daten gelöscht.\r\n"
    ).encode("utf-8")
    emlx_dir = (
        home / "Library" / "Mail" / "V10" / ACCOUNT_UUID / "INBOX.mbox" / "UUID" / "Data" / "Messages"
    )
    emlx_dir.mkdir(parents=True)
    (emlx_dir / "1.emlx").write_bytes(f"{len(payload)}\n".encode("ascii") + payload + b"\n<?xml version='1.0'?><plist/>")

    accounts_dir = home / "Library" / "Accounts"
    accounts_dir.mkdir(parents=True)
    accounts = sqlite3.connect(accounts_dir / "Accounts4.sqlite")
    accounts.execute(
        "CREATE TABLE ZACCOUNT (Z_PK INTEGER PRIMARY KEY, ZIDENTIFIER TEXT, ZPARENTACCOUNT INTEGER, ZUSERNAME TEXT, ZACCOUNTDESCRIPTION TEXT)"
    )
    accounts.execute(
        "INSERT INTO ZACCOUNT(Z_PK, ZIDENTIFIER, ZPARENTACCOUNT, ZUSERNAME, ZACCOUNTDESCRIPTION) VALUES (1, 'PARENT', NULL, 'erika@example.de', 'iCloud')"
    )
    accounts.execute(
        "INSERT INTO ZACCOUNT(Z_PK, ZIDENTIFIER, ZPARENTACCOUNT, ZUSERNAME, ZACCOUNTDESCRIPTION) VALUES (2, ?, 1, NULL, NULL)",
        (ACCOUNT_UUID,),
    )
    accounts.commit()
    accounts.close()


@pytest.fixture()
def fake_mail_home(tmp_path, monkeypatch):
    build_fake_mail_home(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_list_accounts_maps_mail_accounts_to_email_addresses(fake_mail_home):
    accounts = macmail.list_accounts()
    assert len(accounts) == 1
    assert accounts[0]["email"] == "erika@example.de"
    assert accounts[0]["description"] == "iCloud"
    assert accounts[0]["uuids"] == [ACCOUNT_UUID]
    assert macmail.emails() == ["erika@example.de"]


def test_scan_inboxes_reads_only_headers_from_inbox(fake_mail_home, monkeypatch):
    def fail_if_bodies_read(_path):
        raise AssertionError("scan_inboxes must not open message bodies")

    monkeypatch.setattr(macmail, "_parse_emlx", fail_if_bodies_read)
    result = macmail.scan_inboxes(months=12, progress=None)
    assert result["messages_found"] == 1
    assert result["messages_scanned"] == 1
    assert result["mail_accounts"] == ["erika@example.de"]
    assert len(result["accounts"]) == 1
    account = result["accounts"][0]
    assert account["domain"] == "shop-example.de"
    assert account["service_name"] == "Example Shop"
    assert account["count"] == 1
    assert account["sample_subjects"] == ["Your order confirmation"]


def test_sync_replies_reads_matching_emlx_and_classifies(fake_mail_home):
    now = datetime.now(timezone.utc)
    active = [{
        "id": 42,
        "recipient_email": "privacy@shop-example.de",
        "sent_at": (now - timedelta(days=3)).isoformat(timespec="seconds"),
    }]
    replies = macmail.sync_replies(active, since_days=30, progress=None)
    assert len(replies) == 1
    reply = replies[0]
    assert reply["request_id"] == 42
    assert reply["from_addr"] == "service@shop-example.de"
    assert reply["subject"] == "Re: Request for erasure"
    assert "gelöscht" in reply["body"]
    assert reply["message_id"] == "<reply-1@shop-example.de>"
    assert reply["in_reply_to"] == "<orig-1@example.de>"
    assert reply["classification"] == "completed"


def test_sync_replies_ignores_unrelated_senders(fake_mail_home):
    now = datetime.now(timezone.utc)
    active = [{
        "id": 1,
        "recipient_email": "privacy@other-example.de",
        "sent_at": (now - timedelta(days=1)).isoformat(timespec="seconds"),
    }]
    assert macmail.sync_replies(active, since_days=30, progress=None) == []


def test_send_email_passes_values_as_osascript_arguments(fake_mail_home, monkeypatch):
    captured: list[list[str]] = []

    def fake_run(argv, **kwargs):
        captured.append(argv)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(macmail.subprocess, "run", fake_run)
    sent = macmail.send_email(
        "erika@example.de",
        to_addr="privacy@shop-example.de",
        subject="Request",
        body_text="Bitte löschen Sie meine Daten.",
    )
    assert sent["from"] == "erika@example.de"
    assert sent["to"] == "privacy@shop-example.de"
    assert sent["message_id"].endswith("@example.de>")
    argv = captured[0]
    assert argv[:3] == ["/usr/bin/osascript", "-e", macmail.APPLESCRIPT_SEND]
    assert argv[3:] == ["erika@example.de", "privacy@shop-example.de", "Request", "Bitte löschen Sie meine Daten."]


def test_send_email_translates_automation_permission_error(fake_mail_home, monkeypatch):
    def fake_run(argv, **kwargs):
        return types.SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="execution error: Not authorized to send Apple events to Mail. (-1743)",
        )

    monkeypatch.setattr(macmail.subprocess, "run", fake_run)
    with pytest.raises(macmail.MacMailError) as excinfo:
        macmail.send_email("erika@example.de", to_addr="a@example.de", subject="Hi", body_text="Body")
    assert "Automation" in str(excinfo.value)


def test_missing_mail_data_explains_what_to_do(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(macmail.MacMailError) as excinfo:
        macmail.list_accounts()
    assert "Apple Mail data was found" in str(excinfo.value)
