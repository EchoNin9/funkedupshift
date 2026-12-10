#!/usr/bin/env python3
"""
Content Studio scriptwriter helper (JIN-17).

The machine-API client the scriptwriter routine (a Claude agent run as a
recurring Paperclip routine) uses to list ideas awaiting a script, check a
script pack locally and submit it. Operating procedure:
.claude/skills/content-scriptwriter/SKILL.md. Schema and API:
docs/content/README.md ("Machine API", "Script pack").

Stdlib only (urllib, json, argparse), so it runs anywhere python3 does.

    content_scriptwriter.py list [--account-id ID]
    content_scriptwriter.py get IDEA_ID
    content_scriptwriter.py validate PACK.json [--idea IDEA.json]
    content_scriptwriter.py submit IDEA_ID PACK.json [--dry-run]

Configuration (environment only):

    FUS_CONTENT_API_TOKEN  machine token (fus_ct_ + 43 url-safe characters),
                           scopes ideas:read + scripts:write. Never a CLI
                           argument, never printed, never put in error
                           output. A value that isn't in that format is
                           rejected before any request (exit 2).
    FUS_CONTENT_API_BASE   API base URL, https (required; there is no
                           fallback, so the token only ever goes where the
                           routine's own settings say).

Requests never follow HTTP redirects (urllib would re-send the
Authorization header to wherever a 3xx points); a 3xx is an error (exit 2).

Validation = the server's schema (content.scriptpack.validateScriptPack,
imported from src/lambda) PLUS house rules the server does not enforce
(see houseRules()). House-rule ERRORS block submit just like schema errors;
WARNINGS are printed and do not block.

Exit codes: 0 ok; 1 validation error, bad input, bad command-line usage or
HTTP 4xx other than 401/403; 2 configuration, network, redirect or HTTP 5xx;
3 HTTP 401/403 (the token is revoked or lacks a scope: stop the whole run).
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_LAMBDA_DIR = str(ROOT / "src" / "lambda")
if _LAMBDA_DIR not in sys.path:
    sys.path.insert(0, _LAMBDA_DIR)

from content import scriptpack  # noqa: E402  (needs src/lambda on sys.path)
from content.models import ValidationError  # noqa: E402

TOKEN_ENV = "FUS_CONTENT_API_TOKEN"
BASE_ENV = "FUS_CONTENT_API_BASE"

TIMEOUT_S = 20
RETRY_BACKOFF_S = 2.0
USER_AGENT = "funkedupshift-content-scriptwriter/1"

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_ENV = 2
EXIT_AUTH = 3

# House rules (not enforced by the server; see SKILL.md "Pack content rules").
MIN_HASHTAGS = 15
MAX_HASHTAGS = 25
BRAND_HASHTAG = "#funkedupshift"
CTA_DOMAIN = "funkedupshift.com"

# Mirrors content.tokens._TOKEN_RE (a test keeps them in sync); not imported
# so the CLI stays stdlib-only without pulling in the Lambda's AWS imports.
_TOKEN_RE = re.compile(r"fus_ct_[A-Za-z0-9_-]{43}")
# The disclosure is a line of its own in the positive form, e.g.
# "Visuals: AI-generated." ("not AI-generated" must not count).
_AI_DISCLOSURE_RE = re.compile(r"^\s*visuals?\s*:\s*(?:partly\s+|partially\s+)?AI[\s\-‐‑]generated\b",
                               re.IGNORECASE | re.MULTILINE)
_ASPECT_RE = re.compile(r"\b(4\s*:\s*5|9\s*:\s*16)\b")
_INLINE_TAG_RE = re.compile(r"(?:^|\s)#\w+", re.UNICODE)
# Whole-phrase patterns: "Tag your files automatically" or "what it would look
# like if AI ran your inbox" are fine; "tag a friend who..." is not.
_ENGAGEMENT_BAIT = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\btag (?:a|your) (?:friend|friends|bestie|bff|mate|partner)\b",
    r"\btag someone who\b",
    r"\b(?:like|share) (?:this )?if you\b",
    r"\bcomment\s+[\"'“‘]?(?:yes|amen)\b",
    r"\bcomment below if\b",
    r"\bsmash (?:that|the) (?:like|follow)\b",
    r"\bdouble[- ]tap if\b",
    r"\btype (?:amen|yes)\b",
))


class CliError(Exception):
    """A failure to report and exit with `code`. Messages never hold the token."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class ApiError(CliError):
    def __init__(self, message, code, status=None, body=None):
        super().__init__(message, code)
        self.status = status
        self.body = body


# --- configuration ------------------------------------------------------------


def getToken(env):
    token = (env.get(TOKEN_ENV) or "").strip()
    if not token:
        raise CliError(
            f"{TOKEN_ENV} not set. Create a machine token in Content -> Settings "
            "(scopes ideas:read + scripts:write) and provide it via the environment.",
            EXIT_ENV,
        )
    if not _TOKEN_RE.fullmatch(token):
        # Never echo any part of it: a malformed value may still be a secret.
        raise CliError(f"{TOKEN_ENV} is not a machine token (expected fus_ct_ followed by 43 url-safe "
                       "characters, nothing else). Re-copy it from Content -> Settings.", EXIT_ENV)
    return token


def resolveBase(env):
    """FUS_CONTENT_API_BASE (required, https)."""
    base = (env.get(BASE_ENV) or "").strip().rstrip("/")
    if not base:
        raise CliError(f"{BASE_ENV} not set. Set it to the Content API base URL "
                       "(https://<id>.execute-api.<region>.amazonaws.com).", EXIT_ENV)
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https" or not parts.hostname:
        raise CliError(f"{BASE_ENV} must be an https URL (got {base[:80]!r}).", EXIT_ENV)
    return base


# --- HTTP ---------------------------------------------------------------------

class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the 3xx surfaces as an HTTPError instead, so
    the Authorization header is never re-sent to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_RefuseRedirect)


def _openUrl(req, timeout):
    return _OPENER.open(req, timeout=timeout)


# Indirection so tests can swap the transport (no network in tests).
_urlopen = _openUrl
_sleep = time.sleep


def _scrub(text, token):
    """Mask the token, including the escaped forms a repr() of it (str or
    bytes) would show, e.g. in http.client's "Invalid header value b'...'"."""
    text = str(text)
    if token:
        forms = {token, repr(token)[1:-1], repr(token.encode("utf-8", "backslashreplace"))[2:-1]}
        for form in sorted(forms, key=len, reverse=True):
            if form:
                text = text.replace(form, "***")
    return text


def _decode(raw):
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
    try:
        return json.loads(text)
    except ValueError:
        return text


def request(method, url, token=None, body=None):
    """(status, parsed body) for a 2xx/4xx answer. One retry (after a short
    backoff) on a 5xx or a network error, never on a 4xx; a 5xx/network error
    that survives the retry raises ApiError(code=2)."""
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    lastError = None
    for attempt in range(2):
        if attempt:
            _sleep(RETRY_BACKOFF_S)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with _urlopen(req, timeout=TIMEOUT_S) as resp:
                return resp.status, _decode(resp.read())
        except urllib.error.HTTPError as e:
            try:
                parsed = _decode(e.read())
            except Exception:  # noqa: BLE001 - body is best effort
                parsed = None
            if 300 <= e.code < 400:
                target = urllib.parse.urlsplit((e.headers.get("Location") if e.headers else None) or "")
                raise ApiError(f"HTTP {e.code} redirect from {method} {_path(url)} "
                               f"(to {target.hostname or 'an unknown host'}); refusing to follow it with the token. "
                               f"Check {BASE_ENV}.", EXIT_ENV, status=e.code)
            if e.code < 500:
                return e.code, parsed
            lastError = ApiError(f"HTTP {e.code} from {method} {_path(url)}: {_scrub(_errorText(parsed), token)}",
                                 EXIT_ENV, status=e.code, body=parsed)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            reason = getattr(e, "reason", None) or e
            lastError = ApiError(f"network error on {method} {_path(url)}: {_scrub(reason, token)}", EXIT_ENV)
    raise lastError


def _path(url):
    return urllib.parse.urlsplit(url).path or "/"


def _errorText(body):
    if isinstance(body, dict):
        if isinstance(body.get("errors"), list):
            return "; ".join(str(x) for x in body["errors"])
        if body.get("error"):
            return str(body["error"])
        return json.dumps(body)[:300]
    return str(body or "")[:300]


class Client:
    def __init__(self, base, token):
        self.base = base
        self._token = token

    def __repr__(self):  # never show the token, even in a traceback's locals
        return f"Client(base={self.base!r}, token=***)"

    def call(self, method, path, body=None, query=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        status, parsed = request(method, url, token=self._token, body=body)
        if 200 <= status < 300:
            return parsed
        code = EXIT_AUTH if status in (401, 403) else EXIT_INVALID
        raise ApiError(_describe(status, method, path, parsed, self._token), code, status=status, body=parsed)

    def listIdeas(self, accountId=None):
        return self.call("GET", "/content/machine/ideas", query={"accountId": accountId} if accountId else None)

    def getIdea(self, ideaId):
        return self.call("GET", f"/content/machine/ideas/{urllib.parse.quote(ideaId, safe='')}")

    def putScriptPack(self, ideaId, pack):
        return self.call("PUT", f"/content/machine/ideas/{urllib.parse.quote(ideaId, safe='')}/script-pack", body=pack)


def _describe(status, method, path, body, token):
    detail = _scrub(_errorText(body), token)
    if status == 401:
        return (f"HTTP 401 on {method} {path}: the token in {TOKEN_ENV} is missing, invalid or revoked "
                f"({detail}). Create a new one in Content -> Settings.")
    if status == 403:
        return (f"HTTP 403 on {method} {path}: the token lacks the needed scope (ideas:read / scripts:write) "
                f"or its owner lost Content access ({detail}).")
    return f"HTTP {status} on {method} {path}: {detail}"


# --- validation ---------------------------------------------------------------


def formatsIn(pack):
    return [k for k in scriptpack.FORMAT_KEYS if pack.get(k)]


VISUAL_KINDS = ("image", "video")


def _usesAiMedia(pack, idea):
    """True when the rendered post may show AI visuals. The renderer
    (content/generate.py) fills every slide, image, story and Reel shot that
    names no mediaId (and has no b-roll hit) with the idea's own images and
    videos, so ANY AI-generated visual attached to the idea counts, referenced
    or not. A sonovidPrompt means an AI clip will be attached. imagePrompts are
    not used by generation, but they exist so the owner can make Gemini images
    for this post, so they count too (over-disclosing is harmless)."""
    if pack.get("imagePrompts") or pack.get("sonovidPrompt"):
        return True
    return any(m.get("isAiGenerated") and m.get("kind") in VISUAL_KINDS for m in (idea or {}).get("media") or [])


def houseRules(pack, idea=None):
    """(errors, warnings) for a schema-valid, normalised pack. `idea` (the
    machine API's idea view) enables the media checks."""
    errors, warnings = [], []
    caption = pack.get("caption") or ""
    hashtags = pack.get("hashtags") or []

    n = len(hashtags)
    if n < MIN_HASHTAGS or n > MAX_HASHTAGS:
        errors.append(f"hashtags: house rule is {MIN_HASHTAGS}-{MAX_HASHTAGS} unique hashtags (got {n}).")
    if BRAND_HASHTAG not in hashtags:
        warnings.append(f"hashtags: include the brand tag {BRAND_HASHTAG}.")

    lines = [ln.strip() for ln in caption.splitlines() if ln.strip()]
    while lines and _AI_DISCLOSURE_RE.match(lines[-1]) and CTA_DOMAIN not in lines[-1].lower():
        lines.pop()  # a trailing "Visuals: AI-generated." line may follow the CTA
    if not lines or CTA_DOMAIN not in lines[-1].lower():
        errors.append(f"caption must end with a call to action mentioning {CTA_DOMAIN} "
                      "(only a 'Visuals: AI-generated' line may follow it).")

    if _usesAiMedia(pack, idea) and not _AI_DISCLOSURE_RE.search(caption):
        errors.append("caption must disclose AI visuals on a line of its own ('Visuals: AI-generated.') because "
                      "the pack has "
                      "imagePrompts or a sonovidPrompt, or the idea has AI-generated images/videos attached "
                      "(the renderer uses them even when the pack doesn't name them).")

    if _INLINE_TAG_RE.search(caption):
        warnings.append("caption contains #hashtags; put them in `hashtags` (they are appended to the caption).")
    low = caption.lower()
    bait = [m.group(0) for m in (p.search(low) for p in _ENGAGEMENT_BAIT) if m]
    if bait:
        errors.append(f"caption looks like engagement bait ({', '.join(repr(b) for b in bait)}); rewrite it.")

    for i, p in enumerate(pack.get("imagePrompts") or []):
        if not _ASPECT_RE.search(p):
            warnings.append(f"imagePrompts[{i}] should state the aspect ratio (4:5 for feed, 9:16 for Reel/Story).")

    # Every idea should yield a Reel AND a feed post (single image or
    # carousel); a Story doesn't count as the feed post.
    if not pack.get("reel"):
        warnings.append("formats: every pack should include a `reel` (plus an `image` or `carousel`).")
    if not (pack.get("image") or pack.get("carousel")):
        warnings.append("formats: no feed post; add a single `image` or a `carousel` next to the reel "
                        "(a story alone doesn't count).")

    reel = pack.get("reel")
    if reel:
        vo = sum(x["durationSec"] for x in reel.get("voiceover") or [])
        shots = sum(x["durationSec"] for x in reel.get("shots") or [])
        if abs(vo - shots) > 3:
            warnings.append(f"reel: voiceover totals {vo:g}s but shots total {shots:g}s; keep them within ~3s.")

    if pack.get("sonovidPrompt"):
        warnings.append("sonovidPrompt set: the idea will wait for the sonovid worker before generating.")

    if idea is not None:
        attached = {m.get("mediaId") for m in idea.get("media") or []}
        for mid in scriptpack.referencedMediaIds(pack):
            if mid not in attached:
                errors.append(f"mediaId {mid} is not attached to this idea.")
    return errors, warnings


def validatePack(raw, idea=None):
    """(normalised pack or None, errors, warnings)."""
    try:
        pack = scriptpack.validateScriptPack(raw)
    except ValidationError as e:
        return None, list(e.errors), []
    errors, warnings = houseRules(pack, idea)
    return pack, errors, warnings


def loadPack(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise CliError(f"cannot read {path}: {e.strerror or e}", EXIT_INVALID)
    try:
        return json.loads(text)
    except ValueError as e:
        raise CliError(f"{path} is not valid JSON: {e}", EXIT_INVALID)


def loadIdea(path):
    """An idea JSON file: `get` output ({"idea": {...}}), or one `list` entry.
    It must have an ideaId and a media list, so a wrong file (e.g. the whole
    `list` output) can't silently skip the media checks."""
    data = loadPack(path)
    if isinstance(data, dict) and isinstance(data.get("idea"), dict):
        data = data["idea"]
    if not (isinstance(data, dict) and isinstance(data.get("ideaId"), str) and isinstance(data.get("media"), list)):
        raise CliError(f"{path} is not one idea (needs ideaId and a media list); save the output of "
                       "`get IDEA_ID`.", EXIT_INVALID)
    return data


def _report(errors, warnings, err):
    for e in errors:
        print(f"ERROR: {e}", file=err)
    for w in warnings:
        print(f"WARNING: {w}", file=err)


# --- commands -----------------------------------------------------------------


def _dump(obj, out):
    print(json.dumps(obj, indent=2, ensure_ascii=False), file=out)


def _client(env):
    token = getToken(env)  # first: a missing token fails before any network call
    return Client(resolveBase(env), token)


def cmdList(args, env, out, err):
    _dump(_client(env).listIdeas(args.account_id), out)
    return EXIT_OK


def cmdGet(args, env, out, err):
    _dump(_client(env).getIdea(args.idea_id), out)
    return EXIT_OK


def cmdValidate(args, env, out, err):
    idea = loadIdea(args.idea) if args.idea else None
    pack, errors, warnings = validatePack(loadPack(args.pack), idea)
    _report(errors, warnings, err)
    if not idea:
        print("note: no --idea given, so the checks against the idea's own media (AI disclosure, mediaIds) "
              "run at submit.", file=err)
    if errors:
        print(f"INVALID: {len(errors)} error(s) in {args.pack}", file=out)
        return EXIT_INVALID
    print(f"OK: {args.pack} is valid (formats: {', '.join(formatsIn(pack))}; "
          f"{len(pack['hashtags'])} hashtags; {len(warnings)} warning(s))", file=out)
    return EXIT_OK


def cmdSubmit(args, env, out, err):
    raw = loadPack(args.pack)
    pack, errors, warnings = validatePack(raw)
    if errors:
        _report(errors, warnings, err)
        print(f"NOT SUBMITTED: {len(errors)} error(s) in {args.pack}", file=out)
        return EXIT_INVALID
    if args.dry_run:
        _report([], warnings, err)
        print(f"DRY RUN: {args.pack} is valid (formats: {', '.join(formatsIn(pack))}); nothing sent.", file=out)
        return EXIT_OK

    client = _client(env)
    idea = (client.getIdea(args.idea_id) or {}).get("idea") or {}
    if idea.get("status") != "idea":
        print(f"NOT SUBMITTED: idea {args.idea_id} is {idea.get('status')!r}; packs are only accepted in 'idea'.",
              file=err)
        return EXIT_INVALID
    if idea.get("scriptPack"):
        print(f"NOT SUBMITTED: idea {args.idea_id} already has a script pack; never resubmit.", file=err)
        return EXIT_INVALID
    errors, warnings = houseRules(pack, idea)
    _report(errors, warnings, err)
    if errors:
        print(f"NOT SUBMITTED: {len(errors)} error(s) against idea {args.idea_id}", file=out)
        return EXIT_INVALID

    try:
        result = client.putScriptPack(args.idea_id, raw)
    except ApiError as e:
        if e.status == 400 and isinstance(e.body, dict) and isinstance(e.body.get("errors"), list):
            for x in e.body["errors"]:
                print(f"SERVER ERROR: {x}", file=err)
        if e.status == 409:
            print(f"hint: run `get {args.idea_id}`; if a first attempt hit a 5xx and was retried, "
                  "it may already have been accepted. Do not resubmit.", file=err)
        raise
    _dump(result, out)
    return EXIT_OK


COMMANDS = {"list": cmdList, "get": cmdGet, "validate": cmdValidate, "submit": cmdSubmit}


class _Parser(argparse.ArgumentParser):
    """Usage errors exit 1 (fix the command), not argparse's 2, which here
    means a config/network problem that should stop the run."""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_INVALID, f"{self.prog}: error: {message}\n")


def buildParser():
    p = _Parser(
        prog="content_scriptwriter.py",
        description="Content Studio scriptwriter helper (JIN-17). Token from "
                    f"${TOKEN_ENV} only; API base from ${BASE_ENV} (required).",
    )
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("list", help="ideas awaiting a script (oldest first)")
    s.add_argument("--account-id", help="only this IG account's ideas")
    s = sub.add_parser("get", help="one idea (status, scriptPack, media, account)")
    s.add_argument("idea_id")
    s = sub.add_parser("validate", help="check a pack locally: server schema + house rules (no network)")
    s.add_argument("pack")
    s.add_argument("--idea", help="idea JSON (saved `get IDEA_ID` output) to also run the media checks")
    s = sub.add_parser("submit", help="validate, check the idea, then PUT the pack")
    s.add_argument("idea_id")
    s.add_argument("pack")
    s.add_argument("--dry-run", action="store_true", help="validate locally only; no token or network needed")
    return p


def main(argv=None, env=None, out=None, err=None):
    import os
    env = os.environ if env is None else env
    out = out or sys.stdout
    err = err or sys.stderr
    args = buildParser().parse_args(argv)
    token = (env.get(TOKEN_ENV) or "").strip()
    try:
        return COMMANDS[args.command](args, env, out, err)
    except CliError as e:
        print(f"error: {_scrub(e, token)}", file=err)
        return e.code
    except Exception as e:  # noqa: BLE001 - never let a traceback carry request state
        print(f"error: unexpected {type(e).__name__}: {_scrub(e, token)}", file=err)
        return EXIT_ENV


if __name__ == "__main__":
    sys.exit(main())
