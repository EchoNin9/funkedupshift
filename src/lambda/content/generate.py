"""
Generate worker for Content Studio (JIN-12): turns one Idea's script pack
into Drafts. Lambda entrypoint `content.generate.handler`, packaged in the
ffmpeg container image (infra/content-render/Dockerfile) and fed by the SQS
queue fus-content-generate (batch size 1, partial batch failures).

Per message {"ownerSub", "ideaId", "attempt"}:

  1. Skip unless the idea is `generating` AND its generateAttempt equals the
     message's attempt (duplicates / superseded attempts are no-ops), then
     claim the attempt with a conditional write so two concurrent
     deliveries can't both render it.
  2. For each format in the pack (reel / carousel / image / story) create a
     Draft in `generating` with a DETERMINISTIC id (uuid5 of owner, idea,
     attempt, format), so a retried message reuses the same drafts and
     skips ones already finished.
  3. Render:
       Reel      Polly neural voiceover per line, shots from attached media /
                 Pexels b-roll / a plain background, burned-in captions,
                 owner music bed if any -> 1080x1920 MP4
       Carousel  1080x1350 JPG per slide
       Image     1080x1350 JPG
       Story     1080x1920 JPG
     and upload to content/{sub}/drafts/{draftId}/.
  4. Draft -> pending_approval (or failed + failureReason). Idea ->
     pending_approval if at least one draft succeeded, else failed. Both via
     models.canTransition, conditional on this attempt.

Missing optional pieces are WARNINGS on the Draft, never failures: Pexels
key absent, no music bed uploaded, a requested sonovid clip not attached.
"""
import json
import logging
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from content import ideas, media, models, render, scriptpack, storage
from content.providers import broll as brollProvider
from content.providers import tts as ttsProvider

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

FORMAT_REELS = "REELS"
FORMAT_CAROUSEL = "CAROUSEL"
FORMAT_IMAGE = "IMAGE"
FORMAT_STORIES = "STORIES"
FORMATS = ((FORMAT_REELS, "reel"), (FORMAT_CAROUSEL, "carousel"), (FORMAT_IMAGE, "image"), (FORMAT_STORIES, "story"))

DRAFT_NAMESPACE = uuid.UUID("6f1c2b1e-3c55-4d0e-9a51-0c0f6b7a2d12")
CLAIM_STALE = timedelta(minutes=16)  # > the 15-min Lambda timeout

WARN_NO_MUSIC = "no music bed: upload a royalty-free track under Content -> Music; rendered voiceover only"
WARN_SONOVID_MISSING = "the script pack asked for a sonovid clip but none was attached; rendered without it"


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def draftIdFor(ownerSub, ideaId, attempt, fmt):
    return str(uuid.uuid5(DRAFT_NAMESPACE, f"{ownerSub}:{ideaId}:{int(attempt)}:{fmt}"))


def _userSafe(e):
    msg = str(e) or type(e).__name__
    if isinstance(e, ClientError):
        msg = f"{e.response.get('Error', {}).get('Code', 'AWS error')}: {e.response.get('Error', {}).get('Message', '')}"
    return msg.strip()[:300]


class Deps:
    """Everything with side effects, swappable in tests."""

    def __init__(self, tts=None, loadBroll=None, run=None, probe=None, download=None, upload=None, listMusic=None):
        self.tts = tts or ttsProvider.PollyTTS()
        self.loadBroll = loadBroll or brollProvider.loadProvider
        self.run = run or render.run
        self.probe = probe or render.probeDuration
        self.download = download or media.downloadFile
        self.upload = upload or media.uploadFile
        self.listMusic = listMusic or media.listMusic


class Generator:
    def __init__(self, ownerSub, idea, attempt, deps, workdir):
        self.owner = ownerSub
        self.idea = idea
        self.attempt = int(attempt)
        self.deps = deps
        self.work = workdir
        self.pack = idea.get("scriptPack") or {}
        self.mediaById = {m["mediaId"]: m for m in idea.get("media") or [] if m.get("mediaId")}
        self._local = {}
        self._broll = None
        self._brollLoaded = False
        self._brollWarning = None
        self._n = 0

    # --- helpers ---------------------------------------------------------------

    def path(self, name):
        self._n += 1
        return os.path.join(self.work, f"{self._n:03d}-{name}")

    def local(self, m):
        """Local copy of an idea media item (downloaded once)."""
        if m["mediaId"] not in self._local:
            p = self.path(f"media-{m['mediaId'][:8]}")
            self.deps.download(m["key"], p)
            self._local[m["mediaId"]] = p
        return self._local[m["mediaId"]]

    def source(self, m):
        return {"type": "video" if m.get("kind") == "video" else "image", "path": self.local(m)}

    def visualMedia(self, kinds=("image", "video")):
        return [m for m in self.idea.get("media") or [] if m.get("kind") in kinds]

    def broll(self):
        if not self._brollLoaded:
            self._brollLoaded = True
            self._broll, self._brollWarning = self.deps.loadBroll()
        return self._broll

    def text(self, content, wrap):
        return render.writeText(self.path("text.txt"), render.wrapText(content, wrap))

    def background(self, mediaId, fallbackIndex):
        """(source, usedMedia|None) for a still: the named media, else the
        idea's images (then videos) in rotation, else a plain colour."""
        m = self.mediaById.get(mediaId) if mediaId else None
        if not m:
            pool = self.visualMedia(("image",)) or self.visualMedia(("video",))
            m = pool[fallbackIndex % len(pool)] if pool else None
        if not m:
            return {"type": "color"}, None
        return self.source(m), m

    # --- formats ---------------------------------------------------------------

    def reel(self, draftId):
        spec = self.pack["reel"]
        warnings, used, attribution = [], [], []

        voicePaths, durations, captions = [], [], []
        for line in spec["voiceover"]:
            p = self.path("vo.mp3")
            with open(p, "wb") as f:
                f.write(self.deps.tts.synthesize(line["text"]))
            voicePaths.append(p)
            durations.append(self.deps.probe(p))
        total, segDurations = render.planReel(durations, [s["durationSec"] for s in spec["shots"]])
        for (start, end), line in zip(render.captionTimings(durations, total), spec["voiceover"]):
            captions.append((self.text(line["text"], render.CAPTION_WRAP), start, end))

        pool = self.visualMedia()
        poolIdx = 0
        segments = []
        for shot, dur in zip(spec["shots"], segDurations):
            src = None
            m = self.mediaById.get(shot.get("mediaId")) if shot.get("mediaId") else None
            if m:
                src = self.source(m)
                used.append(m)
            if src is None and shot.get("brollQuery"):
                src = self._brollSource(shot["brollQuery"], attribution, warnings)
            if src is None and pool:
                # Prefer attached media this Reel hasn't shown yet, then rotate.
                usedIds = {u["mediaId"] for u in used}
                fresh = [p for p in pool if p["mediaId"] not in usedIds]
                if fresh:
                    m = fresh[0]
                else:
                    m = pool[poolIdx % len(pool)]
                    poolIdx += 1
                src = self.source(m)
                used.append(m)
            if src is None:
                src = self._brollSource(shot["description"][:100], attribution, warnings)
            if src is None:
                src = {"type": "color"}
            out = self.path("seg.mp4")
            self.deps.run(render.segmentArgv(src, dur, out))
            segments.append(out)
        listFile = render.writeText(self.path("segments.txt"), render.concatList(segments))

        music = self._music(warnings)
        out = self.path("reel.mp4")
        self.deps.run(render.reelArgv(listFile, voicePaths, captions, total, out, musicPath=music))
        key = media.draftKey(self.owner, draftId, "reel.mp4")
        self.deps.upload(out, key, "video/mp4")
        return {
            "mediaKeys": [key], "mediaType": "VIDEO", "width": render.REEL_W, "height": render.REEL_H,
            "durationSec": total, "usedMedia": used, "brollAttribution": attribution, "warnings": warnings,
            "voice": {"provider": "polly", "engine": "neural", "voiceId": getattr(self.deps.tts, "voiceId", None)},
        }

    def _brollSource(self, query, attribution, warnings):
        provider = self.broll()
        if provider is None:
            if self._brollWarning and self._brollWarning not in warnings:
                warnings.append(self._brollWarning)
            return None
        try:
            clip = provider.search(query)
            if not clip:
                warnings.append(f"no Pexels b-roll found for {query[:60]!r}")
                return None
            p = self.path("broll.mp4")
            provider.download(clip["url"], p)
        except Exception as e:
            logger.warning("pexels b-roll failed: %s", type(e).__name__)
            warnings.append(f"Pexels b-roll unavailable for {query[:60]!r} ({type(e).__name__})")
            return None
        attribution.append(clip["attribution"])
        return {"type": "video", "path": p}

    def _music(self, warnings):
        try:
            tracks = self.deps.listMusic(self.owner)
        except Exception as e:
            logger.warning("music listing failed: %s", type(e).__name__)
            tracks = []
        if not tracks:
            warnings.append(WARN_NO_MUSIC)
            return None
        # Deterministic per idea so a retry picks the same bed.
        track = tracks[uuid.UUID(self.idea["ideaId"]).int % len(tracks)]
        p = self.path("music")
        self.deps.download(track["key"], p)
        return p

    def still(self, draftId, filename, card, w, h, index, headingWrap=render.HEADING_WRAP):
        bg, m = self.background(card.get("mediaId"), index)
        heading = render.wrapText(card.get("heading") or "", headingWrap)
        body = render.wrapText(card.get("body") or "", render.BODY_WRAP)
        hf = render.writeText(self.path("h.txt"), heading)
        bf = render.writeText(self.path("b.txt"), body)
        top, blocks = render.textBlocks(heading, body, w, h, hf, bf)
        out = self.path(filename)
        self.deps.run(render.stillArgv(bg, w, h, blocks, out, boxTop=top))
        key = media.draftKey(self.owner, draftId, filename)
        self.deps.upload(out, key, "image/jpeg")
        return key, m

    def carousel(self, draftId):
        keys, used = [], []
        for i, slide in enumerate(self.pack["carousel"]["slides"]):
            key, m = self.still(draftId, f"slide-{i + 1:02d}.jpg", slide, render.POST_W, render.POST_H, i)
            keys.append(key)
            if m:
                used.append(m)
        return {"mediaKeys": keys, "mediaType": "CAROUSEL", "width": render.POST_W, "height": render.POST_H,
                "usedMedia": used, "brollAttribution": [], "warnings": []}

    def image(self, draftId):
        key, m = self.still(draftId, "image.jpg", self.pack["image"], render.POST_W, render.POST_H, 0)
        return {"mediaKeys": [key], "mediaType": "IMAGE", "width": render.POST_W, "height": render.POST_H,
                "usedMedia": [m] if m else [], "brollAttribution": [], "warnings": []}

    def story(self, draftId):
        spec = self.pack["story"]
        card = {"heading": spec["text"], "body": "", "mediaId": spec.get("mediaId")}
        key, m = self.still(draftId, "story.jpg", card, render.STORY_W, render.STORY_H, 0,
                            headingWrap=render.STORY_WRAP)
        return {"mediaKeys": [key], "mediaType": "STORIES", "width": render.STORY_W, "height": render.STORY_H,
                "usedMedia": [m] if m else [], "brollAttribution": [], "warnings": []}


# --- drafts ----------------------------------------------------------------------


def _ensureDraft(ownerSub, idea, attempt, fmt, draftId):
    """Create the draft in `generating`, or return the existing one (retry)."""
    existing = storage.getItem(ownerSub, storage.draftSk(draftId))
    if existing:
        return existing
    now = _now()
    pack = idea.get("scriptPack") or {}
    item = {
        "PK": storage.ownerPk(ownerSub),
        "SK": storage.draftSk(draftId),
        "entityType": storage.ENTITY_DRAFT,
        "draftId": draftId,
        "ideaId": idea["ideaId"],
        "accountId": idea.get("accountId"),
        "ownerSub": ownerSub,
        "attempt": int(attempt),
        "format": fmt,
        "status": models.STATUS_GENERATING,
        "caption": pack.get("caption", ""),
        "hashtags": list(pack.get("hashtags") or []),
        "captionFull": scriptpack.captionWithHashtags(pack.get("caption", ""), pack.get("hashtags") or []),
        "mediaKeys": [],
        "is_ai_generated": False,
        "brollAttribution": [],
        "warnings": [],
        "createdAt": now,
        "updatedAt": now,
    }
    try:
        storage.putItem(item, mustNotExist=True)
    except ClientError as e:
        if not storage.isConditionFailed(e):
            raise
        return storage.getItem(ownerSub, storage.draftSk(draftId))
    return item


def _finishDraft(ownerSub, draftId, result, commonWarnings):
    used = result.pop("usedMedia", [])
    warnings = list(dict.fromkeys(list(commonWarnings) + list(result.pop("warnings", []))))
    fields = {
        **result,
        "status": models.STATUS_PENDING_APPROVAL,
        "warnings": warnings,
        "is_ai_generated": any(bool(m.get("isAiGenerated")) for m in used),
        "sourceMediaIds": [m["mediaId"] for m in used],
        "generatedAt": _now(),
        "updatedAt": _now(),
    }
    names = {f"#f{i}": k for i, k in enumerate(fields)}
    values = {f":v{i}": v for i, v in enumerate(fields.values())}
    storage.updateItem(
        ownerSub, storage.draftSk(draftId),
        UpdateExpression="SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(fields))) + " REMOVE failureReason",
        ConditionExpression=Attr("status").eq(models.STATUS_GENERATING),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def _failDraft(ownerSub, draftId, reason, warnings):
    if not models.canTransition(models.STATUS_GENERATING, models.STATUS_FAILED):
        return
    try:
        storage.updateItem(
            ownerSub, storage.draftSk(draftId),
            UpdateExpression="SET #s = :failed, failureReason = :r, warnings = :w, updatedAt = :now",
            ConditionExpression=Attr("status").eq(models.STATUS_GENERATING),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":failed": models.STATUS_FAILED, ":r": reason, ":w": list(warnings),
                                       ":now": _now()},
        )
    except ClientError as e:
        if not storage.isConditionFailed(e):
            raise


# --- orchestration ---------------------------------------------------------------


def _claim(ownerSub, ideaId, attempt, now):
    stale = (now - CLAIM_STALE).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        storage.updateItem(
            ownerSub, storage.ideaSk(ideaId),
            UpdateExpression="SET workerAttempt = :a, workerStartedAt = :now",
            ConditionExpression=(
                Attr("status").eq(models.STATUS_GENERATING) & Attr("generateAttempt").eq(int(attempt))
                & (Attr("workerAttempt").not_exists() | Attr("workerAttempt").ne(int(attempt))
                   | Attr("workerStartedAt").lt(stale))
            ),
            ExpressionAttributeValues={":a": int(attempt), ":now": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
        )
        return True
    except ClientError as e:
        if storage.isConditionFailed(e):
            return False
        raise


def process(msg, deps=None, now=None):
    """Handle one queue message. Returns a short outcome string (for logs
    and tests). Raises only on infrastructure errors worth an SQS retry."""
    ownerSub = str(msg.get("ownerSub") or "")
    ideaId = str(msg.get("ideaId") or "")
    try:
        attempt = int(msg.get("attempt"))
    except (TypeError, ValueError):
        return "skipped:bad-message"
    if not ownerSub or not ideaId:
        return "skipped:bad-message"
    now = now or datetime.now(timezone.utc)

    idea = ideas.getIdea(ownerSub, ideaId)
    if not idea:
        return "skipped:no-idea"
    if idea.get("status") != models.STATUS_GENERATING or int(idea.get("generateAttempt") or 0) != attempt:
        return "skipped:stale-attempt"
    if not idea.get("scriptPack"):
        ideas.markIdeaFailed(ownerSub, ideaId, attempt, "no script pack")
        return "failed:no-pack"
    if not _claim(ownerSub, ideaId, attempt, now):
        return "skipped:claimed"

    try:
        return _render(ownerSub, idea, attempt, deps or Deps())
    except Exception as e:
        # The attempt is claimed, so an SQS retry would be skipped anyway:
        # record the failure on the idea instead of leaving it `generating`.
        logger.exception("content generate idea %s attempt %s crashed", ideaId, attempt)
        ideas.markIdeaFailed(ownerSub, ideaId, attempt, f"internal error: {_userSafe(e)}")
        return "failed:error"


def _render(ownerSub, idea, attempt, deps):
    ideaId = idea["ideaId"]
    workdir = tempfile.mkdtemp(prefix="gen-", dir=os.environ.get("CONTENT_WORK_DIR") or None)
    commonWarnings = []
    if scriptpack.wantsSonovid(idea["scriptPack"]) and not ideas.hasSonovidClip(idea):
        commonWarnings.append(WARN_SONOVID_MISSING)
    gen = Generator(ownerSub, idea, attempt, deps, workdir)
    draftIds, ok, failures = [], 0, []
    try:
        for fmt, key in FORMATS:
            if not idea["scriptPack"].get(key):
                continue
            draftId = draftIdFor(ownerSub, ideaId, attempt, fmt)
            draftIds.append(draftId)
            draft = _ensureDraft(ownerSub, idea, attempt, fmt, draftId)
            if draft.get("status") == models.STATUS_PENDING_APPROVAL:
                ok += 1
                continue
            if draft.get("status") != models.STATUS_GENERATING:
                failures.append(f"{fmt}: {draft.get('failureReason') or draft.get('status')}")
                continue
            try:
                result = getattr(gen, key)(draftId)
                _finishDraft(ownerSub, draftId, result, commonWarnings)
                ok += 1
            except Exception as e:
                reason = _userSafe(e)
                logger.warning("content draft %s (%s) failed: %s", draftId, fmt, type(e).__name__)
                _failDraft(ownerSub, draftId, reason, commonWarnings + ([gen._brollWarning] if gen._brollWarning else []))
                failures.append(f"{fmt}: {reason}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if ok:
        _ideaDone(ownerSub, ideaId, attempt, draftIds, commonWarnings + failures)
        return f"done:{ok}/{len(draftIds)}"
    ideas.markIdeaFailed(ownerSub, ideaId, attempt, "; ".join(failures)[:500] or "nothing to render",
                         warnings=commonWarnings, draftIds=draftIds)
    return "failed:all-drafts"


def _ideaDone(ownerSub, ideaId, attempt, draftIds, warnings):
    if not models.canTransition(models.STATUS_GENERATING, models.STATUS_PENDING_APPROVAL):
        return
    try:
        storage.updateItem(
            ownerSub, storage.ideaSk(ideaId),
            UpdateExpression="SET #s = :pa, draftIds = :d, warnings = :w, generatedAt = :now, updatedAt = :now "
                             "REMOVE failureReason",
            ConditionExpression=Attr("status").eq(models.STATUS_GENERATING) & Attr("generateAttempt").eq(int(attempt)),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":pa": models.STATUS_PENDING_APPROVAL, ":d": list(draftIds),
                                       ":w": list(warnings), ":now": _now()},
        )
    except ClientError as e:
        if not storage.isConditionFailed(e):
            raise


def handler(event, context):
    """SQS event source (ReportBatchItemFailures). Never logs message
    bodies beyond ids."""
    failures = []
    for rec in (event or {}).get("Records", []):
        try:
            msg = json.loads(rec.get("body") or "{}")
            outcome = process(msg if isinstance(msg, dict) else {})
            logger.info("content generate %s idea=%s attempt=%s -> %s",
                        rec.get("messageId"), msg.get("ideaId"), msg.get("attempt"), outcome)
        except Exception:
            logger.exception("content generate message %s failed", rec.get("messageId"))
            failures.append({"itemIdentifier": rec.get("messageId")})
    return {"batchItemFailures": failures}
