# Admin Panel UI/UX & Core Service Testing Guidelines

## 1. Semantic Color System (Neon Blue Primary)

Every color in `media_bot/web/admin/console.css` serves **one distinct semantic role** and meets WCAG 2.2 AA contrast (≥ 4.5:1 for text, ≥ 3:1 for UI boundaries):

| Role | Token(s) | Hex | Allowed Usage | Prohibited Usage |
| :--- | :--- | :--- | :--- | :--- |
| **Primary Brand & Action (Neon Blue)** | `--neon-blue`, `--neon-blue-hover`, `--neon-blue-tint`, `--neon-blue-ink` | `#0057ff`, `#0043cc`, `#eef4ff`, `#0039b3` | Primary CTA buttons (max 1 per form/card), active navigation item, active segmented-switch pill, text links, `:focus-visible` ring | Passive status badges, neutral accordion headers, decorative backgrounds |
| **Neutral Canvas & Hierarchy (Slate)** | `--bg-canvas`, `--bg-surface`, `--bg-subtle`, `--ink`, `--muted`, `--line`, `--border-strong` | `#f4f6fb`, `#ffffff`, `#f8faff`, `#0f172a`, `#475569`, `#e2e8f0`, `#94a3b8` | Page background, cards, secondary buttons, `<details>/<summary>` disclosures, metadata labels | Destructive or primary state indicators |
| **Healthy / Active Status (Emerald)** | `--ok-bg`, `--ok-border`, `--ok-ink` | `#ecfdf5`, `#a7f3d0`, `#065f46` | Non-interactive `Enabled`, `Connected`, `Verified`, `Passed` badges and success banners | Action buttons or links |
| **Pending / Warning / Cooldown (Amber)** | `--warn-bg`, `--warn-border`, `--warn-ink` | `#fffbeb`, `#fde68a`, `#92400e` | Non-interactive `Pending`, `Awaiting verification`, `Cooldown` badges and callouts | Action buttons |
| **Error / Destructive (Crimson)** | `--err-bg`, `--err-border`, `--err-ink` | `#fef2f2`, `#fecaca`, `#991b1b` | Error alerts (`[role=alert]`), `Failed` badges, and destructive actions (`Delete`, `Revoke`) | Routine secondary actions (`Disable`, `Pause`) |

## 2. Interaction & Information Architecture Rules

1. **Mode Switching vs. Credential Editing**:
   - Switching how an account authenticates (e.g., `Dedicated browser` ↔ `Imported cookies`) uses a dedicated **Segmented Mode Switch (`.mode-switch`)**.
   - Switching to previously saved cookies must act immediately as a switch (`use-imported-cookies` / `restore-cookies`), never masquerading as a cookie-editing form.
   - Uploading or editing raw cookies lives in its own separate, collapsed `<details>` section (`Edit imported cookies`).
2. **Progressive Disclosure (Default Hidden Secondary Content)**:
   - Show only identity, current status, mode switch, and primary day-to-day actions at top level.
   - Collapse secondary/infrequent details by default using native `<details>`: raw cookie editors, credential timestamps/diagnostics, rename/delete controls, rate-limit tables, and credential replacement forms when already configured.
3. **Concise Copywriting**:
   - Use short, scannable labels and action verbs (`Switch to cookies`, `Test key`, `Simulate request`). Avoid repeating explanations already communicated by structure.

## 3. Core Service Admin Testability Rule

Every core service, credential pool, and external integration **must** be testable directly from the Admin Panel without exposing raw secrets to the browser:

1. **Telegram Bot Connection (`/`)**: `Test Bot connection` (`getMe` + `getWebhookInfo` verification).
2. **Platform Account Pools (`/accounts`)** support `Simulate Telegram request` for Instagram, TikTok, Twitter / X, Threads, YouTube and Bilibili. Test the pool policy or pin an enabled account. Display the simulated reply and media verification summary for the selected post, reel, video or Story.
   - For Bilibili, accept BV, av, `/s/video/`, `b23.tv` and `bili2233.cn` video links and preserve the selected part. An empty pool permits anonymous downloads. Keep cookie import and zero-JS inline SVG QR sign-in/refresh separate from the simulation, provide 1-click **Verify sign-in** (`/x/web-interface/nav`) and **Cancel cooldown**, and omit browser controls.
   - Show whether the session was anonymous, verified, expired or unavailable. Only a positive login check confirms sign-in. Connection failures leave the login unconfirmed. Describe quality in terms of the formats available to that session.
   - Require one complete video with audio. Never display cookies, signed media URLs or raw provider responses.
3. **AI & Translation API Keys (`/keys`)**: `Simulate Telegram /translate` supporting both the default fallback pipeline (`Gemini → OpenAI`) and individual saved keys, plus `Simulate Telegram /ask` verifying Gemini model, reasoning level and Google Search grounding, displaying provider/model, latency, and simulated Telegram reply.
4. **Local Bot API (`/keys`)**: `Test Local Bot API` checking local server reachability and credential state.
5. **Subscription Providers (`/subscriptions`)**: `Test connection` verifying upstream authenticated session health (e.g., Takaneko Fanclub).
