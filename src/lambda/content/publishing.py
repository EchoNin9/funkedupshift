"""
Draft approval, scheduling and publish-result handling (JIN-13).

    pending_approval --approve--> approved --hand-off ok--> scheduled
                                      \\--hand-off failed + cancel confirmed--> pending_approval
                                      \\--hand-off outcome unknown--> stays approved
    pending_approval --reject--> rejected
    approved | scheduled --reject (cancel by socialPostId first)--> rejected
    approved | scheduled --social callback--> published | failed
    failed --social callback "published" (admin retry in the social UI)--> published

The `approved` write already carries socialPostId + the slot, so a draft
whose approve died mid hand-off can always be rejected (cancel by postId)
and can still receive its publish result.

Every draft write is an optimistic-locked put on the status AND the `rev`
read (storage.putItem expectedStatus/expectedRev), from a consistent read,
so two concurrent mutations of one draft can never both win and a stale
read can never overwrite a newer edit. Slots are reserved with SLOT# claim
items (storage.claimSlot) so two drafts never get the same slot.

Entry points
  approveDraft(draft, account, actor)   POST .../approve and the auto path
  rejectDraft(draft, note)              POST .../reject
  regenerateDraft(draft)                POST .../regenerate
  onDraftReady(draft)                   for JIN-12 generation: call after a
                                        draft enters pending_approval; it
                                        auto-approves only when the account
                                        has autoPublish=true
  cancelForAccountDelete(draft)         force-delete of an account
  handleSocialEvent(event)              social -> content result callback
"""
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

from content import media, models, secrets, slots, social_bridge, storage

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MAX_SLOT_CLAIM_ATTEMPTS = 20
MAX_ERROR_LEN = 1000
APPROVED_BY_USER = "user"
APPROVED_BY_AUTO = "auto"

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SUB_RE = re.compile(r"[0-9A-Za-z-]{1,64}")
_POST_ID_RE = re.compile(r"[0-9a-f]{32}")

# Draft states in which the slot claim is still meaningful.
SLOT_HOLDING_STATUSES = (models.STATUS_APPROVED, models.STATUS_SCHEDULED, models.STATUS_PUBLISHED)


class PublishError(Exception):
    """User-facing failure; routes turn it into {error|errors} + status."""

    def __init__(self, message, status=409, errors=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.errors = list(errors) if errors else None


def _nowUtc():
    """A function so tests can pin the clock."""
    return datetime.now(timezone.utc)


def _iso(dt):
    return slots.isoUtc(dt)


def contentRefFor(draft):
    return {"ownerSub": draft["ownerSub"], "accountId": draft["accountId"], "draftId": draft["draftId"]}


def _put(item, expectedStatus, base=None):
    """Optimistic-locked write. With `base` (the item as read), also
    conditional on base's rev, and writes rev+1. Returns False on a
    status/rev mismatch."""
    kwargs = {}
    if base is not None:
        cur, item["rev"] = storage.nextRev(base)
        kwargs["expectedRev"] = cur
    try:
        storage.putItem(item, expectedStatus=expectedStatus, **kwargs)
        return True
    except ClientError as e:
        if storage.isConditionFailed(e):
            return False
        raise


# --- publishing target -----------------------------------------------------------


def publishTargetFor(account):
    """Which credentials the social publisher should use:
      {"kind": "content", "igUserId"}      the account's own Content Studio
                                           token (/funkedupshift/content/{sub}/{id}/access-token)
      {"kind": "social", "socialAccountId"} an admin-imported account without
                                           its own token keeps using the social
                                           module's token (socialAccountRef)
    Raises PublishError when neither is available."""
    owner, accountId = account["ownerSub"], account["accountId"]
    has = secrets.hasAccessToken(owner, accountId)
    if has is None:
        raise PublishError("could not verify the account's access token right now; try again", 503)
    if has:
        igUserId = str(account.get("igUserId") or "")
        if not igUserId:
            raise PublishError("set the account's Instagram user id (igUserId) before publishing", 409)
        return {"kind": "content", "igUserId": igUserId}
    ref = str(account.get("socialAccountRef") or "")
    prefix = secrets.SOCIAL_INSTAGRAM_PREFIX + "/"
    if account.get("source") == models.SOURCE_SOCIAL_IMPORT and ref.startswith(prefix):
        socialId = ref[len(prefix):]
        if socialId and "/" not in socialId:
            return {"kind": "social", "socialAccountId": socialId}
    raise PublishError("the account has no access token; set one on the Accounts page first", 409)


# --- slots -------------------------------------------------------------------------

# Claims for slots more than this far in the past can't affect any slot we
# could still pick (weekly caps only look at the slot's own local week), so
# they are ignored -- and pruned -- instead of piling up forever.
STALE_CLAIM_DAYS = 8


def _takenSlots(ownerSub, accountId, now):
    """(at, format) for every slot claim on the account that can still
    matter; claims older than STALE_CLAIM_DAYS are deleted best-effort."""
    cutoff = now - timedelta(days=STALE_CLAIM_DAYS)
    out = []
    for c in storage.queryOwner(ownerSub, f"SLOT#{accountId}#"):
        at = c.get("at")
        if not at:
            continue
        try:
            stale = slots.toUtc(at) < cutoff
        except (TypeError, ValueError):
            stale = False
        if stale:
            try:
                storage.deleteItem(ownerSub, c["SK"])
            except Exception as e:  # noqa: BLE001 -- pruning is housekeeping only
                logger.warning("content: pruning slot claim failed: %s", type(e).__name__)
            continue
        out.append((at, c.get("format") or ""))
    return out


def _reserveSlot(draft, account, now):
    owner, accountId, fmt = draft["ownerSub"], draft["accountId"], draft["format"]
    schedule = account.get("schedule") or models.defaultSchedule()
    lane = slots.laneFor(fmt)
    taken = _takenSlots(owner, accountId, now)
    for _ in range(MAX_SLOT_CLAIM_ATTEMPTS):
        at = slots.nextSlot(schedule, fmt, now, taken)  # NoSlotError propagates
        atIso = _iso(at)
        if storage.claimSlot(owner, accountId, lane, atIso, draft["draftId"], fmt):
            return at, lane, schedule.get("timezone") or slots.DEFAULT_TIMEZONE
        taken.append((at, fmt))  # lost a race for it; try the next one
    raise PublishError("could not reserve a posting slot; try again", 409)


def _releaseDraftSlot(draft):
    """Release the draft's slot claim -- only if the draft still holds it."""
    try:
        storage.releaseSlot(draft["ownerSub"], draft["accountId"], draft.get("slotLane"),
                            draft.get("scheduledAt"), draftId=draft.get("draftId"))
    except Exception as e:  # noqa: BLE001 -- a stale claim only blocks one slot
        logger.warning("content: slot release failed for draft %s: %s", draft.get("draftId"), type(e).__name__)


# --- approve -------------------------------------------------------------------------

# Fields an approval adds to a draft; dropped again when it goes back to the queue.
_SCHEDULE_FIELDS = ("socialPostId", "scheduledAt", "scheduledAtLocal", "scheduleTimezone", "slotLane",
                    "scheduleName", "publishTarget", "approvedAt", "approvedBy")


def _cancelByPostId(draft):
    """Cancel the draft's social post by socialPostId. True when social
    confirmed it is cancelled or never existed (social then leaves a
    tombstone, so a create still in flight can't write it afterwards);
    False when the outcome is unknown or it is too late."""
    postId = draft.get("socialPostId")
    if not postId:
        return True
    try:
        resp = social_bridge.cancelContentPost(postId, contentRefFor(draft))
    except Exception as e:  # noqa: BLE001 -- best effort cleanup
        logger.error("content: cleanup cancel of social post %s failed: %s", postId, type(e).__name__)
        return False
    if resp.get("ok"):
        return True
    logger.error("content: cleanup cancel of social post %s refused: %s", postId,
                 resp.get("state") or str(resp.get("error") or "")[:200])
    return False


def _revertToQueue(claimed, message):
    back = dict(claimed, status=models.STATUS_PENDING_APPROVAL, error=message[:MAX_ERROR_LEN],
                updatedAt=_iso(_nowUtc()))
    for key in _SCHEDULE_FIELDS:
        back.pop(key, None)
    try:
        if not _put(back, models.STATUS_APPROVED, base=claimed):
            logger.warning("content: draft %s changed before revert", claimed.get("draftId"))
    except Exception as e:  # noqa: BLE001
        logger.error("content: revert of draft %s failed: %s", claimed.get("draftId"), type(e).__name__)


def _abandonApproval(claimed, message):
    """Undo an approval whose hand-off failed. Only when social confirms the
    post is cancelled/absent is the slot released and the draft put back in
    the queue; otherwise the draft STAYS `approved` with its socialPostId, so
    a publish result can still land on it and the owner can reject it (which
    cancels by postId again). Returns True if it went back to the queue."""
    if not _cancelByPostId(claimed):
        return False
    _releaseDraftSlot(claimed)
    _revertToQueue(claimed, message)
    return True


_HELD_MESSAGE = ("the post may still be scheduled, so the draft is kept as approved; "
                 "reject it to cancel, or wait for it to publish")


def approveDraft(draft, account, actor=APPROVED_BY_USER):
    """pending_approval -> approved -> scheduled. Returns the stored draft.
    Raises PublishError (draft left / put back in pending_approval, or held
    in `approved` when the hand-off outcome is unknown).

    `draft` must come from a consistent read: the approved write is
    conditioned on its status AND rev, so a stale copy (e.g. read just
    before a caption edit landed) fails with 409 instead of publishing the
    old caption."""
    status = draft.get("status")
    if status != models.STATUS_PENDING_APPROVAL:
        raise PublishError(f"only a draft awaiting approval can be approved (status: {status})", 409)
    # validateDraftForPublish refuses mediaKeys that aren't a non-empty list
    # of strings (e.g. the "generating" string JIN-90 stored): such a draft
    # is a 400 here and never reaches social.
    errors = models.validateDraftForPublish(draft)
    owner = draft["ownerSub"]
    keys = draft.get("mediaKeys")
    for key in keys if isinstance(keys, list) else []:
        if isinstance(key, str) and not media.isOwnedKey(owner, key):
            errors.append("draft media must be stored under the owner's content/ prefix.")
            break
    if errors:
        raise PublishError("this draft can't be published as is", 400, errors)
    target = publishTargetFor(account)

    now = _nowUtc()
    try:
        at, lane, tzName = _reserveSlot(draft, account, now)
    except slots.NoSlotError as e:
        raise PublishError(str(e), 409) from e

    # Everything needed to find (and cancel) the social post is persisted
    # BEFORE social is called: if this invocation dies mid hand-off, the
    # draft sits in `approved` with its socialPostId and slot, and can still
    # be rejected (cancel by postId) or receive the publish result.
    atIso = _iso(at)
    postId = uuid.uuid4().hex
    claimed = dict(
        draft,
        status=models.STATUS_APPROVED,
        socialPostId=postId,
        scheduledAt=atIso,
        scheduledAtLocal=slots.isoLocal(at, tzName),
        scheduleTimezone=tzName,
        slotLane=lane,
        publishTarget=target["kind"],
        approvedAt=_iso(now),
        approvedBy=actor,
        updatedAt=_iso(now),
    )
    claimed.pop("error", None)
    try:
        ok = _put(claimed, models.STATUS_PENDING_APPROVAL, base=draft)
    except Exception:
        _releaseDraftSlot(claimed)
        raise
    if not ok:
        _releaseDraftSlot(claimed)
        raise PublishError("the draft changed meanwhile; reload and try again", 409)

    contentRef = contentRefFor(draft)
    fmt = draft["format"]
    payload = {
        "postId": postId,
        "scheduledAt": atIso,
        "createdBy": f"content:{owner}",
        "contentRef": contentRef,
        "target": target,
        "format": fmt,
        # Instagram's API takes no caption for Stories.
        "caption": "" if fmt == models.FORMAT_STORIES else models.composeCaption(
            draft.get("caption"), models.normalizeHashtags(draft.get("hashtags"))),
        "mediaKeys": list(draft["mediaKeys"]),
        # JIN-12 names the draft field after the Graph API parameter.
        "isAiGenerated": bool(draft.get("is_ai_generated")),
    }
    try:
        resp = social_bridge.createContentPost(payload)
    except social_bridge.BridgeError as e:
        # The invoke may have timed out AFTER social stored the post: cancel
        # by postId so nothing can publish behind our back.
        if _abandonApproval(claimed, str(e)):
            raise PublishError(str(e), 502) from e
        raise PublishError(f"{e}; {_HELD_MESSAGE}", 502) from e

    scheduled = dict(
        claimed,
        status=models.STATUS_SCHEDULED,
        scheduleName=str(resp.get("scheduleName") or ""),
        updatedAt=_iso(_nowUtc()),
    )
    try:
        ok = _put(scheduled, models.STATUS_APPROVED, base=claimed)
    except Exception:
        ok = False
    if not ok:
        # Rejected meanwhile (that already cancelled by postId) or the write
        # failed: make sure nothing stays scheduled behind the draft's back.
        if _abandonApproval(claimed, "could not record the schedule"):
            raise PublishError("could not record the schedule; nothing was scheduled, try again", 409)
        raise PublishError(f"could not record the schedule; {_HELD_MESSAGE}", 500)
    return scheduled


def onDraftReady(draft):
    """Hook for generation (JIN-12): call once a draft is in pending_approval.
    Auto-approves (same slot + hand-off code as a manual approve) only when
    the account's autoPublish is exactly True; otherwise the draft waits in
    the queue and nothing publishes without an explicit approve.
    Never raises; returns {"autoApproved": bool, "draft"?, "error"?}."""
    try:
        if draft.get("status") != models.STATUS_PENDING_APPROVAL:
            return {"autoApproved": False, "reason": "draft is not pending approval"}
        account = storage.getItem(draft.get("ownerSub"), storage.accountSk(draft.get("accountId")), consistent=True)
        if not account or account.get("entityType") != storage.ENTITY_ACCOUNT or account.get("autoPublish") is not True:
            return {"autoApproved": False, "reason": "autoPublish is off"}
        return {"autoApproved": True, "draft": approveDraft(draft, account, actor=APPROVED_BY_AUTO)}
    except PublishError as e:
        logger.warning("content: auto-approve of draft %s failed: %s", draft.get("draftId"), e.message)
        return {"autoApproved": False, "error": e.message}
    except Exception as e:  # noqa: BLE001
        logger.exception("content: auto-approve of draft %s crashed", draft.get("draftId"))
        return {"autoApproved": False, "error": type(e).__name__}


# --- reject / regenerate -------------------------------------------------------------


def _cancelSocial(draft):
    """Cancel the draft's social post + schedule. Tolerates an already-gone
    post/schedule; raises PublishError when it is too late or unreachable."""
    postId = draft.get("socialPostId")
    if not postId:
        return
    try:
        resp = social_bridge.cancelContentPost(postId, contentRefFor(draft))
    except social_bridge.BridgeError as e:
        raise PublishError(f"could not cancel the scheduled post: {e}", 502) from e
    if resp.get("ok"):
        return
    state = resp.get("state")
    if state in ("published", "publishing"):
        raise PublishError(f"too late to cancel: the post is already {state}", 409)
    raise PublishError(f"could not cancel the scheduled post: {resp.get('error') or 'unknown error'}", 502)


# Statuses whose draft has (or may have) a social post that must be cancelled first.
_CANCEL_FIRST = (models.STATUS_APPROVED, models.STATUS_SCHEDULED)


def rejectDraft(draft, note):
    """pending_approval -> rejected; approved | scheduled -> (cancel the
    social post by socialPostId) -> rejected. `approved` is accepted so a
    draft stranded mid hand-off always has a way out."""
    status = draft.get("status")
    if status not in (models.STATUS_PENDING_APPROVAL,) + _CANCEL_FIRST:
        raise PublishError(
            f"only a draft awaiting approval, approved or scheduled can be rejected (status: {status})", 409)
    if status in _CANCEL_FIRST:
        _cancelSocial(draft)  # BEFORE marking rejected

    def rejectedFrom(base):
        now = _iso(_nowUtc())
        return dict(base, status=models.STATUS_REJECTED, rejectNote=note, rejectedAt=now, updatedAt=now)

    rejected = rejectedFrom(draft)
    if _put(rejected, status, base=draft):
        if status in _CANCEL_FIRST:
            _releaseDraftSlot(draft)
        return rejected
    if status in _CANCEL_FIRST:
        # The post is already cancelled; an approve that was still in flight
        # may have moved approved -> scheduled meanwhile. Same post -> the
        # draft must still end up rejected.
        fresh = storage.getItem(draft["ownerSub"], storage.draftSk(draft["draftId"]), consistent=True) or {}
        if fresh.get("status") in _CANCEL_FIRST and fresh.get("socialPostId") == draft.get("socialPostId"):
            rejected = rejectedFrom(fresh)
            if _put(rejected, fresh["status"], base=fresh):
                _releaseDraftSlot(fresh)
                return rejected
        raise PublishError("the draft changed meanwhile (it may have just published); reload", 409)
    raise PublishError("the draft changed meanwhile; reload and try again", 409)


REGENERATE_FROM = (models.STATUS_PENDING_APPROVAL, models.STATUS_REJECTED, models.STATUS_FAILED)


def regenerateDraft(draft):
    """Reject (if still pending) the draft and re-queue its Idea to `idea`
    for generation (JIN-12 picks it up). Returns (draft, idea).

    The idea is re-queued FIRST (conditional on the status read): if that
    fails nothing has changed. If the draft write then fails, the idea is
    put back, so a 409 never leaves a half-done regenerate behind."""
    status = draft.get("status")
    if status in _CANCEL_FIRST:
        raise PublishError(f"reject the {status} draft before regenerating it", 409)
    if status not in REGENERATE_FROM:
        raise PublishError(f"a draft in status {status} can't be regenerated", 409)
    ideaId = str(draft.get("ideaId") or "")
    idea = storage.getItem(draft["ownerSub"], storage.ideaSk(ideaId), consistent=True) \
        if _UUID_RE.fullmatch(ideaId) else None
    if not idea or idea.get("entityType") != storage.ENTITY_IDEA:
        raise PublishError("this draft has no idea to regenerate from", 409)
    if not models.canRequeueIdea(idea.get("status")):
        raise PublishError("the idea is already being generated", 409)

    ideaStatus = idea.get("status")
    now = _iso(_nowUtc())

    # Back to `idea` AWAITING A SCRIPT: JIN-12's scriptwriter only picks up
    # ideas in `idea` with no scriptPack, and submitting the new pack queues
    # generation. The old pack is kept as previousScriptPack for reference.
    newIdea = dict(
        idea, status=models.STATUS_IDEA, requeuedAt=now, requeuedFromDraftId=draft["draftId"],
        regenerateCount=int(idea.get("regenerateCount") or 0) + 1, updatedAt=now,
    )
    if idea.get("scriptPack"):
        newIdea["previousScriptPack"] = idea["scriptPack"]
    for key in ("scriptPack", "scriptPackSubmittedAt", "scriptPackSubmittedBy", "awaitingSonovid",
                "error", "failureReason"):
        newIdea.pop(key, None)
    try:
        # Conditional on the status we read, so a generation that started
        # meanwhile is never overwritten.
        storage.putItem(newIdea, expectedStatus=ideaStatus)
    except ClientError as e:
        if not storage.isConditionFailed(e):
            raise
        raise PublishError(
            "the idea changed meanwhile (e.g. it started generating) and was not re-queued; "
            "reload and check the Ideas page", 409,
        )

    newDraft = dict(draft, regenerateRequestedAt=now, updatedAt=now)
    if status == models.STATUS_PENDING_APPROVAL:
        newDraft.update(status=models.STATUS_REJECTED, rejectNote="regenerate requested", rejectedAt=now)
    try:
        ok = _put(newDraft, status, base=draft)
    except Exception:
        _restoreIdea(idea, newIdea)
        raise
    if not ok:
        _restoreIdea(idea, newIdea)
        raise PublishError("the draft changed meanwhile; reload and try again", 409)
    return newDraft, newIdea


def _restoreIdea(original, requeued):
    """Undo regenerateDraft's idea re-queue -- only while the idea is still
    exactly as we left it (nothing picked it up meanwhile)."""
    try:
        storage.putItem(original, expectedStatus=models.STATUS_IDEA)
    except Exception as e:  # noqa: BLE001
        logger.error("content: could not restore idea %s after a failed regenerate: %s",
                     original.get("ideaId"), type(e).__name__)


def cancelForAccountDelete(draft):
    """Account force-delete: an approved/scheduled draft's social post must
    not outlive its account. Raises PublishError if it can't be cancelled."""
    if draft.get("status") in _CANCEL_FIRST and draft.get("socialPostId"):
        _cancelSocial(draft)


# --- social -> content result callback ----------------------------------------------


GENERATE_EVENT_SOURCE = "fus-content-generate"


def isGenerateEvent(event):
    """A direct IAM invoke from the generate worker (content/generate.py)
    saying a draft just reached pending_approval on an autoPublish account.
    Same trust model as isSocialEvent: no requestContext means it did not
    come through API Gateway (infra/content_generate.tf grants the generate
    role lambda:InvokeFunction on this function)."""
    return (
        isinstance(event, dict)
        and not event.get("requestContext")
        and event.get("source") == GENERATE_EVENT_SOURCE
        and event.get("action") == "draftReady"
    )


def handleGenerateEvent(event):
    """{"source":"fus-content-generate","action":"draftReady","ownerSub","draftId"}
    -> onDraftReady(stored draft). The event carries ids only: the draft and
    account are re-read here, so a replayed or forged event can do no more
    than the owner's own autoPublish setting already allows. Never raises."""
    owner = str(event.get("ownerSub") or "")
    draftId = str(event.get("draftId") or "")
    if not (_SUB_RE.fullmatch(owner) and _UUID_RE.fullmatch(draftId)):
        logger.warning("content: malformed draftReady event ignored")
        return {"ok": False, "error": "malformed event"}
    draft = storage.getItem(owner, storage.draftSk(draftId), consistent=True)
    if not draft or draft.get("entityType") != storage.ENTITY_DRAFT:
        return {"ok": False, "error": "draft not found"}
    out = onDraftReady(draft)
    if "draft" in out:
        out = dict(out, draft={"draftId": draftId, "status": out["draft"].get("status")})
    return {"ok": True, **out}


def isSocialEvent(event):
    """A direct IAM invoke from the social publisher. API Gateway events
    ALWAYS carry requestContext (http + authorizer), so an event without one
    can only come from a principal allowed lambda:InvokeFunction on this
    function -- the social role (infra/social.tf)."""
    return (
        isinstance(event, dict)
        and not event.get("requestContext")
        and event.get("source") == "fus-social"
        and event.get("action") == "contentPublishResult"
    )


# Draft statuses a publish result may move on from: `scheduled` normally;
# `approved` when the approve invocation died after social stored the post;
# `failed` -> published only (an admin retried the post in the social UI).
_RESULT_FROM = {
    models.STATUS_PUBLISHED: (models.STATUS_SCHEDULED, models.STATUS_APPROVED, models.STATUS_FAILED),
    models.STATUS_FAILED: (models.STATUS_SCHEDULED, models.STATUS_APPROVED),
}


def handleSocialEvent(event):
    """{"source":"fus-social","action":"contentPublishResult","postId",
    "contentRef":{ownerSub,accountId,draftId},"status":"published"|"failed",
    "permalink","igMediaId","publishedAt","error"} -> the draft whose
    socialPostId matches becomes published / failed (see _RESULT_FROM).
    A failed draft releases its slot claim (it no longer uses the slot or
    the weekly cap). Idempotent; anything else is ignored (never raises)."""
    ref = event.get("contentRef") or {}
    owner = str(ref.get("ownerSub") or "")
    draftId = str(ref.get("draftId") or "")
    postId = str(event.get("postId") or "")
    status = event.get("status")
    if not (_SUB_RE.fullmatch(owner) and _UUID_RE.fullmatch(draftId) and _POST_ID_RE.fullmatch(postId)):
        logger.warning("content: malformed social result ignored")
        return {"ok": False, "error": "malformed event"}
    if status not in _RESULT_FROM:
        return {"ok": False, "error": "unknown status"}

    draft = storage.getItem(owner, storage.draftSk(draftId), consistent=True)
    if not draft or draft.get("entityType") != storage.ENTITY_DRAFT or draft.get("socialPostId") != postId:
        logger.warning("content: social result for unknown draft/post ignored (post %s)", postId)
        return {"ok": False, "error": "unknown draft"}
    current = draft.get("status")
    if current == status:
        return {"ok": True, "duplicate": True}
    if current not in _RESULT_FROM[status]:
        logger.info("content: social result %s for draft %s in status %s ignored", status, draftId, current)
        return {"ok": False, "ignored": True, "status": current}

    now = _iso(_nowUtc())
    new = dict(draft, status=status, updatedAt=now)
    if status == models.STATUS_PUBLISHED:
        new.update(
            permalink=str(event.get("permalink") or ""),
            igMediaId=str(event.get("igMediaId") or ""),
            publishedAt=str(event.get("publishedAt") or now),
        )
        new.pop("error", None)
    else:
        new.update(error=str(event.get("error") or "publish failed")[:MAX_ERROR_LEN], failedAt=now)
    if not _put(new, current, base=draft):
        return {"ok": False, "ignored": True}
    if status == models.STATUS_FAILED:
        _releaseDraftSlot(draft)
    elif current == models.STATUS_FAILED:
        _reclaimSlot(new)
    return {"ok": True, "status": status}


def _reclaimSlot(draft):
    """A failed draft that published after all counts towards its weekly
    cap again. Best effort: if the slot was re-used meanwhile, both stand."""
    if not (draft.get("slotLane") and draft.get("scheduledAt")):
        return
    try:
        storage.claimSlot(draft["ownerSub"], draft["accountId"], draft.get("slotLane"),
                          draft.get("scheduledAt"), draft["draftId"], draft.get("format") or "")
    except Exception as e:  # noqa: BLE001
        logger.warning("content: re-claiming slot for draft %s failed: %s", draft.get("draftId"), type(e).__name__)
