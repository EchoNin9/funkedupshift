# Skills registry — funkedupshift

Every skill an agent uses on this project is listed here. The rules for adding
skills are in [`AGENTS.md`](../../AGENTS.md), section 3: use a skill, record it,
and vendor it into `.claude/skills/<name>/` unless there's a reason not to.

Claude Code loads every top-level folder here that contains a `SKILL.md`. Other agents (Antigravity,
Codex, Cursor, Paperclip agents on other runtimes) can read a skill's
`SKILL.md` as plain instructions.

## Vendored skills

| Skill | Purpose | Source | Version / commit | Vendored |
|---|---|---|---|---|
| `agent-delegate` | Lead/sidekick delegation protocol (`/delegate`) | local (`docs/delegation/`) | in-repo | 2026-07-16 (`e4f90eae`), updated 2026-11-14 (`477f35c9`) |
| `bulk-sites-add` | Bulk-add URLs as site cards: dedupe, draft, review page, write to DynamoDB | local (FUNK-101) | in-repo | 2026-11-28 (`96d02b82`) |
| `content-scriptwriter` | Write and submit Content Studio Instagram script packs | local (JIN-17) | in-repo | 2026-12-07 (`121d43aa`), updated 2026-12-09 (`55eab551`) |
| `impeccable` | Frontend design, critique, audit and polish | <https://github.com/pbakaus/impeccable> (plugin `impeccable@impeccable`), Apache-2.0 | 4.5.2 (scripts 0.1.14) | 2026-10-13 (`76721f9e`) |
| `ponytail` | Simplest-solution mode (YAGNI, stdlib first) | <https://github.com/DietrichGebert/ponytail> (plugin `ponytail@ponytail`), MIT | 4.7.0 | 2026-10-13 (`76721f9e`) |
| `ponytail-review` | Over-engineering review of a diff | same as `ponytail` | 4.7.0 | 2026-10-13 (`76721f9e`) |
| `ponytail-audit` | Whole-repo over-engineering audit | same as `ponytail` | 4.7.0 | 2026-10-13 (`76721f9e`) |
| `ponytail-debt` | Collect `ponytail:` comments into a debt ledger | same as `ponytail` | 4.7.0 | 2026-10-13 (`76721f9e`) |
| `ponytail-help` | Quick reference for ponytail commands | same as `ponytail` | 4.7.0 | 2026-10-13 (`76721f9e`) |

Related, not skills: `.claude/agents/impeccable-*.md` are subagent definitions
that come with `impeccable`. `.claude/skills/impeccable/ponytail*` are copies
of the ponytail skills nested inside the impeccable folder by the original
vendoring commit; Claude Code doesn't load them. The top-level `ponytail*`
folders are the ones to update. Each vendored third-party skill folder carries
its upstream `LICENSE` (impeccable's was added from upstream in JIN-253).

## Used but not vendored

| Skill | Used for | Why not vendored |
|---|---|---|
| Claude Code built-ins (`code-review`, `simplify`, `init`, `security-review`, `run`, …) | PR review, cleanup | Ship with Claude Code; no copy needed |
| Paperclip platform skills | Task coordination for Paperclip agents | Only work inside Paperclip; not project code |

## Adding a row

Fill every column. "Source" is a URL, a plugin id, or `local` (written in this
repo, with the ticket key). "Version / commit" is the upstream version tag or
commit SHA you copied from, or `in-repo` for local skills. "Vendored" is the
date plus commit that added the folder, and the latest update if there is one.
