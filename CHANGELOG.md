# Changelog

## Unreleased

### Changed

- Fix TikTok `/photo/` slideshow and gallery-dl downloads failing with SlardarWAF `HTTP 403` (`media_bot.platforms.tiktok`, `media_bot.platforms.common.gallery_runner`, `tests.platforms.test_adapters`): set `browser: False` and `python-requests` default `User-Agent` in `tiktok.options()` so `gallery-dl` stops sending mismatched Firefox browser headers that trigger TikTok's SlardarWAF challenge/403, attach `imagePost` CDN mirror fallbacks (`_fallback`) per item without cross-item leakage, and extend magic-byte extension normalization (`_normalize_media_extension`) to TikTok downloads (`1.3.0.dev9`).
- Prepend a clickable Telegram sender hashtag (e.g. `#松本ももな`) to Takaneko Fanclub post headers (`services/takaneko/takaneko_telegram/takaneko_content.py`, `media_bot/telegram/push.py`, `services/takaneko/takaneko_telegram/transport.py`, `services/takaneko/takaneko_telegram/backfill_tags.py`, `docs/push.md`): add `_sender_hashtag()` and prepend it outside translation requests in `article_blocks()` (skipping unknown `未提供` or empty senders), add `op: "edit"` (`editMessageText`) support to the push transport with matching access and subscription guards, and provide an idempotent `python -m takaneko_telegram.backfill_tags` CLI utility (`--dry-run`, `--limit`, `--delay`) to retroactively prepend sender hashtags to previously delivered posts.
- Sync `README.md`, `docs/takaneko.md`, `docs/push.md`, and `docs/admin-ui-guidelines.md` with current Takaneko (sender hashtags, immediate recovery poll, expired session & 30-day `messageBox` agreement alerts), `/ask`, and Bilibili (WBI API-direct, multi-format/QR login, cookie health, cooldown cancel) behavior; update `AGENTS.md` to require reading and checking `README.md` / `docs/*.md` on every commit/PR and bumping the `.dev<N>` version in `pyproject.toml` and `media_bot/__init__.py` by default (`1.3.0.dev8`).
- Detect expired Takaneko Fanclub refresh tokens and send a deduplicated owner Telegram alert (`services/takaneko/takaneko_telegram`, `media_bot.core.error_log`, `media_bot.telegram.push`, `media_bot.core.notifications`): raise `FanclubLoginRejected` in `Client._authenticate()` when `/auth/refresh` returns HTTP 400 with no usable fallback access token (including when FaveConnect rejects an expired access token with HTTP 403 or 401), allow `Client.check_session()` to refresh once on HTTP 403 as well as HTTP 401 so `/subscriptions` `Test connection` accurately reports expired sessions as `unauthorized`, map expired-session poll/content failures to `fanclub_session_expired` (plus raw HTTP 401 poll/read failures) in `/errors` and owner Telegram alerts, and reset `takaneko_next_poll` and pending post `retry_at` on `set_session` so newly saved refresh tokens trigger immediate recovery.
- Block stripped/empty HTTP 200 Takaneko Fanclub responses when FaveConnect's periodic 30-day `messageBox` agreement expires (`services/takaneko/takaneko_telegram`, `media_bot.core.error_log`, `media_bot.telegram.push`, `media_bot.core.notifications`): verify meaningful title/text/media content in `Client.detail()` and `prepare_post()` before writing `source.json` or `article-layout-v3.json`, probe `GET /auth/agreements` when a notification response contains no content fields (`FanclubAgreementRequired` vs `FanclubEmptyContentError`), hold affected posts in `pending` for automatic retry without delivering `標題：未提供` / `（無文字）` stubs to subscribers, record `fanclub_agreement_required` / `fanclub_empty_content` in `/errors`, and enqueue a deduplicated owner Telegram alert when `failure_alerts` is enabled.
- Enrich owner failure, pause, and partial-delivery Telegram alerts (`media_bot.core.notifications`, `media_bot.platforms.worker`, `media_bot.telegram.delivery`) with structured request context (Job ID, HKT timestamp, platform/mode, requester identity and private/group scope, URL or batch failed items, account/browser method, preferences) and sanitized technical error diagnostics (stage, user-facing message, capture exit/failure code, HTTP errors, request/file counts, sanitized `instagram_diagnostic` / `profile_diagnostic` fields, file delivery breakdown, and exception type/status codes) while keeping `admin_alert_queue` and `admin_errors` content-free on disk, stripping all credential/cookie/token keys, preserving context across HTTP 429 retries, and capping alerts to 3,800 characters.
- Document the `1.3.0` modular architecture (Phase 4): add `docs/architecture.md` with the 8-domain dependency diagram, 6-file top-level host-contract table, complete package reference, and a **Minimal Telegram-only branch checklist**; update `README.md` source layout and `docs/admin-ui-guidelines.md` (`media_bot/web/admin/console.css`).
- Complete `1.3.0` package restructuring (Phase 3): consolidate AI commands under `media_bot.ai` (`ask`, `translations/*`), credential broker and account pool maintenance under `media_bot.accounts` (`api_keys`, `broker`, `cookie_maintenance`, `login_health`, `maintenance_incidents`, `pool`, `pool_checks`, `usage`), web administration under `media_bot.web` (`auth`, `server`, `admin/*` with `console.css` package data), local Unix-socket bridges under `media_bot.bridges` (`archive_bridge`, `push_socket`), and core infrastructure under `media_bot.core` (splitting `core.py` into `db`, `jobs`, `urls`, `ipc` with lazy `MEDIA_BOT_DATA` resolution so standalone callers like `takaneko_telegram` and `--env-file` CLI invocations import `media_bot.core.*` safely without pre-setting `MEDIA_BOT_DATA`); reduce top-level `media_bot/*.py` to only 6 files (`__init__`, `__main__`, and the 4 thin host-contract entrypoints `storage`, `profile_service`, `push_socket`, `admin_auth`); update `services/takaneko/takaneko_telegram`, `pyproject.toml`, and `.github/workflows/release.yml`; and organize all remaining tests under `tests/{ai,accounts,web,core,takaneko,deploy}/`.
- Continue `1.3.0` package restructuring (Phase 2): consolidate all Telegram Bot API transport, polling, update authorization, access control, UI commands/menus, group download routing, inbox persistence, delivery, preferences, and push transport under `media_bot.telegram` (`api`, `access`, `bot_ui`, `command_reply`, `delivery`, `group_download`, `group_menu`, `inbox`, `message_links`, `polling`, `preferences`, `push`); split `media_bot.worker` cleanly into `media_bot.telegram.polling` (zero imports from `media_bot.platforms`) and `media_bot.platforms.worker`; remove the empty `media_bot.processing` package; update `media_bot.__main__` component routing; and organize Telegram tests under `tests/telegram/` with layout and boundary verification.
- Begin `1.3.0` package restructuring (Phase 1): remove 15 zero-caller legacy compatibility shims (`batch_ocr`, `ig_cookie_refresh`, `instagram_*`, `threads_runner`, `translation*`, `twitter_runner`, `web_layout`); consolidate isolated browser profile modules under `media_bot.browser` (splitting the 1,441-line `profile_native.py` into `browser/native/{common,instagram,youtube}.py` while keeping thin host systemd entrypoint `media_bot.profile_service`); consolidate all platform adapters and shared runners under `media_bot.platforms` (`common/`, `instagram/`, `bilibili/{client,cookies,extractor,qr_svg}`, `youtube/{bootstrap,cookies,maintenance,session}`, `tiktok/`, `threads/`, `twitter/`); and organize matching tests under `tests/browser/` and `tests/platforms/`.

## 1.2.8 — 2026-12-22

### Added

- Add the **MIT + NO CLAUDE License (MITNC-1.0)** (`LicenseRef-MITNC-1.0`) in `LICENSE` and bundle it in release distributions (`pyproject.toml`, `MANIFEST.in`, and `README.md`).
- Add Bilibili BV, av, `/s/video/`, `b23.tv`, and `bili2233.cn` video downloads in private chats, group replies and mixed batches. Preserve the selected part and per-job quality and HDR preferences, request 4K/HDR DASH streams (`fourk=1`) via WBI `playurl`, prefer native MP4 and merge audio and video without re-encoding under one media reservation and a combined 2000 MB limit.
- Add a separate Bilibili cookie pool, verified sign-in, anonymous access only for an empty pool, platform controls and account or pool simulations. Reject previews, redirects to other extractors, mismatched videos and incomplete downloads, while pruning unselected fragmented/unapproved candidate formats when valid MP4/DASH streams exist. Report session-specific quality and login failures without exposing credentials.
- Support bounded gzip decoding for Bilibili pages and APIs, HTTP/1.1 `keep-alive` media stream ownership (`_MediaStream`), `Origin: https://www.bilibili.com` headers, PCDN/MCDN (`mcdn` / `szbdyd.com`) deprioritization with automatic `backupUrl` mirror promotion and initial 403/connection failover, cookie-free media requests (including `upos-hz-mirrorakam.akamaized.net`), and resumable HTTP ranges up to 4 MiB. Stop media transfers on unrecoverable HTTP 403, 412, or 429, applying platform cooldown on HTTP 412/429.
- Apply Bilibili quality preferences to the shorter side, prefer higher frame rates at equal quality and show the selected dimensions and fps when known. Cover anonymous, account and credential revision isolation (`session-<sha256>`) in worker retries, scratch recovery, and retention manifest/directory cleanup.

### Changed

- Fix Instagram CDN extension mismatches (`media_bot.media_format`, `profile_native`, `instagram.archive_runner`, `gallery_runner`, and `pool_checks`): detect actual media format from downloaded file magic bytes and response `Content-Type` (preferring magic bytes > `Content-Type` > URL path suffix) so posts whose CDN URL ends in `.png` (or `.webp`/`.heic`) while serving JPEG/WebP/other bytes are saved with the matching extension instead of failing `ffprobe` format verification or delivery, and add `.heic`/`.heif`/`.avif` demuxer coverage in `pool_checks.PROBE_FORMATS`.
- Add OmniGet-inspired Bilibili cookie lifecycle & QR login management: extract exact cookie expiry timestamps (from Netscape `cookies.txt`, JSON cookie exports, QR callbacks, and `SESSDATA`'s embedded server timestamp) alongside 7-day `fresh` / 7–27-day `aging` / 28-day `expired` health badges and cookie counts on Bilibili account cards; support multi-format Bilibili cookie imports (JSON array / `{"cookies": [...]}` exports, Netscape `cookies.txt`, and `Cookie:` headers); add 1-click live `/x/web-interface/nav` `Verify sign-in` (`bilibili-verify-account`) displaying sanitized Bilibili username, UID, and VIP expiry; and add zero-JS, CSP-compliant inline SVG Bilibili mobile-app QR login & in-place cookie refresh (`bilibili-qr` + `media_bot.qr_svg`).
- Prevent Bilibili HTTP 412 Gaia/WAF rate-limit blocks via an OmniGet-inspired API-direct architecture: preserve scoped `.bilibili.com` browser/risk cookies (`buvid3`, `buvid4`, `bili_ticket`, `_uuid`, `b_nut`, `b_lsid`, `buvid_fp`, `bili_jct`, `DedeUserID`) alongside `SESSDATA`, auto-bootstrap and persist 3-day official anonymous risk cookies (`/x/frontend/finger/spi`, `GenWebTicket`, `ExClimbWuzhi`) when absent, cache 30-minute WBI signing keys across captures, query signed WBI JSON endpoints (`/x/web-interface/wbi/view` + `/x/player/wbi/playurl`) directly without scraping `www.bilibili.com/video/*` HTML pages (falling back cleanly if needed), retry transient 412/5xx metadata responses once after refreshing risk cookies, and add Admin Panel Bilibili cooldown status & 1-click cancellation (`bilibili-cancel-cooldown` plus automatic clear on Bilibili cookie save/enable).
- Segment Takaneko Fanclub article translation inputs line-by-line in `takaneko_telegram.takaneko_content` so every `<p>`, `<br>`, `<hr>`, and `&nbsp;` blank-line break stays structurally preserved outside JSON translation segments instead of allowing structured-output models to collapse newlines into spaces or emit literal `\n` escape sequences, while normalizing accidental newline/escaped-`\n` artifacts inside single-line translated segments.
- Set `/ask` conversation session TTL to 6 hours (`SESSION_TTL = 21600`), append a system-generated `<session id: ...>` footer to every `/ask` reply (keeping identical IDs across follow-ups within an active session and issuing a new ID for new or expired sessions without polluting Gemini conversation history), and switch both Telegram `/translate` (text, image, and multi-image OCR) and Takaneko automatic Fanclub article translation (`takaneko_telegram`, supporting `gemini_keys` and optional shared bot `TAKANEKO_SHARED_TRANSLATION_SECRETS` with OpenAI fallback) to `gemini-4-carbon` with `thinkingLevel: "medium"`.
- Continue multi-turn `/ask` conversation sessions (`ask_turns` / `ask_bot_messages` in `state.sqlite3`, up to 12 prior turns with bounded inline media history and branching support) whenever a user quotes or replies to a bot `/ask` response (either with `/ask ...` or via a direct reply/media upload).
- Add Admin Panel model, reasoning level, and Google Search web grounding controls for `/ask` on `/keys` and `/features`, enable Google Search grounding (`tools: [{"googleSearch": {}}]`) by default, surface explicit HTTP 429 Gemini quota guidance, and auto-synchronize Telegram `setMyCommands` menus (`group_menu.sync_all`) when commands, approved users, or groups change.
- Add `/ask` Telegram command (`media_bot.ask`) backed by `gemini-4-carbon` with `thinkingLevel: "medium"`, accepting user prompts, quoted messages/captions, quoted media attachments (labeled under `[Quote content]` / `[Quote media]`), and user-uploaded media or albums (labeled under `[User prompt]` / `[User media]`, up to 20 MB total across images, PDFs, UTF-8 text/code files, videos, and audio via Local or Cloud Bot API), plus a `/features` switch (`ask`) and an interactive Admin Panel `/ask` simulator on `/keys`.

## 1.2.7 — 2026-12-18

- Support `heic`/`heif`/`avif`/`mov`/`jfif` and extensionless CDN media URLs (inferred via `Content-Type`) in `profile_native`, `profile_protocol`, and `instagram.archive_common`.
- Route browser-linked Instagram post lookups (`profile_native`) through the authenticated web GraphQL `doc_id` (`27128499623469141`, with `_optional_post_errors`) whenever web tokens are available, instead of legacy `/api/v1/media/{id}/info/`, and classify `media_transfer`, empty-entry, and `profile_diagnostic` details on Instagram capture failures.
- Track bounded per-account usage history (`media_bot.account_usage`, up to 50 recent events per account in `state.sqlite3`) across Telegram downloads, batch downloads, Instagram Archive bridge runs, Admin Panel URL simulations, and sign-in verification checks, with automatic cleanup when an account is deleted and sanitized display inside each account card on `/accounts`.
- Display the running application version (`media_bot.__version__`) in the authenticated Admin Panel navigation rail and Bot status overview.
- Document in `AGENTS.md` that `dev`/trial builds must never be tagged on Git or GitHub (only formal stable `vX.Y.Z` releases are tagged), and isolate offline account/web tests from host `/etc/telegram-maintenance/profiles.json` while verifying retained `cookie_backup` separation on browser profile bindings.

## 1.2.6 — 2026-12-04

- Redesign the Admin Panel (`media_bot.admin`) around a semantic Neon Blue (`#0057ff`) token system (`docs/admin-ui-guidelines.md`), progressive `<details>` disclosure for secondary controls, and a dedicated segmented Sign-in Method Switch separating 1-click mode switching (`use-imported-cookies`) from raw cookie editing (`save-cookies-only`).
- Add interactive Admin Panel simulation & health tests for core services: per-account (`account_id`) and Story URL support in `pool_checks` with simulated Telegram reply previews, a simulated Telegram `/translate` key/pipeline tester (`media_bot.admin.service_tests`), and a Local Bot API reachability check.
- Add Gemini API key management (`gemini_keys` supporting both `AIza` and `AQ.` prefixes) in the secret broker and admin `/keys` view.
- Switch Telegram text and image/album translation to default to Gemini (`gemini-4-hydrogen` with `thinkingLevel: "low"`), falling back to OpenAI (`gpt-6.2-sol`) when Gemini fails or has no configured key.

## 1.2.4 — 2026-12-03

- Add an optional local Unix-socket Instagram archive bridge (`media_bot.archive_bridge`) exposing Telegram Downloader's Instagram account pool status, shared cooldown, browser-profile execution (`op: archive` via `tsm-profile-op`), and cookie-mode execution (`media_bot.instagram.archive_runner`) for profile scopes (`posts`, `reels`, `stories`, `highlights`, `avatar`) with streaming media transfer and incremental boundary callbacks.
- Add Instagram Web Reels GraphQL (`media_bot.instagram.reels`) and HD avatar (`media_bot.instagram.avatar`) support to both browser-linked and cookie-based Instagram adapters.

## 1.2.3 — 2026-12-03

- Route browser-linked Instagram Stories discovery and pagination through Instagram's authenticated `/api/graphql` endpoint using the `fb_dtsg`, `lsd`, and `IG_USER_EIMU` tokens already returned during web home verification, avoiding stock `gallery-dl` bundle scraping and unsupported GraphQL calls.
- Verify browser-linked Instagram accounts against Instagram's authenticated web home `PolarisViewer` payload instead of `/api/v1/accounts/current_user/`, which now redirects valid web sessions to `/`.
- Enable the local Deno JavaScript runtime (with remote solver downloads still disabled) and yt-dlp's default authenticated YouTube clients for browser-linked YouTube downloads, with per-request `DENO_DIR` and update-check suppression.
- Save the selected noVNC browser immediately on each account. Downloads for that account resume after browser verification or an explicit return to its saved cookies. The account card shows the previous verification and identifies provider redirects when that information is available.
- Discard captures from an older sign-in revision when the owner changes credentials during a download.
- Show verified YouTube browser accounts and the specific media retrieval failure in Telegram and account download checks. Distinguish unsupported streams, local format processing, and explicit format protections. Stop before downloading when only audio streams are available for a video.
- Check the completed CI run for the exact trial commit when GitHub delays indexing its successful status.
- Use the Instagram browser's saved CSRF token during profile verification and show the failed verification step and available HTTP status on the account card.
- Add controls to refresh Instagram status and cancel the current local cooldown from General settings.
- Download media included in the directly quoted post when a Threads post has no media of its own. Report when Threads withholds the quote.
- Remove standalone sign-in checks for imported Instagram cookies. Use cookies for media downloads and keep sign-in verification available for linked browser profiles.
- Let operators enable public HTTPS domains for Instagram’s interactive sign-in browser while keeping account checks and downloads on the platform allowlist.
- Fetch the latest account verification or download-check status on every refresh and show the recorded Instagram cooldown reason when browser switching is paused.
- Switch an account's download sign-in method from its card and see its browser verification result there. A switch requested while the dedicated browser is busy stays queued for up to ten minutes.
- Allow the Instagram maintenance browser and its HTTPS proxy to reach first-party Facebook Login and Meta account services.
- Give every account its own settings card. Keep platform-wide download controls and service-wide maintenance in General settings, and return to the same account after edits.
- Display the login result once when both account health and the latest check confirm the same status.
- Manage each Instagram and YouTube account's login source, dedicated browser and sign-in checks on the Accounts page. Removing an account retires its browser and clears its private profile before reuse.
- Share Instagram's scheduled sign-in cooldown with the downloader and honor the upstream retry time across accounts.
- Report which step stopped a profile-backed download so the owner can distinguish a verified browser sign-in from an unavailable video.
- Report the stage and a bounded cause when a browser-linked YouTube capture stops. The worker distinguishes human verification, inaccessible formats, transport, storage and output validation.
- Owners can select and verify a browser profile directly from its downloader account in Account pools.
- Preserve an owner's pending browser binding during routine checks, and discard verification results when a newer account outcome supersedes them.
- Let owners verify and bind an isolated browser profile to an Instagram or YouTube downloader account. Existing cookie-based accounts can switch explicitly after verification.
- Keep a private, persistent identity-comparison key for each local downloader profile.
- Add isolated server-browser accounts for Instagram and YouTube. The optional host installer preserves existing sign-ins, supports two concurrent viewers on separate profiles, and provisions restricted per-account local worker sockets.
- Add account-bound Instagram and YouTube checks and bounded media capture using each service browser's dedicated Chromium profile. Capture checks the signed-in identity before requesting media and stops on a provider's login challenge or rate limit.
- Distinguish provider access refusal and a signed-in account without a verifiable identity from an expired login.
- Verify a YouTube viewer who has no channel when the current account settings show the signed-in address and the option to create its first channel. Store a keyed digest scoped to the browser slot.
- Add an owner-only mode for account maintenance. Owners can open the server browser, check downloader credentials and retry eligible jobs using their usual web login.
- Fix the optional maintenance desktop getting stuck on “Connecting” behind a restrictive nginx policy or when loading its browser modules in parallel. Keep a connection available for revoking an open viewer.
- Let a paired maintenance operator request an account-specific downloader sign-in check after a repair and see its outcome before retrying jobs. Checks for separate accounts on one platform are spaced apart.
- Add owner-approved NotSena maintenance devices for Instagram and YouTube. The console shows account verification and review dates, preserves HTTPS cookie import for the owner, and limits retries to eligible sign-in failures.
- Show recent error history on the service homepage and support a private Grok routine for login incidents. Ship the optional noVNC desktop as a separately installed host component.
- Keep production activation independent of publishing a release. Hosts can opt in to tagged-release deployments with `AUTO_DEPLOY_RELEASE_TAGS`.
- Instagram completion messages explain when Instagram muted the music and the downloaded video has no audio track. A licensing notice is shown when Instagram gives that specific reason.
- Threads WebP originals are uploaded as individual documents. Each successful upload has its own receipt. An unconfirmed send stops further delivery for the job. The downloader error log distinguishes transport failures, ambiguous album replies, missing message IDs and failures to save a receipt.
- Instagram downloads now read explicit PQ, HLG and SDR transfer characteristics in VP9 and AV1 renditions. The HDR preference applies within the requested resolution, including silent Reels. Completion notices distinguish a confirmed SDR file from one with missing color metadata. The worker checks the downloaded video stream before reporting its range.
- Update yt-dlp from 2026.10.21 to 2026.11.23 for YouTube and TikTok downloads.

## 1.2.2 — 2026-11-26

- Save new YouTube session cookies after a successful account-bound download or scheduled check when YouTube confirms the account is signed in. Updates apply only to the checked account and revision. Expired or revoked sessions need a fresh browser export.
- Skip partitioned YouTube visitor cookies while saving eligible session cookie updates from the same response. Existing unpartitioned visitor cookies are preserved.

## 1.2.1 — 2026-11-26

- Instagram download messages, account pool checks and the Error log distinguish the bot's local limits from a cooldown caused by an Instagram HTTP 429. Downloads show the Hong Kong retry time, including for batches and after a restart. Older cooldowns without a recorded cause are labelled accordingly.

## 1.2.0 — 2026-11-25

- Connect or switch Fanclub accounts with a single refresh token in **Takaneko subscriptions**. Use **Test connection** to verify the saved login, including while the provider is paused.
- Add a read-only Error log for failed, partial or paused downloads, Telegram push errors and provider health reports. Takaneko subscriptions now contains Fanclub login and recipient settings. Takaneko errors are logged without sending owner reminders.
- Rename the subscription management page to **Takaneko subscriptions**.
- Redesign the web console for desktop and mobile. Connection settings save independently, access and subscription rows show available actions, and credential edits return to the selected pool.
- Allow operators to test a development build on a selected installation by manually deploying its verified CI artifact and commit SHA.
- Add a Features page to the web console for individual download platforms, Telegram translation and OCR, and the optional Takaneko Fanclub service. Paused download platforms and Fanclub subscriptions retain pending work. New Fanclub installations start paused.
- Fix browser sign-in and settings updates when the browser applies the console’s referrer policy to form submissions.
- Organize platform adapters, worker processing, translation and web administration into focused modules. Existing service commands and platform import paths remain available.

## 1.1.1 — 2026-11-25

- Verify the selected media volume and provider services during setup and release upgrades.
- Continue dispatching to eligible subscribers when other recipients lose access or cannot be checked.
- Recover a completed Fanclub attachment after an interrupted receipt write and preserve a differing local file for review.

## 1.1.0 — 2026-11-25

- Include a dedicated Fanclub credential broker in the release wheel. Database checkpoints use the configured service identity and groups.

- Ship the Takaneko Fanclub feed provider with the bot. Operators can connect their own Fanclub session, manage subscribers in the web console and deliver new posts through Telegram.
- Register optional services before activation so an interrupted installation can resume. Test their control socket as the Bot service account on a fresh Linux installation.
- Keep Fanclub discovery, subscription state and delivery checkpoints in a separate service package. The Linux deployment guide covers installing and updating both services.

## 1.0.3 — 2026-11-25

- Remove Telegram deployment announcements and retire outstanding announcement approvals.

- Select the latest published release in the installation guide.

## 1.0.2 — 2026-11-25

- Return the production deployment receipt through the public status endpoint so the Actions job can confirm activation.

## 1.0.1 — 2026-11-25

- Install the standalone Linux service and deploy tested releases from the production workflow.

## 1.0.0 — 2026-11-25

- Download social media from Telegram, select delivery preferences and receive direct files or expiring links.
- Manage access, subscriptions, failure alerts, API credentials and platform account pools from the web console.
- Build and publish versioned Python distributions with GitHub Actions.
