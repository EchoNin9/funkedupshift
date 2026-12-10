"""
Machine-client API for Content Studio (JIN-12): /content/machine/*.

Callers: the JIN-17 script-writing routine (Claude agents on the owner's
subscription) and the JIN-16 sonovid browser worker. API Gateway routes are
authorization NONE; THIS module authenticates every call with a per-user
API token (content/tokens.py):

    Authorization: Bearer fus_ct_...

and, on every call: hashed-token lookup -> token not revoked -> required
scope present -> the token's owner still passes the Content access gate.
All data access is scoped to that owner; another owner's id answers 404.

Endpoints (documented in docs/content/README.md, "Machine API"):

  GET  /content/machine/ideas[?accountId=]                       ideas:read
       ideas awaiting a script (status idea, no script pack), each with
       its account's styleProfile and media descriptions
  GET  /content/machine/ideas/{ideaId}                           ideas:read
  PUT  /content/machine/ideas/{ideaId}/script-pack               scripts:write
  GET  /content/machine/sonovid-requests[?accountId=]            ideas:read
       ideas whose pack wants a sonovid clip that isn't attached yet
  POST /content/machine/ideas/{ideaId}/media/upload-url          media:write
  POST /content/machine/ideas/{ideaId}/media/{mediaId}/confirm   media:write

The token value is never logged: the handler's error log carries only the
method and path.
"""
import re

from content import idea_routes, ideas, media, models, storage, tokens

_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _resp(body, status=200):
    from content.routes import jsonResponse
    resp = jsonResponse(body, status)
    if status == 401:
        resp["headers"] = {**resp.get("headers", {}), "WWW-Authenticate": 'Bearer realm="content-machine"'}
    return resp


class _MachineCtx:
    """Shape-compatible with routes._Ctx for the shared upload helpers."""

    def __init__(self, sub, record):
        self.sub = sub
        self.admin = False
        self.token = record


def _accountView(account):
    if not account:
        return None
    return {
        "accountId": account.get("accountId"),
        "handle": account.get("handle"),
        "displayName": account.get("displayName"),
        "styleProfile": account.get("styleProfile") or {"notes": "", "referencePostUrls": []},
    }


def _ideaView(idea, account):
    out = {k: idea.get(k) for k in (
        "ideaId", "accountId", "title", "notes", "links", "status", "origin", "createdAt", "updatedAt",
        "scriptPack", "scriptPackSubmittedAt", "awaitingSonovid", "generateAttempt", "failureReason",
    ) if k in idea}
    out["media"] = [ideas.mediaPublic(m) for m in idea.get("media") or []]
    out["account"] = _accountView(account)
    return out


def _accountsById(ownerSub):
    return {a.get("accountId"): a for a in storage.queryOwner(ownerSub, "ACCOUNT#")}


def _accountFilter(event):
    accountId = str((event.get("queryStringParameters") or {}).get("accountId") or "").strip()
    return accountId or None


def listAwaitingScript(event, ownerSub):
    accountId = _accountFilter(event)
    accounts = _accountsById(ownerSub)
    items = storage.queryOwner(ownerSub, "IDEA#", accountId=accountId)
    items = [i for i in items if ideas.awaitingScript(i)]
    items.sort(key=lambda i: i.get("createdAt", ""))
    return _resp({"ideas": [_ideaView(i, accounts.get(i.get("accountId"))) for i in items]})


def listSonovidRequests(event, ownerSub):
    accountId = _accountFilter(event)
    accounts = _accountsById(ownerSub)
    items = storage.queryOwner(ownerSub, "IDEA#", accountId=accountId)
    items = [i for i in items if ideas.wantsSonovidClip(i)]
    items.sort(key=lambda i: i.get("createdAt", ""))
    return _resp({"requests": [{
        "ideaId": i["ideaId"],
        "accountId": i.get("accountId"),
        "title": i.get("title"),
        "sonovidPrompt": (i.get("scriptPack") or {}).get("sonovidPrompt"),
        "account": _accountView(accounts.get(i.get("accountId"))),
    } for i in items]})


def getOne(ownerSub, ideaId):
    idea = ideas.getIdea(ownerSub, ideaId) if _ID_RE.fullmatch(ideaId or "") else None
    if not idea:
        return _resp({"error": "not found"}, 404)
    account = storage.getItem(ownerSub, storage.accountSk(idea.get("accountId", "")))
    return _resp({"idea": _ideaView(idea, account)})


def putScriptPack(event, ownerSub, record, ideaId):
    if not _ID_RE.fullmatch(ideaId or ""):
        return _resp({"error": "not found"}, 404)
    from content.routes import _jsonBody
    body = _jsonBody(event)
    if body is None:
        return _resp({"errors": ["body must be a JSON object (the script pack)."]}, 400)
    try:
        idea, queued = ideas.submitScriptPack(ownerSub, ideaId, body, f"token:{record.get('tokenId')}")
    except models.ValidationError as e:
        return _resp({"errors": e.errors}, 400)
    except ideas.IdeaError as e:
        return _resp({"error": str(e)}, e.status)
    return _resp({
        "ideaId": ideaId,
        "status": idea.get("status") if idea else None,
        "generationQueued": queued,
        "awaitingSonovid": bool(idea and idea.get("awaitingSonovid")),
    })


# (method, scope) for each literal / parameterised route
SCOPE_FOR = {
    "list-ideas": tokens.SCOPE_IDEAS_READ,
    "get-idea": tokens.SCOPE_IDEAS_READ,
    "sonovid": tokens.SCOPE_IDEAS_READ,
    "script-pack": tokens.SCOPE_SCRIPTS_WRITE,
    "upload-url": tokens.SCOPE_MEDIA_WRITE,
    "confirm": tokens.SCOPE_MEDIA_WRITE,
}


def _match(method, path, parts):
    """(routeName, params) or (None, None)."""
    if method == "GET" and path == "/content/machine/ideas":
        return "list-ideas", {}
    if method == "GET" and path == "/content/machine/sonovid-requests":
        return "sonovid", {}
    n = len(parts)
    if n >= 4 and parts[:3] == ["content", "machine", "ideas"]:
        ideaId = parts[3]
        if n == 4 and method == "GET":
            return "get-idea", {"ideaId": ideaId}
        if n == 5 and parts[4] == "script-pack" and method == "PUT":
            return "script-pack", {"ideaId": ideaId}
        if n == 6 and parts[4] == "media" and parts[5] == "upload-url" and method == "POST":
            return "upload-url", {"ideaId": ideaId}
        if n == 7 and parts[4] == "media" and parts[6] == "confirm" and method == "POST":
            return "confirm", {"ideaId": ideaId, "mediaId": parts[5]}
    return None, None


def route(event):
    path = event.get("rawPath", "") or event.get("requestContext", {}).get("http", {}).get("path", "")
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    parts = [p for p in path.split("/") if p]
    name, params = _match(method, path, parts)
    if not name:
        return _resp({"error": "not found"}, 404)
    try:
        ownerSub, record = tokens.authenticate(event, SCOPE_FOR[name])
    except tokens.TokenError as e:
        return _resp({"error": str(e)}, e.status)
    ctx = _MachineCtx(ownerSub, record)

    if name == "list-ideas":
        return listAwaitingScript(event, ownerSub)
    if name == "sonovid":
        return listSonovidRequests(event, ownerSub)
    if name == "get-idea":
        return getOne(ownerSub, params["ideaId"])
    if name == "script-pack":
        return putScriptPack(event, ownerSub, record, params["ideaId"])
    if name == "upload-url":
        return idea_routes.mediaUploadUrl(event, ctx, params["ideaId"], media.SOURCES_MACHINE, ownerSub=ownerSub)
    if name == "confirm":
        return idea_routes.mediaConfirm(event, ctx, params["ideaId"], params["mediaId"], media.SOURCES_MACHINE,
                                        ownerSub=ownerSub)
    return _resp({"error": "not found"}, 404)
