from __future__ import annotations

import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import catalog, languages, mailer, scanner, service
from .config import APP_NAME, APP_TAGLINE, STATIC_DIR, TEMPLATES_DIR
from .db import (
    delete_setting,
    exposure_row_to_dict,
    get_conn,
    get_mac_sender,
    get_mail_config,
    get_profile,
    get_request,
    init_db,
    list_requests,
    now_iso,
    set_setting,
    upsert_exposure,
)
from .recipes import RECIPES

BERLIN = ZoneInfo("Europe/Berlin")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _fmt_dt(value: str | None, fmt: str = "%d %b %Y, %H:%M") -> str:
    if not value:
        return "Not set"
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BERLIN).strftime(fmt)
    except ValueError:
        return value[:16]


def _fmt_date(value: str | None) -> str:
    return _fmt_dt(value, "%d %b %Y")


def _status_label(value: str) -> str:
    return service.REQUEST_STATUS_LABELS.get(value, value.replace("_", " ").title())


def _exposure_label(value: str) -> str:
    return {
        "new": "Needs decision",
        "keep": "Kept online",
        "remove": "Remove requested",
        "requested": "Request active",
        "removed": "Verified removed",
        "not_mine": "Not mine",
        "snoozed": "Snoozed",
    }.get(value, value.replace("_", " ").title())


def _source_label(value: str) -> str:
    return service.SOURCE_LABELS.get(value, value.title())


def _kind_label(value: str) -> str:
    return {
        "broker_removal": "Data broker removal",
        "custom_removal": "Website removal",
        "account_deletion": "Account deletion",
    }.get(value, value.replace("_", " ").title())


templates.env.filters["fmt_dt"] = _fmt_dt
templates.env.filters["fmt_date"] = _fmt_date
templates.env.filters["status_label"] = _status_label
templates.env.filters["exposure_label"] = _exposure_label
templates.env.filters["source_label"] = _source_label
templates.env.filters["kind_label"] = _kind_label


def _scheduler_tick() -> None:
    """Periodic, non-destructive work: sync replies for active sent requests."""
    try:
        if not service.mail_scan_ready():
            return
        active = [r for r in list_requests_safe() if r["status"] in service.ACTIVE_REQUEST_STATUSES and r.get("recipient_email")]
        if not active:
            return
        with get_conn() as conn:
            running = conn.execute("SELECT 1 FROM runs WHERE kind = 'reply_sync' AND status = 'running' LIMIT 1").fetchone()
        if running:
            return
        service.start_run("reply_sync", service.worker_reply_sync())
    except Exception:
        pass


def list_requests_safe() -> list[dict[str, Any]]:
    try:
        with get_conn() as conn:
            return list_requests(conn)
    except Exception:
        return []


_scheduler: BackgroundScheduler | None = None


def _start_scheduler() -> None:
    global _scheduler
    if os.environ.get("FOOTPRINT_DISABLE_SCHEDULER") == "1" or _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(timezone="UTC")
    _scheduler.add_job(
        _scheduler_tick,
        "interval",
        hours=6,
        id="footprint-reply-sync",
        replace_existing=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3),
    )
    _scheduler.start()


def _stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    _start_scheduler()
    try:
        yield
    finally:
        _stop_scheduler()


app = FastAPI(title=APP_NAME, lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _is_loopback_host(host_header: str) -> bool:
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        name = host.split("]", 1)[0].lstrip("[")
    else:
        name = host.rsplit(":", 1)[0] if ":" in host and host.count(":") == 1 else host
    return name in {"127.0.0.1", "localhost", "::1", "testserver"}


@app.middleware("http")
async def local_security_middleware(request: Request, call_next):
    host = request.headers.get("host", "")
    if not _is_loopback_host(host):
        return JSONResponse({"detail": "Footprint only accepts loopback requests."}, status_code=403)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        fetch_site = request.headers.get("sec-fetch-site", "")
        if fetch_site == "cross-site":
            return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
        if origin and origin != "null":
            parsed = urlparse(origin)
            if parsed.netloc != host:
                return JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)
        elif origin == "null" and fetch_site not in {"same-origin", "none", ""}:
            return JSONResponse({"detail": "Opaque cross-site request blocked."}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _redirect(path: str, *, msg: str | None = None, err: str | None = None, anchor: str = "") -> RedirectResponse:
    params: dict[str, str] = {}
    if msg:
        params["msg"] = msg
    if err:
        params["err"] = err
    if params:
        separator = "&" if "?" in path else "?"
        path = path + separator + urlencode(params)
    if anchor:
        path = path + f"#{anchor}"
    return RedirectResponse(url=path, status_code=303)


def _render(request: Request, template: str, **context: Any) -> HTMLResponse:
    with get_conn() as conn:
        profile = get_profile(conn)
        inbox_count = conn.execute("SELECT COUNT(*) AS c FROM exposures WHERE status IN ('new', 'remove')").fetchone()["c"] if profile else 0
        draft_count = conn.execute("SELECT COUNT(*) AS c FROM requests WHERE status = 'draft'").fetchone()["c"] if profile else 0
    context.setdefault("profile", profile)
    context.setdefault("inbox_count", inbox_count)
    context.setdefault("draft_count", draft_count)
    context.setdefault("msg", request.query_params.get("msg", ""))
    context.setdefault("err", request.query_params.get("err", ""))
    context.setdefault("current_path", request.url.path)
    context.setdefault("app_name", APP_NAME)
    context.setdefault("app_tagline", APP_TAGLINE)
    return templates.TemplateResponse(request=request, name=template, context=context)


def _parse_lines(value: str) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in re.split(r"[\n,;]+", value or ""):
        item = " ".join(raw.strip().split())
        if item and item.lower() not in seen:
            seen.add(item.lower())
            result.append(item)
    return result


def _parse_address_lines(value: str) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in (value or "").splitlines():
        item = " ".join(raw.split())
        if item and item.lower() not in seen:
            seen.add(item.lower())
            result.append(item)
    return result


def _parse_emails(value: str) -> list[str]:
    emails: list[str] = []
    for item in _parse_lines(value):
        clean = item.strip().lower().strip("<>")
        if EMAIL_RE.match(clean) and clean not in emails:
            emails.append(clean)
    return emails


def _parse_ports(value: Any, default: int) -> int:
    try:
        port = int(str(value).strip())
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    return default


def _run_public(run: dict[str, Any] | None) -> dict[str, Any] | None:
    if not run:
        return None
    return {
        "id": run["id"],
        "kind": run["kind"],
        "status": run["status"],
        "started_at": run["started_at"],
        "finished_at": run.get("finished_at"),
        "summary": run.get("summary", ""),
        "log": run.get("log", []),
    }


# ---------------------------------------------------------------------------
# Dashboard and profile
# ---------------------------------------------------------------------------

@app.get("/welcome", response_class=HTMLResponse)
def welcome_page(request: Request):
    return _render(request, "welcome.html", catalog_stats=catalog.catalog_stats())


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with get_conn() as conn:
        data = service.dashboard_data(conn)
        if not data.get("profile"):
            return _render(request, "welcome.html", data=data, catalog_stats=catalog.catalog_stats())
        has_requests = sum(data["request_counts"].values()) > 0
        has_sent = any(data["request_counts"].get(s, 0) for s in ("sent", "awaiting", "reply_received", "needs_action", "completed_claimed", "verified_removed"))
        mac_accounts, mac_error = service.mac_mail_info()
        sending_ready = service.mail_send_ready()
        steps = {
            "profile": True,
            "mailbox": sending_ready or bool(mac_accounts),
            "sending": sending_ready,
            "inbox_scan": bool(conn.execute("SELECT 1 FROM exposures WHERE source_type = 'account' LIMIT 1").fetchone()),
            "custom_or_breach": bool(conn.execute("SELECT 1 FROM exposures WHERE source_type IN ('custom', 'breach') LIMIT 1").fetchone()),
            "catalog": has_requests,
            "sent": has_sent,
        }
    return _render(
        request,
        "dashboard.html",
        data=data,
        steps=steps,
        catalog_stats=catalog.catalog_stats(),
        has_mac=bool(mac_accounts),
        mac_error=mac_error,
    )


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request):
    profile = get_profile() or {}
    mail = get_mail_config()
    return _render(
        request,
        "profile.html",
        profile=profile,
        has_mail=service.mail_send_ready(),
        mail_email=service.get_mailbox_email(),
        mac_emails=service.mac_mail_emails(),
    )


@app.post("/profile")
def profile_save(
    full_name: str = Form(""),
    aliases: str = Form(""),
    date_of_birth: str = Form(""),
    emails: str = Form(""),
    phones: str = Form(""),
    addresses: str = Form(""),
    city: str = Form(""),
    language: str = Form("de"),
    disclose_dob: str = Form(""),
    auto_send_removal: str = Form(""),
):
    name = " ".join((full_name or "").split())
    if not name:
        return _redirect("/profile", err="Full name is required.")
    email_list = _parse_emails(emails)
    if not email_list and not service.mail_send_ready() and not service.mac_mail_emails():
        return _redirect("/profile", err="Add at least one email address (or connect a mailbox first).")
    data = {
        "full_name": name,
        "aliases": _parse_lines(aliases),
        "date_of_birth": (date_of_birth or "").strip(),
        "emails": email_list,
        "phones": _parse_lines(phones),
        "addresses": _parse_address_lines(addresses),
        "city": " ".join((city or "").split()),
        "country": "DE",
        "language": languages.normalize_language(language, "de"),
        "disclose_dob": disclose_dob in {"1", "on", "true", "yes"},
        "auto_send_removal": auto_send_removal in {"1", "on", "true", "yes"},
    }
    from .db import save_profile

    save_profile(data)
    return _redirect("/", msg="Identity profile saved. Your details are encrypted on this Mac.")


# ---------------------------------------------------------------------------
# Inbox / decisions
# ---------------------------------------------------------------------------

@app.get("/inbox", response_class=HTMLResponse)
def inbox_page(request: Request, status: str = "open", type: str = "", q: str = ""):
    where: list[str] = []
    params: list[Any] = []
    if status == "open":
        where.append("e.status IN ('new', 'remove')")
    elif status and status != "all":
        where.append("e.status = ?")
        params.append(status)
    if type:
        where.append("e.source_type = ?")
        params.append(type)
    if q.strip():
        where.append("(e.title LIKE ? OR e.source_name LIKE ?)")
        params.extend([f"%{q.strip()}%", f"%{q.strip()}%"])
    sql = "SELECT e.* FROM exposures e"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY CASE e.status WHEN 'new' THEN 0 WHEN 'remove' THEN 1 WHEN 'requested' THEN 2 ELSE 3 END, e.found_at DESC, e.id DESC"
    with get_conn() as conn:
        exposures = [exposure_row_to_dict(r) for r in conn.execute(sql, params).fetchall()]
        counts = {r["status"]: r["count"] for r in conn.execute("SELECT status, COUNT(*) AS count FROM exposures GROUP BY status").fetchall()}
        by_source = {r["source_type"]: r["count"] for r in conn.execute("SELECT source_type, COUNT(*) AS count FROM exposures GROUP BY source_type").fetchall()}
        total = conn.execute("SELECT COUNT(*) AS c FROM exposures").fetchone()["c"]
        linked_requests: dict[int, dict[str, Any]] = {}
        for row in conn.execute("SELECT id, exposure_id, status FROM requests WHERE exposure_id IS NOT NULL ORDER BY id DESC").fetchall():
            linked_requests.setdefault(row["exposure_id"], {"id": row["id"], "status": row["status"]})
    actionable_count = sum(1 for e in exposures if e["status"] in service.INBOX_ACTIONABLE_STATUSES)
    return _render(
        request,
        "inbox.html",
        exposures=exposures,
        counts=counts,
        by_source=by_source,
        total=total,
        actionable_count=actionable_count,
        filters={"status": status, "type": type, "q": q},
        has_mailbox=service.mail_send_ready(),
        linked_requests=linked_requests,
    )


def _bulk_failure_summary(failures: list[dict[str, Any]]) -> str:
    if not failures:
        return ""
    breaches = sum(1 for item in failures if "Breaches cannot be removed" in item["error"])
    others = [item for item in failures if "Breaches cannot be removed" not in item["error"]]
    parts: list[str] = []
    if breaches:
        parts.append(f"{breaches} breach(es) skipped: change the password, then mark them as handled. A breach cannot be removed by email.")
    if others:
        shown = " | ".join(f"#{item['exposure_id']}: {item['error']}" for item in others[:3])
        if len(others) > 3:
            shown += f" | and {len(others) - 3} more"
        parts.append(shown)
    return " ".join(parts)


@app.post("/exposures/{exposure_id}/decision")
def exposure_decision(exposure_id: int, action: str = Form(...), return_to: str = Form("/inbox")):
    safe_return = return_to if return_to.startswith("/") and not return_to.startswith("//") else "/inbox"
    try:
        result = service.decide_exposure(exposure_id, action)
    except service.ServiceError as exc:
        return _redirect(safe_return, err=str(exc))
    if result.get("request_id"):
        auto_sent, auto_err = service.maybe_auto_send(result["request_id"])
        if auto_sent:
            return _redirect(
                f"/requests/{result['request_id']}",
                msg="Auto-send is on: removal request sent from your mailbox. A follow-up is scheduled in 30 days.",
            )
        if auto_err:
            return _redirect(
                f"/requests/{result['request_id']}",
                err=f"Auto-send did not complete, draft kept: {auto_err}",
            )
        return _redirect(
            f"/requests/{result['request_id']}",
            msg="Removal request drafted. Review it, add a recipient if needed, then approve and send.",
        )
    messages = {
        "keep": "Kept online. Future scans will not queue this item for removal.",
        "not_mine": "Marked as not mine. It will stay out of your removal queue.",
        "snooze": "Snoozed for 30 days.",
    }
    return _redirect(safe_return, msg=messages.get(result["action"], "Decision saved."))


@app.post("/inbox/bulk_decision")
def inbox_bulk_decision(
    action: str = Form(...),
    exposure_ids: list[str] = Form(default=[]),
    return_to: str = Form("/inbox"),
):
    safe_return = return_to if return_to.startswith("/inbox") and not return_to.startswith("//") else "/inbox"
    ids: list[int] = []
    for raw_id in exposure_ids:
        try:
            ids.append(int(raw_id))
        except (TypeError, ValueError):
            continue
    if not ids:
        return _redirect(safe_return, err="Select at least one finding first.")
    try:
        outcome = service.bulk_decide_exposures(ids, action)
    except service.ServiceError as exc:
        return _redirect(safe_return, err=str(exc))

    chosen_action = outcome["action"]
    results = outcome["results"]
    failures = outcome["failures"]
    failure_text = _bulk_failure_summary(failures)

    if chosen_action != "remove":
        messages = {
            "keep": f"Kept {len(results)} finding(s) online. Future scans will not queue them for removal.",
            "not_mine": f"Marked {len(results)} finding(s) as not mine.",
            "snooze": f"Snoozed {len(results)} finding(s) for 30 days.",
        }
        msg = messages[chosen_action] if results else ""
        return _redirect(safe_return, msg=msg or None, err=failure_text or None)

    sent = 0
    draft_ids: list[int] = []
    auto_errors: list[str] = []
    for item in results:
        request_id = item.get("request_id")
        if not request_id:
            continue
        auto_sent, auto_err = service.maybe_auto_send(request_id)
        if auto_sent:
            sent += 1
        else:
            draft_ids.append(int(request_id))
            if auto_err:
                auto_errors.append(auto_err)

    msg_parts: list[str] = []
    if draft_ids:
        msg_parts.append(f"{len(draft_ids)} draft request(s) ready to review. Nothing is sent until you approve them.")
    if sent:
        msg_parts.append(f"Auto-send is on: sent {sent} request(s) from your mailbox. Follow-ups are scheduled in 30 days.")
    if results and not draft_ids and not sent and not auto_errors:
        msg_parts.append(f"Prepared {len(results)} removal request(s).")

    err_parts: list[str] = []
    if failure_text:
        err_parts.append(failure_text)
    if auto_errors:
        unique_errors = list(dict.fromkeys(auto_errors))
        err_parts.append(f"Auto-send did not complete for {len(auto_errors)} draft(s), kept for review: {unique_errors[0]}")

    if draft_ids:
        target = "/requests?status=draft"
    elif sent:
        target = "/requests?status=active"
    elif results:
        target = "/requests"
    else:
        target = safe_return
    return _redirect(target, msg=" ".join(msg_parts) or None, err=" ".join(err_parts) or None)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

@app.get("/catalog", response_class=HTMLResponse)
def catalog_page(
    request: Request,
    q: str = "",
    scope: str = "de",
    category: str = "",
    automation: str = "",
    email_only: str = "",
    include_credit: str = "1",
    page: int = 1,
):
    if scope not in {"de", "de_only", "email", "all"}:
        scope = "de"
    page = max(1, page)
    per_page = 48
    with get_conn() as conn:
        queued_rows = conn.execute("SELECT target_name, id, status FROM requests WHERE kind = 'broker_removal' ORDER BY id DESC").fetchall()
    queued_by_target: dict[str, dict[str, Any]] = {}
    for row in queued_rows:
        queued_by_target.setdefault(row["target_name"], {"id": row["id"], "status": row["status"]})
    brokers_all = catalog.filter_brokers(
        query=q,
        scope=scope,
        category=category,
        automation=automation,
        email_only=bool(email_only),
        include_credit=include_credit != "0",
    )
    total = len(brokers_all)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    brokers = brokers_all[start : start + per_page]
    for broker in brokers:
        broker["queued"] = queued_by_target.get(broker["name"])
    args = {
        "q": q,
        "scope": scope,
        "category": category,
        "automation": automation,
        "email_only": email_only,
        "include_credit": include_credit,
    }

    def page_url(number: int) -> str:
        query = {k: v for k, v in args.items() if v not in ("", None)}
        query["page"] = str(number)
        return "/catalog?" + urlencode(query)

    return _render(
        request,
        "catalog.html",
        brokers=brokers,
        total=total,
        page=page,
        pages=pages,
        page_url=page_url,
        categories=catalog.all_categories(),
        stats=catalog.catalog_stats(),
        args=args,
        queued_by_target=queued_by_target,
    )


@app.post("/catalog/queue")
def catalog_queue(request: Request, broker_ids: list[str] = Form(default=[])):
    if not broker_ids:
        return _redirect("/catalog", err="Select at least one broker first.")
    if len(broker_ids) > 500:
        return _redirect("/catalog", err="Too many brokers selected at once.")
    try:
        result = service.queue_brokers(broker_ids)
    except service.ServiceError as exc:
        return _redirect("/catalog", err=str(exc))
    msg = f"{result['created']} draft request(s) created."
    if result["existing"]:
        msg += f" {result['existing']} already had an open request."
    if result["skipped"]:
        msg += f" {result['skipped']} skipped."
    msg += " Nothing has been sent yet. Review the drafts under Requests."
    return _redirect("/requests?status=draft", msg=msg)


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

@app.get("/requests", response_class=HTMLResponse)
def requests_page(request: Request, status: str = "all"):
    with get_conn() as conn:
        all_requests = list_requests(conn)
    if status == "draft":
        filtered = [r for r in all_requests if r["status"] == "draft"]
    elif status == "active":
        filtered = [r for r in all_requests if r["status"] in service.ACTIVE_REQUEST_STATUSES]
    elif status == "done":
        filtered = [r for r in all_requests if r["status"] in {"verified_removed", "closed"}]
    elif status == "needs":
        filtered = [r for r in all_requests if r["status"] in {"needs_action", "rejected", "completed_claimed"}]
    else:
        filtered = all_requests
    for item in filtered:
        item["follow_up_due"] = bool(item.get("follow_up_at") and item["follow_up_at"] <= now_iso() and item["status"] in {"sent", "awaiting", "reply_received", "needs_action", "rejected"})
    counts = {
        "all": len(all_requests),
        "draft": sum(1 for r in all_requests if r["status"] == "draft"),
        "active": sum(1 for r in all_requests if r["status"] in service.ACTIVE_REQUEST_STATUSES),
        "needs": sum(1 for r in all_requests if r["status"] in {"needs_action", "rejected", "completed_claimed"}),
        "done": sum(1 for r in all_requests if r["status"] in {"verified_removed", "closed"}),
    }
    return _render(request, "requests.html", requests=filtered, counts=counts, status=status, has_mailbox=service.mail_scan_ready())


@app.post("/requests/bulk_send")
def requests_bulk_send(request: Request, ids: list[str] = Form(default=[])):
    if not ids:
        return _redirect("/requests", err="Select at least one draft request.")
    if len(ids) > 25:
        return _redirect("/requests?status=draft", err="Send at most 25 requests per batch to stay within mail-provider limits.")
    sent = 0
    failed: list[str] = []
    for raw_id in ids:
        try:
            request_id = int(raw_id)
        except ValueError:
            continue
        try:
            service.send_request(request_id)
            sent += 1
        except Exception as exc:
            failed.append(f"#{request_id}: {exc}")
    msg = f"Sent {sent} request(s)." if sent else ""
    err = ("Could not send: " + " | ".join(failed[:3])) if failed else ""
    return _redirect("/requests", msg=msg or None, err=err or None)


@app.post("/requests/bulk_delete")
def requests_bulk_delete(request: Request, ids: list[str] = Form(default=[])):
    if not ids:
        return _redirect("/requests?status=draft", err="Select at least one draft request.")
    deleted = 0
    restored = 0
    failed: list[str] = []
    for raw_id in ids:
        try:
            request_id = int(raw_id)
        except ValueError:
            continue
        try:
            result = service.delete_draft_request(request_id)
            deleted += 1
            if result.get("exposure_restored"):
                restored += 1
        except Exception as exc:
            failed.append(f"#{request_id}: {exc}")
    msg = f"Deleted {deleted} draft(s)." if deleted else ""
    if restored:
        msg += f" {restored} linked finding(s) returned to the inbox."
    err = ("Could not delete: " + " | ".join(failed[:3])) if failed else ""
    return _redirect("/requests?status=draft", msg=msg or None, err=err or None)


@app.get("/requests/{request_id}", response_class=HTMLResponse)
def request_detail(request: Request, request_id: int):
    with get_conn() as conn:
        req = get_request(conn, request_id)
        if not req:
            return _redirect("/requests", err="Request not found.")
        exposure = exposure_row_to_dict(conn.execute("SELECT * FROM exposures WHERE id = ?", (req["exposure_id"],)).fetchone()) if req.get("exposure_id") else None
        messages = service.list_request_messages(conn, request_id)
    now = now_iso()
    follow_up_due = bool(req.get("follow_up_at") and req["follow_up_at"] <= now and req["status"] in {"sent", "awaiting", "reply_received", "needs_action", "rejected"})
    recheck_due = bool(req.get("recheck_at") and req["recheck_at"] <= now and req["status"] not in {"verified_removed", "closed"})
    return _render(
        request,
        "request_detail.html",
        req=req,
        exposure=exposure,
        messages=messages,
        follow_up_due=follow_up_due,
        recheck_due=recheck_due,
        has_mailbox=service.mail_send_ready(),
        status_options=[
            ("awaiting", "Awaiting response"),
            ("reply_received", "Reply received"),
            ("needs_action", "Action needed (verification / refusal)"),
            ("completed_claimed", "Broker claims completed, verify"),
            ("verified_removed", "Verified removed (re-checked)"),
            ("rejected", "Rejected, needs follow-up"),
            ("closed", "Close and keep online"),
        ],
    )


@app.post("/requests/{request_id}/save")
def request_save(
    request_id: int,
    recipient_email: str = Form(""),
    channel: str = Form("manual"),
    language: str = Form("de"),
    subject: str = Form(""),
    body: str = Form(""),
):
    try:
        service.save_request_edit(request_id, recipient_email=recipient_email, channel=channel, subject=subject, body=body, language=language)
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc))
    return _redirect(f"/requests/{request_id}", msg="Draft updated.")


@app.post("/requests/{request_id}/regenerate")
def request_regenerate(
    request_id: int,
    recipient_email: str | None = Form(None),
    channel: str | None = Form(None),
    language: str = Form("en"),
):
    try:
        service.regenerate_request_letter(
            request_id,
            language,
            recipient_email=recipient_email,
            channel=channel,
        )
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc))
    label = languages.LANGUAGE_LABELS.get(languages.normalize_language(language, ""), "the selected language")
    return _redirect(
        f"/requests/{request_id}",
        msg=f"Letter rewritten in {label}. Review it before saving or sending.",
    )


@app.post("/requests/{request_id}/delete")
def request_delete(request_id: int):
    try:
        result = service.delete_draft_request(request_id)
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc))
    msg = "Draft deleted."
    if result.get("exposure_restored"):
        msg += " The linked finding is back in your inbox under Open."
    return _redirect("/requests?status=draft", msg=msg)


@app.post("/requests/{request_id}/send")
def request_send(request_id: int):
    try:
        service.send_request(request_id)
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc))
    return _redirect(f"/requests/{request_id}", msg="Request sent from your mailbox. Follow-up is scheduled in 30 days.")


@app.post("/requests/{request_id}/mark_sent")
def request_mark_sent(request_id: int, note: str = Form("")):
    try:
        service.mark_request_sent_manual(request_id, note)
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc))
    return _redirect(f"/requests/{request_id}", msg="Marked as sent manually. Follow-up is scheduled in 30 days.")


@app.post("/requests/{request_id}/status")
def request_status(request_id: int, status: str = Form(...), note: str = Form("")):
    try:
        service.update_request_status(request_id, status, note)
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc))
    return _redirect(f"/requests/{request_id}", msg=f"Status updated: {service.REQUEST_STATUS_LABELS.get(status, status)}.")


@app.post("/requests/{request_id}/followup/prepare")
def request_followup_prepare(request_id: int):
    try:
        service.prepare_followup(request_id)
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc))
    return _redirect(f"/requests/{request_id}", msg="Follow-up drafted. Review it below and send when ready.", anchor="followup")


@app.post("/requests/{request_id}/followup/send")
def request_followup_send(request_id: int, body: str = Form("")):
    try:
        with get_conn() as conn:
            req = get_request(conn, request_id)
            if not req:
                raise service.ServiceError("Request not found.")
            metadata = dict(req.get("metadata") or {})
            if body.strip():
                metadata["follow_up_body"] = body.strip()
                from .db import update_request_fields

                update_request_fields(conn, request_id, metadata=metadata)
        service.send_followup(request_id)
    except service.ServiceError as exc:
        return _redirect(f"/requests/{request_id}", err=str(exc), anchor="followup")
    return _redirect(f"/requests/{request_id}", msg="Follow-up sent.")


# ---------------------------------------------------------------------------
# Discover, mailbox, runs, exports
# ---------------------------------------------------------------------------

@app.get("/discover", response_class=HTMLResponse)
def discover_page(request: Request):
    with get_conn() as conn:
        runs = [service.get_run(conn, row["id"]) for row in conn.execute("SELECT id FROM runs ORDER BY id DESC LIMIT 12").fetchall()]
        recipe_brokers = []
        for recipe_id, recipe in RECIPES.items():
            broker = catalog.get_broker(recipe["broker_id"]) or {}
            recipe_brokers.append(
                {
                    "recipe_id": recipe_id,
                    "name": broker.get("name") or recipe["broker_id"],
                    "website": broker.get("website") or "",
                    "search_url": recipe["search_url"].format(
                        query="Vorname+Nachname", query_plus="Vorname+Nachname", query_slug="vorname-nachname"
                    ),
                }
            )
    mail = get_mail_config()
    profile = get_profile() or {}
    mac_accounts, mac_error = service.mac_mail_info()
    emails: list[str] = []
    seen_emails: set[str] = set()
    candidates = list(profile.get("emails") or [])
    if mail and mail.get("email"):
        candidates.append(mail["email"])
    candidates.extend(account["email"] for account in mac_accounts)
    for candidate in candidates:
        cleaned = (candidate or "").strip()
        if cleaned and "@" in cleaned and cleaned.lower() not in seen_emails:
            seen_emails.add(cleaned.lower())
            emails.append(cleaned)
    return _render(
        request,
        "discover.html",
        runs=[_run_public(r) for r in runs if r],
        recipes=recipe_brokers,
        has_mailbox=bool(mail),
        has_mac=bool(mac_accounts),
        mac_accounts=mac_accounts,
        mac_error=mac_error,
        mac_sender=get_mac_sender(),
        has_sender=service.mail_send_ready(),
        emails=emails,
        has_profile=bool(profile),
    )


@app.post("/discover/custom")
def discover_custom(url: str = Form(""), force: str = Form("")):
    profile = get_profile()
    if not profile:
        return _redirect("/profile", err="Create your identity profile first.")
    try:
        result = scanner.analyze_custom_url(url, profile)
    except scanner.FetchError as exc:
        return _redirect("/discover", err=str(exc))
    except Exception as exc:
        return _redirect("/discover", err=f"Could not analyze that URL: {exc}")
    domain = result.get("site_domain") or scanner.site_domain(result.get("final_url") or url)
    page_title = result.get("page_title") or ""
    source_name = page_title or domain or "Unknown website"
    clean_url = result.get("final_url") or scanner.normalize_url(url)
    with get_conn() as conn:
        exposure_id, created = upsert_exposure(
            conn,
            profile_id=profile["id"],
            source_type="custom",
            source_id=domain or "unknown",
            source_name=source_name[:180],
            title=(page_title or f"Page on {domain}")[:220],
            url=clean_url,
            details=result,
        )
    if result.get("fetch_error"):
        return _redirect(
            "/inbox?type=custom",
            msg="URL saved as a custom exposure, but the page could not be read automatically. You can still draft a manual removal request.",
            err=f"Page fetch: {result['fetch_error']}",
        )
    matched = result.get("matched") or []
    note = f"Matched on the page: {', '.join(matched)}." if matched else "No profile identifiers matched automatically. Review it."
    if result.get("contact_email"):
        note += f" Suggested privacy contact: {result['contact_email']}."
    else:
        note += " No privacy email found; it will be a manual task unless you add one."
    return _redirect("/inbox?type=custom", msg=("Custom URL added. " if created else "Custom URL refreshed. ") + note)


@app.get("/mailbox", response_class=HTMLResponse)
def mailbox_page(request: Request):
    cfg = get_mail_config()
    public_cfg: dict[str, Any] = {}
    if cfg:
        public_cfg = {k: v for k, v in cfg.items() if k != "password"}
    mac_accounts, mac_error = service.mac_mail_info()
    return _render(
        request,
        "mailbox.html",
        cfg=public_cfg,
        has_mailbox=bool(cfg),
        has_password=bool(cfg and cfg.get("password")),
        mac_accounts=mac_accounts,
        has_mac=bool(mac_accounts),
        mac_error=mac_error,
        mac_sender=get_mac_sender(),
        has_sender=service.mail_send_ready(),
        inbox_unsubscribe="",
    )


@app.post("/mailbox")
def mailbox_save(
    request: Request,
    email: str = Form(""),
    display_name: str = Form(""),
    imap_host: str = Form(""),
    imap_port: str = Form("993"),
    smtp_host: str = Form(""),
    smtp_port: str = Form("465"),
    smtp_security: str = Form("ssl"),
    username: str = Form(""),
    password: str = Form(""),
    scan_months: str = Form("12"),
    mac_sender_email: str = Form(""),
    action: str = Form("save"),
):
    if action == "remove_mailbox":
        delete_setting("mail_config")
        return _redirect("/mailbox", msg="Mailbox connection removed from this Mac.")
    if action == "clear_mac_sender":
        delete_setting("mac_sender_email")
        return _redirect("/mailbox", msg="Apple Mail is no longer used for sending.")
    if action == "set_mac_sender":
        wanted = (mac_sender_email or "").strip().lower()
        available = {address.lower(): address for address in service.mac_mail_emails()}
        if wanted not in available:
            return _redirect("/mailbox", err="Choose an email account that is configured in Apple Mail.")
        set_setting("mac_sender_email", available[wanted])
        return _redirect("/mailbox", msg=f"Apple Mail will send requests from {available[wanted]}.")
    existing = get_mail_config() or {}
    email_clean = (email or "").strip().lower()
    if action == "test":
        if not existing:
            return _redirect("/mailbox", err="Save a mailbox first, then test the connection.")
        result = mailer.test_connection(existing)
        text = f"IMAP: {'OK' if result['imap_ok'] else 'failed'}, SMTP: {'OK' if result['smtp_ok'] else 'failed'}."
        if result["errors"]:
            return _redirect("/mailbox", err=text + " " + " | ".join(result["errors"])[:500])
        return _redirect("/mailbox", msg=text)
    if not EMAIL_RE.match(email_clean):
        return _redirect("/mailbox", err="Enter a valid mailbox email address.")
    if not imap_host.strip() or not smtp_host.strip():
        return _redirect("/mailbox", err="IMAP host and SMTP host are required.")
    password_value = (password or "").strip() or existing.get("password", "")
    if not password_value:
        return _redirect("/mailbox", err="Enter the mailbox password / app password. It is stored encrypted on this Mac.")
    try:
        months = max(1, min(int(scan_months or 12), 120))
    except ValueError:
        months = 12
    config = {
        "email": email_clean,
        "display_name": " ".join((display_name or "").split())[:80],
        "imap_host": imap_host.strip(),
        "imap_port": _parse_ports(imap_port, 993),
        "imap_ssl": True,
        "smtp_host": smtp_host.strip(),
        "smtp_port": _parse_ports(smtp_port, 465),
        "smtp_security": smtp_security if smtp_security in {"ssl", "starttls", "none"} else "ssl",
        "username": (username or "").strip() or email_clean,
        "password": password_value,
        "scan_months": months,
    }
    set_setting("mail_config", config)
    result = mailer.test_connection(config)
    text = f"Mailbox saved. Connection test: IMAP {'OK' if result['imap_ok'] else 'failed'}, SMTP {'OK' if result['smtp_ok'] else 'failed'}."
    if result["errors"]:
        return _redirect("/mailbox", msg="Mailbox saved encrypted on this Mac.", err=text + " " + " | ".join(result["errors"])[:500])
    return _redirect("/mailbox", msg=text)


@app.post("/api/runs/mail-scan")
def api_mail_scan(months: str = Form("12"), source: str = Form("auto")):
    requested = source if source in {"mac", "imap", "auto"} else "auto"
    resolved = service.mail_source_available(requested)
    if resolved is None:
        if requested == "mac":
            accounts, error = service.mac_mail_info()
            return JSONResponse({"error": error or "No Apple Mail accounts were found."}, status_code=400)
        if requested == "imap":
            return JSONResponse({"error": "No IMAP mailbox is configured."}, status_code=400)
        return JSONResponse({"error": "No mailbox is configured. Connect an IMAP mailbox or use Apple Mail."}, status_code=400)
    config = get_mail_config() if resolved == "imap" else None
    try:
        month_count = max(1, min(int(months or (config or {}).get("scan_months") or 12), 120))
    except ValueError:
        month_count = 12
    run_id = service.start_run(
        "mail_scan",
        service.worker_mail_scan(month_count, dict(config) if config else None, source=resolved),
    )
    return {"run_id": run_id}


@app.post("/api/runs/reply-sync")
def api_reply_sync(source: str = Form("auto")):
    requested = source if source in {"mac", "imap", "auto"} else "auto"
    resolved = service.mail_source_available(requested)
    if resolved is None:
        return JSONResponse({"error": "No mailbox is configured. Connect an IMAP mailbox or use Apple Mail."}, status_code=400)
    run_id = service.start_run("reply_sync", service.worker_reply_sync(source=resolved))
    return {"run_id": run_id}


@app.post("/api/runs/broker-scan")
def api_broker_scan():
    if not get_profile():
        return JSONResponse({"error": "No profile."}, status_code=400)
    run_id = service.start_run("broker_scan", service.worker_broker_scan())
    return {"run_id": run_id}


@app.post("/api/runs/breach-check")
def api_breach_check(emails: list[str] = Form(default=[])):
    if not get_profile():
        return JSONResponse({"error": "No profile."}, status_code=400)
    if not emails:
        return JSONResponse({"error": "Select at least one email address."}, status_code=400)
    run_id = service.start_run("breach_check", service.worker_breach_check(emails))
    return {"run_id": run_id}


@app.get("/api/runs/{run_id}")
def api_run_status(run_id: int):
    with get_conn() as conn:
        run = service.get_run(conn, run_id)
    if not run:
        return JSONResponse({"error": "Run not found."}, status_code=404)
    return _run_public(run)


@app.get("/export.json")
def export_json():
    payload = json.dumps(service.export_data(), ensure_ascii=False, indent=2)
    return Response(
        content=payload,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="footprint-export.json"'},
    )


@app.get("/export.csv")
def export_csv():
    payload = service.export_requests_csv()
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="footprint-requests.csv"'},
    )


@app.get("/healthz")
def healthz():
    return {"ok": True, "app": APP_NAME}
