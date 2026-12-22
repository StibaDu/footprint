from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from app import catalog, service
from app.db import get_conn, get_request, list_requests, set_setting, upsert_exposure


def create_profile(client, **overrides):
    data = {
        "full_name": "Erika Mustermann",
        "aliases": "Erika Musterfrau",
        "date_of_birth": "1985-04-12",
        "emails": "erika@example.de\nerika.old@example.org",
        "phones": "+49 30 1234567",
        "addresses": "Musterstraße 1, 10115 Berlin",
        "city": "Berlin",
        "language": "de",
    }
    data.update(overrides)
    return client.post("/profile", data=data, follow_redirects=False)


def test_catalog_has_germany_focus():
    stats = catalog.catalog_stats()
    assert stats["total"] == 463
    assert stats["eu"] == 179
    assert stats["de"] == 48
    assert stats["email_eu"] == 167
    broker = catalog.get_broker("11880-de")
    assert broker["email"] == "datenschutz.solutions@11880.com"
    assert broker["preferred_language"] == "de"
    assert broker["in_eu"] is True
    assert broker["in_de"] is True
    assert len(catalog.filter_brokers(scope="de")) == 179
    assert len([b for b in catalog.filter_brokers(scope="de", email_only=True)]) == 167


def test_start_screen_explains_how_it_works(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "Take your data back, one clear decision at a time." in page.text
    assert "Create your encrypted profile" in page.text
    for phrase in (
        "Four steps from",
        "Create your private profile",
        "Find where you appear",
        "Decide what stays online",
        "Send, follow up, confirm",
        "Your data stays on this Mac",
        "What Footprint does not pretend to do",
    ):
        assert phrase in page.text
    assert 'href="/profile"' in page.text
    assert "Good to see you" not in page.text

    welcome = client.get("/welcome")
    assert welcome.status_code == 200
    assert "Create your encrypted profile" in welcome.text

    profile_page = client.get("/profile")
    assert "First step" in profile_page.text
    assert "See how Footprint works" in profile_page.text

    create_profile(client)
    after = client.get("/")
    assert "Good to see you, Erika." in after.text
    assert "Four steps from" not in after.text

    welcome_after = client.get("/welcome")
    assert welcome_after.status_code == 200
    assert "Open your overview" in welcome_after.text
    assert "guided tour" in welcome_after.text


def test_dashboard_profile_and_security(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Create your encrypted profile" in response.text
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]

    response = create_profile(client)
    assert response.status_code == 303
    page = client.get("/")
    assert "Good to see you, Erika." in page.text
    assert "179" in page.text

    # Cross-origin writes are blocked.
    blocked = client.post("/profile", data={"full_name": "X"}, headers={"Origin": "https://evil.example"})
    assert blocked.status_code == 403


def test_queue_review_edit_and_send_with_mock_smtp(client, monkeypatch):
    create_profile(client)
    response = client.post("/catalog/queue", data={"broker_ids": ["11880-de", "personensuche-de"]}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/requests?status=draft")

    page = client.get("/requests?status=draft")
    assert page.status_code == 200
    assert "11880.com" in page.text
    assert "Personensuche.de" in page.text
    assert "Draft" in page.text

    with get_conn() as conn:
        reqs = [r for r in list_requests(conn) if r["kind"] == "broker_removal"]
    assert len(reqs) == 2
    req = next(r for r in reqs if r["target_name"] == "11880.com")
    detail = client.get(f"/requests/{req['id']}")
    assert detail.status_code == 200
    assert "Antrag auf Löschung personenbezogener Daten" in detail.text
    assert "datenschutz.solutions@11880.com" in detail.text
    assert "Musterstraße 1, 10115 Berlin" in detail.text
    # DOB is not included unless explicitly enabled for a broker that lists it.
    assert "1985-04-12" not in req["body"]

    # Sending without a mailbox must fail safely and leave the request as draft.
    failed = client.post(f"/requests/{req['id']}/send", follow_redirects=False)
    assert failed.status_code == 303
    assert "err=" in failed.headers["location"]
    with get_conn() as conn:
        assert get_request(conn, req["id"])["status"] == "draft"

    set_setting("mail_config", {
        "email": "privacy.requests@example.de",
        "display_name": "Erika Mustermann",
        "imap_host": "imap.example.de",
        "imap_port": 993,
        "imap_ssl": True,
        "smtp_host": "smtp.example.de",
        "smtp_port": 465,
        "smtp_security": "ssl",
        "username": "privacy.requests@example.de",
        "password": "secret-app-password",
        "scan_months": 12,
    })
    sent_calls = []

    def fake_send(config, *, to_addr, subject, body_text, in_reply_to="", extra_headers=None):
        sent_calls.append({"to": to_addr, "subject": subject, "body": body_text, "in_reply_to": in_reply_to})
        message_id = f"<test-message-{len(sent_calls)}@example.de>"
        return {"message_id": message_id, "to": to_addr, "from": config["email"]}

    monkeypatch.setattr(service.mailer, "send_email", fake_send)
    sent = client.post(f"/requests/{req['id']}/send", follow_redirects=False)
    assert sent.status_code == 303
    assert "msg=" in sent.headers["location"]
    assert len(sent_calls) == 1
    assert sent_calls[0]["to"] == "datenschutz.solutions@11880.com"
    with get_conn() as conn:
        updated = get_request(conn, req["id"])
    assert updated["status"] == "sent"
    assert updated["sent_at"]
    assert updated["follow_up_at"]
    assert updated["message_id"] == "<test-message-1@example.de>"

    prepared = client.post(f"/requests/{req['id']}/followup/prepare", follow_redirects=False)
    assert prepared.status_code == 303
    with get_conn() as conn:
        updated = get_request(conn, req["id"])
    assert updated["metadata"]["follow_up_ready"] is True
    assert "Erinnerung" not in updated["metadata"]["follow_up_body"]
    assert "Art. 12 Abs. 3 DSGVO" in updated["metadata"]["follow_up_body"]

    follow = client.post(f"/requests/{req['id']}/followup/send", data={"body": updated["metadata"]["follow_up_body"]}, follow_redirects=False)
    assert follow.status_code == 303
    assert len(sent_calls) == 2
    assert sent_calls[1]["in_reply_to"] == "<test-message-1@example.de>"
    with get_conn() as conn:
        updated = get_request(conn, req["id"])
        messages = service.list_request_messages(conn, req["id"])
    assert updated["status"] == "awaiting"
    assert len(messages) == 2



def test_delete_draft_restores_exposure_and_rejects_sent(client, monkeypatch):
    create_profile(client)
    monkeypatch.setattr(service.scanner, "analyze_custom_url", lambda url, profile: {})
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        exp_id, _ = upsert_exposure(
            conn,
            profile_id=profile["id"],
            source_type="account",
            source_id="delete-me.de",
            source_name="Delete Me",
            title="Account at Delete Me",
            url="https://delete-me.de",
            details={"sample_subjects": ["Ihre Bestellung wurde versandt"], "category": "shopping"},
        )
    decision = client.post(f"/exposures/{exp_id}/decision", data={"action": "remove"}, follow_redirects=False)
    request_id = int(decision.headers["location"].split("/requests/")[1].split("?")[0])
    with get_conn() as conn:
        assert conn.execute("SELECT status FROM exposures WHERE id = ?", (exp_id,)).fetchone()["status"] == "requested"

    detail = client.get(f"/requests/{request_id}")
    assert "Delete draft" in detail.text
    assert f'action="/requests/{request_id}/delete"' in detail.text

    deleted = client.post(f"/requests/{request_id}/delete", follow_redirects=False)
    assert deleted.status_code == 303
    assert deleted.headers["location"].startswith("/requests?status=draft")
    assert "msg=" in deleted.headers["location"]
    with get_conn() as conn:
        assert get_request(conn, request_id) is None
        assert conn.execute("SELECT status FROM exposures WHERE id = ?", (exp_id,)).fetchone()["status"] == "remove"

    inbox = client.get("/inbox?status=open&type=account")
    assert "Account at Delete Me" in inbox.text
    assert "Delete account" in inbox.text

    client.post("/catalog/queue", data={"broker_ids": ["11880-de"]}, follow_redirects=False)
    with get_conn() as conn:
        broker_req = next(r for r in list_requests(conn) if r["kind"] == "broker_removal")
    client.post(f"/requests/{broker_req['id']}/mark_sent", data={"note": "sent manually"}, follow_redirects=False)
    blocked = client.post(f"/requests/{broker_req['id']}/delete", follow_redirects=False)
    assert blocked.status_code == 303
    assert "err=" in blocked.headers["location"]
    with get_conn() as conn:
        assert get_request(conn, broker_req["id"]) is not None


def test_bulk_delete_drafts_only(client):
    create_profile(client)
    client.post("/catalog/queue", data={"broker_ids": ["11880-de", "personensuche-de"]}, follow_redirects=False)
    with get_conn() as conn:
        reqs = list_requests(conn)
    assert len(reqs) == 2
    page = client.get("/requests?status=draft")
    assert "Delete selected drafts" in page.text
    assert ">Delete</button>" in page.text

    sent_id = reqs[0]["id"]
    draft_id = reqs[1]["id"]
    client.post(f"/requests/{sent_id}/mark_sent", data={"note": "sent manually"}, follow_redirects=False)
    response = client.post("/requests/bulk_delete", data={"ids": [str(sent_id), str(draft_id)]}, follow_redirects=False)
    assert response.status_code == 303
    assert "msg=" in response.headers["location"]
    assert "err=" in response.headers["location"]
    with get_conn() as conn:
        assert get_request(conn, draft_id) is None
        assert get_request(conn, sent_id) is not None


def test_inbox_bulk_keep_selection_and_multi_select_markup(client):
    create_profile(client)
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        exp_ids = []
        for idx in range(3):
            exp_id, _ = upsert_exposure(
                conn,
                profile_id=profile["id"],
                source_type="account",
                source_id=f"bulk-keep-{idx}.example",
                source_name=f"Bulk Keep {idx}",
                title=f"Account at Bulk Keep {idx}",
                url=f"https://bulk-keep-{idx}.example",
                details={"message_count": 1, "sample_subjects": ["Hello"]},
            )
            exp_ids.append(exp_id)

    page = client.get("/inbox?status=open&type=account")
    assert 'id="inbox-bulk-form"' in page.text
    assert 'action="/inbox/bulk_decision"' in page.text
    assert 'data-check-all="exposure_ids"' in page.text
    assert "Select all in this view" in page.text
    assert "3 actionable" in page.text
    assert "Keep selected" in page.text
    assert "Draft requests" in page.text
    for exp_id in exp_ids:
        assert f'name="exposure_ids" value="{exp_id}"' in page.text

    response = client.post(
        "/inbox/bulk_decision",
        data={
            "action": "keep",
            "exposure_ids": [str(exp_ids[0]), str(exp_ids[1])],
            "return_to": "/inbox?status=open&type=account",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/inbox?status=open&type=account")
    assert "msg=" in response.headers["location"]
    with get_conn() as conn:
        statuses = {row["id"]: row["status"] for row in conn.execute("SELECT id, status FROM exposures").fetchall()}
        assert list_requests(conn) == []
    assert statuses[exp_ids[0]] == "keep"
    assert statuses[exp_ids[1]] == "keep"
    assert statuses[exp_ids[2]] == "new"

    after = client.get("/inbox?status=open&type=account")
    assert f'name="exposure_ids" value="{exp_ids[0]}"' not in after.text
    assert f'name="exposure_ids" value="{exp_ids[2]}"' in after.text
    assert "1 actionable" in after.text


def test_inbox_bulk_remove_creates_drafts_and_skips_breaches(client):
    create_profile(client)
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        broker1, _ = upsert_exposure(
            conn, profile_id=profile["id"], source_type="broker", source_id="11880-de", source_name="11880.com",
            title="Listing on 11880.com", url="https://11880.com/p/1", details={"matched": ["Name"]},
        )
        broker2, _ = upsert_exposure(
            conn, profile_id=profile["id"], source_type="broker", source_id="personensuche-de", source_name="Personensuche.de",
            title="Listing on Personensuche.de", url="https://personensuche.de/p/2", details={"matched": ["Name"]},
        )
        breach, _ = upsert_exposure(
            conn, profile_id=profile["id"], source_type="breach", source_id="breach-1", source_name="Example Breach",
            title="Breach at Example", url="", details={"email": "erika@example.de", "breach_name": "Example"},
        )

    response = client.post(
        "/inbox/bulk_decision",
        data={
            "action": "remove",
            "exposure_ids": [str(broker1), str(broker2), str(breach)],
            "return_to": "/inbox?status=open",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/requests?status=draft")
    assert "msg=" in response.headers["location"]
    assert "err=" in response.headers["location"]
    with get_conn() as conn:
        reqs = list_requests(conn)
        statuses = {row["id"]: row["status"] for row in conn.execute("SELECT id, status FROM exposures").fetchall()}
    assert {r["exposure_id"] for r in reqs} == {broker1, broker2}
    assert all(r["status"] == "draft" for r in reqs)
    assert statuses[broker1] == "requested"
    assert statuses[broker2] == "requested"
    assert statuses[breach] == "new"


def test_inbox_bulk_auto_send_and_batch_limit(client, monkeypatch):
    from urllib.parse import parse_qs, urlparse

    create_profile(client, auto_send_removal="1")
    set_setting("mail_config", {
        "email": "privacy.requests@example.de", "display_name": "Erika Mustermann", "imap_host": "x", "imap_port": 993,
        "imap_ssl": True, "smtp_host": "y", "smtp_port": 465, "smtp_security": "ssl",
        "username": "privacy.requests@example.de", "password": "pw", "scan_months": 12,
    })
    sent_calls = []

    def fake_send(config, *, to_addr, subject, body_text, in_reply_to="", extra_headers=None):
        sent_calls.append({"to": to_addr, "subject": subject})
        return {"message_id": f"<bulk-auto-{len(sent_calls)}@example.de>", "to": to_addr, "from": config["email"]}

    monkeypatch.setattr(service.mailer, "send_email", fake_send)

    def fail_live_lookup(*args, **kwargs):
        raise AssertionError("batch remove must not run live website lookups")

    monkeypatch.setattr(service.scanner, "analyze_custom_url", fail_live_lookup)
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        broker1, _ = upsert_exposure(
            conn, profile_id=profile["id"], source_type="broker", source_id="11880-de", source_name="11880.com",
            title="Listing on 11880.com", url="https://11880.com/p/1", details={"matched": ["Name"]},
        )
        broker2, _ = upsert_exposure(
            conn, profile_id=profile["id"], source_type="broker", source_id="personensuche-de", source_name="Personensuche.de",
            title="Listing on Personensuche.de", url="https://personensuche.de/p/2", details={"matched": ["Name"]},
        )
        manual, _ = upsert_exposure(
            conn, profile_id=profile["id"], source_type="account", source_id="manual-only.example", source_name="Manual Only",
            title="Account at Manual Only", url="https://manual-only.example", details={"privacy_email": ""},
        )

    inbox = client.get("/inbox?status=open")
    assert "Remove &amp; send" in inbox.text
    response = client.post(
        "/inbox/bulk_decision",
        data={
            "action": "remove",
            "exposure_ids": [str(broker1), str(manual), str(broker2)],
            "return_to": "/inbox?status=open",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/requests?status=draft")
    query = parse_qs(urlparse(location).query)
    msg = query.get("msg", [""])[0]
    assert "1 draft request(s)" in msg
    assert "sent 2 request(s)" in msg
    assert len(sent_calls) == 2
    with get_conn() as conn:
        reqs = list_requests(conn)
    assert sorted(r["status"] for r in reqs) == ["draft", "sent", "sent"]
    manual_req = next(r for r in reqs if r["target_name"] == "Manual Only")
    assert manual_req["channel"] == "manual"
    assert manual_req["recipient_email"] == ""

    # Auto-send refuses an oversized batch before creating or sending anything.
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        many_ids = []
        for idx in range(26):
            exp_id, _ = upsert_exposure(
                conn, profile_id=profile["id"], source_type="account", source_id=f"bulk-limit-{idx}.example",
                source_name=f"Limit {idx}", title=f"Account at Limit {idx}", url=f"https://bulk-limit-{idx}.example",
                details={"privacy_email": "privacy@example.com"},
            )
            many_ids.append(exp_id)
        before_requests = len(list_requests(conn))
    blocked = client.post(
        "/inbox/bulk_decision",
        data={"action": "remove", "exposure_ids": [str(exp_id) for exp_id in many_ids]},
        follow_redirects=False,
    )
    assert blocked.status_code == 303
    assert blocked.headers["location"].startswith("/inbox")
    assert "err=" in blocked.headers["location"]
    assert len(sent_calls) == 2
    with get_conn() as conn:
        assert len(list_requests(conn)) == before_requests
        statuses = [row["status"] for row in conn.execute("SELECT status FROM exposures WHERE id IN (%s)" % ",".join("?" * len(many_ids)), many_ids).fetchall()]
    assert set(statuses) == {"new"}


def test_inbox_decision_keep_and_custom_url_flow(client, monkeypatch):
    create_profile(client)

    def fake_fetch(url, **kwargs):
        if "datenschutz" in url:
            return ("https://beispiel.de/datenschutz", "<html><body>Datenschutz: datenschutz@beispiel.de</body></html>", "text/html")
        return (
            "https://beispiel.de/profil/erika",
            """
            <html><head><title>Erika Mustermann – Beispielprofil</title></head>
            <body><h1>Erika Mustermann</h1><p>erika@example.de, +49 30 1234567, Musterstraße 1, 10115 Berlin</p>
            <a href="/datenschutz">Datenschutz</a></body></html>
            """,
            "text/html",
        )

    monkeypatch.setattr("app.scanner.safe_fetch", fake_fetch)
    added = client.post("/discover/custom", data={"url": "https://beispiel.de/profil/erika"}, follow_redirects=False)
    assert added.status_code == 303
    assert "msg=" in added.headers["location"]
    inbox = client.get("/inbox?status=all&type=custom")
    assert "Erika Mustermann – Beispielprofil" in inbox.text
    assert "datenschutz@beispiel.de" in inbox.text

    with get_conn() as conn:
        exposure = dict(conn.execute("SELECT * FROM exposures WHERE source_type = 'custom'").fetchone())
    decision = client.post(f"/exposures/{exposure['id']}/decision", data={"action": "remove"}, follow_redirects=False)
    assert decision.status_code == 303
    assert decision.headers["location"].startswith("/requests/")
    request_id = int(decision.headers["location"].split("/requests/")[1].split("?")[0])
    detail = client.get(f"/requests/{request_id}")
    assert detail.status_code == 200
    assert "Aufforderung zur Löschung personenbezogener Daten" in detail.text
    assert "datenschutz@beispiel.de" in detail.text
    assert "https://beispiel.de/profil/erika" in detail.text

    # Keep decision creates no request and is remembered.
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        exp_id, created = upsert_exposure(conn, profile_id=profile["id"], source_type="broker", source_id="11880-de", source_name="11880.com", title="Test listing", url="https://11880.com/test", details={"matched": ["Name"]})
    assert created is True
    keep = client.post(f"/exposures/{exp_id}/decision", data={"action": "keep"}, follow_redirects=False)
    assert keep.status_code == 303
    with get_conn() as conn:
        row = conn.execute("SELECT status FROM exposures WHERE id = ?", (exp_id,)).fetchone()
    assert row["status"] == "keep"


def test_account_finding_delete_and_manual_send(client, monkeypatch):
    create_profile(client)
    monkeypatch.setattr(service.scanner, "analyze_custom_url", lambda url, profile: {})
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        exp_id, _ = upsert_exposure(
            conn,
            profile_id=profile["id"],
            source_type="account",
            source_id="spotify.com",
            source_name="Spotify",
            title="Account at Spotify",
            url="https://spotify.com",
            details={"message_count": 5, "sample_subjects": ["Welcome to Spotify"], "category": "media"},
        )
    page = client.get("/inbox?type=account")
    assert "Account at Spotify" in page.text
    assert "Delete account" in page.text
    decision = client.post(f"/exposures/{exp_id}/decision", data={"action": "remove"}, follow_redirects=False)
    assert decision.status_code == 303
    request_id = int(decision.headers["location"].split("/requests/")[1].split("?")[0])
    with get_conn() as conn:
        req = get_request(conn, request_id)
    assert req["kind"] == "account_deletion"
    assert req["channel"] == "manual"
    assert req["language"] == "en"
    assert "Account deletion" in req["subject"]
    assert "Spotify" in req["body"]
    marked = client.post(f"/requests/{request_id}/mark_sent", data={"note": "Used the account settings page"}, follow_redirects=False)
    assert marked.status_code == 303
    with get_conn() as conn:
        req = get_request(conn, request_id)
    assert req["status"] == "sent"
    detail = client.get(f"/requests/{request_id}")
    assert "Used the account settings page" in detail.text or "Marked as sent manually" in detail.text



def test_japanese_account_custom_requests_and_rewrite(client, monkeypatch):
    create_profile(client)
    monkeypatch.setattr(service.scanner, "analyze_custom_url", lambda url, profile: {})
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        account_exp, _ = upsert_exposure(
            conn,
            profile_id=profile["id"],
            source_type="account",
            source_id="expy.jp",
            source_name="Expy",
            title="Account at Expy",
            url="https://expy.jp",
            details={"message_count": 3, "sample_subjects": ["ご注文ありがとうございます"], "category": "shopping"},
        )
        custom_exp, _ = upsert_exposure(
            conn,
            profile_id=profile["id"],
            source_type="custom",
            source_id="example.com",
            source_name="プロフィール",
            title="プロフィール",
            url="https://example.com/profile",
            details={
                "site_domain": "example.com",
                "page_language": "ja",
                "page_title": "プロフィール",
                "snippet": "",
                "contact_email": "privacy@example.com",
            },
        )
    decision = client.post(f"/exposures/{account_exp}/decision", data={"action": "remove"}, follow_redirects=False)
    account_request_id = int(decision.headers["location"].split("/requests/")[1].split("?")[0])
    with get_conn() as conn:
        req = get_request(conn, account_request_id)
    assert req["language"] == "ja"
    assert req["channel"] == "manual"
    assert "アカウント削除" in req["subject"]
    assert "GDPR第17条" in req["body"]

    decision = client.post(f"/exposures/{custom_exp}/decision", data={"action": "remove"}, follow_redirects=False)
    custom_request_id = int(decision.headers["location"].split("/requests/")[1].split("?")[0])
    with get_conn() as conn:
        req = get_request(conn, custom_request_id)
    assert req["language"] == "ja"
    assert req["recipient_email"] == "privacy@example.com"
    assert "個人データの消去請求" in req["subject"]
    assert "https://example.com/profile" in req["body"]

    detail = client.get(f"/requests/{custom_request_id}")
    assert 'value="ja"' in detail.text
    assert "Rewrite letter in selected language" in detail.text

    client.post("/catalog/queue", data={"broker_ids": ["11880-de"]}, follow_redirects=False)
    with get_conn() as conn:
        broker_req = next(r for r in list_requests(conn) if r["kind"] == "broker_removal")
    assert broker_req["language"] == "de"
    rewritten = client.post(
        f"/requests/{broker_req['id']}/regenerate",
        data={"language": "ja", "recipient_email": broker_req["recipient_email"], "channel": "email"},
        follow_redirects=False,
    )
    assert rewritten.status_code == 303
    assert "msg=" in rewritten.headers["location"]
    with get_conn() as conn:
        updated = get_request(conn, broker_req["id"])
    assert updated["language"] == "ja"
    assert updated["recipient_email"] == "datenschutz.solutions@11880.com"
    assert updated["channel"] == "email"
    assert "個人データの消去請求" in updated["subject"]
    assert "11880.com" in updated["body"]
    assert "GDPR第17条" in updated["legal_basis"]

    rewritten_en = client.post(
        f"/requests/{broker_req['id']}/regenerate",
        data={"language": "en", "recipient_email": updated["recipient_email"], "channel": "email"},
        follow_redirects=False,
    )
    assert "msg=" in rewritten_en.headers["location"]
    with get_conn() as conn:
        updated = get_request(conn, broker_req["id"])
    assert updated["language"] == "en"
    assert "Request for erasure of personal data under Article 17 GDPR" in updated["subject"]

    saved = client.post(
        f"/requests/{broker_req['id']}/save",
        data={
            "language": "ja",
            "recipient_email": updated["recipient_email"],
            "channel": "email",
            "subject": updated["subject"],
            "body": updated["body"],
        },
        follow_redirects=False,
    )
    assert "msg=" in saved.headers["location"]
    with get_conn() as conn:
        assert get_request(conn, broker_req["id"])["language"] == "ja"

    client.post(f"/requests/{broker_req['id']}/mark_sent", data={"note": "sent manually"}, follow_redirects=False)
    blocked = client.post(
        f"/requests/{broker_req['id']}/regenerate",
        data={"language": "en", "recipient_email": updated["recipient_email"], "channel": "email"},
        follow_redirects=False,
    )
    assert "err=" in blocked.headers["location"]


def test_account_finding_auto_discovers_privacy_email(client, monkeypatch):
    create_profile(client)
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        exp_id, _ = upsert_exposure(
            conn,
            profile_id=profile["id"],
            source_type="account",
            source_id="example-shop.de",
            source_name="Example Shop",
            title="Account at Example Shop",
            url="https://example-shop.de",
            details={"message_count": 2, "sample_subjects": ["Ihre Rechnung"], "category": "shopping"},
        )
    monkeypatch.setattr(
        service.scanner,
        "analyze_custom_url",
        lambda url, profile: {"contact_email": "datenschutz@example-shop.de", "contact_page": "https://example-shop.de/datenschutz", "contact_candidates": ["datenschutz@example-shop.de", "info@example-shop.de"]},
    )
    decision = client.post(f"/exposures/{exp_id}/decision", data={"action": "remove"}, follow_redirects=False)
    assert decision.status_code == 303
    request_id = int(decision.headers["location"].split("/requests/")[1].split("?")[0])
    with get_conn() as conn:
        req = get_request(conn, request_id)
    assert req["channel"] == "email"
    assert req["recipient_email"] == "datenschutz@example-shop.de"
    assert req["language"] == "de"
    assert "Kontolöschung" in req["subject"]
    assert req["metadata"]["contact_page"] == "https://example-shop.de/datenschutz"


def test_auto_send_on_remove_only_for_email_ready_targets(client, monkeypatch):
    create_profile(client, auto_send_removal="1")
    set_setting("mail_config", {
        "email": "privacy.requests@example.de", "display_name": "Erika Mustermann", "imap_host": "x", "imap_port": 993,
        "imap_ssl": True, "smtp_host": "y", "smtp_port": 465, "smtp_security": "ssl",
        "username": "privacy.requests@example.de", "password": "pw", "scan_months": 12,
    })
    sent_calls = []

    def fake_send(config, *, to_addr, subject, body_text, in_reply_to="", extra_headers=None):
        sent_calls.append({"to": to_addr, "subject": subject})
        return {"message_id": f"<auto-{len(sent_calls)}@example.de>", "to": to_addr, "from": config["email"]}

    monkeypatch.setattr(service.mailer, "send_email", fake_send)
    with get_conn() as conn:
        profile = dict(conn.execute("SELECT * FROM profiles LIMIT 1").fetchone())
        broker_exp, _ = upsert_exposure(conn, profile_id=profile["id"], source_type="broker", source_id="11880-de", source_name="11880.com", title="Listing on 11880.com", url="https://11880.com/p/1", details={"matched": ["Name"]})
        account_exp, _ = upsert_exposure(conn, profile_id=profile["id"], source_type="account", source_id="manual-only.example", source_name="Manual Only", title="Account at Manual Only", url="https://manual-only.example", details={"privacy_email": ""})
    monkeypatch.setattr(service.scanner, "analyze_custom_url", lambda url, profile: {})

    inbox = client.get("/inbox?type=broker")
    assert "Remove &amp; send" in inbox.text

    response = client.post(f"/exposures/{broker_exp}/decision", data={"action": "remove"}, follow_redirects=False)
    assert response.status_code == 303
    assert "Auto-send+is+on" in response.headers["location"] or "Auto-send%20is%20on" in response.headers["location"]
    assert len(sent_calls) == 1
    assert sent_calls[0]["to"] == "datenschutz.solutions@11880.com"
    with get_conn() as conn:
        sent_req = list_requests(conn)[0]
    assert sent_req["status"] == "sent"

    # An account with no discoverable privacy email stays a manual draft even with auto-send on.
    manual = client.post(f"/exposures/{account_exp}/decision", data={"action": "remove"}, follow_redirects=False)
    assert manual.status_code == 303
    assert "/requests/" in manual.headers["location"]
    assert len(sent_calls) == 1
    with get_conn() as conn:
        requests = list_requests(conn)
    assert any(r["status"] == "draft" and r["kind"] == "account_deletion" for r in requests)


def test_mailbox_save_encrypts_and_hides_secret(client, monkeypatch):
    from app import mailer

    monkeypatch.setattr(mailer, "test_connection", lambda cfg: {"imap_ok": True, "smtp_ok": True, "errors": []})
    saved = client.post(
        "/mailbox",
        data={
            "action": "save",
            "email": "privacy.requests@example.de",
            "display_name": "Erika Mustermann",
            "imap_host": "imap.example.de",
            "imap_port": "993",
            "smtp_host": "smtp.example.de",
            "smtp_port": "465",
            "smtp_security": "ssl",
            "username": "privacy.requests@example.de",
            "password": "very-secret-app-password",
            "scan_months": "24",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert "msg=" in saved.headers["location"]
    with get_conn() as conn:
        row = conn.execute("SELECT value_enc FROM settings WHERE key = 'mail_config'").fetchone()
    assert row["value_enc"].startswith("enc:v1:")
    assert "very-secret-app-password" not in row["value_enc"]
    page = client.get("/mailbox")
    assert page.status_code == 200
    assert "very-secret-app-password" not in page.text
    assert "Test saved connection" in page.text


def test_mailbox_scan_worker_creates_accounts_and_preserves_keep(client, monkeypatch):
    create_profile(client)
    fake_result = {
        "accounts": [
            {"domain": "spotify.com", "service_name": "Spotify", "count": 4, "sample_subjects": ["Welcome to Spotify"], "first_seen": "2025-01-01T00:00:00+00:00", "last_seen": "2025-12-01T00:00:00+00:00", "has_unsubscribe": False, "category": "media", "score": 9, "website": "https://spotify.com"},
            {"domain": "amazon.de", "service_name": "Amazon.de", "count": 9, "sample_subjects": ["Ihre Bestellung"], "first_seen": "2025-01-01T00:00:00+00:00", "last_seen": "2025-12-01T00:00:00+00:00", "has_unsubscribe": False, "category": "shopping", "score": 12, "website": "https://amazon.de"},
        ],
        "messages_found": 100,
        "messages_scanned": 90,
        "months": 12,
    }
    monkeypatch.setattr(service.mailer, "scan_mailbox", lambda cfg, **kwargs: fake_result)
    result = service.worker_mail_scan(12, {"email": "privacy.requests@example.de", "password": "x", "imap_host": "x", "smtp_host": "y"})(lambda _m: None)
    assert result["status"] == "done"
    assert "2 new account findings" in result["summary"]
    page = client.get("/inbox?type=account")
    assert "Account at Spotify" in page.text
    assert "Account at Amazon.de" in page.text
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM exposures WHERE source_type = 'account' AND source_id = 'amazon.de'").fetchone()
    client.post(f"/exposures/{row['id']}/decision", data={"action": "keep"}, follow_redirects=False)
    # Re-scanning refreshes the row but never overwrites the user's Keep decision.
    service.worker_mail_scan(12, {"email": "privacy.requests@example.de", "password": "x", "imap_host": "x", "smtp_host": "y"})(lambda _m: None)
    with get_conn() as conn:
        status = conn.execute("SELECT status FROM exposures WHERE id = ?", (row["id"],)).fetchone()["status"]
    assert status == "keep"


def test_reply_sync_worker_updates_case_and_deduplicates(client, monkeypatch):
    create_profile(client)
    set_setting("mail_config", {"email": "privacy.requests@example.de", "password": "x", "imap_host": "x", "smtp_host": "y"})
    client.post("/catalog/queue", data={"broker_ids": ["11880-de"]}, follow_redirects=False)
    with get_conn() as conn:
        req = list_requests(conn)[0]
    client.post(f"/requests/{req['id']}/mark_sent", data={"note": "sent"}, follow_redirects=False)

    fake_reply = {
        "request_id": req["id"],
        "from_name": "Datenschutz",
        "from_addr": "datenschutz@11880.com",
        "subject": "Bestätigung erforderlich",
        "body": "Bitte bestätigen Sie Ihre E-Mail-Adresse über den Bestätigungslink.",
        "message_id": "<reply-1@11880.com>",
        "in_reply_to": "",
        "received_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds"),
        "classification": "verification",
    }
    monkeypatch.setattr(service.mailer, "sync_replies", lambda cfg, active, **kwargs: [fake_reply])
    first = service.worker_reply_sync()(lambda _m: None)
    assert first["status"] == "done"
    assert "1 new reply message" in first["summary"]
    with get_conn() as conn:
        updated = get_request(conn, req["id"])
        msgs = service.list_request_messages(conn, req["id"])
    assert updated["status"] == "needs_action"
    assert "Verification/confirmation requested" in updated["status_detail"]
    assert len(msgs) == 2
    assert msgs[-1]["direction"] == "in"
    assert "Bestätigungslink" in msgs[-1]["body"]

    second = service.worker_reply_sync()(lambda _m: None)
    assert "0 new reply message" in second["summary"]
    with get_conn() as conn:
        assert len(service.list_request_messages(conn, req["id"])) == 2


def test_free_breach_worker_creates_findings_without_key(client, monkeypatch):
    create_profile(client)
    monkeypatch.setattr(service.scanner, "check_breaches", lambda email: [{
        "Name": "ExampleBreach", "BreachDate": "2024-01-01", "AddedDate": "2024-02-01T00:00:00+00:00",
        "PwnCount": 1000, "DataClasses": ["Email addresses", "Passwords"], "IsVerified": True,
        "Domain": "example.com", "Description": "Example breach description.", "PasswordRisk": "high", "Industry": "Retail",
    }])
    result = service.worker_breach_check(["erika@example.de"])(lambda _m: None)
    assert result["status"] == "done"
    assert "Checked 1 email(s) with XposedOrNot (free): 1 breach result(s), 1 new finding(s)" in result["summary"]
    page = client.get("/inbox?type=breach")
    assert "ExampleBreach breach" in page.text
    assert "Passwords" in page.text
    assert "Mark password changed / handled" in page.text
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM exposures WHERE source_type = 'breach'").fetchone()
    # Breaches cannot be turned into removal emails.
    response = client.post(f"/exposures/{row['id']}/decision", data={"action": "remove"}, follow_redirects=False)
    assert response.status_code == 303
    assert "err=" in response.headers["location"]


def test_breach_check_api_needs_no_hibp_key(client, monkeypatch):
    create_profile(client)
    seen: list[str] = []

    def fake_check(email: str):
        seen.append(email)
        return []

    monkeypatch.setattr(service.scanner, "check_breaches", fake_check)
    response = client.post("/api/runs/breach-check", data={"emails": ["erika@example.de"]})
    assert response.status_code == 200
    run_id = response.json()["run_id"]
    import time as _time

    for _ in range(60):
        status = client.get(f"/api/runs/{run_id}").json()
        if status["status"] != "running":
            break
        _time.sleep(0.1)
    assert status["status"] == "done"
    assert "XposedOrNot (free)" in status["summary"]
    assert seen == ["erika@example.de"]


def test_send_request_via_chosen_apple_mail_account(client, monkeypatch):
    create_profile(client)
    monkeypatch.setattr(
        service.macmail,
        "list_accounts",
        lambda: [{"email": "erika@example.de", "description": "iCloud", "uuids": ["X"]}],
    )
    calls: list[dict] = []

    def fake_mac_send(sender_email, *, to_addr, subject, body_text, in_reply_to=""):
        calls.append({"sender": sender_email, "to": to_addr, "subject": subject, "in_reply_to": in_reply_to})
        return {"message_id": "<mac-1@example.de>", "to": to_addr, "from": sender_email}

    monkeypatch.setattr(service.macmail, "send_email", fake_mac_send)
    set_setting("mac_sender_email", "erika@example.de")
    client.post("/catalog/queue", data={"broker_ids": ["11880-de"]}, follow_redirects=False)
    with get_conn() as conn:
        req = [r for r in list_requests(conn) if r["kind"] == "broker_removal"][0]
    result = service.send_request(req["id"])
    assert result["message_id"] == "<mac-1@example.de>"
    assert calls and calls[0]["sender"] == "erika@example.de"
    assert calls[0]["to"] == "datenschutz.solutions@11880.com"
    with get_conn() as conn:
        updated = get_request(conn, req["id"])
        msgs = service.list_request_messages(conn, req["id"])
    assert updated["status"] == "sent"
    assert msgs[-1]["from_addr"] == "erika@example.de"


def test_apple_mail_scan_worker_creates_account_findings(client, monkeypatch):
    create_profile(client)
    monkeypatch.setattr(service.macmail, "list_accounts", lambda: [{"email": "erika@example.de", "description": "iCloud", "uuids": ["X"]}])
    monkeypatch.setattr(
        service.macmail,
        "scan_inboxes",
        lambda months=12, max_messages=3000, progress=None: {
            "accounts": [{
                "domain": "shop-example.de", "service_name": "Example Shop", "count": 3,
                "sample_subjects": ["Your order"], "first_seen": "2026-11-01T00:00:00+00:00",
                "last_seen": "2026-12-01T00:00:00+00:00", "has_unsubscribe": False, "category": "shopping",
                "score": 7, "website": "https://shop-example.de",
            }],
            "messages_found": 10, "messages_scanned": 10, "months": months, "mail_accounts": ["erika@example.de"],
        },
    )
    result = service.worker_mail_scan(12, source="mac")(lambda _m: None)
    assert result["status"] == "done"
    assert "Apple Mail (1 account(s))" in result["summary"]
    assert "1 new account findings" in result["summary"]
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM exposures WHERE source_type = 'account'").fetchone()
    assert row["source_id"] == "shop-example.de"
    assert "Example Shop" == row["source_name"]


def test_mailbox_route_sets_and_clears_apple_mail_sender(client, monkeypatch):
    monkeypatch.setattr(service, "mac_mail_emails", lambda: ["erika@example.de"])
    response = client.post("/mailbox", data={"action": "set_mac_sender", "mac_sender_email": "erika@example.de"}, follow_redirects=False)
    assert response.status_code == 303
    assert "msg=" in response.headers["location"]
    from app.db import get_mac_sender

    assert get_mac_sender() == "erika@example.de"
    bad = client.post("/mailbox", data={"action": "set_mac_sender", "mac_sender_email": "other@example.de"}, follow_redirects=False)
    assert "err=" in bad.headers["location"]
    cleared = client.post("/mailbox", data={"action": "clear_mac_sender"}, follow_redirects=False)
    assert "msg=" in cleared.headers["location"]
    assert get_mac_sender() == ""


def test_export_contains_no_secrets(client):
    create_profile(client)
    set_setting("mail_config", {"email": "privacy.requests@example.de", "password": "do-not-export", "imap_host": "x", "smtp_host": "y"})
    exported = client.get("/export.json")
    assert exported.status_code == 200
    assert "Erika Mustermann" in exported.text
    assert "do-not-export" not in exported.text
    data = json.loads(exported.text)
    assert data["profile"]["full_name"] == "Erika Mustermann"
    csv_response = client.get("/export.csv")
    assert csv_response.status_code == 200
    assert "target,recipient" in csv_response.text
