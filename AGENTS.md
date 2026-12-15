# AGENTS.md — funkedupshift (FunkedUpShift)

Notes for **every** agent working on this project: Claude Code (web, CLI,
headless), Paperclip agents, Antigravity, Codex, Cursor, and any other tool.
Read this first, then [`CLAUDE.md`](CLAUDE.md). Despite its name, CLAUDE.md
holds the detailed project rules for all agents, not just Claude.

---

## 1. Always use the canonical repo

- **Only this repo:** <https://github.com/echonin9/funkedupshift>
  (GitHub shows the owner as `EchoNin9`, so `gh` / API calls use
  `EchoNin9/funkedupshift`. It is the same repo.)
- Don't start from a fork, mirror, a copy of the code in another repo, or an
  old local checkout. Don't create a new repo for this project's work.
- If your workspace has no checkout, clone it:
  `git clone https://github.com/echonin9/funkedupshift`.
  If you have one, run `git fetch origin` before branching.
- Deliver work as a PR against this repo. Work that only exists in a scratch
  workspace, a task comment, or an agent's home directory is not delivered.

## 2. Branches, PRs, deploys (summary; details are in CLAUDE.md)

- Branch off **`development`**, never commit to `development` or `main`.
- Name the branch for the ticket: `feature/<KEY>-<n>-<slug>`,
  `fix/<KEY>-<n>-<slug>` or `docs/<KEY>-<n>-<slug>`, where `<KEY>` is the
  tracker prefix (`FUNK` for Jira tickets, `JIN` for Paperclip tasks).
- PR branch → `development`. Wait for **PR Check** to pass and for a
  **fresh-context review** (CLAUDE.md, "PR review"). Then merge.
  `development` → `main` is the production release.
- Merging to `development` deploys staging **and applies shared infra to
  prod** (one terraform state). Treat infra changes as live on merge.
- Check deploy results with `gh run view <id> --json conclusion`. Don't trust
  `gh run watch | tail`, which hides the exit code.

## 3. Skills: note them, and vendor them into the repo

Skills used on this project live in the repo so every agent and every cloud
session gets the same ones. The registry is
[`.claude/skills/README.md`](.claude/skills/README.md).

**Rule: when you use a skill for work on this project, record it and install
it into the repo, unless doing so is a bad idea (see below).**

1. **Check the registry first.** If the skill is already listed and vendored,
   use the repo copy.
2. **Vendor it:** copy the skill folder (its `SKILL.md` and any `scripts/`,
   `reference/` and `LICENSE`) into `.claude/skills/<name>/`. Claude Code
   loads skills from there automatically. Other agents can read the
   `SKILL.md` as instructions.
3. **Record it:** add or update its row in `.claude/skills/README.md` with
   the name, what it is for, its source (URL, plugin or "local"), the version
   or commit, and the date it was vendored.
4. **Ship it in a PR** like any other change: its own small PR, or included
   with the work that needed it.

**Don't vendor it (record it in the "Used but not vendored" table with the
reason) when:**

- it contains or needs **secrets**, tokens, cookies or personal account data
  (vendor a version that reads them from env or a gitignored file instead);
- its **license** doesn't allow redistribution, or it has no license and isn't
  ours;
- it is **built into the agent tool** (for example Claude Code's own
  `code-review`, `simplify`, `init`, `security-review`) or a platform skill
  that only works inside that platform (for example Paperclip control-plane
  skills);
- it is **machine- or host-specific** (hard-coded local paths, a single
  laptop's setup);
- it is **large binary** content, or a **plugin** already declared in
  `.claude/settings.json` (`enabledPlugins` / `extraKnownMarketplaces`). For
  plugins, list them in the registry and vendor them only if cloud sessions
  need them (as with `impeccable` and `ponytail`);
- it would conflict with or duplicate a skill that's already vendored (update
  the existing one instead).

When unsure about anything else, vendor it and say what you weren't sure
about in the PR body. Unsure about the **license** is the exception: record
the skill as not vendored and don't commit it.

**Updating a vendored skill:** replace the folder from the upstream source,
bump the version and date in the registry, and say so in the PR. Don't make
local edits to third-party skills unless the registry notes the fork.

## 4. Environment notes

- **AWS:** on agent hosts and laptops with the `echo9` profile configured
  (for example the Paperclip host), pass `--profile echo9` on every `aws`
  command, as in `docs/content/runbook.md`. Cloud sessions have no AWS
  access. Don't hard-code the profile in code or tests; tests must not
  depend on `AWS_PROFILE`.
- **Tests:** fast and full commands, and known baselines, are in CLAUDE.md
  ("Fast vs full test commands"). Treat any pytest failure as real.
- **zsh:** inline flags rather than bundling them in a variable (CLAUDE.md
  gotcha).
- Never commit secrets, `.env` files, tokens or local state directories.

## 5. Working style

- Non-trivial work follows the **lead/sidekick delegation** protocol
  (CLAUDE.md, `docs/delegation/`, skill `.claude/skills/agent-delegate/`).
- Planning briefs, design docs and runbooks go in `docs/`.
- When you learn something that cost you a failed deploy or a prod bug, add it
  to the "Hard-won gotchas" section of CLAUDE.md so the next agent doesn't
  repeat it.
- Keep these notes current. If a rule here is wrong or stale, fix it in a PR
  rather than working around it.
