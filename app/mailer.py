from __future__ import annotations

import email
import imaplib
import re
import smtplib
import ssl
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default as email_policy
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr, parsedate_to_datetime
from html import unescape
from typing import Any, Callable

import tldextract

_EXTRACT = tldextract.TLDExtract(suffix_list_urls=())

FREEMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "yahoo.de", "ymail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com",
    "pm.me", "gmx.de", "gmx.net", "gmx.com", "web.de", "t-online.de", "freenet.de", "mail.de", "posteo.de",
    "mailbox.org", "fastmail.com", "fastmail.fm", "hey.com", "zoho.com", "yandex.com", "yandex.ru",
    "mail.ru", "ukr.net", "orange.fr", "free.fr", "laposte.net", "libero.it", "virgilio.it",
}

# Email service providers / bulk senders are not useful account targets by themselves.
ESP_DOMAINS = {
    "sendgrid.net", "sendgrid.com", "mailchimp.com", "mandrillapp.com", "mailgun.org", "mailgun.net",
    "amazonses.com", "ses.com", "postmarkapp.com", "sparkpostmail.com", "constantcontact.com",
    "salesforce.com", "exacttarget.com", "mcsv.net", "rsgsv.net", "hubspotemail.net", "hubspot.com",
    "klaviyo.com", "customer.io", "intercom-mail.com", "zendesk.com", "freshdesk.com", "helpscout.net",
    "substack.com", "medium.com", "wordpress.com", "wix.com", "shopify.com", "squarespace.com",
    "docusign.net", "dropboxmail.com", "adobesign.com",
}

ACCOUNT_KEYWORDS = (
    "account", "konto", "benutzerkonto", "welcome", "willkommen", "verify", "verification", "bestätigen",
    "bestätigung", "confirm", "password", "passwort", "sign in", "login", "anmeld", "receipt", "invoice",
    "rechnung", "order", "bestellung", "subscription", "abo", "membership", "mitglied", "profile", "profil",
    "security", "sicherheit", "new login", "neue anmeldung", "reset", "zurücksetzen", "newsletter",
)

CATEGORY_KEYWORDS = {
    "shopping": ("order", "bestellung", "receipt", "rechnung", "shipment", "versand", "delivery", "lieferung", "shop", "amazon", "ebay", "zalando", "otto"),
    "finance": ("bank", "invoice", "rechnung", "payment", "zahlung", "paypal", "klarna", "insurance", "versicherung", "depot", "kredit"),
    "social": ("friend", "follow", "follower", "like", "comment", "kommentar", "post", "social", "linkedin", "facebook", "instagram", "xing", "tiktok", "discord", "reddit"),
    "travel": ("booking", "buchung", "flight", "flug", "hotel", "trip", "reise", "bahn", "lufthansa", "airbnb", "booking.com"),
    "work": ("meeting", "calendar", "team", "workspace", "project", "projekt", "bewerbung", "application", "recruit", "slack", "notion", "github", "atlassian", "zoom"),
    "media": ("newsletter", "unsubscribe", "abbestellen", "read", "story", "podcast", "stream", "netflix", "spotify", "audible", "disney"),
}


class MailError(RuntimeError):
    pass


def registered_domain(address: str) -> str:
    raw = (address or "").strip().lower()
    if "@" not in raw:
        return ""
    host = raw.rsplit("@", 1)[1].strip(" >")
    ext = _EXTRACT(host)
    if ext.domain and ext.suffix:
        return f"{ext.domain}.{ext.suffix}"
    return host if "." in host else ""


def _decode_mime(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _decode_part(part: email.message.Message) -> str:
    try:
        payload = part.get_payload(decode=True)
        if payload is None:
            raw = part.get_payload()
            return raw if isinstance(raw, str) else ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    except Exception:
        return ""


def extract_message_text(msg: email.message.Message, limit: int = 5000) -> str:
    plain: str | None = None
    html: str | None = None
    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            disposition = str(part.get("Content-Disposition") or "")
            if "attachment" in disposition.lower():
                continue
            if ctype == "text/plain" and plain is None:
                plain = _decode_part(part)
            elif ctype == "text/html" and html is None:
                html = _decode_part(part)
    elif msg.get_content_type() == "text/plain":
        plain = _decode_part(msg)
    elif msg.get_content_type() == "text/html":
        html = _decode_part(msg)
    text = plain
    if text is None and html is not None:
        text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = unescape(text)
    text = re.sub(r"\r\n?", "\n", text or "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:limit]


def _date_sort_key(raw: str) -> str:
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return ""


def parse_header_bytes(raw: bytes) -> dict[str, str]:
    msg = BytesParser(policy=email_policy).parsebytes(raw)
    return {
        "from": str(msg.get("From") or ""),
        "subject": _decode_mime(str(msg.get("Subject") or "")),
        "date": str(msg.get("Date") or ""),
        "list_unsubscribe": str(msg.get("List-Unsubscribe") or ""),
    }


def _service_name_from_sender(display: str, domain: str) -> str:
    name = (display or "").strip().strip('"').strip("'")
    if not name or "@" in name or name.lower() in {"no reply", "noreply", "no-reply", "notifications", "notification", "support", "info", "mail", "team"}:
        name = domain.split(".")[0].replace("-", " ").title()
    # Drop legal suffixes and common noise without destroying brand names.
    name = re.sub(r"\s+(GmbH|AG|KG|UG|Ltd\.?|LLC|Inc\.?|S\.A\.?|B\.V\.?)$", "", name, flags=re.I).strip()
    return name[:80] or domain


def _categorize(text: str, has_unsubscribe: bool) -> str:
    lowered = text.lower()
    for category, words in CATEGORY_KEYWORDS.items():
        if any(word in lowered for word in words):
            return category
    return "newsletter" if has_unsubscribe else "other"


def collect_accounts(parsed_headers: list[dict[str, str]], own_domains: set[str] | None = None) -> list[dict[str, Any]]:
    """Aggregate message headers into sender-domain service candidates.

    Only headers are inspected; message bodies are never read here.
    """
    own_domains = {d.lower() for d in (own_domains or set()) if d}
    buckets: dict[str, dict[str, Any]] = {}
    for header in parsed_headers:
        from_value = header.get("from") or ""
        parsed = getaddresses([from_value])
        if not parsed:
            continue
        display, address = parsed[0]
        domain = registered_domain(address)
        if not domain:
            continue
        if domain in own_domains or domain in FREEMAIL_DOMAINS or domain in ESP_DOMAINS:
            continue
        bucket = buckets.get(domain)
        if bucket is None:
            bucket = {
                "domain": domain,
                "names": Counter(),
                "subjects": [],
                "count": 0,
                "first": "",
                "last": "",
                "unsubscribe": False,
                "keyword_hits": 0,
                "all_text": [],
            }
            buckets[domain] = bucket
        bucket["count"] += 1
        display_clean = _decode_mime(display).strip()
        if display_clean:
            bucket["names"][display_clean[:80]] += 1
        subject = (header.get("subject") or "").strip()
        lowered = f"{display_clean} {subject}".lower()
        hits = sum(1 for word in ACCOUNT_KEYWORDS if word in lowered)
        bucket["keyword_hits"] += hits
        if subject and subject not in bucket["subjects"] and len(bucket["subjects"]) < 6:
            bucket["subjects"].append(subject[:180])
        if len(bucket["all_text"]) < 8:
            bucket["all_text"].append(f"{display_clean} {subject}".lower())
        if header.get("list_unsubscribe"):
            bucket["unsubscribe"] = True
        date_key = _date_sort_key(header.get("date") or "")
        if date_key:
            if not bucket["first"] or date_key < bucket["first"]:
                bucket["first"] = date_key
            if not bucket["last"] or date_key > bucket["last"]:
                bucket["last"] = date_key

    results: list[dict[str, Any]] = []
    for domain, bucket in buckets.items():
        if bucket["count"] < 1:
            continue
        common_name = bucket["names"].most_common(1)[0][0] if bucket["names"] else ""
        service_name = _service_name_from_sender(common_name, domain)
        score = 2 + min(bucket["keyword_hits"], 8) + min(bucket["count"], 5)
        if bucket["unsubscribe"]:
            score -= 1
        category = _categorize(" ".join(bucket["all_text"]), bucket["unsubscribe"])
        results.append(
            {
                "domain": domain,
                "service_name": service_name,
                "count": bucket["count"],
                "sample_subjects": bucket["subjects"],
                "first_seen": bucket["first"],
                "last_seen": bucket["last"],
                "has_unsubscribe": bucket["unsubscribe"],
                "category": category,
                "score": score,
                "website": f"https://{domain}",
            }
        )
    results.sort(key=lambda item: (-item["score"], -item["count"], item["service_name"].lower()))
    return results


def _imap_connect(config: dict[str, Any]) -> imaplib.IMAP4:
    host = config["imap_host"]
    port = int(config.get("imap_port") or 993)
    if not config.get("imap_ssl", True):
        raise MailError("Only implicit-TLS IMAP (port 993) is supported. Use port 993 with SSL.")
    try:
        client = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=30)
        client.login(config.get("username") or config["email"], config["password"])
        return client
    except Exception as exc:
        raise MailError(f"IMAP connection failed: {exc}") from exc


def _smtp_connect(config: dict[str, Any]) -> smtplib.SMTP:
    host = config["smtp_host"]
    port = int(config.get("smtp_port") or 465)
    security = (config.get("smtp_security") or "ssl").lower()
    context = ssl.create_default_context()
    try:
        if security == "ssl":
            client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=context, timeout=30)
        else:
            client = smtplib.SMTP(host, port, timeout=30)
            client.ehlo()
            if security == "starttls":
                client.starttls(context=context)
                client.ehlo()
        client.login(config.get("username") or config["email"], config["password"])
        return client
    except Exception as exc:
        raise MailError(f"SMTP connection failed: {exc}") from exc


def test_connection(config: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"imap_ok": False, "smtp_ok": False, "errors": []}
    try:
        client = _imap_connect(config)
        try:
            client.select("INBOX", readonly=True)
            result["imap_ok"] = True
        finally:
            try:
                client.logout()
            except Exception:
                pass
    except Exception as exc:
        result["errors"].append(str(exc))
    try:
        smtp = _smtp_connect(config)
        try:
            smtp.noop()
            result["smtp_ok"] = True
        finally:
            try:
                smtp.quit()
            except Exception:
                try:
                    smtp.close()
                except Exception:
                    pass
    except Exception as exc:
        result["errors"].append(str(exc))
    return result


def send_email(
    config: dict[str, Any],
    *,
    to_addr: str,
    subject: str,
    body_text: str,
    in_reply_to: str = "",
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    to_addr = (to_addr or "").strip()
    if not to_addr or "@" not in to_addr:
        raise MailError("No valid recipient email address is set for this request.")
    if not config or not config.get("email"):
        raise MailError("No mailbox is configured. Connect a mailbox under Mailbox first.")
    from_addr = config["email"]
    msg = EmailMessage()
    msg["From"] = formataddr((config.get("display_name") or "", from_addr))
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    domain = from_addr.rsplit("@", 1)[-1]
    message_id = make_msgid(domain=domain)
    msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg["X-Footprint-Request"] = "personal-gdpr-request"
    for key, value in (extra_headers or {}).items():
        if value and "\n" not in key and "\n" not in value:
            msg[key] = value
    msg.set_content(body_text, subtype="plain", charset="utf-8")
    smtp = _smtp_connect(config)
    try:
        smtp.send_message(msg)
    finally:
        try:
            smtp.quit()
        except Exception:
            try:
                smtp.close()
            except Exception:
                pass
    return {"message_id": message_id, "to": to_addr, "from": from_addr}


def _fetch_header_batch(client: imaplib.IMAP4, uids: list[bytes]) -> list[dict[str, str]]:
    if not uids:
        return []
    headers: list[dict[str, str]] = []
    chunk_size = 40
    for start in range(0, len(uids), chunk_size):
        chunk = uids[start : start + chunk_size]
        uid_set = ",".join(uid.decode("ascii", errors="ignore") for uid in chunk)
        try:
            typ, data = client.uid(
                "fetch",
                uid_set,
                "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE)])",
            )
        except Exception:
            continue
        if typ != "OK" or not data:
            continue
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                headers.append(parse_header_bytes(bytes(item[1])))
    return headers


def scan_mailbox(
    config: dict[str, Any],
    *,
    months: int = 12,
    max_messages: int = 3000,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Read only message headers from INBOX and aggregate sender domains into account candidates."""
    log = progress or (lambda _msg: None)
    months = max(1, min(int(months or 12), 120))
    max_messages = max(50, min(int(max_messages or 3000), 20000))
    own_domain = registered_domain(config.get("email", ""))
    client = _imap_connect(config)
    try:
        log("Connected to IMAP. Opening INBOX read-only…")
        typ, _ = client.select("INBOX", readonly=True)
        if typ != "OK":
            raise MailError("Could not open INBOX.")
        since = (datetime.now(timezone.utc) - timedelta(days=months * 31)).strftime("%d-%b-%Y")
        log(f"Searching messages since {since}…")
        typ, data = client.uid("search", None, "SINCE", since)
        if typ != "OK":
            raise MailError("IMAP search failed.")
        uids = (data[0] or b"").split() if data else []
        total_found = len(uids)
        if len(uids) > max_messages:
            uids = uids[-max_messages:]
        log(f"Found {total_found} messages; reading headers for {len(uids)} most recent messages.")
        parsed: list[dict[str, str]] = []
        processed = 0
        for start in range(0, len(uids), 200):
            batch = uids[start : start + 200]
            parsed.extend(_fetch_header_batch(client, batch))
            processed += len(batch)
            if processed % 400 == 0 or processed >= len(uids):
                log(f"Processed {processed} / {len(uids)} messages…")
        accounts = collect_accounts(parsed, own_domains={own_domain} if own_domain else set())
        log(f"Found {len(accounts)} sender domains; {len(parsed)} headers inspected.")
        return {
            "accounts": accounts,
            "messages_found": total_found,
            "messages_scanned": len(parsed),
            "months": months,
        }
    finally:
        try:
            client.logout()
        except Exception:
            pass


def classify_reply(subject: str, body: str) -> str:
    text = f"{subject}\n{body}".lower()
    verification_terms = (
        "verify your email", "verify your e-mail", "verify email", "verification link", "confirmation link",
        "confirm your email", "confirm your e-mail", "confirm this request", "click here to confirm",
        "bestätigen sie ihre e-mail", "e-mail-adresse bestätigen", "bestätigungslink", "verifizieren sie ihre",
        "opt-out confirmation", "bestätigen sie diesen antrag",
        "確認してください", "確認リンク", "メールアドレスの確認", "ご本人確認", "本人確認をお願い",
    )
    rejected_terms = (
        "cannot delete", "can't delete", "unable to delete", "cannot comply", "unable to comply", "must retain",
        "legally required", "legal obligation", "identification", "identity verification", "proof of identity",
        "ausweis", "identitätsnachweis", "identität", "nicht löschen", "nicht möglich", "ablehnen", "abgelehnt",
        "aufbewahrungspflicht", "gesetzliche aufbewahrung", "widerspruch abgelehnt", "nicht zuständig",
        "削除できません", "消去できません", "対応できません", "法令上", "保存義務", "本人確認書類", "本人確認が必要", "身分証明書",
    )
    completed_terms = (
        "has been deleted", "have been deleted", "has been removed", "have been removed", "successfully deleted",
        "successfully removed", "erasure completed", "request completed", "no data", "no records", "not found",
        "keine daten", "keine datensätze", "nicht gespeichert", "gelöscht", "entfernt", "abgeschlossen",
        "erfolgreich gelöscht", "wurde gelöscht", "wurden gelöscht", "kein eintrag",
        "削除しました", "削除いたしました", "削除が完了", "消去しました", "消去いたしました", "消去が完了",
        "該当するデータはありません", "該当する情報はありません", "登録されていません", "保有しておりません",
    )
    if any(term in text for term in verification_terms):
        return "verification"
    if any(term in text for term in rejected_terms):
        return "rejected"
    if any(term in text for term in completed_terms):
        return "completed"
    return "info"


def sync_replies(
    config: dict[str, Any],
    active_requests: list[dict[str, Any]],
    *,
    since_days: int = 75,
    max_messages: int = 80,
    progress: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Find replies in INBOX to requests that were already sent.

    Each active request needs: id, recipient_email, sent_at.
    Returns reply dicts; persistence/dedup belongs to the caller.
    """
    log = progress or (lambda _msg: None)
    if not active_requests:
        return []
    by_domain: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for req in active_requests:
        domain = registered_domain(req.get("recipient_email", ""))
        if domain:
            by_domain[domain].append(req)
    client = _imap_connect(config)
    try:
        typ, _ = client.select("INBOX", readonly=True)
        if typ != "OK":
            raise MailError("Could not open INBOX.")
        since_default = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")
        seen_uids: set[bytes] = set()
        replies: list[dict[str, Any]] = []
        for domain, reqs in by_domain.items():
            log(f"Checking replies from {domain}…")
            since = since_default
            sent_dates = [r.get("sent_at") or "" for r in reqs if r.get("sent_at")]
            if sent_dates:
                earliest = min(sent_dates)[:10]
                try:
                    dt = datetime.strptime(earliest, "%Y-%m-%d") - timedelta(days=2)
                    since = dt.strftime("%d-%b-%Y")
                except ValueError:
                    pass
            try:
                typ, data = client.uid("search", None, "SINCE", since, "FROM", domain)
            except Exception:
                continue
            if typ != "OK" or not data:
                continue
            uids = [u for u in (data[0] or b"").split() if u not in seen_uids]
            for uid in uids[-max_messages:]:
                seen_uids.add(uid)
                try:
                    typ, msg_data = client.uid("fetch", uid, "(BODY.PEEK[])")
                except Exception:
                    continue
                if typ != "OK" or not msg_data:
                    continue
                raw: bytes | None = None
                for item in msg_data:
                    if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                        raw = bytes(item[1])
                        break
                if not raw:
                    continue
                msg = BytesParser(policy=email_policy).parsebytes(raw)
                from_display, from_addr = parseaddr(str(msg.get("From") or ""))
                subject = _decode_mime(str(msg.get("Subject") or ""))
                body = extract_message_text(msg)
                received_at = _date_sort_key(str(msg.get("Date") or "")) or datetime.now(timezone.utc).isoformat(timespec="seconds")
                message_id = str(msg.get("Message-ID") or "").strip()
                in_reply_to = str(msg.get("In-Reply-To") or "").strip()
                sender_domain = registered_domain(from_addr)
                # Prefer a matching sender domain/address; fall back to the domain bucket.
                candidates = [r for r in reqs if registered_domain(r.get("recipient_email", "")) == sender_domain]
                if not candidates:
                    candidates = reqs
                candidates.sort(key=lambda r: r.get("sent_at") or "", reverse=True)
                req = candidates[0]
                if req.get("sent_at") and received_at:
                    try:
                        rec = datetime.fromisoformat(received_at)
                        sent = datetime.fromisoformat(req["sent_at"])
                        if rec < sent - timedelta(minutes=5):
                            continue
                    except ValueError:
                        pass
                replies.append(
                    {
                        "request_id": req["id"],
                        "from_name": _decode_mime(from_display),
                        "from_addr": from_addr,
                        "subject": subject,
                        "body": body,
                        "message_id": message_id,
                        "in_reply_to": in_reply_to,
                        "received_at": received_at,
                        "classification": classify_reply(subject, body),
                    }
                )
        log(f"Found {len(replies)} reply candidate(s).")
        return replies
    finally:
        try:
            client.logout()
        except Exception:
            pass
