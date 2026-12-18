---
name: "agency-agents"
description: "Select and activate relevant Agency Agents specialist skills (msitarzewski/agency-agents, MIT) for architecture, code review, security, and testing tasks in this repository."
---

# Agency Agents (TelegramSocialDownloader)

Use this skill to select and apply the right specialist persona from the bundled
MIT-licensed **Agency Agents** roster (`msitarzewski/agency-agents`, pinned
commit `b37b5bb33b78f2c1d6567d98e25ca818e3259219`) for substantive engineering,
review, security, or testing work.

## Rules

1. **Local guidelines take precedence.** Repository `AGENTS.md` and explicit
   user instructions always override upstream persona defaults.
2. **Select only the needed specialists.** Pick the 1–3 roles that fit the task;
   do not load or spawn the entire roster.
3. **Stay truthful about delegation.** Distinguish reading/applying a specialist
   `SKILL.md` in-chat from spawning an actual subagent, and report which skills
   or subagents were actually used.
4. **Protect repository hygiene.** Never commit credentials, cookies, tokens,
   private datasets, or runtime state. Use synthetic fixtures for tests.

## Bundled Specialist Skills

Read the matching `.agents/skills/<slug>/SKILL.md` when needed:

- `agency-backend-architect`
- `agency-video-streaming-engineer`
- `agency-codebase-onboarding-engineer`
- `agency-code-reviewer`
- `agency-test-automation-engineer`
- `agency-appsec-engineer`
