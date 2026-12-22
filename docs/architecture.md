# Architecture & Source Layout

Starting in `1.3.0`, `media_bot/` is organized into **eight domain packages** and **six top-level entrypoints**. The layout is designed so that you can inspect or branch a single capability—such as a Telegram-only bot without social-media downloaders—without hunting through flat top-level files.

## Domain dependency overview

```mermaid
flowchart LR
    TG["media_bot/telegram/<br/>Polling, access, commands, menus, delivery, push"] --> CORE["media_bot/core/<br/>Config, SQLite, queue, URL policy, storage, limits"]
    AI["media_bot/ai/<br/>/ask and /translate + OCR"] --> CORE
    AI --> TG
    PLAT["media_bot/platforms/<br/>Worker + IG, Bilibili, YouTube, TikTok, X, Threads"] --> CORE
    PLAT --> ACCT["media_bot/accounts/<br/>Broker, pools, API keys, usage, health"]
    PLAT --> BRW["media_bot/browser/<br/>Isolated Chromium / noVNC profile slots"]
    PLAT --> TG
    WEB["media_bot/web/<br/>HTTP server, admin auth, console views"] --> CORE
    WEB --> ACCT
    WEB --> AI
    WEB --> TG
    BRG["media_bot/bridges/<br/>Push socket & Instagram Archive bridge"] --> CORE
    BRG --> PLAT
    TG -.->|"optional AI admission"| AI
```

## Top-level entrypoints (`media_bot/*.py`)

Only six files live at the root of `media_bot/`. Four of them are thin compatibility entrypoints that preserve existing Linux systemd units, host deployment tooling, and documented operator CLIs without requiring host-level edits during application upgrades:

| File | Role | External contract |
| --- | --- | --- |
| `media_bot/__init__.py` | Package version (`__version__`) | Packaging, CI, admin UI version badge |
| `media_bot/__main__.py` | Main CLI dispatcher (`worker`, `web`, `broker`, `push`, `refresh-cookies`) | `telegram-social-downloader` / `python -m media_bot <component>` |
| `media_bot/storage.py` | Thin wrapper forwarding to `media_bot.core.storage` | `ExecStartPre` (`python -m media_bot.storage --check [--download]`) |
| `media_bot/profile_service.py` | Thin wrapper forwarding to `media_bot.browser.service` | `tsm-profile-op@.service` (`python -IB -m media_bot.profile_service %i`) |
| `media_bot/push_socket.py` | Thin wrapper forwarding to `media_bot.bridges.push_socket` | Host `deploy/upgrade.py` (`from media_bot.push_socket import exchange`) |
| `media_bot/admin_auth.py` | Thin wrapper forwarding to `media_bot.web.auth` | Operator password-hash CLI (`python -m media_bot.admin_auth`) |

## Domain packages

### 1. `media_bot/core/` — Shared infrastructure

| Module | Responsibility |
| --- | --- |
| `__init__.py` | Facade re-exporting `db`, `jobs`, `urls`, and `ipc` with PEP 562 lazy `MEDIA_BOT_DATA` resolution so standalone callers (e.g., `takaneko_telegram`, `--env-file`) can import `media_bot.core.*` safely before `MEDIA_BOT_DATA` is populated |
| `config.py` | Environment file loading and per-component validation |
| `db.py` | SQLite WAL connections, schema migrations, `retry_write`, persistent `settings` |
| `jobs.py` | Durable `jobs` / `batch_items` admission, platform cooldowns, rolling `media_budget` |
| `urls.py` | Host allowlists, URL canonicalization/classification, SSRF-pinned `public_https` redirect resolution |
| `ipc.py` | Unix-socket HTTP RPC client (`UnixHTTP`, `rpc`), `digest`, confined `safe_file` path check |
| `storage.py` | Filesystem UUID / mount verification and 5 GiB reserve check |
| `limits.py`, `download_size.py` | Transfer, file-size (2,000 MB), and retention constants |
| `local_socket.py` | Safe Unix socket reservation and permissions |
| `features.py` | Runtime feature switches (per-platform downloads, `/translate`, `/ask`, providers) |
| `error_log.py`, `notifications.py` | Sanitized operational error log and owner alert delivery |
| `retention.py`, `links.py` | Media/session expiry sweep and expiring capability download links |

### 2. `media_bot/telegram/` — Telegram Bot interaction layer

All Telegram Bot API transport, polling, authorization, UI menus, delivery, and subscription push handling live in one package. `tests/telegram/test_telegram_layout.py` enforces that `media_bot/telegram/polling.py` has **zero imports from `media_bot.platforms`**.

| Module | Responsibility |
| --- | --- |
| `api.py` | Cloud and Local Bot API HTTP client, file payload routing, `TelegramError` classification |
| `polling.py` | `getUpdates` loop, bot identity caching (`getMe`), update authorization, job status updates, and command dispatch |
| `inbox.py` | Durable `telegram_inbox` queue with per-chat ordering and crash recovery |
| `access.py` | Owner/approved/pending/rejected/revoked user membership enforcement |
| `bot_ui.py` | Private chat `/start`, `/help`, `/status`, `/settings` commands and inline keyboard callbacks |
| `group_download.py`, `command_reply.py` | Group `/download` command parsing and reply/quote target resolution |
| `group_menu.py` | Automatic Telegram `setMyCommands` menu synchronization |
| `message_links.py` | Extracting URLs from message text, captions, and Telegram entities |
| `preferences.py` | Per-user quality, HDR, and Instagram/TikTok scope preferences |
| `delivery.py` | Album grouping, video/photo/document fallback, Local Bot API delivery, and uncertain-send protection |
| `push.py` | Local Unix-socket receiver validating external subscription providers before sending to Telegram |

### 3. `media_bot/ai/` — Optional AI commands

| Module | Responsibility |
| --- | --- |
| `ask.py` | `/ask` multi-turn Gemini Q&A sessions (6-hour TTL, inline media/quote handling, Google Search grounding) |
| `translations/` | `/translate` text, image, and multi-image album OCR (`commands`, `ocr`, `albums`, `image_cache`, `replies`, `sources`) |

### 4. `media_bot/accounts/` — Credential broker and pool health

| Module | Responsibility |
| --- | --- |
| `broker.py` | Privileged credential Unix-socket daemon (`python -m media_bot broker`) |
| `pool.py` | Multi-account pool selection, pinning, rotation, and platform labels |
| `api_keys.py` | Gemini / OpenAI API key storage and rotation |
| `usage.py` | Bounded per-account usage event history |
| `login_health.py` | Asynchronous sign-in verification queue and status tracking |
| `cookie_maintenance.py`, `maintenance_incidents.py` | Scheduled `refresh-cookies` entrypoint and incident tracking |
| `pool_checks.py` | Admin-triggered "Simulate Telegram request" single-post checks and `ffprobe` validation |

### 5. `media_bot/browser/` — Isolated Chromium / noVNC profile slots

| Module | Responsibility |
| --- | --- |
| `profiles.py`, `ownership.py` | Slot registry and exclusive per-account profile ownership |
| `protocol.py`, `client.py`, `service.py` | Seqpacket IPC between worker and per-slot `tsm-profile-op@*.service` daemons |
| `jobs.py`, `budget.py`, `messages.py` | Verification job reconciliation, rate budget, and user-facing profile error copy |
| `native/` | In-slot native browser runners split into `common.py`, `instagram.py`, and `youtube.py` |

### 6. `media_bot/platforms/` — Social-media downloaders & worker supervisor

| Module | Responsibility |
| --- | --- |
| `worker.py` | Multi-platform download threads, batch processing, and top-level worker supervisor (`python -m media_bot worker`) |
| `common/` | Subprocess capture (`capture.py`), magic-byte/`Content-Type` extension sniffing (`media_format.py`), quality/HDR preference matching (`media_preferences.py`), `ffprobe` metadata (`video.py`), `gallery-dl` and `yt-dlp` runners (`gallery_runner.py`, `yt_runner.py`) |
| `instagram/` | Instagram web/GraphQL/story/timeline/reel/archive adapters and rate-limit policy |
| `bilibili/` | WBI API-direct client & risk-cookie bootstrap (`client.py`), cookie lifecycle/health & QR auth (`cookies.py`, `qr_svg.py`), and yt-dlp extractor integration (`extractor.py`) |
| `youtube/` | YouTube session/cookie bootstrap, persistence, and scheduled health checks (`bootstrap.py`, `cookies.py`, `maintenance.py`, `session.py`) |
| `tiktok/`, `threads/`, `twitter/` | Platform-specific extractors and error classification |

### 7. `media_bot/web/` — Web administration console

| Module | Responsibility |
| --- | --- |
| `server.py` | Authenticated HTTPS-behind-proxy HTTP server (`python -m media_bot web`) |
| `auth.py` | Scrypt administrator password verification |
| `admin/` | Admin actions, forms, views, feature controls, maintenance console, service tests, and bundled `console.css` |

### 8. `media_bot/bridges/` — Local service bridges

| Module | Responsibility |
| --- | --- |
| `push_socket.py` | Authenticated `AF_UNIX` `SOCK_SEQPACKET` transport with `SO_PEERCRED` and `SCM_RIGHTS` FD passing |
| `archive_bridge.py` | Local bridge allowing the companion Instagram Archive service to share the Instagram account pool |

---

## Branching a Telegram-only bot (Quick Locator Checklist)

If you branch this repository to build a **Telegram-only bot** (without social-media downloaders or browser automation), here is the exact scope you need to inspect:

1. **Always keep & inspect**:
   - `media_bot/telegram/` — every Telegram API call (`api.py`), polling loop (`polling.py`), durable inbox (`inbox.py`), user/group access control (`access.py`), menus (`bot_ui.py`, `group_menu.py`), and message/media delivery (`delivery.py`).
   - `media_bot/core/` — environment validation (`config.py`), SQLite state & settings (`db.py`), storage/limits (`storage.py`, `limits.py`), feature flags (`features.py`), and error logging (`error_log.py`).
   - `media_bot/__main__.py` — update the component dispatcher to start your Telegram polling entrypoint directly instead of `media_bot.platforms.worker`.
2. **Optional (keep only if needed)**:
   - `media_bot/ai/` — keep if you want `/ask` or `/translate` (otherwise remove the two admission calls `_admit_translation` / `_admit_ask` in `media_bot/telegram/polling.py`).
   - `media_bot/web/` — keep if you want the web admin console and user-approval panel.
   - `media_bot/bridges/push_socket.py` + `media_bot/telegram/push.py` — keep if external local services push notifications through your bot.
   - `media_bot/accounts/broker.py` + `media_bot/accounts/api_keys.py` — keep if you want isolated Unix-socket bot-token / AI-key storage.
3. **Entire directories you can ignore or remove**:
   - `media_bot/platforms/` (all downloaders, `gallery-dl`/`yt-dlp` runners, and `platforms/worker.py`)
   - `media_bot/browser/` and `media_bot/profile_service.py` (Chromium / noVNC slot subsystem)
   - `media_bot/accounts/{pool,usage,login_health,cookie_maintenance,maintenance_incidents,pool_checks}.py`
   - `media_bot/bridges/archive_bridge.py`
   - `services/takaneko/`

## Test suite layout (`tests/`)

The `tests/` tree mirrors the domain packages so you can run either the entire suite or a single domain directly:

```sh
# Full unit test suite
python -m unittest discover -s tests

# Telegram-only tests
python -m unittest discover -s tests/telegram -t .

# Other domains: tests/{core,ai,accounts,browser,platforms,web,takaneko,deploy}
python -m unittest discover -s tests/core -t .
```
