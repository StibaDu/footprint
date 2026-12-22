from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import catalog, languages, macmail, mailer, scanner, templates_text
from .crypto import encrypt_json
from .db import (
    add_message,
    create_request,
    create_run,
    exposure_row_to_dict,
    finish_run,
    get_conn,
    get_exposure,
    get_mac_sender,
    get_mail_config,
    get_profile,
    get_request,
    list_requests,
    message_row_to_dict,
    now_iso,
    request_row_to_dict,
    update_request_fields,
    upsert_exposure,
)
from .recipes import RECIPES

MAX_BREACH_FINDINGS_PER_EMAIL = 30

ACTIVE_REQUEST_STATUSES = {"sent", "awaiting", "reply_received", "needs_action", "completed_claimed"}
TERMINAL_REQUEST_STATUSES = {"verified_removed", "rejected", "closed"}
REQUEST_STATUS_LABELS = {
    "draft": "Draft, needs approval",
    "sent": "Sent, awaiting response",
    "awaiting": "Awaiting response",
    "reply_received": "Reply received",
    "needs_action": "Action needed",
    "completed_claimed": "Broker claims completed, verify",
    "verified_removed": "Verified removed",
    "rejected": "Rejected / needs follow-up",
    "closed": "Closed",
    "failed": "Sending failed",
}
EXPOSURE_STATUSES = {"new", "keep", "remove", "requested", "removed", "not_mine", "snoozed"}
INBOX_ACTIONABLE_STATUSES = {"new", "remove", "snoozed"}
AUTO_SEND_BATCH_LIMIT = 25
SOURCE_LABELS = {
    "broker": "Data broker",
    "custom": "Website / custom URL",
    "account": "Online account",
    "breach": "Data breach",
}


class ServiceError(RuntimeError):
    pass


def _future(days: int, base: datetime | None = None) -> str:
    return ((base or datetime.now(timezone.utc)) + timedelta(days=days)).isoformat(timespec="seconds")


def mac_mail_info() -> tuple[list[dict[str, Any]], str]:
    """Return (accounts, error_message) for Apple Mail on this Mac."""
    try:
        return macmail.list_accounts(), ""
    except Exception as exc:
        return [], str(exc)


def mac_mail_emails() -> list[str]:
    accounts, _error = mac_mail_info()
    return [account["email"] for account in accounts]


def mail_send_ready() -> bool:
    """True when an IMAP/SMTP mailbox is saved or an Apple Mail sender was chosen."""
    return bool(get_mail_config() or get_mac_sender())


def mail_scan_ready() -> bool:
    """True when Apple Mail has accounts or an IMAP mailbox is configured."""
    if get_mail_config():
        return True
    accounts, _error = mac_mail_info()
    return bool(accounts)


def mail_source_available(source: str = "auto") -> str | None:
    """Resolve auto/mac/imap to a usable source, or None.

    Explicit IMAP/SMTP settings win in auto mode; otherwise Apple Mail is used.
    """
    accounts, _error = mac_mail_info()
    has_mac = bool(accounts)
    has_imap = bool(get_mail_config())
    if source == "mac":
        return "mac" if has_mac else None
    if source == "imap":
        return "imap" if has_imap else None
    if has_imap:
        return "imap"
    if has_mac:
        return "mac"
    return None


def get_mailbox_email() -> str:
    cfg = get_mail_config()
    if cfg and cfg.get("email"):
        return str(cfg["email"])
    sender = get_mac_sender()
    if sender:
        return sender
    accounts, _error = mac_mail_info()
    return accounts[0]["email"] if accounts else ""


def _send_outgoing(*, to_addr: str, subject: str, body_text: str, in_reply_to: str = "") -> dict[str, Any]:
    """Send through the saved SMTP mailbox, or through the chosen Apple Mail account."""
    config = get_mail_config()
    if config:
        return mailer.send_email(config, to_addr=to_addr, subject=subject, body_text=body_text, in_reply_to=in_reply_to)
    sender = get_mac_sender()
    if sender:
        return macmail.send_email(sender, to_addr=to_addr, subject=subject, body_text=body_text, in_reply_to=in_reply_to)
    raise ServiceError("Connect an IMAP/SMTP mailbox or choose an Apple Mail account under Mailbox & settings before sending.")


def _existing_open_request(conn: sqlite3.Connection, profile_id: int, kind: str, target_name: str) -> int | None:
    row = conn.execute(
        """
        SELECT id FROM requests
        WHERE profile_id = ? AND kind = ? AND target_name = ?
          AND status NOT IN ('verified_removed', 'rejected', 'closed')
        ORDER BY id DESC LIMIT 1
        """,
        (profile_id, kind, target_name),
    ).fetchone()
    return int(row["id"]) if row else None


def _existing_open_request_for_exposure(conn: sqlite3.Connection, exposure_id: int) -> int | None:
    row = conn.execute(
        """
        SELECT id FROM requests
        WHERE exposure_id = ? AND status NOT IN ('verified_removed', 'rejected', 'closed')
        ORDER BY id DESC LIMIT 1
        """,
        (exposure_id,),
    ).fetchone()
    return int(row["id"]) if row else None


def _existing_verified_request(conn: sqlite3.Connection, profile_id: int, kind: str, target_name: str) -> int | None:
    row = conn.execute(
        """
        SELECT id FROM requests
        WHERE profile_id = ? AND kind = ? AND target_name = ? AND status = 'verified_removed'
        ORDER BY id DESC LIMIT 1
        """,
        (profile_id, kind, target_name),
    ).fetchone()
    return int(row["id"]) if row else None


def queue_broker_request(
    conn: sqlite3.Connection,
    profile: dict[str, Any],
    broker: dict[str, Any],
    *,
    exposure_id: int | None = None,
    allow_reopen_if_verified: bool = True,
) -> tuple[int, bool]:
    existing_id = _existing_open_request(conn, profile["id"], "broker_removal", broker["name"])
    if existing_id:
        return existing_id, False
    if not allow_reopen_if_verified:
        verified = _existing_verified_request(conn, profile["id"], "broker_removal", broker["name"])
        if verified:
            return verified, False
    reply_email = get_mailbox_email()
    letter = templates_text.broker_request(profile, broker, reply_email=reply_email)
    email = broker.get("email") or ""
    channel = "email" if email else "manual"
    metadata = {
        "broker_id": broker["id"],
        "form_url": broker.get("form_url") or "",
        "postal": broker.get("postal") or "",
        "website": broker.get("website") or "",
        "notes": broker.get("notes") or "",
        "notes_de": broker.get("notes_de") or "",
        "automation": broker.get("automation") or "",
        "identity_check": broker.get("identity_check") or "",
        "verified_at": broker.get("verified_at") or "",
        "sources": [s.get("url", "") for s in (broker.get("sources") or [])[:3] if isinstance(s, dict)],
        "categories": broker.get("categories") or [],
        "is_credit": broker.get("is_credit", False),
    }
    request_id = create_request(
        conn,
        profile_id=profile["id"],
        exposure_id=exposure_id,
        kind="broker_removal",
        target_name=broker["name"],
        target_domain=scanner.site_domain(broker.get("website") or ""),
        recipient_email=email,
        channel=channel,
        subject=letter["subject"],
        body=letter["body"],
        language=letter["language"],
        legal_basis=letter["legal_basis"],
        metadata=metadata,
    )
    return request_id, True


def queue_brokers(broker_ids: list[str]) -> dict[str, int]:
    profile = get_profile()
    if not profile:
        raise ServiceError("Create your identity profile first.")
    created = 0
    existing = 0
    skipped = 0
    with get_conn() as conn:
        for broker_id in broker_ids:
            broker = catalog.get_broker(broker_id)
            if not broker or broker.get("status") != "active":
                skipped += 1
                continue
            _req_id, was_created = queue_broker_request(conn, profile, broker)
            if was_created:
                created += 1
            else:
                existing += 1
    return {"created": created, "existing": existing, "skipped": skipped}


def _exposure_details_for_request(
    conn: sqlite3.Connection, exposure: dict[str, Any], profile: dict[str, Any]
) -> tuple[dict[str, str], dict[str, Any]]:
    """Return generated letter and metadata for a non-broker exposure."""
    details = exposure.get("details") or {}
    reply_email = get_mailbox_email()
    fallback = profile.get("language") or "en"
    if exposure["source_type"] == "custom":
        domain = details.get("site_domain") or scanner.site_domain(exposure.get("url") or "")
        language = languages.language_for_site(
            domain,
            declared=details.get("page_language") or "",
            text=" ".join([str(details.get("page_title") or ""), str(details.get("snippet") or "")]),
            fallback=fallback,
        )
        letter = templates_text.custom_request(
            profile,
            site_name=exposure["source_name"],
            url=exposure.get("url") or details.get("final_url") or "",
            language=language,
            reply_email=reply_email,
        )
        metadata = {
            "site_domain": domain,
            "contact_page": details.get("contact_page") or "",
            "contact_candidates": details.get("contact_candidates") or [],
            "url": exposure.get("url") or "",
        }
        return letter, metadata
    if exposure["source_type"] == "account":
        domain = exposure["source_id"]
        language = languages.language_for_site(
            domain,
            text=" ".join(
                [str(exposure.get("source_name") or "")]
                + [str(subject) for subject in (details.get("sample_subjects") or [])]
            ),
            fallback=fallback,
        )
        mailbox_email = get_mailbox_email()
        account_emails = [e for e in [mailbox_email] + list(profile.get("emails") or []) if e]
        letter = templates_text.account_deletion_request(
            profile,
            service_name=exposure["source_name"],
            domain=domain,
            language=language,
            reply_email=mailbox_email,
            account_emails=account_emails,
        )
        metadata = {
            "site_domain": domain,
            "contact_page": details.get("contact_page") or "",
            "contact_candidates": details.get("contact_candidates") or [],
            "settings_url": details.get("settings_url") or f"https://{domain}",
        }
        return letter, metadata
    raise ServiceError("This exposure type cannot be turned into a removal request.")


def _letter_for_request(
    conn: sqlite3.Connection, req: dict[str, Any], profile: dict[str, Any], *, language: str | None = None
) -> dict[str, str]:
    """Generate the letter for an existing request, optionally forcing a language."""
    metadata = dict(req.get("metadata") or {})
    reply_email = get_mailbox_email()
    exposure = None
    if req.get("exposure_id"):
        row = conn.execute("SELECT * FROM exposures WHERE id = ?", (req["exposure_id"],)).fetchone()
        if row:
            exposure = exposure_row_to_dict(row)
    details = (exposure.get("details") or {}) if exposure else {}
    fallback = profile.get("language") or "en"

    if req["kind"] == "broker_removal":
        broker = catalog.get_broker(metadata.get("broker_id") or "")
        if not broker:
            broker = {
                "id": metadata.get("broker_id") or req["target_name"],
                "name": req["target_name"],
                "website": metadata.get("website") or "",
                "email": req.get("recipient_email") or "",
                "email_languages": [language] if language else [],
                "identifiers": [],
                "optional_identifiers": [],
                "categories": metadata.get("categories") or [],
            }
        return templates_text.broker_request(profile, broker, reply_email=reply_email, language=language)
    if req["kind"] == "custom_removal":
        url = (
            metadata.get("url")
            or (exposure.get("url") if exposure else "")
            or details.get("final_url")
            or ""
        )
        domain = metadata.get("site_domain") or details.get("site_domain") or scanner.site_domain(url)
        chosen = language or languages.language_for_site(
            domain,
            declared=details.get("page_language") or "",
            text=" ".join([str(details.get("page_title") or ""), str(details.get("snippet") or "")]),
            fallback=fallback,
        )
        return templates_text.custom_request(
            profile,
            site_name=req["target_name"],
            url=url,
            language=chosen,
            reply_email=reply_email,
        )
    if req["kind"] == "account_deletion":
        domain = req.get("target_domain") or metadata.get("site_domain") or ""
        chosen = language or languages.language_for_site(
            domain,
            text=" ".join(
                [str(req.get("target_name") or "")]
                + [str(subject) for subject in (details.get("sample_subjects") or [])]
            ),
            fallback=fallback,
        )
        mailbox_email = get_mailbox_email()
        account_emails = [e for e in [mailbox_email] + list(profile.get("emails") or []) if e]
        return templates_text.account_deletion_request(
            profile,
            service_name=req["target_name"],
            domain=domain,
            language=chosen,
            reply_email=mailbox_email,
            account_emails=account_emails,
        )
    raise ServiceError("Unsupported request type for letter generation.")


def regenerate_request_letter(
    request_id: int,
    language: str,
    *,
    recipient_email: str | None = None,
    channel: str | None = None,
) -> None:
    """Rewrite a draft in the chosen language, replacing subject and body."""
    normalized = languages.normalize_language(language, "")
    if not normalized:
        raise ServiceError("Choose German, English, or Japanese.")
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        if req["status"] != "draft":
            raise ServiceError("Only draft requests can be rewritten.")
        profile = get_profile(conn)
        if not profile:
            raise ServiceError("Profile missing.")
        letter = _letter_for_request(conn, req, profile, language=normalized)
        fields: dict[str, Any] = {
            "subject": letter["subject"],
            "body": letter["body"],
            "language": letter["language"],
            "legal_basis": letter["legal_basis"],
        }
        if recipient_email is not None:
            recipient = (recipient_email or "").strip()
            if recipient and "@" not in recipient:
                raise ServiceError("Recipient must be an email address or left empty for a manual task.")
            new_channel = channel if channel in {"email", "manual"} else req["channel"]
            fields["recipient_email"] = recipient
            fields["channel"] = "email" if new_channel == "email" and recipient else "manual"
        update_request_fields(conn, request_id, **fields)


def delete_draft_request(request_id: int) -> dict[str, Any]:
    """Permanently delete a draft request. Only drafts may be deleted."""
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        if req["status"] != "draft":
            raise ServiceError("Only draft requests can be deleted. Sent and active requests stay in your case history.")
        exposure_id = req.get("exposure_id")
        conn.execute("DELETE FROM requests WHERE id = ?", (request_id,))
        restored = False
        if exposure_id:
            result = conn.execute(
                "UPDATE exposures SET status = 'remove' WHERE id = ? AND status = 'requested'",
                (exposure_id,),
            )
            restored = result.rowcount > 0
    return {"request_id": request_id, "exposure_restored": restored}


def decide_exposure(exposure_id: int, action: str, *, discover_contact: bool = True) -> dict[str, Any]:
    """Apply Keep / Remove / Not mine / Snooze. Returns {'exposure_id', 'request_id', 'action'}.

    discover_contact=False skips the live website lookup for account findings, so batch
    actions stay fast; accounts without a saved privacy email become manual drafts.
    """
    action = (action or "").strip().lower()
    if action not in {"keep", "remove", "not_mine", "snooze"}:
        raise ServiceError("Unknown decision.")
    profile = get_profile()
    if not profile:
        raise ServiceError("Create your identity profile first.")
    with get_conn() as conn:
        exposure = get_exposure(conn, exposure_id)
        if not exposure:
            raise ServiceError("Exposure not found.")
        now = now_iso()
        if action != "remove":
            status = {"keep": "keep", "not_mine": "not_mine", "snooze": "snoozed"}[action]
            next_check = _future(30) if action == "snooze" else None
            conn.execute(
                "UPDATE exposures SET status = ?, decision_at = ?, next_check_at = ? WHERE id = ?",
                (status, now, next_check, exposure_id),
            )
            return {"exposure_id": exposure_id, "request_id": None, "action": action}

        if exposure["source_type"] == "breach":
            raise ServiceError("Breaches cannot be removed by email. Change the password and mark the item as handled.")
        source_type = exposure["source_type"]
        if source_type == "broker":
            broker = catalog.get_broker(exposure["source_id"])
            if not broker:
                raise ServiceError("This broker is not in the catalog anymore.")
            request_id, _created = queue_broker_request(conn, profile, broker, exposure_id=exposure_id)
        elif source_type in {"custom", "account"}:
            kind = "custom_removal" if source_type == "custom" else "account_deletion"
            if source_type == "custom":
                existing_id = _existing_open_request_for_exposure(conn, exposure_id)
            else:
                existing_id = _existing_open_request(conn, profile["id"], kind, exposure["source_name"])
            if existing_id:
                request_id = existing_id
            else:
                details = dict(exposure.get("details") or {})
                if source_type == "account" and not details.get("privacy_email") and discover_contact:
                    website = details.get("settings_url") or f"https://{exposure['source_id']}"
                    try:
                        analysis = scanner.analyze_custom_url(website, profile)
                    except Exception:
                        analysis = {}
                    if analysis.get("contact_email"):
                        details["privacy_email"] = analysis["contact_email"]
                        details["contact_page"] = analysis.get("contact_page") or ""
                        details["contact_candidates"] = analysis.get("contact_candidates") or []
                        exposure["details"] = details
                        conn.execute("UPDATE exposures SET details_enc = ? WHERE id = ?", (encrypt_json(details), exposure_id))
                letter, metadata = _exposure_details_for_request(conn, exposure, profile)
                if source_type == "custom":
                    recipient = details.get("contact_email") or ""
                    domain = details.get("site_domain") or scanner.site_domain(exposure.get("url") or "")
                    metadata["contact_candidates"] = details.get("contact_candidates") or []
                else:
                    recipient = details.get("privacy_email") or ""
                    domain = exposure["source_id"]
                channel = "email" if recipient else "manual"
                request_id = create_request(
                    conn,
                    profile_id=profile["id"],
                    exposure_id=exposure_id,
                    kind=kind,
                    target_name=exposure["source_name"],
                    target_domain=domain,
                    recipient_email=recipient,
                    channel=channel,
                    subject=letter["subject"],
                    body=letter["body"],
                    language=letter["language"],
                    legal_basis=letter["legal_basis"],
                    metadata=metadata,
                )
        else:
            raise ServiceError("Unsupported exposure type.")
        conn.execute(
            "UPDATE exposures SET status = 'requested', decision_at = ? WHERE id = ?",
            (now, exposure_id),
        )
    return {"exposure_id": exposure_id, "request_id": request_id, "action": "remove"}


def bulk_decide_exposures(exposure_ids: list[int], action: str) -> dict[str, Any]:
    """Apply one decision to several inbox findings, collecting per-item failures.

    Returns {"action", "results": [decision, ...], "failures": [{"exposure_id", "error"}, ...]}.
    Successful items commit individually so one blocked finding does not undo the rest.
    """
    action = (action or "").strip().lower()
    if action not in {"keep", "remove", "not_mine", "snooze"}:
        raise ServiceError("Unknown decision.")
    unique_ids: list[int] = []
    seen: set[int] = set()
    for exposure_id in exposure_ids:
        if exposure_id not in seen:
            seen.add(exposure_id)
            unique_ids.append(exposure_id)
    if not unique_ids:
        raise ServiceError("Select at least one finding.")
    profile = get_profile()
    if not profile:
        raise ServiceError("Create your identity profile first.")

    if action == "remove" and profile.get("auto_send_removal") and mail_send_ready():
        with get_conn() as conn:
            removable = 0
            for exposure_id in unique_ids:
                exposure = get_exposure(conn, exposure_id)
                if exposure and exposure["source_type"] != "breach":
                    removable += 1
        if removable > AUTO_SEND_BATCH_LIMIT:
            raise ServiceError(
                f"Auto-send supports at most {AUTO_SEND_BATCH_LIMIT} requests per batch. "
                "Select fewer findings, or turn auto-send off to create drafts for all of them."
            )

    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for exposure_id in unique_ids:
        try:
            results.append(decide_exposure(exposure_id, action, discover_contact=False))
        except Exception as exc:
            failures.append({"exposure_id": exposure_id, "error": str(exc)})
    return {"action": action, "results": results, "failures": failures}


def maybe_auto_send(request_id: int) -> tuple[bool, str]:
    """If the profile opted into auto-send and the draft is email-ready, send it.

    Returns (sent, error_message). Clicking Remove is the recorded approval in this mode.
    """
    profile = get_profile()
    if not profile or not profile.get("auto_send_removal"):
        return False, ""
    with get_conn() as conn:
        req = get_request(conn, request_id)
    if not req or req["status"] != "draft" or req["channel"] != "email" or not req["recipient_email"]:
        return False, ""
    if not mail_send_ready():
        return False, "Auto-send is on, but no sending mailbox is ready. Connect one or choose an Apple Mail account; the draft was kept."
    try:
        send_request(request_id)
    except Exception as exc:
        return False, str(exc)
    return True, ""


def save_request_edit(request_id: int, *, recipient_email: str, channel: str, subject: str, body: str, language: str) -> None:
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        if req["status"] != "draft":
            raise ServiceError("Only draft requests can be edited. Use the status panel for sent cases.")
        recipient = (recipient_email or "").strip()
        if recipient and "@" not in recipient:
            raise ServiceError("Recipient must be an email address or left empty for a manual task.")
        channel = "email" if channel == "email" and recipient else "manual"
        if channel == "email" and not recipient:
            channel = "manual"
        update_request_fields(
            conn,
            request_id,
            recipient_email=recipient,
            channel=channel,
            subject=subject.strip(),
            body=body.strip(),
            language=languages.normalize_language(language, "") or languages.normalize_language(req["language"], "de"),
        )
        if req["status"] == "draft" and req.get("exposure_id"):
            pass
        # Keep broker catalog metadata intact; only editable fields change.


def send_request(request_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        if req["status"] != "draft":
            raise ServiceError("Only draft requests can be sent.")
        if not req.get("recipient_email"):
            raise ServiceError("Add a recipient email address first, or use it as a manual task.")
        if not mail_send_ready():
            raise ServiceError("Connect an IMAP/SMTP mailbox or choose an Apple Mail account under Mailbox & settings before sending.")
        try:
            sent = _send_outgoing(to_addr=req["recipient_email"], subject=req["subject"], body_text=req["body"])
        except Exception as exc:
            update_request_fields(conn, request_id, status_detail=f"Sending failed: {exc}")
            raise ServiceError(f"Sending failed: {exc}") from exc
        now = now_iso()
        update_request_fields(
            conn,
            request_id,
            status="sent",
            approved_at=now,
            sent_at=now,
            follow_up_at=_future(30),
            recheck_at=_future(44),
            message_id=sent["message_id"],
            status_detail=f"Sent to {req['recipient_email']}. First follow-up due in 30 days.",
        )
        add_message(
            conn,
            request_id=request_id,
            direction="out",
            from_addr=sent["from"],
            to_addr=sent["to"],
            subject=req["subject"],
            body=req["body"],
            message_id=sent["message_id"],
            sent_at=now,
        )
        if req.get("exposure_id"):
            conn.execute("UPDATE exposures SET status = 'requested' WHERE id = ?", (req["exposure_id"],))
        return {"request_id": request_id, "message_id": sent["message_id"]}


def mark_request_sent_manual(request_id: int, note: str = "") -> None:
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        if req["status"] not in {"draft", "sent", "awaiting"}:
            raise ServiceError("This request cannot be marked as sent manually in its current state.")
        now = now_iso()
        detail = "Marked as sent manually" + (f": {note.strip()}" if note.strip() else ".")
        update_request_fields(
            conn,
            request_id,
            status="sent",
            approved_at=req.get("approved_at") or now,
            sent_at=req.get("sent_at") or now,
            follow_up_at=req.get("follow_up_at") or _future(30),
            recheck_at=req.get("recheck_at") or _future(44),
            status_detail=detail,
        )
        if not conn.execute("SELECT 1 FROM messages WHERE request_id = ? AND direction = 'out' LIMIT 1", (request_id,)).fetchone():
            add_message(
                conn,
                request_id=request_id,
                direction="out",
                from_addr=get_mailbox_email(),
                to_addr=req.get("recipient_email") or "",
                subject=req["subject"],
                body=req["body"],
                sent_at=now,
            )
        if req.get("exposure_id"):
            conn.execute("UPDATE exposures SET status = 'requested' WHERE id = ?", (req["exposure_id"],))


def update_request_status(request_id: int, status: str, note: str = "") -> None:
    allowed = {"draft", "sent", "awaiting", "reply_received", "needs_action", "completed_claimed", "verified_removed", "rejected", "closed"}
    if status not in allowed:
        raise ServiceError("Unknown request status.")
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        now = now_iso()
        fields: dict[str, Any] = {"status": status, "status_detail": (note.strip() or req["status_detail"] or "")}
        if status == "verified_removed":
            fields.update(completed_at=now, recheck_at=_future(90), follow_up_at=None)
            if req.get("exposure_id"):
                conn.execute(
                    "UPDATE exposures SET status = 'removed', next_check_at = ?, decision_at = COALESCE(decision_at, ?) WHERE id = ?",
                    (_future(90), now, req["exposure_id"]),
                )
        elif status == "rejected":
            fields.update(recheck_at=_future(30), follow_up_at=_future(14))
            if req.get("exposure_id"):
                conn.execute("UPDATE exposures SET status = 'remove' WHERE id = ?", (req["exposure_id"],))
        elif status in {"completed_claimed", "reply_received", "needs_action"}:
            fields.update(recheck_at=_future(14))
            if req.get("exposure_id"):
                conn.execute("UPDATE exposures SET status = 'requested' WHERE id = ?", (req["exposure_id"],))
        elif status in {"draft", "sent", "awaiting"}:
            if req.get("exposure_id"):
                conn.execute("UPDATE exposures SET status = 'requested' WHERE id = ?", (req["exposure_id"],))
        elif status == "closed":
            if req.get("exposure_id"):
                conn.execute("UPDATE exposures SET status = 'keep' WHERE id = ?", (req["exposure_id"],))
        update_request_fields(conn, request_id, **fields)


def prepare_followup(request_id: int) -> str:
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        if req["status"] not in ACTIVE_REQUEST_STATUSES:
            raise ServiceError("A follow-up can only be prepared for an active request.")
        profile = get_profile(conn)
        if not profile:
            raise ServiceError("Profile missing.")
        body = templates_text.followup_body(profile, req["target_name"], req.get("sent_at") or "", req["language"])
        metadata = dict(req.get("metadata") or {})
        metadata["follow_up_body"] = body
        metadata["follow_up_ready"] = True
        update_request_fields(conn, request_id, metadata=metadata)
        return body


def send_followup(request_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            raise ServiceError("Request not found.")
        metadata = dict(req.get("metadata") or {})
        body = (metadata.get("follow_up_body") or "").strip()
        if not body:
            raise ServiceError("Prepare the follow-up first.")
        if not req.get("recipient_email"):
            raise ServiceError("No recipient email is set for this request.")
        if not mail_send_ready():
            raise ServiceError("Connect a mailbox or choose an Apple Mail account first.")
        subject = templates_text.followup_subject(req["language"], req["subject"])
        try:
            sent = _send_outgoing(
                to_addr=req["recipient_email"],
                subject=subject,
                body_text=body,
                in_reply_to=req.get("message_id") or "",
            )
        except Exception as exc:
            raise ServiceError(f"Sending failed: {exc}") from exc
        now = now_iso()
        add_message(
            conn,
            request_id=request_id,
            direction="out",
            from_addr=sent["from"],
            to_addr=sent["to"],
            subject=subject,
            body=body,
            message_id=sent["message_id"],
            in_reply_to=req.get("message_id") or "",
            sent_at=now,
        )
        metadata["follow_up_ready"] = False
        metadata["follow_up_sent_at"] = now
        metadata["follow_up_body"] = ""
        update_request_fields(
            conn,
            request_id,
            status="awaiting",
            message_id=sent["message_id"],
            follow_up_at=_future(14),
            recheck_at=_future(30),
            status_detail="Follow-up sent.",
            metadata=metadata,
        )
        return {"request_id": request_id, "message_id": sent["message_id"]}


def list_request_messages(conn: sqlite3.Connection, request_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM messages WHERE request_id = ? ORDER BY COALESCE(sent_at, received_at, created_at) ASC, id ASC", (request_id,)).fetchall()
    return [message_row_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Discovery / scan workers
# ---------------------------------------------------------------------------

def worker_mail_scan(
    months: int,
    config_snapshot: dict[str, Any] | None = None,
    source: str = "auto",
) -> Callable[[Callable[[str], None]], dict[str, Any]]:
    def _work(log: Callable[[str], None]) -> dict[str, Any]:
        profile = get_profile()
        if not profile:
            return {"status": "error", "summary": "Create your identity profile first."}
        resolved = source if source in {"mac", "imap"} else "auto"
        config = config_snapshot or get_mail_config()
        if resolved == "auto":
            if config:
                resolved = "imap"
            else:
                mac_accounts, mac_error = mac_mail_info()
                if mac_accounts:
                    resolved = "mac"
                elif mac_error:
                    return {"status": "error", "summary": mac_error}
                else:
                    return {"status": "error", "summary": "No mailbox is configured. Connect an IMAP mailbox or use Apple Mail."}
        if resolved == "mac":
            try:
                result = macmail.scan_inboxes(months=months, progress=log)
            except Exception as exc:
                return {"status": "error", "summary": str(exc)}
            source_text = f"Apple Mail ({len(result.get('mail_accounts') or [])} account(s))"
        else:
            if not config:
                return {"status": "error", "summary": "No IMAP mailbox is configured."}
            try:
                result = mailer.scan_mailbox(config, months=months, progress=log)
            except Exception as exc:
                return {"status": "error", "summary": str(exc)}
            source_text = "IMAP mailbox"
        accounts = result["accounts"]
        created = 0
        updated = 0
        with get_conn() as conn:
            for account in accounts[:500]:
                details = {
                    "message_count": account["count"],
                    "sample_subjects": account["sample_subjects"],
                    "first_seen": account["first_seen"],
                    "last_seen": account["last_seen"],
                    "has_unsubscribe": account["has_unsubscribe"],
                    "category": account["category"],
                    "score": account["score"],
                    "contact_email": "",
                    "contact_candidates": [],
                    "contact_page": "",
                    "settings_url": account["website"],
                    "discovered_by": "mac_mail_scan" if resolved == "mac" else "mailbox_scan",
                    "mail_source": "apple_mail" if resolved == "mac" else "imap",
                }
                _id, was_created = upsert_exposure(
                    conn,
                    profile_id=profile["id"],
                    source_type="account",
                    source_id=account["domain"],
                    source_name=account["service_name"],
                    title=f"Account at {account['service_name']}",
                    url=account["website"],
                    details=details,
                )
                if was_created:
                    created += 1
                else:
                    updated += 1
        summary = (
            f"Scanned {result['messages_scanned']} of {result['messages_found']} message(s) in {source_text} over the last {result['months']} months. "
            f"Found {len(accounts)} sender domains; {created} new account findings, {updated} refreshed."
        )
        return {"status": "done", "summary": summary}

    return _work


def worker_breach_check(emails: list[str]) -> Callable[[Callable[[str], None]], dict[str, Any]]:
    def _work(log: Callable[[str], None]) -> dict[str, Any]:
        profile = get_profile()
        if not profile:
            return {"status": "error", "summary": "Create your identity profile first."}
        cleaned: list[str] = []
        seen_emails: set[str] = set()
        for raw in emails:
            email = (raw or "").strip()
            if "@" not in email or email.lower() in seen_emails:
                continue
            seen_emails.add(email.lower())
            cleaned.append(email)
        if not cleaned:
            return {"status": "error", "summary": "Select at least one email address."}
        checked = 0
        created = 0
        total = 0
        errors: list[str] = []
        with get_conn() as conn:
            for index, email in enumerate(cleaned):
                log(f"Checking breaches for {email} via XposedOrNot (free, no key)…")
                try:
                    breaches = scanner.check_breaches(email)
                except Exception as exc:
                    errors.append(f"{email}: {exc}")
                    log(f"Error: {exc}")
                    if index < len(cleaned) - 1:
                        time.sleep(1.0)
                    continue
                checked += 1
                if not breaches:
                    log("No breaches found.")
                else:
                    total += len(breaches)
                    if len(breaches) > MAX_BREACH_FINDINGS_PER_EMAIL:
                        log(
                            f"Found {len(breaches)} breach record(s); keeping the {MAX_BREACH_FINDINGS_PER_EMAIL} newest for this email."
                        )
                    for breach in breaches[:MAX_BREACH_FINDINGS_PER_EMAIL]:
                        name = str(breach.get("Name") or "breach")
                        details = {
                            "email": email,
                            "breach_name": name,
                            "breach_date": breach.get("BreachDate") or "",
                            "added_date": breach.get("AddedDate") or "",
                            "pwn_count": breach.get("PwnCount") or 0,
                            "data_classes": breach.get("DataClasses") or [],
                            "is_verified": bool(breach.get("IsVerified")),
                            "domain": breach.get("Domain") or "",
                            "description": str(breach.get("Description") or "")[:800],
                            "password_risk": breach.get("PasswordRisk") or "",
                            "industry": breach.get("Industry") or "",
                            "discovered_by": "xposedornot",
                            "source_name": "XposedOrNot",
                        }
                        _id, was_created = upsert_exposure(
                            conn,
                            profile_id=profile["id"],
                            source_type="breach",
                            source_id=f"{name}::{email.lower()}",
                            source_name=name,
                            title=f"{name} breach",
                            url="https://xposedornot.com/",
                            details=details,
                        )
                        if was_created:
                            created += 1
                if index < len(cleaned) - 1:
                    time.sleep(1.0)
        summary = f"Checked {checked} email(s) with XposedOrNot (free): {total} breach result(s), {created} new finding(s)."
        if errors:
            summary += " " + " ".join(errors[:2])
        return {"status": "done" if checked else "error", "summary": summary}

    return _work


def worker_broker_scan() -> Callable[[Callable[[str], None]], dict[str, Any]]:
    def _work(log: Callable[[str], None]) -> dict[str, Any]:
        profile = get_profile()
        if not profile:
            return {"status": "error", "summary": "Create your identity profile first."}
        outcomes = scanner.scan_urls_for_profile(profile, progress=log)
        created = 0
        found_links = 0
        counts = {"found": 0, "no_results": 0, "blocked": 0, "error": 0}
        with get_conn() as conn:
            for outcome in outcomes:
                counts[outcome.get("status", "error")] = counts.get(outcome.get("status", "error"), 0) + 1
                broker_id = outcome.get("broker_id") or ""
                broker = catalog.get_broker(broker_id)
                if not broker:
                    continue
                for result in outcome.get("results") or []:
                    found_links += 1
                    details = {
                        "matched": ["Name (search result)"],
                        "snippet": result.get("title", ""),
                        "search_url": outcome.get("search_url", ""),
                        "final_url": outcome.get("final_url", ""),
                        "page_title": outcome.get("page_title", ""),
                        "recipe_id": outcome.get("recipe_id", ""),
                        "discovered_by": "broker_scan",
                    }
                    _id, was_created = upsert_exposure(
                        conn,
                        profile_id=profile["id"],
                        source_type="broker",
                        source_id=broker["id"],
                        source_name=broker["name"],
                        title=result.get("title") or f"Search listing on {broker['name']}",
                        url=result["url"],
                        details=details,
                    )
                    if was_created:
                        created += 1
        summary = (
            f"Scanned {len(outcomes)} public broker search page(s): {counts.get('found', 0)} with matches, "
            f"{counts.get('no_results', 0)} without matches, {counts.get('blocked', 0)} blocked by bot checks, "
            f"{counts.get('error', 0)} error(s). {found_links} listing link(s), {created} new exposure(s)."
        )
        return {"status": "done", "summary": summary}

    return _work


def worker_reply_sync(source: str = "auto") -> Callable[[Callable[[str], None]], dict[str, Any]]:
    def _work(log: Callable[[str], None]) -> dict[str, Any]:
        resolved = mail_source_available(source if source in {"mac", "imap"} else "auto")
        if resolved is None:
            _accounts, error = mac_mail_info()
            return {"status": "error", "summary": error or "No mailbox is configured. Connect an IMAP mailbox or use Apple Mail."}
        with get_conn() as conn:
            active = [
                r for r in list_requests(conn)
                if r["status"] in ACTIVE_REQUEST_STATUSES and r.get("recipient_email")
            ]
        if not active:
            return {"status": "done", "summary": "No sent requests are waiting for replies."}
        try:
            if resolved == "mac":
                log("Checking replies in Apple Mail's local store…")
                replies = macmail.sync_replies(active, progress=log)
            else:
                config = get_mail_config()
                if not config:
                    return {"status": "error", "summary": "No IMAP mailbox is configured."}
                replies = mailer.sync_replies(config, active, progress=log)
        except Exception as exc:
            return {"status": "error", "summary": str(exc)}
        added = 0
        with get_conn() as conn:
            for reply in replies:
                message_id = add_message(
                    conn,
                    request_id=reply["request_id"],
                    direction="in",
                    from_addr=reply.get("from_addr") or "",
                    to_addr=get_mailbox_email(),
                    subject=reply.get("subject") or "",
                    body=reply.get("body") or "",
                    message_id=reply.get("message_id") or "",
                    in_reply_to=reply.get("in_reply_to") or "",
                    received_at=reply.get("received_at"),
                    classification=reply.get("classification") or "info",
                )
                if message_id is None:
                    continue
                added += 1
                req = get_request(conn, reply["request_id"])
                if not req or req["status"] == "verified_removed":
                    continue
                classification = reply.get("classification") or "info"
                if classification == "verification":
                    new_status = "needs_action"
                    detail = f"Verification/confirmation requested: {reply.get('subject', '')[:200]}"
                elif classification == "rejected":
                    new_status = "needs_action"
                    detail = f"Possible refusal or identity request: {reply.get('subject', '')[:200]}"
                elif classification == "completed":
                    new_status = "completed_claimed"
                    detail = f"Broker claims completion. Verify independently: {reply.get('subject', '')[:200]}"
                else:
                    new_status = "reply_received"
                    detail = f"Reply received: {reply.get('subject', '')[:200]}"
                update_request_fields(conn, reply["request_id"], status=new_status, status_detail=detail, recheck_at=_future(14))
        source_text = "Apple Mail" if resolved == "mac" else "IMAP"
        return {"status": "done", "summary": f"Checked {len(active)} active request(s) via {source_text}; {len(replies)} reply candidate(s), {added} new reply message(s)."}

    return _work


def start_run(kind: str, worker: Callable[[Callable[[str], None]], dict[str, Any]]) -> int:
    with get_conn() as conn:
        run_id = create_run(conn, kind)

    def _target() -> None:
        logs: list[str] = []
        stamp = datetime.now().strftime("%H:%M:%S")
        logs.append(f"[{stamp}] {kind} started")

        def log(message: str) -> None:
            logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")

        try:
            result = worker(log) or {}
            status = str(result.get("status") or "done")
            summary = str(result.get("summary") or "Completed.")
        except Exception as exc:  # pragma: no cover - defensive background boundary
            status = "error"
            summary = f"{type(exc).__name__}: {exc}"
            log(f"Error: {exc}")
        log("Finished.")
        with get_conn() as conn:
            finish_run(conn, run_id, status=status, summary=summary, log_lines=logs[-500:])

    threading.Thread(target=_target, name=f"footprint-{kind}-{run_id}", daemon=True).start()
    return run_id


def get_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    from .db import run_row_to_dict

    row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    return run_row_to_dict(row) if row else None


# ---------------------------------------------------------------------------
# Data export and dashboard queries
# ---------------------------------------------------------------------------

def export_data() -> dict[str, Any]:
    with get_conn() as conn:
        profile = get_profile(conn)
        exposures = [exposure_row_to_dict(r) for r in conn.execute("SELECT * FROM exposures ORDER BY id").fetchall()]
        requests = list_requests(conn)
        messages: list[dict[str, Any]] = []
        for req in requests:
            messages.extend(list_request_messages(conn, req["id"]))
    return {
        "exported_at": now_iso(),
        "app": "Footprint",
        "profile": profile,
        "exposures": exposures,
        "requests": requests,
        "messages": messages,
    }


def export_requests_csv() -> str:
    with get_conn() as conn:
        requests = list_requests(conn)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["id", "kind", "target", "recipient", "channel", "status", "language", "created_at", "sent_at", "follow_up_at", "recheck_at", "legal_basis"])
    for req in requests:
        writer.writerow([
            req["id"], req["kind"], req["target_name"], req["recipient_email"], req["channel"], req["status"],
            req["language"], req["created_at"], req.get("sent_at") or "", req.get("follow_up_at") or "",
            req.get("recheck_at") or "", req["legal_basis"],
        ])
    return buffer.getvalue()


def dashboard_data(conn: sqlite3.Connection) -> dict[str, Any]:
    profile = get_profile(conn)
    if not profile:
        return {"profile": None}
    exposure_counts = {row["status"]: row["count"] for row in conn.execute("SELECT status, COUNT(*) AS count FROM exposures GROUP BY status")}
    request_counts = {row["status"]: row["count"] for row in conn.execute("SELECT status, COUNT(*) AS count FROM requests GROUP BY status")}
    account_count = conn.execute("SELECT COUNT(*) AS c FROM exposures WHERE source_type = 'account' AND status IN ('new', 'remove', 'requested')").fetchone()["c"]
    now = now_iso()
    due_followups = conn.execute(
        """
        SELECT * FROM requests
        WHERE status IN ('sent', 'awaiting', 'reply_received', 'needs_action', 'rejected')
          AND follow_up_at IS NOT NULL AND follow_up_at <= ?
        ORDER BY follow_up_at ASC LIMIT 8
        """,
        (now,),
    ).fetchall()
    followup_ids = {row["id"] for row in due_followups}
    due_recheck_rows = conn.execute(
        """
        SELECT r.* FROM requests r
        WHERE r.recheck_at IS NOT NULL AND r.recheck_at <= ?
          AND r.status NOT IN ('verified_removed', 'closed')
        ORDER BY r.recheck_at ASC LIMIT 12
        """,
        (now,),
    ).fetchall()
    due_rechecks = [row for row in due_recheck_rows if row["id"] not in followup_ids][:8]
    recent_requests = [request_row_to_dict(r) for r in conn.execute("SELECT * FROM requests ORDER BY updated_at DESC, id DESC LIMIT 5").fetchall()]
    return {
        "profile": profile,
        "exposure_counts": exposure_counts,
        "request_counts": request_counts,
        "account_count": account_count,
        "due_followups": [request_row_to_dict(r) for r in due_followups],
        "due_rechecks": [request_row_to_dict(r) for r in due_rechecks],
        "recent_requests": recent_requests,
        "now": now,
    }
