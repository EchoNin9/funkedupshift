---
name: bulk-sites-add
description: >
  Bulk-add a list of websites/repos to the fus "websites" directory: dedupe against live
  sites, have Opus agents draft title + AI description + categories + logo per URL, build a
  self-contained HTML review page (links, logo previews, Reviewed/Exclude checkboxes), iterate
  on the user's edits, then write approved cards straight to DynamoDB with an undo manifest.
  Use when the user says /bulk-sites-add or pastes a list of URLs to add as sites/cards.
---

# /bulk-sites-add

Scripts: `scripts/bulk_sites_review.py` (review page) and `scripts/bulk_sites_write.py`
(writer, dry-run by default, `--apply`, `--undo`). First run: FUNK-101 (2026-11-28, 35 sites).

## Gotchas: tell the user these BEFORE starting

1. **Writes are LIVE in prod.** Staging and prod share `fus-main` and the `fus-media` bucket.
   `GET /sites` is public, and sites have no draft or hidden flag. Always do draft → review →
   approve → write. Never write first.
2. **There is no bulk API.** `POST /sites` needs a Cognito manager/admin JWT. The writer goes
   straight to DynamoDB (`AWS_PROFILE=echo9`, us-east-1). It mirrors `createSite` and
   `createCategory` in `src/lambda/api/handler.py`, and it re-does the dedupe with
   `site_urls.normalize_site_url`. If either handler's item shape changes, update the writer
   to match.
3. **The in-app generator is not Opus.** The UI's generate-description uses Bedrock Nova Micro,
   and IAM allows only Nova and Sonnet. Drafting happens in-session on Opus-tier agents
   (`model: opus`). The user asked for Opus, so this overrides the Sonnet-sidekick default
   for the drafting step. Logo grunt work can go to Sonnet. Cards get
   `descriptionAiGenerated: true`.
4. **Categories exist only in the live table.** There's no seed list. Fetch them with
   `GET <API>/categories` (API base from `https://funkedupshift.com/config.js`). Never
   create a new category silently. Propose it as `newCategories` and the user approves it.
   The writer aborts the run if `categories` holds a name that isn't live (match is
   case-insensitive after `strip()`), and only creates names listed in `newCategories`
   (reusing a live category when one matches).
5. **Every `https://github.com/...` URL gets "Repo"** (house convention, also enforced by
   the review builder).
6. **Logos.**
   - Store logos the same way as existing sites: `logos/new/<uuid>.<ext>` in `fus-media`,
     with the site item holding `logoKey`. Don't hotlink `logoUrl`.
   - Allowed formats are png, jpeg, gif, webp and svg. Rasters must be at least 100x100.
     Nothing resizes them, so keep files under ~500KB (`sips -Z 512`).
   - Owner avatars on GitHub are often personal photos. Prefer, in order: the repo's custom
     social preview, README/assets logos, the project site's icon, then the org avatar.
     If none of those exists, generate a square monogram SVG and say so.
   - Pad wide wordmarks onto a square, or extract the icon mark.
   - Check that SVGs contain no `<script>` and no `on*` attributes.
   - "No logo" is acceptable. The user OK'd it for Perchance.
7. **Some sites can't be read.** JS-only and Cloudflare-protected sites need outside sources:
   web search, the archive.org capture list (`https://web.archive.org/web/<year>*/<domain>`),
   public JSON feeds and meta tags. Flag thin sourcing and never invent content.
8. **Sensitive entries.** Harassment tools, people-search/OSINT, abliterated or uncensored
   models, manipulation, anti-detect browsers and piracy are all possible. Write them up
   neutrally and factually, flag them with ⚠, and let the user decide. In the first run the
   user chose to include all of them.
9. **Dead or forked repos.** If a link is a 0-star fork, find the live canonical repo (fork
   network `source`, stars, last push) and offer it.

## Flow

Work in the scratchpad (WD), and copy anything the user keeps into `docs/bulk-sites/`
(untracked).

1. **Setup.** Save the URLs to `WD/urls.txt`. Fetch `cats.json` and `sites.json` from the
   public API. Write `WD/catnames.txt` as a comma-joined list of names. Dedupe with
   `normalize_site_url`, then report duplicates with their existing titles and drop them.
2. **Draft.** Split the URLs into batches of about 9 and spawn one Opus agent per batch, in
   parallel and in the background. Each agent's brief:
   - **Read the source.** Read the page or README (`gh api repos/O/R`, `/readme`), plus stars
     and last push.
   - **Write the card.** A short title, and a 2-4 sentence neutral description in house style
     ("X is an open-source … It allows users to …"). Pick 1-4 categories from
     `catnames.txt` only, and propose at most 2 `newCategories`.
   - **Find a logo.** Download it to `WD/logos/<slug>.<ext>`, following the logo rules above.
   - **Add flags.** Note sensitive, unreadable, stale, low-star, or a personal-avatar logo.
   - **Output.** Write `WD/drafts/batch_XX.json` as a list of
     `{url, title, description, categories, newCategories, logoSource, logoFile, logoNote, flags}`,
     with each url exactly as given.
   - **Limits.** Write nothing remote. Report a table back.
3. **Review page.** Run `python3 scripts/bulk_sites_review.py WD docs/bulk-sites/review-<date>.html`
   and `open` it. Copy `WD/drafts/all.json` to `docs/bulk-sites/drafts-<date>.json`, and
   rsync `WD/logos/` to `docs/bulk-sites/logos/`. Summarise the decisions the user needs to
   make: new categories, missing or weak logos, thin sources, sensitive entries, forks.
4. **Iterate.** The user refers to cards by their page number (1-based, across batches in
   order). Put agent fixes in `drafts/content_fixes.json` and `drafts/logo_fixes.json`, and
   the user's own edits in `drafts/user_fixes.json`. All three are keyed by the ORIGINAL
   url. List fields replace the existing value, so give the full category list.
   `{"exclude": true}` drops a card. Rebuild and reopen the page each round.
5. **Write**, only after an explicit go:
   - **Regenerate first.** Put the user's "Copy excluded list" output into
     `drafts/user_fixes.json` as `{"<url>": {"exclude": true}}` entries (one per URL).
     Rerun `python3 scripts/bulk_sites_review.py WD docs/bulk-sites/review-<date>.html`, copy the
     fresh `WD/drafts/all.json` to `docs/bulk-sites/drafts-<date>.json`, and rsync `WD/logos/` to
     `docs/bulk-sites/logos/`. Never write from a stale drafts file.
   - **Dry run.** Run
     `AWS_PROFILE=echo9 .venv/bin/python scripts/bulk_sites_write.py docs/bulk-sites/drafts-<date>.json`.
     It aborts if any logo is missing, of a bad type, under 100x100, mismatched with its
     extension, or an unsafe SVG, or if `categories` names a category that doesn't exist.
     Repeated normalized URLs in the batch are skipped.
   - **Write.** Run the same command with
     `--apply --manifest docs/bulk-sites/created-<date>.json`. The manifest is
     `{"categories": [{id, name}], "sites": [{id, url, title, logoKey}]}`. An existing manifest
     is appended to, never truncated. It is written atomically before anything is created,
     after every category and after every site. Each entry is recorded before its remote
     write (the logoKey before the logo upload), so a partial run or an orphaned S3 object
     stays traceable and undoable.
   - **Verify.** Fetch `GET <API>/sites`, check every manifest id is present, and check
     every presigned logo URL loads.
   - **Undo.** `--undo <manifest>` previews the removal and `--undo <manifest> --apply`
     does it, mirroring `deleteSite`: every item under each site PK is deleted, the live
     METADATA `logoKey` object is deleted from S3 (plus the manifest's logoKey if it
     differs), and sites that no longer exist are skipped with a message. The categories
     the manifest recorded are deleted after the sites. Old manifests (a plain list of
     sites) are still accepted.
6. **Report** the count added, duplicates skipped, categories created and the manifest path.
