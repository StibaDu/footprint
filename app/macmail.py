"""Read-only bridge to accounts and messages already configured in Apple Mail.

Everything here stays local:

* accounts and inbox headers come from ``~/Library/Mail/V*/MailData/Envelope Index``
  (SQLite, opened read-only) and ``~/Library/Accounts/Accounts4.sqlite`` (read-only);
* message bodies are read from local ``.emlx`` files only for reply candidates from
  domains you already sent a removal request to;
* sending uses AppleScript only when you explicitly pick an Apple Mail account.

macOS protects these folders with Full Disk Access (and Mail.app control with
Automation). Permission errors are turned into an actionable MacMailError.
"""
from __future__ import annotations

import email
import sqlite3
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from email.utils import format_datetime, make_msgid, parseaddr
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from . import mailer

FULL_DISK_ACCESS_HINT = (
    "Footprint could not read Apple Mail's data. Open System Settings → Privacy & Security → "
    "Full Disk Access and enable the app running Footprint (for example Terminal), then try again."
)

APPLESCRIPT_SEND = """
on run argv
  set senderAddr to item 1 of argv
  set toAddr to item 2 of argv
  set subj to item 3 of argv
  set bodyText to item 4 of argv
  tell application "Mail"
    set outgoingMsg to make new outgoing message with properties {subject:subj, content:bodyText, visible:false}
    tell outgoingMsg
      make new to recipient at end of to recipients with properties {address:toAddr}
      set sender to senderAddr
    end tell
    send outgoingMsg
  end tell
end run
""".strip()


class MacMailError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Apple Mail locations and read-only SQLite helpers
# ---------------------------------------------------------------------------

def _mail_root() -> Path:
    return Path.home() / "Library" / "Mail"


def _version_dir() -> Path:
    root = _mail_root()
    candidates: list[tuple[int, Path]] = []
    try:
        if root.exists():
            for child in root.iterdir():
                if child.is_dir() and child.name[:1].upper() == "V" and child.name[1:].isdigit():
                    if (child / "MailData" / "Envelope Index").exists():
                        candidates.append((int(child.name[1:]), child))
    except OSError as exc:
        raise MacMailError(FULL_DISK_ACCESS_HINT) from exc
    if not candidates:
        raise MacMailError(
            "No Apple Mail data was found on this Mac. Open Apple Mail once with an account configured, or connect an IMAP mailbox instead."
        )
    return max(candidates, key=lambda item: item[0])[1]


def _open_sqlite(path: Path) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    except (sqlite3.Error, OSError) as exc:
        raise MacMailError(FULL_DISK_ACCESS_HINT) from exc


def _accounts_db_path() -> Path:
    return Path.home() / "Library" / "Accounts" / "Accounts4.sqlite"


def _account_map() -> dict[str, dict[str, str]]:
    """Map Mail account UUIDs to the email address they send and receive with."""
    path = _accounts_db_path()
    if not path.exists():
        return {}
    try:
        conn = _open_sqlite(path)
    except MacMailError:
        return {}
    try:
        rows = conn.execute(
            "SELECT Z_PK, ZIDENTIFIER, ZPARENTACCOUNT, ZUSERNAME, ZACCOUNTDESCRIPTION FROM ZACCOUNT"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    by_pk = {int(row["Z_PK"]): row for row in rows}
    mapping: dict[str, dict[str, str]] = {}
    for row in rows:
        identifier = (row["ZIDENTIFIER"] or "").strip().upper()
        if not identifier:
            continue
        parent = by_pk.get(int(row["ZPARENTACCOUNT"])) if row["ZPARENTACCOUNT"] else None
        if parent is not None:
            email = (parent["ZUSERNAME"] or row["ZUSERNAME"] or "").strip()
            description = (parent["ZACCOUNTDESCRIPTION"] or row["ZACCOUNTDESCRIPTION"] or "").strip()
        else:
            email = (row["ZUSERNAME"] or "").strip()
            description = (row["ZACCOUNTDESCRIPTION"] or "").strip()
        if email and "@" in email:
            mapping[identifier] = {"email": email, "description": description}
    return mapping


def _mail_account_uuids(conn: sqlite3.Connection, version_dir: Path) -> list[str]:
    uuids: set[str] = set()
    for row in conn.execute("SELECT url FROM mailboxes"):
        url = row["url"] or ""
        if "://" not in url:
            continue
        rest = url.split("://", 1)[1]
        uuid = rest.split("/", 1)[0]
        if uuid:
            uuids.add(uuid.upper())
    try:
        for child in version_dir.iterdir():
            if child.is_dir() and child.name.upper() != "MAILDATA":
                uuids.add(child.name.upper())
    except OSError:
        pass
    return sorted(uuids)


def list_accounts() -> list[dict[str, Any]]:
    """Return the email accounts Apple Mail is configured to use.

    Each item: {"email", "description", "uuids": [...]}. No message content is read.
    """
    version_dir = _version_dir()
    index = version_dir / "MailData" / "Envelope Index"
    try:
        conn = _open_sqlite(index)
        try:
            uuids = _mail_account_uuids(conn, version_dir)
        finally:
            conn.close()
    except MacMailError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise MacMailError(FULL_DISK_ACCESS_HINT) from exc

    mapping = _account_map()
    combined: dict[str, dict[str, Any]] = {}
    for uuid in uuids:
        info = mapping.get(uuid)
        if not info:
            continue
        key = info["email"].lower()
        item = combined.setdefault(
            key,
            {"email": info["email"], "description": info["description"], "uuids": []},
        )
        item["uuids"].append(uuid)
        if not item["description"] and info["description"]:
            item["description"] = info["description"]
    return sorted(combined.values(), key=lambda item: item["email"].lower())


def emails() -> list[str]:
    return [account["email"] for account in list_accounts()]


def _inbox_mailbox_ids(conn: sqlite3.Connection) -> list[int]:
    ids: list[int] = []
    for row in conn.execute("SELECT ROWID, url FROM mailboxes"):
        url = row["url"] or ""
        if "://" not in url:
            continue
        tail = unquote(url).rstrip("/").rsplit("/", 1)[-1].lower()
        if tail in {"inbox", "posteingang"}:
            ids.append(int(row["ROWID"]))
    return ids


def _placeholders(values: list[Any]) -> str:
    return ",".join("?" for _ in values)


# ---------------------------------------------------------------------------
# Header-only account discovery
# ---------------------------------------------------------------------------

def scan_inboxes(
    *,
    months: int = 12,
    max_messages: int = 3000,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Aggregate inbox senders into account candidates from Apple Mail's local index.

    Only From, Subject and Date are read. Message bodies are never opened here.
    """
    log = progress or (lambda _msg: None)
    months = max(1, min(int(months or 12), 120))
    max_messages = max(50, min(int(max_messages or 3000), 20000))
    accounts = list_accounts()
    if not accounts:
        raise MacMailError("No email accounts were found in Apple Mail. Add an account in Mail, or connect an IMAP mailbox instead.")

    version_dir = _version_dir()
    index = version_dir / "MailData" / "Envelope Index"
    log(f"Reading Apple Mail's local index (read-only) for {len(accounts)} account(s)…")
    since_ts = int((datetime.now(timezone.utc) - timedelta(days=months * 31)).timestamp())
    try:
        conn = _open_sqlite(index)
        try:
            inbox_ids = _inbox_mailbox_ids(conn)
            if not inbox_ids:
                raise MacMailError("Apple Mail has no inbox in its local index yet. Open Mail once so it can download messages.")
            marks = _placeholders(inbox_ids)
            total_found = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM messages WHERE deleted = 0 AND mailbox IN ({marks}) AND date_received >= ?",
                    (*inbox_ids, since_ts),
                ).fetchone()[0]
            )
            log(f"Found {total_found} inbox message(s) in the last {months} months.")
            rows = conn.execute(
                f"""
                SELECT m.date_received AS ts, a.address AS address, a.comment AS display, s.subject AS subject
                FROM messages m
                LEFT JOIN addresses a ON a.ROWID = m.sender
                LEFT JOIN subjects s ON s.ROWID = m.subject
                WHERE m.deleted = 0 AND m.mailbox IN ({marks}) AND m.date_received >= ?
                ORDER BY m.date_received DESC
                LIMIT ?
                """,
                (*inbox_ids, since_ts, max_messages),
            ).fetchall()
        finally:
            conn.close()
    except MacMailError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise MacMailError(FULL_DISK_ACCESS_HINT) from exc

    parsed: list[dict[str, str]] = []
    for row in rows:
        address = (row["address"] or "").strip()
        if not address or "@" not in address:
            continue
        display = (row["display"] or "").strip()
        from_value = f"{display} <{address}>" if display else address
        try:
            stamp = datetime.fromtimestamp(int(row["ts"]), tz=timezone.utc)
            date_value = format_datetime(stamp)
        except (TypeError, ValueError, OSError):
            date_value = ""
        parsed.append(
            {
                "from": from_value,
                "subject": (row["subject"] or "").strip(),
                "date": date_value,
                "list_unsubscribe": "",
            }
        )
    own_domains = {mailer.registered_domain(account["email"]) for account in accounts}
    found = mailer.collect_accounts(parsed, own_domains={d for d in own_domains if d})
    log(f"Found {len(found)} sender domain(s) from {len(parsed)} header(s) inspected.")
    return {
        "accounts": found,
        "messages_found": total_found,
        "messages_scanned": len(parsed),
        "months": months,
        "mail_accounts": [account["email"] for account in accounts],
    }


# ---------------------------------------------------------------------------
# Reply candidates (reads full .emlx only for matching sender domains)
# ---------------------------------------------------------------------------

def _parse_emlx(path: Path) -> email.message.Message:
    raw = path.read_bytes()
    newline = raw.find(b"\n")
    if newline < 0:
        raise MacMailError("Malformed Apple Mail message file.")
    first = raw[:newline].strip().split()
    length = int(first[0]) if first and first[0].isdigit() else None
    payload = raw[newline + 1 : newline + 1 + length] if length else raw[newline + 1 :]
    return BytesParser(policy=email_policy).parsebytes(payload)


def _emlx_index(account_dir: Path) -> dict[int, Path]:
    index: dict[int, Path] = {}
    if not account_dir.exists():
        return index
    try:
        for path in account_dir.rglob("*.emlx"):
            try:
                index[int(path.stem)] = path
            except ValueError:
                continue
    except OSError as exc:
        raise MacMailError(FULL_DISK_ACCESS_HINT) from exc
    return index


def sync_replies(
    active_requests: list[dict[str, Any]],
    *,
    since_days: int = 75,
    max_messages: int = 80,
    progress: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Find inbox replies to sent requests in Apple Mail's local store.

    Only messages whose sender domain matches a recipient domain of an active
    request are opened (their ``.emlx`` body is read to extract and classify it).
    """
    log = progress or (lambda _msg: None)
    if not active_requests:
        return []
    by_domain: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for req in active_requests:
        domain = mailer.registered_domain(req.get("recipient_email", ""))
        if domain:
            by_domain[domain].append(req)
    if not by_domain:
        return []

    accounts = list_accounts()
    if not accounts:
        raise MacMailError("No email accounts were found in Apple Mail.")
    version_dir = _version_dir()
    index_path = version_dir / "MailData" / "Envelope Index"
    now = datetime.now(timezone.utc)
    since_dt = now - timedelta(days=max(1, since_days))
    sent_dates: list[str] = []
    for reqs in by_domain.values():
        for req in reqs:
            value = req.get("sent_at") or ""
            if value:
                sent_dates.append(value)
    if sent_dates:
        try:
            earliest = datetime.fromisoformat(min(sent_dates))
            if earliest.tzinfo is None:
                earliest = earliest.replace(tzinfo=timezone.utc)
            since_dt = min(since_dt, earliest - timedelta(days=2))
        except ValueError:
            pass
    since_ts = int(since_dt.timestamp())

    try:
        conn = _open_sqlite(index_path)
        try:
            inbox_ids = _inbox_mailbox_ids(conn)
            if not inbox_ids:
                return []
            marks = _placeholders(inbox_ids)
            rows = conn.execute(
                f"""
                SELECT m.ROWID AS id, m.date_received AS ts, a.address AS address, mb.url AS mailbox_url
                FROM messages m
                JOIN mailboxes mb ON mb.ROWID = m.mailbox
                LEFT JOIN addresses a ON a.ROWID = m.sender
                WHERE m.deleted = 0 AND m.mailbox IN ({marks}) AND m.date_received >= ?
                ORDER BY m.date_received DESC
                LIMIT 5000
                """,
                (*inbox_ids, since_ts),
            ).fetchall()
        finally:
            conn.close()
    except MacMailError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise MacMailError(FULL_DISK_ACCESS_HINT) from exc

    candidates: list[sqlite3.Row] = []
    per_domain: dict[str, int] = defaultdict(int)
    for row in rows:
        address = (row["address"] or "").strip()
        domain = mailer.registered_domain(address)
        if domain not in by_domain:
            continue
        if per_domain[domain] >= max_messages:
            continue
        per_domain[domain] += 1
        candidates.append(row)

    log(f"Found {len(candidates)} candidate message(s) from request recipient domains.")
    if not candidates:
        return []

    emlx_cache: dict[str, dict[int, Path]] = {}
    replies: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for row in candidates:
        rowid = int(row["id"])
        if rowid in seen_ids:
            continue
        seen_ids.add(rowid)
        mailbox_url = row["mailbox_url"] or ""
        if "://" not in mailbox_url:
            continue
        account_uuid = mailbox_url.split("://", 1)[1].split("/", 1)[0].upper()
        if account_uuid not in emlx_cache:
            emlx_cache[account_uuid] = _emlx_index(version_dir / account_uuid)
        path = emlx_cache[account_uuid].get(rowid)
        if path is None:
            # Mail may not keep a local .emlx for every synced mailbox (e.g. Gmail's virtual INBOX).
            continue
        try:
            msg = _parse_emlx(path)
        except (MacMailError, OSError, ValueError):
            continue
        from_display, from_addr = parseaddr(str(msg.get("From") or ""))
        if not from_addr:
            from_addr = (row["address"] or "").strip()
        if not from_addr:
            continue
        subject = mailer._decode_mime(str(msg.get("Subject") or ""))
        body = mailer.extract_message_text(msg)
        try:
            stamp = datetime.fromtimestamp(int(row["ts"]), tz=timezone.utc)
            received_at = stamp.isoformat(timespec="seconds")
        except (TypeError, ValueError, OSError):
            received_at = mailer._date_sort_key(str(msg.get("Date") or "")) or datetime.now(timezone.utc).isoformat(timespec="seconds")
        message_id = str(msg.get("Message-ID") or "").strip()
        in_reply_to = str(msg.get("In-Reply-To") or "").strip()
        sender_domain = mailer.registered_domain(from_addr)
        reqs = by_domain.get(sender_domain) or []
        if not reqs:
            continue
        req = sorted(reqs, key=lambda item: item.get("sent_at") or "", reverse=True)[0]
        if req.get("sent_at") and received_at:
            try:
                rec = datetime.fromisoformat(received_at)
                sent = datetime.fromisoformat(req["sent_at"])
                if sent.tzinfo is None:
                    sent = sent.replace(tzinfo=timezone.utc)
                if rec < sent - timedelta(minutes=5):
                    continue
            except ValueError:
                pass
        replies.append(
            {
                "request_id": req["id"],
                "from_name": mailer._decode_mime(from_display),
                "from_addr": from_addr,
                "subject": subject,
                "body": body,
                "message_id": message_id,
                "in_reply_to": in_reply_to,
                "received_at": received_at,
                "classification": mailer.classify_reply(subject, body),
            }
        )
    log(f"Found {len(replies)} reply candidate(s).")
    return replies


# ---------------------------------------------------------------------------
# Sending through Apple Mail (AppleScript, only when chosen by the user)
# ---------------------------------------------------------------------------

def _friendly_osascript_error(stderr: str) -> str:
    text = (stderr or "").strip()
    lowered = text.lower()
    if "-1743" in text or "not authorized" in lowered or "not allowed" in lowered:
        return (
            "macOS blocked control of Apple Mail. Open System Settings → Privacy & Security → Automation, "
            "allow the app running Footprint (for example Terminal) to control Mail, then try again."
        )
    if "-600" in text or "isn't running" in lowered or "not running" in lowered:
        return "Apple Mail could not be started. Open Mail once, make sure the account is online, then try again."
    if "-1728" in text or "can't" in lowered:
        return "Apple Mail refused the message. Check that the chosen account can send mail in Mail's settings."
    return f"Apple Mail could not send the message: {text[:300] or 'unknown error'}"


def send_email(
    sender_email: str,
    *,
    to_addr: str,
    subject: str,
    body_text: str,
    in_reply_to: str = "",
) -> dict[str, Any]:
    """Send an email through the user's Apple Mail account using AppleScript.

    Requires Full Disk Access to verify the account and macOS Automation permission
    for the sending app to control Mail. ``in_reply_to`` is accepted for parity with
    the SMTP path; Apple Mail sends the follow-up as a new message.
    """
    sender = (sender_email or "").strip()
    if "@" not in sender:
        raise MacMailError("Choose an Apple Mail account to send from first.")
    if not to_addr or "@" not in to_addr:
        raise MacMailError("A recipient email address is required.")
    try:
        allowed = {account["email"].lower() for account in list_accounts()}
    except MacMailError:
        allowed = set()
    if allowed and sender.lower() not in allowed:
        raise MacMailError("The chosen sender is no longer configured in Apple Mail. Pick another account under Mailbox & settings.")
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", APPLESCRIPT_SEND, sender, to_addr, subject, body_text],
            capture_output=True,
            text=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired as exc:
        raise MacMailError("Apple Mail did not respond in time. Check Mail (and any macOS permission prompt), then try again.") from exc
    except OSError as exc:
        raise MacMailError(f"Could not run osascript: {exc}") from exc
    if proc.returncode != 0:
        raise MacMailError(_friendly_osascript_error(proc.stderr or proc.stdout or ""))
    domain = sender.split("@", 1)[1] if "@" in sender else "localhost"
    return {"message_id": make_msgid(domain=domain), "to": to_addr, "from": sender}
