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
key absent, no music bed uploaded (or it couldn't be downloaded / mixed: the
Reel is re-rendered without it), a requested sonovid clip not attached, a
voiceover cut by the 60 s cap.

Time budget: with a Lambda context the worker stops starting new work when
less than TIME_SAFETY_MS is left, and caps every ffmpeg run so it ends
STEP_SAFETY_S before the deadline. Drafts it can't finish are failed with
REASON_TIMEOUT and the idea is settled (pending_approval / failed) BEFORE
the hard timeout, instead of being left `generating`. Leftover gen-* work
dirs from a run that was killed anyway are removed at handler start.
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
WARN_MUSIC_FAILED = "the music bed couldn't be used (download or mix failed); rendered voiceover only"

TIME_SAFETY_MS = 60_000   # don't start a new step with less than this left
STEP_SAFETY_S = 30        # every ffmpeg run must end this long before the deadline
FFMPEG_STEP_TIMEOUT_S = 600
REASON_TIMEOUT = "render timed out: the generate worker ran out of time; regenerate to try again"
WORKDIR_PREFIX = "gen-"


class RenderTimeout(Exception):
    """Not enough Lambda time left to (finish) rendering a format."""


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
    def __init__(self, ownerSub, idea, attempt, deps, workdir, remainingMs=None):
        self.remainingMs = remainingMs  # () -> ms left before the Lambda deadline, or None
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

    def outOfTime(self, safetyMs=TIME_SAFETY_MS):
        return self.remainingMs is not None and self.remainingMs() < safetyMs

    def checkTime(self):
        if self.outOfTime():
            raise RenderTimeout(REASON_TIMEOUT)

    def run(self, argv):
        """deps.run with the time budget: refuses to start without enough
        time left, and caps ffmpeg so it is killed before the deadline."""
        self.checkTime()
        timeout = FFMPEG_STEP_TIMEOUT_S
        if self.remainingMs is not None:
            timeout = max(1, min(timeout, int(self.remainingMs() / 1000) - STEP_SAFETY_S))
        try:
            return self.deps.run(argv, timeout=timeout)
        except render.RenderError:
            if self.outOfTime(STEP_SAFETY_S * 1000 + 5000):
                raise RenderTimeout(REASON_TIMEOUT)
            raise

    def path(self, name):
        self._n += 1
        return os.path.join(self.work, f"{self._n:03d}-{name}")

    def local(self, m):
        """Local copy of an idea media item (downloaded once)."""
        if m["mediaId"] not in self._local:
            self.checkTime()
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
            self.checkTime()
            p = self.path("vo.mp3")
            with open(p, "wb") as f:
                f.write(self.deps.tts.synthesize(line["text"]))
            voicePaths.append(p)
            durations.append(self.deps.probe(p))
        total, segDurations = render.planReel(durations, [s["durationSec"] for s in spec["shots"]])
        voice = sum(durations)
        if voice > total + 0.05:
            warnings.append(f"the voiceover runs {voice:.1f}s but a Reel is capped at "
                            f"{render.MAX_REEL_SECONDS:g}s: the last {voice - total:.1f}s were cut")
        for (start, end), line in zip(render.captionTimings(durations, total), spec["voiceover"]):
            text, size, y = render.layoutCaption(line["text"])
            captions.append((render.writeText(self.path("cap.txt"), text), start, end, size, y))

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
            self.run(render.segmentArgv(src, dur, out))
            segments.append(out)
        listFile = render.writeText(self.path("segments.txt"), render.concatList(segments))

        music = self._music(warnings)
        out = self.path("reel.mp4")
        try:
            self.run(render.reelArgv(listFile, voicePaths, captions, total, out, musicPath=music))
        except RenderTimeout:
            raise
        except Exception as e:
            if not music:
                raise
            # A bad music file must not cost the whole Reel: mix without it.
            logger.warning("reel mux with music bed failed (%s); retrying without", type(e).__name__)
            warnings.append(WARN_MUSIC_FAILED)
            self.run(render.reelArgv(listFile, voicePaths, captions, total, out, musicPath=None))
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
        self.checkTime()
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
        self.checkTime()
        try:
            self.deps.download(track["key"], p)
        except Exception as e:
            logger.warning("music bed download failed: %s", type(e).__name__)
            warnings.append(WARN_MUSIC_FAILED)
            return None
        return p

    def still(self, draftId, filename, card, w, h, index, headingSize=render.HEADING_FONT_SIZE):
        bg, m = self.background(card.get("mediaId"), index)
        layout = render.layoutStill(card.get("heading") or "", card.get("body") or "", w, h,
                                    headingSize=headingSize)
        blocks = [(render.writeText(self.path(f"{role[0]}.txt"), text), size, y)
                  for role, text, size, y in layout["blocks"]]
        out = self.path(filename)
        self.run(render.stillArgv(bg, w, h, blocks, out, boxTop=layout["top"]))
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
                            headingSize=render.STORY_FONT_SIZE)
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
    # Placeholders must not be #n<i> / :v<i>: boto3 names the condition
    # object's placeholders that way and merges them over ours, so `:v0`
    # (mediaKeys) was silently stored as "generating" (JIN-90).
    names = {f"#fd{i}": k for i, k in enumerate(fields)}
    values = {f":fd{i}": v for i, v in enumerate(fields.values())}
    storage.updateItem(
        ownerSub, storage.draftSk(draftId),
        UpdateExpression="SET " + ", ".join(f"#fd{i} = :fd{i}" for i in range(len(fields))) + " REMOVE failureReason",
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


def process(msg, deps=None, now=None, context=None):
    """Handle one queue message. Returns a short outcome string (for logs
    and tests). Raises only on infrastructure errors worth an SQS retry.
    `context` (the Lambda context) bounds the work by its remaining time."""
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
        remaining = getattr(context, "get_remaining_time_in_millis", None)
        return _render(ownerSub, idea, attempt, deps or Deps(), remainingMs=remaining)
    except Exception as e:
        # The attempt is claimed, so an SQS retry would be skipped anyway:
        # record the failure on the idea instead of leaving it `generating`.
        logger.exception("content generate idea %s attempt %s crashed", ideaId, attempt)
        ideas.markIdeaFailed(ownerSub, ideaId, attempt, f"internal error: {_userSafe(e)}")
        return "failed:error"


def _render(ownerSub, idea, attempt, deps, remainingMs=None):
    ideaId = idea["ideaId"]
    workdir = tempfile.mkdtemp(prefix=WORKDIR_PREFIX, dir=os.environ.get("CONTENT_WORK_DIR") or None)
    commonWarnings = []
    if scriptpack.wantsSonovid(idea["scriptPack"]) and not ideas.hasSonovidClip(idea):
        commonWarnings.append(WARN_SONOVID_MISSING)
    gen = Generator(ownerSub, idea, attempt, deps, workdir, remainingMs=remainingMs)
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
            if gen.outOfTime():
                # Settle this (and every later) draft now, while there is
                # still time to write it, rather than leave it `generating`.
                _failDraft(ownerSub, draftId, REASON_TIMEOUT, commonWarnings)
                failures.append(f"{fmt}: {REASON_TIMEOUT}")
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
        _notifyReadyDrafts(ownerSub, idea.get("accountId"), draftIds)
        return f"done:{ok}/{len(draftIds)}"
    ideas.markIdeaFailed(ownerSub, ideaId, attempt, "; ".join(failures)[:500] or "nothing to render",
                         warnings=commonWarnings, draftIds=draftIds)
    return "failed:all-drafts"


# --- auto-publish hand-off (JIN-13) -------------------------------------------------
#
# When the account's autoPublish is on, every draft that reached
# pending_approval is handed to the content API Lambda (async direct invoke,
# publishing.isGenerateEvent), which runs publishing.onDraftReady with ITS
# role: slot claims, the account token check and the social hand-off. This
# worker only gets lambda:InvokeFunction on that one function -- no social,
# SSM token or extra table access. The event carries ids only; the API
# Lambda re-reads the draft and the account. With autoPublish off nothing is
# sent and the drafts wait in the approval queue.

CONTENT_API_FUNCTION = os.environ.get("CONTENT_API_FUNCTION", "")
_lambda = None


def _lambdaClient():
    global _lambda
    if _lambda is None:
        import boto3
        _lambda = boto3.client("lambda")
    return _lambda


def _autoPublishOn(ownerSub, accountId):
    if not accountId:
        return False
    account = storage.getItem(ownerSub, storage.accountSk(accountId))
    return bool(account) and account.get("entityType") == storage.ENTITY_ACCOUNT and account.get("autoPublish") is True


def _notifyReadyDrafts(ownerSub, accountId, draftIds):
    """Never raises: a failed notification leaves the drafts in the queue
    for a manual approve, which is the safe default."""
    try:
        if not CONTENT_API_FUNCTION or not _autoPublishOn(ownerSub, accountId):
            return 0
        sent = 0
        for draftId in draftIds:
            draft = storage.getItem(ownerSub, storage.draftSk(draftId))
            if not draft or draft.get("status") != models.STATUS_PENDING_APPROVAL:
                continue
            _lambdaClient().invoke(
                FunctionName=CONTENT_API_FUNCTION,
                InvocationType="Event",
                Payload=json.dumps({
                    "source": "fus-content-generate", "action": "draftReady",
                    "ownerSub": ownerSub, "draftId": draftId,
                }).encode(),
            )
            sent += 1
        return sent
    except Exception as e:  # noqa: BLE001
        logger.warning("content draftReady notify failed (drafts stay in the queue): %s", type(e).__name__)
        return 0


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


def cleanStaleWorkdirs(root=None):
    """Remove gen-* work dirs left in /tmp by an invocation that was killed
    (timeout / OOM) before its `finally` ran. Lambda runs one invocation
    per container at a time, so at handler start every one is stale."""
    root = root or os.environ.get("CONTENT_WORK_DIR") or tempfile.gettempdir()
    removed = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(root, name)
        if name.startswith(WORKDIR_PREFIX) and os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    if removed:
        logger.info("removed %d stale work dir(s)", removed)
    return removed


def handler(event, context):
    """SQS event source (ReportBatchItemFailures). Never logs message
    bodies beyond ids. A body that isn't a JSON object can never succeed:
    it is logged and dropped (not retried into the DLQ)."""
    cleanStaleWorkdirs()
    failures = []
    for rec in (event or {}).get("Records", []):
        try:
            msg = json.loads(rec.get("body") or "{}")
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            logger.warning("content generate %s: body is not a JSON object; dropped", rec.get("messageId"))
            continue
        try:
            outcome = process(msg, context=context)
            logger.info("content generate %s idea=%s attempt=%s -> %s",
                        rec.get("messageId"), msg.get("ideaId"), msg.get("attempt"), outcome)
        except Exception:
            logger.exception("content generate message %s failed", rec.get("messageId"))
            failures.append({"itemIdentifier": rec.get("messageId")})
    return {"batchItemFailures": failures}
