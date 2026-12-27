# Telegram Social Downloader

Download media in Telegram and receive subscriptions from connected services. The worker handles Instagram posts and Stories, TikTok, X, Threads, YouTube videos and Shorts, and Bilibili videos. An HTTPS web console manages the bot. The optional Takaneko service uses your own Fanclub account to send new posts to approved subscribers. Both services ship in the same release.

## What users can do

| In Telegram | Result |
| --- | --- |
| Open a private chat and send `/start` | Register with the bot. Access follows the operator’s approval policy. |
| Send a supported link, or several links together | Receive the media in the chat. The bot groups compatible photos and videos into albums and can deliver other files as documents. |
| Use `/download` in a registered group | Download from the message or its quoted content. The worker checks the requesting member’s access. |
| Change download preferences | Choose Instagram and TikTok content scope, Instagram Story scope, and supported video quality and HDR preferences for new requests. |
| Request a translation | Translate text or supported images (including multi-image albums) in a private chat or registered group when a Gemini or OpenAI API key is configured. |
| Ask a question with `/ask` | Run multi-turn Gemini Q&A (6-hour session TTL, Google Search grounding by default, and quoted or uploaded media up to 20 MB) in private chats or registered groups. |
| Receive updates from a subscribed service | The provider selects recipients and submits updates (such as Takaneko Fanclub posts with clickable sender hashtags, optional translation, and media) for delivery through the bot. |
| Read a status or failure message | See the result in Telegram, including the reason when a request cannot finish. |

## Bilibili videos

Send an HTTPS video link with a BV or av ID (including `/s/video/` share paths) in private chat, in a mixed batch or through a group download command. The bot follows the target of a Telegram link, including in replies. It resolves `b23.tv` and `bili2233.cn` short links without credentials and removes tracking parameters. Add `?p=2` for the second part. Each link downloads one part, defaulting to the first. Live streams, interactive playlists, series pages and paid previews are unsupported.

Use `/settings bilibili` to choose a resolution preference and HDR priority for new jobs. The 1080p, 720p and 480p preferences use the shorter side, so a 1080×1920 portrait video qualifies for 1080p. If only one dimension is available, the bot uses that dimension. At equal quality it prefers the higher frame rate. The bot requests 4K/HDR DASH streams (`fourk=1`), prefers official UPOS/Akamai `backupUrl` mirrors over PCDN/MCDN (`mcdn` / `szbdyd.com`) nodes with initial mirror failover, prefers compatible native MP4, and merges separate audio and video without re-encoding.

Telegram results and successful admin simulations distinguish anonymous access from verified sign-in and show the selected video dimensions and frame rate when available. Verified sign-in confirms a valid session. It does not establish premium membership or guarantee the highest quality. Retries keep completed files, separate tracks and partial downloads isolated by account and credential revision, and clean up `session-*` manifests on expiry.

Page and API responses support gzip with an 8 MiB limit both before and after decompression. Single-video extraction prefers signed WBI API-direct endpoints (`/x/web-interface/wbi/view` and `/x/player/wbi/playurl`, with webpage fallback), auto-bootstrapping and caching 3-day official anonymous risk cookies and 30-minute WBI signing keys. Media requests use yt-dlp’s native HTTP ranges of up to 4 MiB over pinned HTTPS streams (preserving stream ownership across HTTP/1.1 `keep-alive` edges), include `Origin: https://www.bilibili.com`, and never send login cookies. The only allowed host on `akamaized.net` is `upos-hz-mirrorakam.akamaized.net`. All ranges and both tracks share one quota reservation and a combined 2000 MB limit. Media downloads stop on unrecoverable HTTP 403, 412 or 429. An HTTP 412 or 429 starts a Bilibili cooldown, which administrators can clear from **Accounts → Bilibili** (**Cancel cooldown** or saving fresh cookies).

In **Accounts → Bilibili**, leave the pool empty for anonymous access. To sign in, paste a Bilibili Cookie header, upload a Netscape `cookies.txt` or browser JSON cookie export (`[...]` or `{"cookies": [...]}`), or scan the built-in zero-JS SVG QR code with the Bilibili mobile app to add or refresh an account in place. Scoped `.bilibili.com` browser and risk cookies are retained alongside `SESSDATA`, and each card tracks cookie expiry and health (`Fresh`, `Aging`, `Expired`) with a 1-click **Verify sign-in** check against `/x/web-interface/nav`. The broker also accepts a private external `BILIBILI_COOKIES_FILE` during initial import. Keep credentials outside the repository and chat.

Use **Simulate Telegram request** with a video URL to check the pool policy or one enabled account. The worker verifies sign-in with Bilibili before extraction. Disabled, missing or expired credentials on a configured or pinned account stop that download. Replace expired cookies in the account editor. Retry connection failures later. The worker never borrows another platform’s session or opens a browser.

## What administrators can do

| Control | Actions |
| --- | --- |
| Features | Enable or pause Instagram, TikTok, X, Threads, YouTube and Bilibili downloads independently. Switch `/ask`, Telegram translation and OCR on or off, and control the installed Takaneko provider. |
| Users and groups | Review requests, approve or revoke users, set the access policy and manage registered groups. The configured owner has additional Telegram controls. |
| Takaneko subscriptions | Save a Fanclub refresh token (triggering an immediate recovery poll), test the connection and manage subscribed recipients. |
| Error log | Read the latest 100 entries for failed, partial or paused downloads, Telegram push errors and provider health reports (including Takaneko session or agreement expiry). Each entry shows its source, message and time when known. |
| Accounts | Choose imported cookies or a dedicated noVNC browser for each Instagram and YouTube account; manage Bilibili cookie imports, QR sign-in, health checks and cooldowns; switch the primary account or rotation policy; and simulate downloads. |
| API credentials | Set up the Telegram Local Bot API, manage Gemini and OpenAI API keys, configure `/ask` model, reasoning level and Google Search grounding, and simulate `/translate` and `/ask`. |
| Bot connection | View the running version, add or replace the bot token, check the connection, enable polling, set media limits and manage owner failure alerts (with structured request context, sanitized diagnostics and Takaneko session/agreement alerts). Each form saves its own settings. |

Open **Features** in the web console and choose **Pause** or **Enable** beside the function you want to change. The setting takes effect without a restart and survives upgrades. An existing batch waits when it reaches a paused platform and resumes in order when you enable it again. Work already in progress can finish. If a new message includes links from a paused platform, the bot names the platform so the user can resend the other links. Account pools, API keys and subscriptions are managed separately.

## How actions flow

```mermaid
flowchart TD
    A[User sends message] --> B{Access allowed?}
    B -->|No| C[Show access status]
    B -->|Yes| D{Request}
    D -->|Media link| V{Requested platforms enabled?}
    V -->|Yes| E[Queue download with user preferences]
    V -->|No| W[Show paused platforms]
    E --> F[Select platform account and fetch media]
    F -->|Ready| G[Send album, file or expiring link]
    F -->|Failure| H[Explain reason to user]
    H --> I[Notify owner when alerts are enabled]
    D -->|Translation enabled| J[Translate text or images and reply]
    K[Admin signs in] --> L[Manage accounts, access and subscriptions]
    L --> M[Provider updates subscription]
    T[Fanclub account and enabled provider] --> N[Takaneko detects new posts]
    N --> O[Queue a delivery for each subscriber]
    O --> P[Bot checks provider identity and user access]
    P -->|Allowed| Q[Send update to Telegram]
    Q --> R[Provider checkpoints delivery]
    R -->|Receipt missing| S[Hold this delivery]
    S --> X[Record the error in the admin Error log]
    H --> X
```

## Deploy on Linux

Install on your own server, then use **Deploy to production** in your fork to select a release for that installation. Publishing and service activation have separate controls. See the [deployment guide](docs/deployment.md).

The owner manages browser sign-in, cookies and review dates from **Accounts**. The optional noVNC server has a separate host installation and update procedure. [Account maintenance](docs/maintenance.md) · [noVNC host installation](docs/maintenance-desktop.md)

## Install

Use Linux, Python 3.11 or later, and FFmpeg with ffprobe. Install Deno on the worker’s PATH for YouTube extraction. Use a dedicated operating system account. The example runs the bot components under that account.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
install -d -m 700 /srv/telegram/data /srv/telegram/credentials /srv/telegram/run
install -m 600 .env.example .env
python -m media_bot.admin_auth
```

Copy the verifier to `MEDIA_BOT_ADMIN_PASSWORD_HASH`. Set your bot token, numeric owner ID, HTTPS origin and service paths in `.env`. For a web prefix, use a trailing slash, for example `MEDIA_BOT_BASE=/telegram/`. Point an HTTPS reverse proxy at the web listener on loopback. Preserve the path prefix and request Origin, and disable access logging for capability download URLs.

Start each long-running component under a separate supervisor unit or in its own shell, using the same environment file.

```sh
telegram-social-downloader --env-file .env broker
telegram-social-downloader --env-file .env web
telegram-social-downloader --env-file .env worker
```

Open the configured HTTPS URL to sign in. Sessions expire after three days. Configure platform accounts and translation keys in the console. On Linux, a supervisor can supply the file with `EnvironmentFile=` and omit the CLI option. Keep the credential directory and environment file readable only by their owner.

### Delivery and storage

The official Telegram API is the default. A self-hosted Local Bot API increases the direct-delivery limit to 500 MB. Larger downloads up to 2,000 MB can be delivered through a two-hour link. Set `MEDIA_BOT_API_BASE` to an explicit loopback HTTP endpoint and enable `MEDIA_BOT_LOCAL_FILE_UPLOADS` only if the API daemon can read the worker’s media directory. See [Local Bot API setup](docs/local-api.md).

Put media and temporary files on the same filesystem under `MEDIA_BOT_DATA`. The worker checks available space before downloading. Set `MEDIA_BOT_STORAGE_UUID` to require a specific filesystem. The scheduled `refresh-cookies` command checks YouTube sessions and queues verification for linked Instagram browser profiles. Instagram uses imported cookies when downloading media.

For YouTube accounts using imported cookies, successful downloads and scheduled checks can save verified cookie updates. If the login expires, open the account in **Accounts** and upload a fresh Netscape `cookies.txt`. For a browser-backed account, sign in again through its noVNC link and verify the browser on the same account card.

### Takaneko Fanclub

Takaneko is optional. For a bot that only downloads media, you can skip the provider installation and Fanclub credentials. To send Fanclub updates, install the bundled provider, paste your Fanclub refresh token in **Takaneko subscriptions**, save it (which immediately schedules a recovery poll) and choose **Test connection**. Subscribe approved Telegram users on the same page, then choose **Enable** beside **Takaneko Fanclub** in **Features**. The first successful poll records a baseline. Subsequent posts go to eligible subscribers with a clickable Telegram sender hashtag (for example `#松本ももな`, sanitized and omitted when the sender is empty or `未提供`, and kept outside AI translation requests) prepended above the title/sender/date header, optional line-preserving Traditional Chinese translation, and attached media. When a refresh token expires (`fanclub_session_expired`) or FaveConnect's periodic 30-day `messageBox` agreement expires (`fanclub_agreement_required`, holding stripped HTTP 200 responses in `pending` instead of delivering empty stubs), the provider records the diagnostic in **Error log** and sends a deduplicated owner Telegram alert when failure alerts are enabled. See the [Takaneko setup guide](docs/takaneko.md).

### Source layout

See [Architecture & source layout](docs/architecture.md) for the full domain map, dependency diagram, and the **Minimal Telegram-only branch checklist**.

| Domain | Source | Responsibility |
| --- | --- | --- |
| Entrypoints | [__main__.py](media_bot/__main__.py) and thin host shims (`storage.py`, `profile_service.py`, `push_socket.py`, `admin_auth.py`) | CLI component dispatcher (`worker`, `web`, `broker`, `push`, `refresh-cookies`) and host systemd / deploy compatibility |
| Core infrastructure | [media_bot/core/](media_bot/core/) | Config, SQLite WAL state (`db.py`), durable queue (`jobs.py`), SSRF-safe URL policy (`urls.py`), Unix RPC (`ipc.py`), storage, limits, features, retention, and error logging |
| Telegram bot layer | [media_bot/telegram/](media_bot/telegram/) | Bot API / Local Bot API transport (`api.py`), `getUpdates` polling (`polling.py`), durable inbox, access control, menus, group commands, delivery, and subscription push |
| AI commands | [media_bot/ai/](media_bot/ai/) | `/ask` multi-turn Q&A (`ask.py`) and `/translate` text, image, and album OCR (`translations/`) |
| Accounts & broker | [media_bot/accounts/](media_bot/accounts/) | Credential broker, account pools, API key rotation, usage history, login checks, and admin download simulations |
| Isolated browsers | [media_bot/browser/](media_bot/browser/) | Per-account Chromium / noVNC profile slots, IPC protocol, and native Instagram / YouTube runners |
| Platform downloaders | [media_bot/platforms/](media_bot/platforms/) | Multi-platform worker supervisor (`worker.py`), shared capture/media pipeline (`common/`), Instagram, Bilibili, YouTube, TikTok, Threads, and X adapters |
| Web administration | [media_bot/web/](media_bot/web/) | Authenticated web server (`server.py`), scrypt admin auth (`auth.py`), and console views (`admin/`) |
| Local bridges | [media_bot/bridges/](media_bot/bridges/) | Authenticated `SOCK_SEQPACKET` push transport (`push_socket.py`) and Instagram Archive pool bridge (`archive_bridge.py`) |
| Takaneko provider | [services/takaneko/](services/takaneko/) | Optional Fanclub login, article discovery, media, subscriptions, and per-recipient delivery records |
| Installation & updates | [deploy/](deploy/) | Linux service installation, noVNC maintenance gateway, and GitHub Actions release upgrades |
| Tests | [tests/](tests/) | Domain-aligned suites under `tests/{core,telegram,ai,accounts,browser,platforms,web,takaneko,deploy}/` |

### Other subscription providers

Register each provider in `MEDIA_BOT_PUSH_PROVIDERS` with its own Unix user ID and control socket. Set `MEDIA_BOT_PUSH_SOCKET` to the transport socket and run the push component alongside the bot. See the [provider protocol](docs/push.md).

```sh
telegram-social-downloader --env-file .env push
```

### Tests and releases

```sh
python -m unittest discover -s tests
```

GitHub Actions tests pull requests and pushes to main. A matching version tag such as `v1.0.0` runs the suite and publishes the wheel and source distribution as GitHub Release assets.

### License

This project is licensed under the **MIT + NO CLAUDE License (MITNC-1.0)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`). See [LICENSE](LICENSE) for the full text. Upstream Instaloader MIT notice is retained in [INSTAGRAM-WEB-NOTICE.txt](INSTAGRAM-WEB-NOTICE.txt).
