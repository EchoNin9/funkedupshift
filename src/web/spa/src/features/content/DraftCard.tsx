import React, { useEffect, useId, useState } from "react";
import {
  CAPTION_MAX_CHARS,
  Draft,
  HASHTAGS_MAX,
  approveDraft,
  regenerateDraft,
  rejectDraft,
  updateDraft,
} from "./api";
import DraftPreview from "./DraftPreview";
import RejectDialog from "./RejectDialog";
import {
  chipCls,
  dangerBtn,
  errorBox,
  errorText,
  formatInTimezone,
  inputCls,
  labelCls,
  primaryBtn,
  secondaryBtn,
} from "./ui";

/** Comma/space separated, leading '#' stripped, empties dropped. */
export function parseHashtags(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((t) => t.replace(/^#+/, ""))
    .filter(Boolean);
}

/** Mirrors the server's caption composition (trimmed caption, blank line, "#tag #tag") for the live counter. */
function composedLength(caption: string, tags: string[]): number {
  const c = caption.trim();
  if (!tags.length) return c.length;
  const tagLine = tags.map((t) => `#${t}`).join(" ");
  return c.length + (c ? 2 : 0) + tagLine.length;
}

/** Instagram's 30-hashtag limit counts every #tag in the posted text, inline ones in the caption included (server does the same). */
function hashtagCount(caption: string, tags: string[]): number {
  const unique = new Set(tags.map((t) => t.toLowerCase()));
  return unique.size + (caption.match(/#[^\s#@]+/g)?.length ?? 0);
}

/** Stored tags may carry their '#' (generation stores "#tag"); show each with exactly one. */
function tagsToText(tags: string[] | undefined): string {
  return (tags ?? []).map((t) => `#${t.replace(/^#+/, "")}`).join(" ");
}

type Busy = null | "save" | "approve" | "reject" | "regenerate";

interface DraftCardProps {
  draft: Draft;
  accountLabel: string;
  /** False when the draft belongs to someone else (admin view): the API 404s their mutations. */
  canAct: boolean;
  onChanged: (notice: string) => void;
}

const DraftCard: React.FC<DraftCardProps> = ({ draft, accountLabel, canAct, onChanged }) => {
  const uid = useId();
  const serverCaption = draft.caption ?? "";
  const serverTagsText = tagsToText(draft.hashtags);

  const [caption, setCaption] = useState(serverCaption);
  const [tagsText, setTagsText] = useState(serverTagsText);
  const [busy, setBusy] = useState<Busy>(null);
  const [error, setError] = useState<string | null>(null);
  const [rejecting, setRejecting] = useState(false);
  const [rejectError, setRejectError] = useState<string | null>(null);
  const [confirmRegen, setConfirmRegen] = useState(false);

  // Only reset local edits when the server copy actually changed (not on every list refresh).
  useEffect(() => {
    setCaption(serverCaption);
    setTagsText(serverTagsText);
  }, [serverCaption, serverTagsText]);

  const tags = parseHashtags(tagsText);
  const length = composedLength(caption, tags);
  const dirty = caption !== serverCaption || tags.join(" ") !== parseHashtags(serverTagsText).join(" ");
  const tagCount = hashtagCount(caption, tags);
  const overLimit = length > CAPTION_MAX_CHARS || tagCount > HASHTAGS_MAX;
  const disabled = !canAct || busy !== null;

  const run = async (kind: Exclude<Busy, null>, fn: () => Promise<string>) => {
    setBusy(kind);
    setError(null);
    try {
      onChanged(await fn());
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  const save = () =>
    run("save", async () => {
      await updateDraft(draft.draftId, { caption, hashtags: tags });
      return `Saved caption for ${accountLabel}.`;
    });

  const approve = () =>
    run("approve", async () => {
      // Approving publishes what's on the server, so persist unsaved edits first.
      if (dirty) await updateDraft(draft.draftId, { caption, hashtags: tags });
      const d = await approveDraft(draft.draftId);
      return `Approved. Scheduled for ${formatInTimezone(d.scheduledAt, d.scheduleTimezone)}.`;
    });

  const regenerate = () =>
    run("regenerate", async () => {
      setConfirmRegen(false);
      await regenerateDraft(draft.draftId);
      return "Draft rejected and its idea re-queued for generation.";
    });

  const reject = async (note: string) => {
    setBusy("reject");
    setRejectError(null);
    try {
      await rejectDraft(draft.draftId, note);
      setRejecting(false);
      onChanged("Draft rejected.");
    } catch (e) {
      setRejectError(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <li className="rounded-lg border border-border-hover bg-surface-2 p-4">
      <div className="grid gap-4 md:grid-cols-[minmax(0,18rem)_1fr]">
        <DraftPreview draft={draft} />

        <div className="min-w-0 space-y-3">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="text-sm font-semibold text-text-primary">{accountLabel}</span>
            {draft.format && <span className={`${chipCls} text-text-secondary`}>{draft.format}</span>}
            {draft.is_ai_generated && <span className={`${chipCls} text-accent-500`}>AI-generated</span>}
            {!canAct && <span className={`${chipCls} text-text-tertiary`}>Read-only (another user's draft)</span>}
            <span className="text-text-tertiary">Created {formatInTimezone(draft.createdAt, draft.scheduleTimezone)}</span>
          </div>

          <div>
            <label className={labelCls} htmlFor={`${uid}-caption`}>
              Caption
            </label>
            <textarea
              id={`${uid}-caption`}
              className={inputCls}
              rows={6}
              value={caption}
              onChange={(e) => setCaption(e.target.value)}
              disabled={disabled}
            />
          </div>
          <div>
            <label className={labelCls} htmlFor={`${uid}-tags`}>
              Hashtags (comma or space separated)
            </label>
            <input
              id={`${uid}-tags`}
              className={inputCls}
              value={tagsText}
              onChange={(e) => setTagsText(e.target.value)}
              placeholder="#travel #vancouver"
              disabled={disabled}
            />
            {tags.length > 0 && (
              <div className="mt-2 flex flex-wrap gap-1">
                {tags.map((t, i) => (
                  <span key={`${t}-${i}`} className={`${chipCls} text-text-primary`}>
                    #{t}
                  </span>
                ))}
              </div>
            )}
          </div>
          <p className={`text-xs ${overLimit ? "text-danger" : "text-text-tertiary"}`} aria-live="polite">
            {length}/{CAPTION_MAX_CHARS} characters · {tagCount}/{HASHTAGS_MAX} hashtags
          </p>

          {error && (
            <div className={errorBox} role="alert">
              {error}
            </div>
          )}

          {canAct && (
            <div className="flex flex-wrap gap-2">
              <button type="button" className={secondaryBtn} onClick={save} disabled={disabled || !dirty}>
                {busy === "save" ? "Saving…" : "Save"}
              </button>
              <button type="button" className={primaryBtn} onClick={approve} disabled={disabled}>
                {busy === "approve" ? "Approving…" : dirty ? "Save & approve" : "Approve"}
              </button>
              <button
                type="button"
                className={dangerBtn}
                onClick={() => {
                  setRejectError(null);
                  setRejecting(true);
                }}
                disabled={disabled}
              >
                Reject
              </button>
              <button type="button" className={secondaryBtn} onClick={() => setConfirmRegen(true)} disabled={disabled}>
                {busy === "regenerate" ? "Regenerating…" : "Regenerate"}
              </button>
            </div>
          )}

          {confirmRegen && (
            <div className="rounded-md border border-border-hover bg-surface-3 p-3 text-sm space-y-2" role="alertdialog">
              <p className="text-text-primary">
                Regenerate? This draft is rejected and its idea goes back in the queue for a fresh draft.
              </p>
              <div className="flex gap-2">
                <button type="button" className={primaryBtn} onClick={regenerate} disabled={busy !== null}>
                  Regenerate
                </button>
                <button type="button" className={secondaryBtn} onClick={() => setConfirmRegen(false)}>
                  Cancel
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {rejecting && (
        <RejectDialog
          title={`Reject this ${draft.format?.toLowerCase() ?? "draft"} for ${accountLabel}?`}
          confirmLabel="Reject draft"
          busy={busy === "reject"}
          error={rejectError}
          onConfirm={reject}
          onClose={() => setRejecting(false)}
        />
      )}
    </li>
  );
};

export default DraftCard;
