# Contributing

Update CHANGELOG.md in the same commit as changes to code, tests, configuration or documentation. Record changes under Unreleased until a release is requested. At release, move the entries under the dated version and match the version in pyproject.toml and media_bot/__init__.py.

Versioning and deployment default: do NOT bump or release a stable version number (e.g. `1.2.6`, `1.2.7`) unless the user explicitly requests a formal stable release, and NEVER create or push Git/GitHub tags or GitHub Releases for `dev`/trial versions (e.g. never tag `v1.2.7.dev1` or `1.2.7.dev1` on GitHub). By default, deploy using a dev/trial version (`<next_patch>.dev<N>`, e.g. `1.2.8.dev1`, installed via `upgrade.py --trial-version <version>`) and keep changelog entries under `## Unreleased`. Only formal stable versions (`vX.Y.Z`) requested by the user may be tagged on GitHub; whenever a formal release tag (`vX.Y.Z`) is created, record and summarize all updates included in that release (in `CHANGELOG.md` under the dated version heading and in the release tag/notes).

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
