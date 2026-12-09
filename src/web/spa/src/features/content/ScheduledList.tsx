import React, { useState } from "react";
import { Draft, DraftStatus, rejectDraft } from "./api";
import RejectDialog from "./RejectDialog";
import { chipCls, dangerBtn, errorText, formatInTimezone } from "./ui";

const STATUS_CLS: Partial<Record<DraftStatus, string>> = {
  approved: "text-text-primary",
  scheduled: "text-accent-500",
  published: "text-text-primary",
  failed: "bg-danger/10 text-danger",
};

interface ScheduledListProps {
  drafts: Draft[];
  accountLabel: (accountId: string) => string;
  canAct: (draft: Draft) => boolean;
  onChanged: (notice: string) => void;
}

/**
 * Approved / scheduled / published / failed drafts, with "Cancel (reject)" for
 * scheduled ones -- and approved ones, which are normally only approved for a
 * moment but can be left there when the hand-off to the publisher timed out.
 */
const ScheduledList: React.FC<ScheduledListProps> = ({ drafts, accountLabel, canAct, onChanged }) => {
  const [cancelling, setCancelling] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const confirmCancel = async (note: string) => {
    if (!cancelling) return;
    setBusy(true);
    setError(null);
    try {
      await rejectDraft(cancelling.draftId, note);
      setCancelling(null);
      onChanged("Scheduled post cancelled.");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <ul className="divide-y divide-border-hover rounded-lg border border-border-hover bg-surface-2">
        {drafts.map((d) => {
          const when = d.status === "published" && d.publishedAt ? d.publishedAt : d.scheduledAt;
          return (
            <li key={d.draftId} className="flex flex-wrap items-start justify-between gap-3 p-3 text-sm">
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-text-primary">{accountLabel(d.accountId)}</span>
                  {d.format && <span className={`${chipCls} text-text-secondary`}>{d.format}</span>}
                  <span className={`${chipCls} ${STATUS_CLS[d.status] ?? "text-text-secondary"}`}>{d.status}</span>
                </div>
                <p className="text-xs text-text-secondary">
                  {d.status === "published" ? "Published " : "Scheduled "}
                  {formatInTimezone(when, d.scheduleTimezone)}
                </p>
                {d.caption && <p className="truncate text-xs text-text-tertiary max-w-prose">{d.caption}</p>}
                {d.status === "failed" && d.error && <p className="text-xs text-danger">{d.error}</p>}
              </div>
              <div className="flex items-center gap-2">
                {d.status === "published" && d.permalink && /^https:\/\//i.test(d.permalink) && (
                  <a
                    href={d.permalink}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-sm text-accent-500 hover:underline"
                  >
                    View post
                  </a>
                )}
                {(d.status === "scheduled" || d.status === "approved") && canAct(d) && (
                  <button
                    type="button"
                    className={dangerBtn}
                    onClick={() => {
                      setError(null);
                      setCancelling(d);
                    }}
                  >
                    Cancel (reject)
                  </button>
                )}
              </div>
            </li>
          );
        })}
      </ul>

      {cancelling && (
        <RejectDialog
          title={`Cancel the scheduled post for ${accountLabel(cancelling.accountId)}?`}
          confirmLabel="Cancel post"
          busy={busy}
          error={error}
          onConfirm={confirmCancel}
          onClose={() => setCancelling(null)}
        />
      )}
    </>
  );
};

export default ScheduledList;
