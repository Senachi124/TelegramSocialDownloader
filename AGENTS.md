# Contributing

## Required Documentation Reading & Sync (Every Commit / PR)

Before making changes, read `README.md` and the relevant guides in `docs/` so code and documentation stay aligned:

- `README.md` — user capabilities, platform behavior (including Bilibili), admin controls, setup, Takaneko summary, and source layout
- `docs/architecture.md` — 8-domain package structure, 6 top-level host entrypoints, Telegram-only branch checklist, and domain test layout
- `docs/takaneko.md` — Takaneko Fanclub installation, post format/hashtags, translation, session recovery, error/alert behavior, and CLI
- `docs/push.md` — notification producer Unix-socket protocol, health states, and owner alert routing
- `docs/admin-ui-guidelines.md` — Admin Panel Neon Blue color system, progressive disclosure rules, and core service testability requirements
- `docs/deployment.md` — Linux installation, GitHub Actions release/trial deployments, and service paths
- `docs/maintenance.md` & `docs/maintenance-desktop.md` — account maintenance workflows and noVNC desktop host setup
- `docs/local-api.md`, `docs/youtube.md`, `docs/instagram-optional-fields.md` — component-specific operational guides

**Mandatory commit / PR checklist:**
1. **Check and update documentation:** On every commit or PR, review `README.md` and all affected `docs/*.md` files and update them in the same commit/PR whenever user-facing behavior, message/post formatting, commands, settings, Admin Panel UI, alerts/error codes, module layout, or deployment/operations change.
2. **Update `CHANGELOG.md`:** Record changes in `CHANGELOG.md` under `## Unreleased` in the same commit/PR as changes to code, tests, configuration, or documentation. At formal release, move entries under the dated version heading and match the version in `pyproject.toml` and `media_bot/__init__.py`.
3. **Bump the `.dev<N>` version by default:** Every commit or PR **must by default increment the development version** (`<next_version>.dev<N>`, e.g. `1.3.0.dev7` → `1.3.0.dev8`, or `<next_patch>.dev1` after a stable release) in **both** `pyproject.toml` (`[project].version`) and `media_bot/__init__.py` (`__version__`) so both files stay identical (verified by CI).

## Versioning & Release Policy

- **Default to `dev` updates:** Do **NOT** bump or release a formal stable version number (e.g. `1.2.8`, `1.3.0`) unless the user explicitly requests a formal stable release. Every regular change/PR increments `.dev<N>` in `pyproject.toml` and `media_bot/__init__.py` and keeps entries under `## Unreleased` in `CHANGELOG.md`.
- **Never tag `dev` builds:** **NEVER** create or push Git/GitHub tags or GitHub Releases for `dev`/trial versions (e.g. never tag `v1.3.0.dev8` or `1.3.0.dev8` on GitHub). By default, deploy development builds via trial workflow (`upgrade.py --trial-version <version>` / `trial_sha`).
- **Formal releases only:** Only formal stable versions (`vX.Y.Z`) explicitly requested by the user may be tagged on GitHub; whenever a formal release tag (`vX.Y.Z`) is created, move and summarize all included updates under the dated version heading in `CHANGELOG.md` and in the release tag/notes.

Admin Panel UI/UX & Core Service Testing (`docs/admin-ui-guidelines.md`):
- **Color & UX rules**: Use Neon Blue (`#0057ff`) strictly for primary actions, active navigation/switch states, links, and focus rings; keep neutral Slate for surfaces/disclosures and Emerald/Amber/Crimson strictly for semantic states and destructive actions. Separate mode switches from edit forms, keep labels concise, and collapse secondary/infrequent details in `<details>` by default.
- **Core service testability**: Every core service, credential pool, and external integration (Bot API, Local Bot API, per-account/pool URL & Story download simulation, Gemini/OpenAI `/translate` key simulation, subscription providers) must provide an interactive test in the Admin Panel without exposing secrets.

Run the offline test suite with synthetic data. Keep deployment environment files, credentials, accounts, runtime databases and media outside the source tree.

<!-- project-skills-guidance:v1 -->
## Project Skills: `find-skills` and `agency-agents`

Use the bundled Agent Skills in `.agents/skills/` by default for TelegramSocialDownloader
tasks when applicable. Repository `AGENTS.md` rules and explicit user
instructions always take precedence.

- **`find-skills`** (`vercel-labs/skills`, MIT): Discover and vet reusable agent
  skills via `npx skills find <query>`. Verify install count, source reputation,
  and repository stars before recommending or installing external skills.
- **`agency-agents`** (`msitarzewski/agency-agents`, MIT): Read
  `.agents/skills/agency-agents/SKILL.md` and apply only the 1–3 relevant
  specialist skills needed for the task (bundled: `agency-backend-architect`, `agency-video-streaming-engineer`, `agency-codebase-onboarding-engineer`, `agency-code-reviewer`, `agency-test-automation-engineer`, `agency-appsec-engineer`). Report which
  skills or subagents were actually used.
<!-- /project-skills-guidance:v1 -->
