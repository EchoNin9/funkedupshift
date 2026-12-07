"""
Google Drive poller for Content Studio (JIN-12). Lambda entrypoint
`content.drive_poller.handler`, run every 15 minutes by EventBridge
(infra/content_generate.tf).

For every IGAccount with a driveFolderId (byEntity GSI, no Scan) it lists
the folder through a read-only service account and copies NEW image/video
files into the content bucket as media on that account's "Drive inbox"
idea: the newest idea with origin=drive that is still `idea` with no script
pack and room for more media; otherwise a new one is created ("Google Drive
upload YYYY-MM-DD"). A script-writing routine then picks the inbox idea up
like any other.

Idempotent on the Drive file id: a marker item
PK=OWNER#{sub} SK=DRIVEFILE#{accountId}#{fileId} is written with
attribute_not_exists BEFORE copying, and removed again if the copy fails so
the next run retries. A run that dies mid-copy (Lambda timeout) can't
remove it: a `copying` marker older than STALE_COPYING is taken over (with
a conditional write) and the file copied again. The media id is derived
from (account, file id), so a repeated attach is a no-op.

A file that keeps not finishing (e.g. a big video on a slow stream) is
taken over at most MAX_STALE_RETRIES times; after that its marker is set
to `failed` (with a reason) and it is never retried. A copy also stops
itself when the Lambda is about to time out (STREAM_MIN_REMAINING_MS),
so the S3 multipart upload is aborted cleanly and the run ends normally;
its marker is left `copying` and counts toward that cap.

Files named "ai-*", "ai_*" or containing "gemini" are recorded as
AI-generated (the owner's Gemini Pro exports); everything else as not.

While the service-account parameter is missing the poller logs
"Google Drive: not configured" and exits 0.
"""
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from content import drive, ideas, media, models, storage

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MAX_FILES_PER_ACCOUNT_RUN = 10
MIN_REMAINING_MS = 60_000
# Stop a copy that is still streaming with this little Lambda time left.
STREAM_MIN_REMAINING_MS = 20_000
# A `copying` marker older than this belongs to a run that died mid-copy
# (the poller's Lambda timeout is 5 min); the file is retried.
STALE_COPYING = timedelta(minutes=20)
# Stale takeovers before a file is given up on (marker -> `failed`).
MAX_STALE_RETRIES = 2
MEDIA_NAMESPACE = uuid.UUID("0b8f3f0e-6d1a-4c1b-9d9e-2f4f5c1d7a33")
_AI_NAME_RE = re.compile(r"^(ai[-_])|gemini", re.IGNORECASE)


class OutOfTime(Exception):
    """The Lambda is about to time out mid-copy."""


class _Limited:
    """File-like wrapper that refuses to read past `limit` bytes, or to
    keep reading once the Lambda (`context`) is nearly out of time."""

    def __init__(self, raw, limit, context=None):
        self.raw = raw
        self.limit = limit
        self.context = context
        self.read_bytes = 0

    def read(self, n=-1):
        if self.context is not None and self.context.get_remaining_time_in_millis() < STREAM_MIN_REMAINING_MS:
            raise OutOfTime("Lambda is about to time out mid-copy")
        chunk = self.raw.read(n if n and n > 0 else 1024 * 1024)
        self.read_bytes += len(chunk or b"")
        if self.read_bytes > self.limit:
            raise ValueError("Drive file exceeds the upload size limit")
        return chunk


def mediaIdFor(accountId, fileId):
    return str(uuid.uuid5(MEDIA_NAMESPACE, f"{accountId}:{fileId}"))


def isAiName(name):
    return bool(_AI_NAME_RE.search(name or ""))


def _inboxIdea(owner, accountId):
    candidates = [
        i for i in storage.queryOwner(owner, "IDEA#", accountId=accountId)
        if i.get("origin") == ideas.ORIGIN_DRIVE and i.get("status") == models.STATUS_IDEA
        and not i.get("scriptPack") and len(i.get("media") or []) < media.MAX_MEDIA_PER_IDEA
    ]
    if candidates:
        return max(candidates, key=lambda i: i.get("createdAt", ""))
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    item = ideas.newIdeaItem(owner, accountId, f"Google Drive upload {day}",
                             notes="Created automatically from the account's Google Drive folder.",
                             origin=ideas.ORIGIN_DRIVE)
    storage.putItem(item, mustNotExist=True)
    return item


def _copyOne(client, owner, accountId, f, idea, context=None):
    kind = media.kindOf(f["mimeType"])
    mediaId = mediaIdFor(accountId, f["id"])
    key = media.ideaMediaKey(owner, idea["ideaId"], mediaId)
    stream = client.open(f["id"])
    try:
        limited = _Limited(stream, media.MAX_BYTES[kind], context)
        media.uploadStream(limited, key, f["mimeType"], metadata={"source": "drive"})
        size = limited.read_bytes
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
    descriptor = {
        "mediaId": mediaId, "key": key, "kind": kind, "contentType": f["mimeType"], "size": size,
        "source": media.SOURCE_DRIVE, "isAiGenerated": isAiName(f["name"]), "description": "",
        "filename": media.cleanFilename(f["name"]), "driveFileId": f["id"],
    }
    try:
        ideas.attachMedia(owner, idea["ideaId"], descriptor)
    except ideas.IdeaError:
        # The inbox idea moved on (script submitted / full): start a new one.
        idea = _inboxIdea(owner, accountId)
        newKey = media.ideaMediaKey(owner, idea["ideaId"], mediaId)
        if newKey != key:
            media.uploadStream(_Limited(client.open(f["id"]), media.MAX_BYTES[kind], context), newKey, f["mimeType"],
                               metadata={"source": "drive"})
            media.deleteObject(key)
            descriptor["key"] = newKey
        ideas.attachMedia(owner, idea["ideaId"], descriptor)
    return idea, mediaId


def _isStaleCopying(existing, now):
    if existing.get("status") != "copying":
        return False
    try:
        started = datetime.strptime(existing.get("createdAt") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return now - started >= STALE_COPYING


def _claimFile(owner, accountId, fileId, marker, now=None):
    """Write the `copying` marker. True if this run may copy the file:
    no marker yet, or a `copying` marker left behind by a run that died
    mid-copy (older than STALE_COPYING), taken over with a conditional
    write so two runs can't both take it. A stale marker that has already
    been taken over MAX_STALE_RETRIES times is set to `failed` instead
    (never retried)."""
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    existing = storage.getItem(owner, marker)
    try:
        if not existing:
            storage.putItem({
                "PK": storage.ownerPk(owner), "SK": marker, "ownerSub": owner, "accountId": accountId,
                "driveFileId": fileId, "status": "copying", "createdAt": stamp,
            }, mustNotExist=True)
            return True
        if not _isStaleCopying(existing, now):
            return False  # copied, failed, or another run is copying it right now
        sameMarker = Attr("status").eq("copying") & Attr("createdAt").eq(existing.get("createdAt"))
        retries = int(existing.get("retries") or 0)
        if retries >= MAX_STALE_RETRIES:
            reason = f"copy did not finish after {retries + 1} attempts (too large or too slow for the poller)"
            storage.updateItem(
                owner, marker,
                UpdateExpression="SET #s = :failed, failedReason = :reason, failedAt = :now",
                ConditionExpression=sameMarker,
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":failed": "failed", ":reason": reason, ":now": stamp},
            )
            logger.warning("drive file %s for account %s: giving up, %s", fileId, accountId, reason)
            return False
        storage.updateItem(
            owner, marker,
            UpdateExpression="SET createdAt = :now, retries = if_not_exists(retries, :zero) + :one",
            ConditionExpression=sameMarker,
            ExpressionAttributeValues={":now": stamp, ":zero": 0, ":one": 1},
        )
        logger.info("drive file %s: retrying a stale copy for account %s", fileId, accountId)
        return True
    except ClientError as e:
        if storage.isConditionFailed(e):
            return False  # another run got it
        raise


def pollAccount(client, account, context=None):
    """Copy up to MAX_FILES_PER_ACCOUNT_RUN new files. Returns the count."""
    owner, accountId, folderId = account["ownerSub"], account["accountId"], account.get("driveFolderId")
    if not folderId:
        return 0
    files = [f for f in client.listFiles(folderId)
             if media.kindOf(f.get("mimeType")) in ("image", "video") and f.get("id")
             and 0 <= int(f.get("size") or 0) <= media.MAX_BYTES[media.kindOf(f["mimeType"])]]
    copied = 0
    idea = None
    for f in files:
        if copied >= MAX_FILES_PER_ACCOUNT_RUN:
            break
        if context is not None and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
            break
        marker = storage.driveFileSk(accountId, f["id"])
        if not _claimFile(owner, accountId, f["id"], marker):
            continue
        try:
            if idea is None:
                idea = _inboxIdea(owner, accountId)
            idea, mediaId = _copyOne(client, owner, accountId, f, idea, context)
            storage.putItem({
                "PK": storage.ownerPk(owner), "SK": marker, "ownerSub": owner, "accountId": accountId,
                "driveFileId": f["id"], "status": "copied", "ideaId": idea["ideaId"], "mediaId": mediaId,
                "createdAt": ideas._now(),
            })
            copied += 1
        except OutOfTime:
            # Leave the `copying` marker: it goes stale and the takeover
            # counts toward MAX_STALE_RETRIES, so a file that can never
            # finish is eventually marked failed instead of looping.
            logger.warning("drive copy for account %s file %s stopped: Lambda nearly out of time", accountId, f["id"])
            break
        except Exception as e:
            logger.warning("drive copy failed for account %s file %s: %s", accountId, f["id"], type(e).__name__)
            storage.deleteItem(owner, marker)
    return copied


def handler(event, context):
    try:
        client = drive.loadClient()
    except drive.DriveNotConfigured as e:
        logger.warning("Google Drive: misconfigured (%s); skipping", e)
        return {"status": "misconfigured"}
    if client is None:
        logger.info("Google Drive: not configured (no %s); nothing to do", drive.integrations.DRIVE_SERVICE_ACCOUNT_PARAM)
        return {"status": "not_configured"}
    total, errors = 0, 0
    for account in storage.queryEntityWithAttr(storage.ENTITY_ACCOUNT, "driveFolderId"):
        try:
            total += pollAccount(client, account, context)
        except Exception as e:
            errors += 1
            logger.warning("drive poll failed for account %s: %s", account.get("accountId"), type(e).__name__)
    logger.info("drive poll: copied %d file(s), %d account error(s)", total, errors)
    return {"status": "ok", "copied": total, "accountErrors": errors}
