# Telegram Social Downloader

Download media in Telegram and receive subscriptions from connected services. The worker handles Instagram posts and Stories, TikTok, X, Threads, YouTube videos and Shorts, and Bilibili videos. An HTTPS web console manages the bot. The optional Takaneko service uses your own Fanclub account to send new posts to approved subscribers. Both services ship in the same release.

## What users can do

| In Telegram | Result |
| --- | --- |
| Open a private chat and send `/start` | Register with the bot. Access follows the operator’s approval policy. |
| Send a supported link, or several links together | Receive the media in the chat. The bot groups compatible photos and videos into albums and can deliver other files as documents. |
| Use `/download` in a registered group | Download from the message or its quoted content. The worker checks the requesting member’s access. |
| Change download preferences | Choose Instagram and TikTok content scope, Instagram Story scope, and supported video quality and HDR preferences for new requests. |
| Request a translation | Translate text or supported images in a private chat or registered group when a translation API key is configured. |
| Receive updates from a subscribed service | The provider selects recipients and submits updates for delivery through the bot. |
| Read a status or failure message | See the result in Telegram, including the reason when a request cannot finish. |

## Bilibili videos

Send an HTTPS video link with a BV or av ID (including `/s/video/` share paths) in private chat, in a mixed batch or through a group download command. The bot follows the target of a Telegram link, including in replies. It resolves `b23.tv` and `bili2233.cn` short links without credentials and removes tracking parameters. Add `?p=2` for the second part. Each link downloads one part, defaulting to the first. Live streams, interactive playlists, series pages and paid previews are unsupported.

Use `/settings bilibili` to choose a resolution preference and HDR priority for new jobs. The 1080p, 720p and 480p preferences use the shorter side, so a 1080×1920 portrait video qualifies for 1080p. If only one dimension is available, the bot uses that dimension. At equal quality it prefers the higher frame rate. The bot requests 4K/HDR DASH streams (`fourk=1`), prefers official UPOS/Akamai `backupUrl` mirrors over PCDN/MCDN (`mcdn` / `szbdyd.com`) nodes with initial mirror failover, prefers compatible native MP4, and merges separate audio and video without re-encoding.

Telegram results and successful admin simulations distinguish anonymous access from verified sign-in and show the selected video dimensions and frame rate when available. Verified sign-in confirms a valid session. It does not establish premium membership or guarantee the highest quality. Retries keep completed files, separate tracks and partial downloads isolated by account and credential revision, and clean up `session-*` manifests on expiry.

Page and API responses support gzip with an 8 MiB limit both before and after decompression. Media requests use yt-dlp’s native HTTP ranges of up to 4 MiB over pinned HTTPS streams (preserving stream ownership across HTTP/1.1 `keep-alive` edges), include `Origin: https://www.bilibili.com`, and never send login cookies. The only allowed host on `akamaized.net` is `upos-hz-mirrorakam.akamaized.net`. All ranges and both tracks share one quota reservation and a combined 2000 MB limit. Media downloads stop on unrecoverable HTTP 403, 412 or 429. An HTTP 412 or 429 starts a Bilibili cooldown.

In **Accounts → Bilibili**, leave the pool empty for anonymous access. To sign in, paste a Bilibili Cookie header or upload a Netscape export from the provider. Only the login field `SESSDATA` is used. An export must cover the root path and subdomains of `.bilibili.com`, be marked secure and have a valid lifetime. The broker also accepts a private external `BILIBILI_COOKIES_FILE` during initial import. Keep credentials outside the repository and chat.

Use **Simulate Telegram request** with a video URL to check the pool policy or one enabled account. The worker verifies sign-in with Bilibili before extraction. Disabled, missing or expired credentials on a configured or pinned account stop that download. Replace expired cookies in the account editor. Retry connection failures later. The worker never borrows another platform’s session or opens a browser.

## What administrators can do

| Control | Actions |
| --- | --- |
| Features | Enable or pause Instagram, TikTok, X, Threads, YouTube and Bilibili downloads independently. Switch Telegram translation and OCR on or off, and control the installed Takaneko provider. |
| Users and groups | Review requests, approve or revoke users, set the access policy and manage registered groups. The configured owner has additional Telegram controls. |
| Takaneko subscriptions | Save a Fanclub refresh token, test the connection and manage subscribed recipients. |
| Error log | Read the latest 100 entries for failed, partial or paused downloads, Telegram push errors and provider health reports. Each entry shows its source, message and time when known. |
| Accounts | Choose imported cookies or a dedicated noVNC browser for each Instagram and YouTube account. Manage sign-in, switch the primary account or rotation policy, and test downloads. |
| API credentials | Set up the Telegram Local Bot API and add, rotate or disable translation API keys. |
| Bot connection | Add or replace the bot token, check the connection, enable polling, set media limits and manage owner failure alerts. Each form saves its own settings. |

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

Takaneko is optional. For a bot that only downloads media, you can skip the provider installation and Fanclub credentials. To send Fanclub updates, install the bundled provider, paste your Fanclub refresh token in **Takaneko subscriptions**, save it and choose **Test connection**. Subscribe approved Telegram users on the same page, then choose **Enable** beside **Takaneko Fanclub** in **Features**. The first successful poll records a baseline. Subsequent posts go to eligible subscribers. See the [Takaneko setup guide](docs/takaneko.md).

### Source layout

| Component | Source | Responsibility |
| --- | --- | --- |
| Telegram worker | [worker.py](media_bot/worker.py) and [processing](media_bot/processing/) | Poll Telegram, coordinate jobs, fetch media and deliver results |
| Platform adapters | [Instagram](media_bot/instagram/), [Threads](media_bot/threads/) and [X](media_bot/twitter/) | Platform-specific requests, parsing and extraction |
| Translation and OCR | [translations](media_bot/translations/) | Handle translation commands, group albums and image recognition |
| Web administration | [web.py](media_bot/web.py) and [admin](media_bot/admin/) | HTTP sessions, management actions, form parsing and views |
| Push transport | [push.py](media_bot/push.py) | Validate provider access and send subscription updates |
| Takaneko provider | [services/takaneko](services/takaneko/) | Fanclub login, article discovery, media, subscriptions and per-recipient delivery records |
| Installation and updates | [deploy](deploy/) | Linux service installation and GitHub Actions release upgrades |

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
