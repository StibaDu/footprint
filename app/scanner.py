from __future__ import annotations

import ipaddress
import re
import socket
import ssl
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote, quote_plus, urljoin, urlparse

import httpx
import tldextract
from bs4 import BeautifulSoup

from . import languages
from .recipes import BLOCK_MARKERS, NAME_SPLIT_RE, RECIPES, name_tokens

_EXTRACT = tldextract.TLDExtract(suffix_list_urls=())
USER_AGENT = "Footprint/0.1 (personal data-removal assistant; single-user local tool)"
MAX_BYTES = 1_500_000


class FetchError(RuntimeError):
    pass


def site_domain(url: str) -> str:
    parsed = urlparse(url)
    ext = _EXTRACT(parsed.hostname or "")
    if ext.domain and ext.suffix:
        return f"{ext.domain}.{ext.suffix}"
    return (parsed.hostname or "").lower()


def normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise FetchError("Please enter a URL.")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise FetchError("Only public http:// and https:// URLs are supported.")
    return raw


def validate_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise FetchError("Only public http:// and https:// URLs are supported.")
    if parsed.username or parsed.password:
        raise FetchError("URLs with embedded credentials are not supported.")
    host = parsed.hostname.strip("[]")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise FetchError(f"Could not resolve host {host}.") from exc
    if not infos:
        raise FetchError(f"Could not resolve host {host}.")
    for info in infos:
        ip_text = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(ip_text)
        except ValueError as exc:
            raise FetchError("Host resolved to an invalid address.") from exc
        if not ip.is_global:
            raise FetchError("For safety, local, private and reserved network addresses are blocked.")


def safe_fetch(url: str, *, timeout: float = 10.0, max_bytes: int = MAX_BYTES) -> tuple[str, str, str]:
    """Fetch a public URL with redirect-by-redirect SSRF validation and a size cap."""
    current = normalize_url(url)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.2",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    }
    with httpx.Client(follow_redirects=False, timeout=timeout, headers=headers, verify=True) as client:
        for _hop in range(6):
            validate_public_url(current)
            try:
                with client.stream("GET", current) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise FetchError(f"Redirect without a destination (HTTP {response.status_code}).")
                        current = urljoin(current, location)
                        continue
                    if response.status_code >= 400:
                        raise FetchError(f"The site answered with HTTP {response.status_code}.")
                    content_type = response.headers.get("content-type", "text/html")
                    if not any(token in content_type.lower() for token in ("html", "text", "xml")):
                        raise FetchError("The URL did not return an HTML or text page.")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        if not chunk:
                            continue
                        remaining = max_bytes - total
                        chunks.append(chunk[:remaining])
                        total += len(chunk)
                        if total >= max_bytes:
                            break
                    raw = b"".join(chunks)
                    encoding = response.encoding or "utf-8"
                    try:
                        text = raw.decode(encoding, errors="replace")
                    except LookupError:
                        text = raw.decode("utf-8", errors="replace")
                    return str(response.url), text, content_type
            except httpx.HTTPError as exc:
                raise FetchError(f"Could not fetch the page: {exc}") from exc
    raise FetchError("Too many redirects.")


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
LINK_KEYWORDS = (
    "datenschutz", "privacy", "dpo", "gdpr", "dsgvo", "legal", "rechtlich", "impressum", "imprint",
    "kontakt", "contact", "remove", "opt-out", "optout", "delete", "löschen", "loeschen", "suppress",
)
STRONG_LOCAL_PARTS = ("datenschutz", "privacy", "dpo", "gdpr", "dsgvo", "data-protection", "dataprotection", "legal", "recht")
BAD_LOCAL_PARTS = ("noreply", "no-reply", "abuse", "postmaster", "webmaster", "security", "hostmaster", "dmarc")
BAD_EMAIL_DOMAINS = ("example.com", "example.org", "sentry.io", "sentry-next.wixpress.com", "wixpress.com", "w3.org", "schema.org")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico")


@dataclass
class PageInfo:
    title: str
    text: str
    emails: list[str]
    candidate_links: list[tuple[str, str]]


def _clean_emails(raw_values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in raw_values:
        email = (raw or "").strip().strip(".,;:()<>[]\"'").lower()
        if email.startswith("mailto:"):
            email = email[7:].split("?", 1)[0]
        if not email or "@" not in email or email.endswith(IMAGE_SUFFIXES):
            continue
        local, domain = email.rsplit("@", 1)
        if not local or not domain or "." not in domain:
            continue
        if domain in BAD_EMAIL_DOMAINS or any(domain.endswith("." + bad) for bad in BAD_EMAIL_DOMAINS):
            continue
        if email not in seen:
            seen.add(email)
            result.append(email)
    return result


def parse_contact_page(html: str, base_url: str) -> PageInfo:
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    title = " ".join((soup.title.get_text(" ", strip=True) if soup.title else "").split())[:220]
    text = " ".join(soup.get_text(" ", strip=True).split())[:20000]
    emails: list[str] = []
    links: list[tuple[int, str, str]] = []
    base_site = site_domain(base_url)
    seen_links: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            emails.append(href)
            continue
        if not href or href.startswith(("#", "javascript:", "tel:")):
            continue
        absolute = urljoin(base_url, href).split("#", 1)[0]
        if not absolute.startswith(("http://", "https://")):
            continue
        if site_domain(absolute) != base_site:
            continue
        label = " ".join(
            part for part in [anchor.get_text(" ", strip=True), str(anchor.get("aria-label") or ""), str(anchor.get("title") or ""), href] if part
        ).lower()
        score = 0
        for index, keyword in enumerate(LINK_KEYWORDS):
            if keyword in label:
                score = max(score, 20 - index)
        if score > 0 and absolute not in seen_links:
            seen_links.add(absolute)
            links.append((score, absolute, label[:120]))
    emails.extend(EMAIL_RE.findall(text))
    emails.extend(EMAIL_RE.findall(html or ""))
    links.sort(key=lambda item: (-item[0], len(item[1])))
    candidates = [(url, label) for _score, url, label in links[:6]]
    return PageInfo(title=title, text=text, emails=_clean_emails(emails), candidate_links=candidates)


def pick_best_email(emails: list[str], page_url: str) -> str:
    target_site = site_domain(page_url)
    best = ""
    best_score = -999
    for email in emails:
        local, domain = email.rsplit("@", 1)
        score = 0
        if any(term in local for term in STRONG_LOCAL_PARTS):
            score += 6
        if any(term in local for term in BAD_LOCAL_PARTS):
            score -= 20
        if domain == target_site or site_domain("https://" + domain) == target_site:
            score += 4
        elif target_site.split(".")[0] in domain:
            score += 1
        if any(term in local for term in ("contact", "kontakt", "info", "hello", "mail")):
            score += 1
        if score > best_score:
            best_score = score
            best = email
    return best if best_score >= 1 else ""


def _match_identifiers(text: str, profile: dict[str, Any]) -> list[str]:
    haystack = (text or "").lower()
    compact_haystack = re.sub(r"[^0-9a-zäöüß]+", "", haystack)
    matched: list[str] = []

    def add(label: str, value: str) -> None:
        if value and label not in matched:
            matched.append(label)

    full_name = (profile.get("full_name") or "").strip()
    if full_name and full_name.lower() in haystack:
        add("Name", full_name)
    for alias in profile.get("aliases") or []:
        if alias and alias.lower() in haystack:
            add("Alias", alias)
    for email in profile.get("emails") or []:
        if email and email.lower() in haystack:
            add("Email", email)
    for phone in profile.get("phones") or []:
        digits = re.sub(r"\D", "", phone or "")
        if len(digits) >= 6 and digits[-7:] in re.sub(r"\D", "", haystack):
            add("Phone", phone)
    for address in profile.get("addresses") or []:
        for part in re.split(r"[,\n]", str(address)):
            part = part.strip()
            if len(part) >= 5 and part.lower() in haystack:
                add("Address", part)
                break
    # Fallback: loose compact matching helps with spacing/punctuation around names.
    if full_name and "Name" not in matched:
        compact_name = re.sub(r"[^0-9a-zäöüß]+", "", full_name.lower())
        if len(compact_name) >= 8 and compact_name in compact_haystack:
            add("Name", full_name)
    return matched


def detect_page_language(html: str) -> str:
    """Return de/en/ja from <html lang>, content-language, or visible text."""
    soup = BeautifulSoup((html or "")[:120000], "html.parser")
    candidates: list[str] = []
    if soup.html and soup.html.get("lang"):
        candidates.append(str(soup.html.get("lang")))
    for meta in soup.find_all("meta"):
        if str(meta.get("http-equiv") or "").strip().lower() == "content-language" and meta.get("content"):
            candidates.append(str(meta.get("content")))
    for candidate in candidates:
        for part in re.split(r"[\s,;]+", candidate):
            detected = languages.normalize_language(part, "")
            if detected:
                return detected
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    return languages.detect_text_language(soup.get_text(" ", strip=True)[:5000])


def analyze_custom_url(url: str, profile: dict[str, Any], *, crawl_contacts: bool = True) -> dict[str, Any]:
    normalized = normalize_url(url)
    target_site = site_domain(normalized)
    result: dict[str, Any] = {
        "input_url": normalized,
        "final_url": normalized,
        "site_domain": target_site,
        "page_title": "",
        "page_language": "",
        "snippet": "",
        "matched": [],
        "contact_email": "",
        "contact_candidates": [],
        "contact_page": "",
        "privacy_links": [],
        "fetch_error": "",
    }
    try:
        final_url, html, _content_type = safe_fetch(normalized)
    except FetchError as exc:
        result["fetch_error"] = str(exc)
        return result
    result["final_url"] = final_url
    result["site_domain"] = site_domain(final_url) or target_site
    result["page_language"] = detect_page_language(html)
    info = parse_contact_page(html, final_url)
    result["page_title"] = info.title
    result["snippet"] = info.text[:450]
    result["matched"] = _match_identifiers(info.text, profile)
    all_emails = list(info.emails)
    privacy_links = [url for url, label in info.candidate_links if any(k in label for k in ("datenschutz", "privacy", "dpo", "gdpr", "dsgvo", "legal"))]
    contact_links = [url for url, _label in info.candidate_links]
    result["privacy_links"] = privacy_links[:4]
    if crawl_contacts:
        crawl_urls: list[str] = []
        for candidate in privacy_links[:2] + contact_links[:3]:
            if candidate not in crawl_urls and candidate != final_url:
                crawl_urls.append(candidate)
        for candidate_url in crawl_urls[:4]:
            if pick_best_email(all_emails, final_url) and any(term in pick_best_email(all_emails, final_url).split("@")[0] for term in STRONG_LOCAL_PARTS):
                break
            try:
                _final, sub_html, _ctype = safe_fetch(candidate_url, timeout=8.0, max_bytes=800_000)
            except FetchError:
                continue
            sub_info = parse_contact_page(sub_html, candidate_url)
            all_emails.extend(sub_info.emails)
            if not result["contact_page"] and any(
                term in candidate_url.lower() for term in ("datenschutz", "privacy", "dpo", "gdpr", "dsgvo", "contact", "kontakt", "impressum")
            ):
                result["contact_page"] = candidate_url
        if not result["contact_page"] and privacy_links:
            result["contact_page"] = privacy_links[0]
        elif not result["contact_page"] and contact_links:
            result["contact_page"] = contact_links[0]
    all_emails = _clean_emails(all_emails)
    all_emails.sort(key=lambda e: (0 if any(term in e.split("@")[0] for term in STRONG_LOCAL_PARTS) else 1, 0 if registered_or_same(e, final_url) else 1, len(e)))
    result["contact_candidates"] = all_emails[:8]
    result["contact_email"] = pick_best_email(all_emails, final_url)
    return result


def registered_or_same(email: str, url: str) -> bool:
    domain = email.rsplit("@", 1)[-1]
    return domain == site_domain(url) or site_domain("https://" + domain) == site_domain(url)


def check_breaches(email: str) -> list[dict[str, Any]]:
    """Check one email address against XposedOrNot's free public breach API.

    No account or API key is needed. Returns normalized breach dicts (newest first);
    an empty list means XposedOrNot has no breach record for that address.
    """
    if not email or "@" not in email:
        raise FetchError("No valid email address to check.")
    url = f"https://api.xposedornot.com/v1/breach-analytics?email={quote(email.strip(), safe='')}"
    headers = {"user-agent": USER_AGENT, "accept": "application/json"}
    try:
        response = httpx.get(url, headers=headers, timeout=25)
    except httpx.HTTPError as exc:
        raise FetchError(f"Could not reach XposedOrNot: {exc}") from exc
    if response.status_code == 429:
        raise FetchError("XposedOrNot rate limit reached. Wait a minute and try again.")
    if response.status_code >= 500:
        raise FetchError(f"XposedOrNot is temporarily unavailable (HTTP {response.status_code}).")
    if response.status_code != 200:
        raise FetchError(f"XposedOrNot answered with HTTP {response.status_code}.")
    try:
        data = response.json()
    except ValueError as exc:
        raise FetchError("XposedOrNot returned an unexpected response.") from exc
    if not isinstance(data, dict):
        return []
    container = data.get("ExposedBreaches")
    items = container.get("breaches_details") if isinstance(container, dict) else None
    if not isinstance(items, list):
        return []
    breaches: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("breach") or "").strip()
        if not name:
            continue
        data_classes = [part.strip() for part in str(item.get("xposed_data") or "").split(";") if part.strip()]
        try:
            records = int(item.get("xposed_records") or 0)
        except (TypeError, ValueError):
            records = 0
        breaches.append(
            {
                "Name": name,
                "BreachDate": str(item.get("xposed_date") or ""),
                "AddedDate": str(item.get("added") or ""),
                "PwnCount": records,
                "DataClasses": data_classes,
                "IsVerified": str(item.get("verified") or "").strip().lower() == "yes",
                "Domain": str(item.get("domain") or ""),
                "Description": str(item.get("details") or ""),
                "PasswordRisk": str(item.get("password_risk") or ""),
                "Industry": str(item.get("industry") or ""),
            }
        )
    breaches.sort(key=lambda b: (b.get("AddedDate") or "", b.get("BreachDate") or "", b["Name"].lower()), reverse=True)
    return breaches


def _normalize_compact(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def extract_recipe_results(
    html: str,
    base_url: str,
    profile: dict[str, Any],
    recipe: dict[str, Any],
) -> tuple[list[dict[str, str]], bool]:
    """Return (results, blocked) for a broker search result page."""
    soup = BeautifulSoup(html or "", "html.parser")
    body_text = " ".join(soup.get_text(" ", strip=True).lower().split())
    link_re = re.compile(recipe["link_regex"], re.I) if recipe.get("link_regex") else None
    skip_re = re.compile(recipe["skip_regex"], re.I) if recipe.get("skip_regex") else None
    tokens = name_tokens(profile.get("full_name") or "")
    base_site = site_domain(base_url)
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        absolute = urljoin(base_url, href).split("#", 1)[0]
        if site_domain(absolute) != base_site:
            continue
        if link_re and not link_re.search(absolute):
            continue
        if skip_re and skip_re.search(absolute):
            continue
        text = " ".join(anchor.get_text(" ", strip=True).split())[:200]
        compact_url = _normalize_compact(absolute)
        compact_text = _normalize_compact(text)
        if recipe.get("requires_name", True) and tokens:
            if not all(token in compact_url or token in compact_text for token in tokens):
                continue
        if not text:
            text = absolute.rsplit("/", 2)[-2] if absolute.endswith("/") else absolute.rsplit("/", 1)[-1]
        if absolute in seen:
            continue
        seen.add(absolute)
        results.append({"url": absolute, "title": text or "Public profile", "snippet": ""})
        if len(results) >= int(recipe.get("max_results") or 8):
            break
    blocked = False
    if not results:
        blocked = any(marker in body_text for marker in BLOCK_MARKERS)
    return results, blocked


def scan_broker_recipe(
    recipe: dict[str, Any],
    profile: dict[str, Any],
    *,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Open a public search URL in headless Chrome, without solving CAPTCHAs or logging in."""
    log = progress or (lambda _msg: None)
    query = " ".join((profile.get("full_name") or "").split())
    if not query:
        return {"status": "error", "error": "Profile has no full name.", "results": [], "log": ["Missing full name."]}
    search_url = recipe["search_url"].format(query=quote(query), query_plus=quote_plus(query), query_slug=quote(query.lower().replace(" ", "-")))
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        return {"status": "error", "error": f"Playwright is not available: {exc}", "results": [], "log": []}
    browser = None
    try:
        with sync_playwright() as p:
            launch_errors: list[str] = []
            for kwargs in ({"channel": "chrome"}, {"executable_path": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"}, {}):
                try:
                    browser = p.chromium.launch(headless=True, **kwargs)
                    break
                except Exception as exc:
                    launch_errors.append(str(exc).splitlines()[0])
            if browser is None:
                return {"status": "error", "error": "Could not start Chrome/Chromium: " + "; ".join(launch_errors[:2]), "results": [], "log": launch_errors}
            context = browser.new_context(locale="de-DE", timezone_id="Europe/Berlin", viewport={"width": 1280, "height": 900})
            page = context.new_page()
            log(f"Opening search page: {search_url}")
            try:
                page.goto(search_url, wait_until="domcontentloaded", timeout=35000)
            except PlaywrightError as exc:
                # A timeout may still leave a usable rendered page.
                log(f"Navigation warning: {str(exc).splitlines()[0]}")
            try:
                page.wait_for_timeout(3000)
            except Exception:
                pass
            final_url = page.url
            title = ""
            html = ""
            try:
                title = page.title()
            except Exception:
                pass
            try:
                html = page.content()
            except Exception:
                pass
            results, blocked = extract_recipe_results(html, final_url, profile, recipe)
            log(f"Page title: {title or '(none)'}; {len(results)} matching result(s).")
            if blocked:
                status = "blocked"
                log("The site presented a bot check/access block. No CAPTCHA solving was attempted; use the manual search link.")
            elif results:
                status = "found"
            else:
                status = "no_results"
            return {
                "status": status,
                "results": results,
                "search_url": search_url,
                "final_url": final_url,
                "page_title": title,
                "blocked": blocked,
                "error": "",
                "log": [],
            }
    except Exception as exc:
        return {"status": "error", "error": str(exc), "results": [], "log": [str(exc)]}
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def scan_urls_for_profile(profile: dict[str, Any], progress: Callable[[str], None] | None = None) -> list[dict[str, Any]]:
    """Run every configured recipe and return normalized outcomes keyed by recipe id."""
    log = progress or (lambda _msg: None)
    outcomes: list[dict[str, Any]] = []
    for recipe_id, recipe in RECIPES.items():
        log(f"[{recipe_id}] Starting broker search…")
        outcome = scan_broker_recipe(recipe, profile, progress=log)
        outcome["recipe_id"] = recipe_id
        outcome["broker_id"] = recipe["broker_id"]
        outcomes.append(outcome)
        log(f"[{recipe_id}] Status: {outcome.get('status')}")
    return outcomes
