"""
Owner-facing (JWT) routes added by JIN-12: ideas, idea media uploads,
Generate / Regenerate, machine API tokens, integration status and music
beds. Dispatched from content/routes.py AFTER the JWT + Content access gate,
so every function here receives an authenticated, allowed caller (`ctx`).

Scoping: everything reads and writes the CALLER's own partition
(ctx.sub). The one exception is GET /content/ideas/{ideaId}/detail, which
honours an admin's ?ownerSub= like the other read routes. Another owner's
id answers 404.
"""
import uuid

from content import ideas, integrations, media, models, storage, tokens

_ID_RE_LEN = 36


def _resp(body, status=200):
    from content.routes import jsonResponse
    return jsonResponse(body, status)


def _isId(v):
    from content.routes import _ID_RE
    return isinstance(v, str) and len(v) == _ID_RE_LEN and bool(_ID_RE.fullmatch(v))


def _body(event):
    from content.routes import _jsonBody
    return _jsonBody(event)


def _ideaError(e):
    return _resp({"error": str(e)}, e.status)


# --- ideas -----------------------------------------------------------------------


def createIdea(event, ctx):
    body = _body(event)
    if body is None:
        return _resp({"errors": ["body must be a JSON object."]}, 400)
    try:
        fields = ideas.validateIdeaInput(body)
    except models.ValidationError as e:
        return _resp({"errors": e.errors}, 400)
    if not _isId(fields["accountId"]):
        return _resp({"error": "not found"}, 404)
    account = storage.getItem(ctx.sub, storage.accountSk(fields["accountId"]))
    if not account or account.get("entityType") != storage.ENTITY_ACCOUNT:
        return _resp({"error": "not found"}, 404)
    item = ideas.newIdeaItem(ctx.sub, fields["accountId"], fields["title"], fields["notes"], fields["links"])
    storage.putItem(item, mustNotExist=True)
    return _resp({"idea": ideas.publicIdea(item)}, 201)


def ideaDetail(event, ctx, ideaId):
    """The idea with viewable media URLs, its account handle, and every
    draft generated from it (newest attempt first) with output URLs."""
    if not _isId(ideaId):
        return _resp({"error": "not found"}, 404)
    from content.routes import _findOwned
    idea = _findOwned(event, ctx, storage.ideaSk(ideaId))
    if not idea or idea.get("entityType") != storage.ENTITY_IDEA:
        return _resp({"error": "not found"}, 404)
    owner = idea["ownerSub"]
    drafts = []
    for d in ideas.draftsForIdea(owner, idea):
        pub = {k: v for k, v in d.items() if k not in ("PK", "SK", "entityType")}
        # Only a list of owner-scoped string keys is signed (a draft once
        # stored mediaKeys="generating" and got one URL per character).
        # mediaKeys is narrowed to match so the SPA's mediaUrls[i] still
        # lines up with mediaKeys[i].
        rawKeys = d.get("mediaKeys")
        keys = [k for k in rawKeys if media.isOwnedKey(owner, k)] if isinstance(rawKeys, list) else []
        pub["mediaKeys"] = keys
        pub["mediaUrls"] = [media.viewUrl(k) for k in keys]
        drafts.append(pub)
    account = storage.getItem(owner, storage.accountSk(idea.get("accountId", ""))) or {}
    return _resp({
        "idea": ideas.publicIdea(idea, withUrls=True),
        "account": {"accountId": account.get("accountId"), "handle": account.get("handle")} if account else None,
        "drafts": drafts,
    })


def mediaUploadUrl(event, ctx, ideaId, allowedSources=media.SOURCES_OWNER, ownerSub=None):
    """Shared by the owner and machine routes: a presigned POST for one new
    media file on this idea."""
    owner = ownerSub or ctx.sub
    if not _isId(ideaId):
        return _resp({"error": "not found"}, 404)
    body = _body(event)
    if body is None:
        return _resp({"errors": ["body must be a JSON object."]}, 400)
    req, errors = media.validateUploadRequest(body, allowedSources)
    if errors:
        return _resp({"errors": errors}, 400)
    try:
        ideas.checkCanUpload(owner, ideaId)
    except ideas.IdeaError as e:
        return _ideaError(e)
    mediaId = str(uuid.uuid4())
    post = media.presignUpload(media.ideaMediaKey(owner, ideaId, mediaId), req)
    return _resp({
        "mediaId": mediaId,
        "upload": {"url": post["url"], "fields": post["fields"], "method": "POST", "fileField": "file"},
        "maxBytes": media.MAX_BYTES[req["kind"]],
        "expiresIn": media.UPLOAD_EXPIRES,
    })


def mediaConfirm(event, ctx, ideaId, mediaId, allowedSources=media.SOURCES_OWNER, ownerSub=None):
    owner = ownerSub or ctx.sub
    if not _isId(ideaId) or not _isId(mediaId):
        return _resp({"error": "not found"}, 404)
    idea = ideas.getIdea(owner, ideaId)
    if not idea:
        return _resp({"error": "not found"}, 404)
    try:
        info = media.inspectUpload(media.ideaMediaKey(owner, ideaId, mediaId))
    except media.UploadError as e:
        return _resp({"error": str(e)}, e.status)
    if info["source"] not in allowedSources:  # metadata is pinned by our own POST policy
        return _resp({"error": "upload source not allowed here"}, 400)
    descriptor = {"mediaId": mediaId, **info}
    try:
        updated = ideas.attachMedia(owner, ideaId, descriptor)
    except ideas.IdeaError as e:
        if e.status == 400:  # over the per-idea media cap: don't keep the orphan object
            media.deleteObject(info["key"])
        return _ideaError(e)
    queued = ideas.afterMediaAttached(owner, updated, descriptor)
    return _resp({"media": ideas.mediaPublic(descriptor), "generationQueued": queued,
                  "idea": ideas.publicIdea(updated)})


def generate(event, ctx, ideaId):
    if not _isId(ideaId):
        return _resp({"error": "not found"}, 404)
    try:
        idea = ideas.requestGenerate(ctx.sub, ideaId, trigger="owner")
    except ideas.IdeaError as e:
        return _ideaError(e)
    return _resp({"idea": ideas.publicIdea(idea), "queued": True}, 202)


# --- machine tokens --------------------------------------------------------------


def listTokens(event, ctx):
    return _resp({"tokens": [tokens.publicToken(t) for t in tokens.listTokens(ctx.sub)],
                  "scopes": list(tokens.SCOPES), "maxActive": tokens.MAX_ACTIVE_TOKENS})


def createToken(event, ctx):
    body = _body(event)
    try:
        name, scopes = tokens.validateCreate(body)
        record, token = tokens.create(ctx.sub, name, scopes)
    except tokens.TokenError as e:
        return _resp({"error": str(e)}, e.status)
    # The ONLY response that ever carries the plaintext token.
    return _resp({"token": token, "record": record,
                  "note": "Copy this token now. It is shown once and can't be retrieved again."}, 201)


def revokeToken(event, ctx, tokenId):
    try:
        if not _isId(tokenId) or not tokens.revoke(ctx.sub, tokenId):
            return _resp({"error": "not found"}, 404)
    except tokens.TokenError as e:
        return _resp({"error": str(e)}, e.status)
    return _resp({"revoked": True, "tokenId": tokenId})


# --- integrations / music --------------------------------------------------------


def integrationStatus(event, ctx):
    s = integrations.configuredStatus()
    return _resp({
        "pexels": {"configured": s["pexels"], "param": integrations.PEXELS_API_KEY_PARAM},
        "googleDrive": {"configured": s["drive"], "param": integrations.DRIVE_SERVICE_ACCOUNT_PARAM},
        "lipsync": {"enabled": s["lipsync"]},
        "llm": {"provider": "none"},
    })


def listMusic(event, ctx):
    return _resp({"tracks": [{k: t[k] for k in ("trackId", "size", "lastModified")} for t in media.listMusic(ctx.sub)],
                  "maxTracks": media.MAX_MUSIC_TRACKS})


def musicUploadUrl(event, ctx):
    body = _body(event)
    if body is None:
        return _resp({"errors": ["body must be a JSON object."]}, 400)
    req, errors = media.validateUploadRequest({**body, "source": "owner", "isAiGenerated": False},
                                              ("owner",), allowedKinds=("audio",))
    if errors:
        return _resp({"errors": errors}, 400)
    if len(media.listMusic(ctx.sub)) >= media.MAX_MUSIC_TRACKS:
        return _resp({"error": f"you can keep at most {media.MAX_MUSIC_TRACKS} music tracks; delete one first"}, 409)
    trackId = str(uuid.uuid4())
    post = media.presignUpload(media.musicKey(ctx.sub, trackId), req)
    return _resp({"trackId": trackId,
                  "upload": {"url": post["url"], "fields": post["fields"], "method": "POST", "fileField": "file"},
                  "maxBytes": media.MAX_BYTES["audio"], "expiresIn": media.UPLOAD_EXPIRES})


def deleteMusic(event, ctx, trackId):
    if not _isId(trackId):
        return _resp({"error": "not found"}, 404)
    media.deleteObject(media.musicKey(ctx.sub, trackId))
    return _resp({"deleted": True, "trackId": trackId})


def dispatch(method, path, parts, event, ctx):
    """Parameterised JIN-12 owner routes. Returns a response or None.
    (Literal routes are dispatched in routes.py so the route-coverage test
    sees them.)"""
    pp = event.get("pathParameters") or {}
    n = len(parts)
    if n >= 3 and parts[0] == "content" and parts[1] == "ideas":
        ideaId = pp.get("ideaId") or parts[2]
        if n == 4 and parts[3] == "detail" and method == "GET":
            return ideaDetail(event, ctx, ideaId)
        if n == 4 and parts[3] == "generate" and method == "POST":
            return generate(event, ctx, ideaId)
        if n == 5 and parts[3] == "media" and parts[4] == "upload-url" and method == "POST":
            return mediaUploadUrl(event, ctx, ideaId)
        if n == 6 and parts[3] == "media" and parts[5] == "confirm" and method == "POST":
            return mediaConfirm(event, ctx, ideaId, pp.get("mediaId") or parts[4])
    if n == 3 and parts[0] == "content" and parts[1] == "tokens" and method == "DELETE":
        return revokeToken(event, ctx, pp.get("tokenId") or parts[2])
    if n == 3 and parts[0] == "content" and parts[1] == "music" and method == "DELETE":
        return deleteMusic(event, ctx, pp.get("trackId") or parts[2])
    return None

