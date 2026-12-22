# Footprint

A local-first personal data removal manager for macOS, built for Germany / GDPR.

Footprint finds places where your identity appears online, lets you choose what stays public, and prepares or sends erasure requests from your own mailbox. It has no cloud account, subscription, telemetry, or remote backend. Everything runs on your Mac at `127.0.0.1`.

The app ships with **no profile and no personal data**. On first launch it opens a start screen explaining how the workflow fits together. You add your own details, and your data stays in a local encrypted database on your machine.

## How it works

1. **Create a private profile.** Enter your name, email addresses, and optionally your address, phone, and date of birth. It is encrypted at rest, with the key stored in your macOS Keychain.
2. **Find where you appear.** Scan mailbox headers for accounts and services, add a public URL, run a breach check, or browse the built-in broker catalog.
3. **Decide in the inbox.** Every finding waits for you: **Keep online**, **Remove**, **Not mine**, or **Snooze**. Kept items are remembered and never queued again.
4. **Send and track.** Review each GDPR letter (German, English, or Japanese), approve it from your own mailbox, and track replies, 30-day follow-ups, and re-checks. A case is only marked **verified removed** when you confirm it.

## What it does

- **Broker catalog:** 465 curated data broker records from the open-source Tarnblau catalog. 179 are relevant to Germany/EU residents, 48 are focused on Germany, and 167 of the regional entries have a verified privacy email. Each record keeps its source links, checked date, legal categories, required identifiers, and ID-check notes.
- **Decision inbox:** Every broker listing, custom URL, mailbox account finding, and breach waits for your decision: **Keep**, **Remove**, **Not mine**, or **Snooze**. Kept items stay kept across later scans. For batch triage, tick individual findings or **Select all in this view**, then use the sticky action bar to keep, draft, mark not mine, or snooze several at once: **Keep selected**, **Draft requests** (or **Remove & send** when auto-send is on, up to 25 per batch), **Not mine**, and **Snooze 30 days**. Batch Remove skips breaches, which can instead be marked handled with Keep selected, and uses saved contact details only so it stays fast; account findings without a saved privacy email become manual drafts.
- **GDPR requests (German, English, Japanese):**
  - Data brokers: erasure request in German, English, or Japanese citing Art. 17, Art. 21(2), and Art. 19 GDPR. Address, phone, and date of birth are included only where the broker lists them as matching identifiers and you allow it.
  - Custom websites: fetches the public page, looks for your identifiers, tries to find the site's privacy email/contact page, and drafts an erasure request.
  - Accounts: turns an account found in your mailbox into an account-closure + erasure request. On "Delete account", Footprint tries the service's public website to find a privacy email automatically; if none is found, the draft becomes a manual task where you can add a recipient.
  - Language matching: German for German/AT/CH brokers and `.de`/`.at`/`.ch` domains; Japanese for `.jp` domains, Japanese pages, Japanese email subjects, or brokers accepting Japanese; English for detected English targets and brokers that only list other languages. The profile's fallback language is used only when nothing can be detected. On any draft, pick another language and click **Rewrite letter in selected language** to regenerate the subject and letter (also rewrites follow-ups in that language).
- **Mailbox discovery (Apple Mail first):** Uses the email accounts already configured in macOS Mail. Footprint reads Mail's local index in place, read-only, inspecting only `From`, `Subject`, and `Date` inbox headers and grouping sender domains into accounts/services. No message bodies are read during discovery. A separate read-only IMAP mailbox can be connected as an alternative.
- **Reply tracking:** Reads replies to sent requests from Apple Mail's local store (or the connected IMAP mailbox), classifies verification/completion/refusal hints, and updates the case. A broker merely claiming completion is **not** marked verified; you confirm that or re-check the source.
- **Follow-ups:** Prepares a reminder letter in the request's language after 30 days (Art. 12(3) GDPR deadline), sends it as a reply when possible, and tracks re-check dates.
- **Breach check (free, no key):** Uses XposedOrNot's free public breach API, with no account or API key. You choose which email addresses to check; selected addresses are sent to `api.xposedornot.com`. Breaches are "change password and mark handled" items, never removal email targets. The newest 30 breaches per email are recorded.
- **Custom URLs:** SSRF-guarded page fetch, identifier matching, contact discovery, manual fallback if a page cannot be read or no privacy contact exists.
- **Draft management:** Edit any draft, rewrite it in another language, or delete drafts individually or in bulk. Deleting a draft linked to an inbox finding returns that finding to Open. Sent and active requests stay in your case history.
- **Automatic sending:** After you approve a draft, it is sent from your own account via SMTP or, if you choose an account under Mailbox & settings, handed to Apple Mail via AppleScript. You can send up to 25 at once from the Requests page. For a more hands-off flow, enable **Auto-send when I click Remove** in your profile: clicking Remove on an email-ready finding then sends the request immediately from your chosen sender (that click is your approval). Manual tasks (forms, postal, ID checks) still become drafts. Off by default.

## Quick start

Requirements: macOS, Python 3.12+ (managed by [`uv`](https://docs.astral.sh/uv/)), and Google Chrome for the optional public-page scan. If Chrome is missing, install Chromium once with `uv run playwright install chromium`.

```bash
git clone https://github.com/StibaDu/footprint.git
cd footprint
./run.sh
```

`run.sh` installs dependencies if needed, starts the app on `http://127.0.0.1:8765`, and opens your browser. Press `Ctrl+C` in the terminal to stop it.

On first launch, Footprint opens the start screen at `/` (also available at `/welcome`). Click **Create your encrypted profile** to begin. You can revisit `/welcome` at any time from **How it works** in the sidebar.

### First run

1. **Identity profile:** enter your full name, email address(es), and optional address/phone. Use only your own details; this is encrypted with a key in your macOS Keychain.
2. **Mailbox & settings** (optional to start): Footprint lists the accounts already in Apple Mail on this Mac. Pick one under **Use Apple Mail for sending** if you want removal requests sent through Mail.app; scanning and reply sync from Apple Mail work without picking a sender. You can also connect a separate IMAP/SMTP mailbox as an alternative (app password required). The first Apple Mail read or send may ask for **Full Disk Access** (System Settings → Privacy & Security) and **Automation** permission to control Mail.
3. **Discover:**
   - Scan Apple Mail's inbox index (or the connected IMAP mailbox) for accounts/services, and check replies to sent requests.
   - Add any public URL that lists you.
   - Run a free breach check with XposedOrNot; select the email addresses to check (profile and Apple Mail addresses are listed automatically). No API key is needed.
   - Optionally run the experimental public broker-page scan.
4. **Broker catalog:** pick brokers and click **Create draft requests**. This creates drafts only.
5. **Requests:** open each draft, check the recipient and letter, then **Approve & send**. Requests with no verified email, or to sites that require forms/ID checks, become manual tasks with links and copyable letters. Drafts can be deleted individually (on the draft page or row) or in bulk from the Requests page; sent and active requests stay as case history.
6. **Decision inbox:** for findings, choose **Keep online** or **Remove → draft request** on each card. For several findings at once, tick their checkboxes (or **Select all in this view**) and use **Keep selected**, **Draft requests**, **Not mine**, or **Snooze 30 days** in the action bar. By default nothing is sent from the inbox until you approve drafts; if you enabled **Auto-send when I click Remove**, email-ready removals send when you click Remove or **Remove & send**.
7. Re-check **Overview** for due follow-ups and re-checks. Connect a mailbox to let the app check replies automatically every six hours while running.

### Trying it safely

You can explore the entire UI without a mailbox. To test sending, use a mailbox you control and send only to yourself first. The app will not send anything unless you press **Approve & send** (or enable auto-send and click Remove).

### Running a second profile

Footprint is designed for one person per local data directory. For a partner or family member, use a separate data folder and mailbox:

```bash
FOOTPRINT_DATA_DIR="$HOME/Library/Application Support/Footprint-Second" FOOTPRINT_PORT=8766 ./run.sh
```

You can also override the data directory with `FOOTPRINT_DATA_DIR` for testing or backups.

## Where data lives

- Database: `~/Library/Application Support/Footprint/footprint.db` (SQLite), unless `FOOTPRINT_DATA_DIR` is set.
- Vault key: macOS Keychain item `com.footprint.vault` (service), account `default`. If Keychain is unavailable, a mode-600 `vault.key` file is created in the data directory instead.
- Profile data, letter bodies, message content, email credentials, and the chosen Apple Mail sender address are encrypted at rest with Fernet (AES-128-CBC + HMAC). Non-sensitive case metadata (target name, status, dates) is stored in plain columns for listing.
- Apple Mail's own data in `~/Library/Mail` and `~/Library/Accounts` is only read in place (read-only SQLite / `.emlx` reads); Footprint does not modify Mail. Header-derived account findings and reply messages it keeps for case files are stored in Footprint's own encrypted database.
- No outbound connection is made except:
  - the public URL(s) you submit for analysis (and same-site privacy/contact links from that page),
  - public broker search pages during the experimental scan,
  - your IMAP/SMTP servers (only if you connect one),
  - `api.xposedornot.com` if you run a breach check (selected email addresses only),
  - GitHub is not contacted at runtime; the catalog is bundled.
- Localhost only: the server binds `127.0.0.1`, rejects non-loopback `Host` headers, and blocks cross-site form posts.

**Backup:** quit Footprint, then back up both the database folder and the Keychain item. On a new Mac, restore the key to Keychain service `com.footprint.vault`, account `default`, before opening the copied database. `Export JSON` / `Export CSV` in the sidebar export decrypted case data without mailbox passwords or other secrets.

## Project layout

```
app/
  main.py            FastAPI routes, security middleware, scheduler
  service.py         Decisions, request lifecycle, workers, exports
  mailer.py          SMTP sending, IMAP header scan, reply sync, classification
  macmail.py         read-only Apple Mail bridge: accounts, inbox index, .emlx replies, AppleScript sending
  scanner.py         SSRF-guarded fetch, custom URL analysis, XposedOrNot breach check, public-page scan
  recipes.py         Experimental public search recipes
  catalog.py         Broker catalog loader/filter
  languages.py       German/English/Japanese detection from domains, metadata, page language and subjects
  templates_text.py  German/English/Japanese GDPR letters and follow-ups
  crypto.py          Fernet vault + Keychain key
  db.py              SQLite schema and helpers
  templates/         Server-rendered UI (welcome.html is the first-run start screen)
  static/            CSS, JavaScript, fonts, favicon
data/catalog/brokers/  465 broker JSON records (Tarnblau, Apache-2.0)
tests/               Pytest suite
run.sh               Start the local app and open the browser
```

## Development and tests

```bash
uv sync
uv run pytest -q
```

The suite covers the start screen, profile and catalog counts, draft creation and deletion, letter content, mocked SMTP and Apple Mail send/follow-up, Apple Mail account mapping, header-only inbox scans, reply classification from `.emlx`, free XposedOrNot breach checks, custom URL analysis/contact discovery, German/English/Japanese language matching and draft rewriting, single and batch inbox decisions, account deletion drafts, mailbox scan aggregation and keep preservation, reply sync and dedupe, mailbox settings encryption, SSRF blocking, export redaction, and security headers.

The GitHub Actions workflow in `.github/workflows/tests.yml` runs the same test command on every push and pull request.

## Honest limits

- **Not every place on the internet.** Footprint can only find what its sources see: the bundled broker catalog, accounts that emailed your mailbox, URLs you submit, breach records indexed by XposedOrNot, and three experimental public search pages. It is not a complete crawl of the web.
- **Public-page scan is experimental.** Radaris.de, Yasni, and Das Telefonbuch change their pages and may show bot checks. Footprint never solves CAPTCHAs. When a site blocks the scanner, it says so and leaves the request as a manual task.
- **Requests vs. discovery.** The catalog is a removal-request list, not proof that every broker holds your data. Many brokers answer a GDPR request by saying they hold nothing or asking for identity verification. Catalog emails and notes come from the Tarnblau records checked 6–9 December 2026; verify a draft if a site has changed.
- **Manual work remains.** Some brokers, people-search sites, and services require web forms, email confirmation, postal mail, phone calls, or an ID check. Footprint prepares the letter and tracks the task, but does **not** upload government IDs, solve CAPTCHAs, or forge authorization. You complete those steps.
- **No account creation.** Footprint cannot create a mailbox or online accounts for you. It can guide you to an app password for an existing or dedicated mailbox you create.
- **Account deletion by email may not be enough.** Some services only close accounts through in-app settings or support chat. Use the manual link and mark the task sent/done yourself.
- **Not everything can be erased.** Court records, government records, social posts, news, and data a controller must retain by law fall outside automatic deletion. Credit agencies (SCHUFA, Creditreform, etc.) may have legal bases or retention duties; the German letters ask for erasure only to the extent legally required and for an explanation of retention.
- **Jurisdiction:** letters use German GDPR wording for German-language targets, Japanese GDPR wording for Japanese targets, and English GDPR wording otherwise. Detection is heuristic (domain, catalog metadata, page language, email subjects); review and rewrite any draft whose language looks wrong. They are not legal advice.
- **One person, one local profile.** For a partner or family member, use a separate data directory and separate mailbox.
- **Replies from unrecognised domains** are not auto-linked. Add a note to the case manually or reply from your mail client and keep the case updated.
- **Apple Mail permissions:** Reading Mail's local index requires Full Disk Access for the app running Footprint (for example Terminal); sending through Mail.app requires Automation permission to control Mail. Without those, use the IMAP/SMTP option or copy drafts and mark them sent manually.
- **Apple Mail replies and threading:** Reply sync reads local `.emlx` files; a message that Mail has not downloaded locally cannot be read. Follow-ups sent through Mail.app are composed as new messages (AppleScript cannot set `In-Reply-To`), while SMTP follow-ups thread normally.
- **Breach data is not exhaustive:** XposedOrNot is a free public index; a "no breaches" result means that index has no record, not that no leak exists. Every breach check sends the selected email address(es) to `api.xposedornot.com`.

## License and third-party data

Footprint's own code is released under the MIT License; see `LICENSE`.

The broker catalog is from [Tarnblau](https://github.com/SomnaiseResearch/tarnblau), licensed under Apache-2.0. The bundled fonts (Host Grotesk and Atkinson Hyperlegible Mono) are licensed under the SIL Open Font License 1.1. See `THIRD_PARTY_NOTICES.md` and `licenses/` for details.
