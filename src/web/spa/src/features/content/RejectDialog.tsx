import React, { useEffect, useId, useState } from "react";
import { REJECT_NOTE_MAX } from "./api";
import { dangerBtn, errorBox, inputCls, labelCls, secondaryBtn } from "./ui";

interface RejectDialogProps {
  title: string;
  confirmLabel: string;
  busy: boolean;
  error: string | null;
  onConfirm: (note: string) => void;
  onClose: () => void;
}

/** Modal asking for an optional reject note. Used to reject queued drafts and to cancel scheduled ones. */
const RejectDialog: React.FC<RejectDialogProps> = ({ title, confirmLabel, busy, error, onConfirm, onClose }) => {
  const uid = useId();
  const [note, setNote] = useState("");

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onClose]);

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    onConfirm(note.trim());
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby={`${uid}-title`}
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <form onSubmit={submit} className="w-full max-w-md space-y-3 rounded-lg border border-border-hover bg-surface-2 p-4">
        <h2 id={`${uid}-title`} className="text-base font-semibold text-text-primary">
          {title}
        </h2>
        <div>
          <label className={labelCls} htmlFor={`${uid}-note`}>
            Note (optional)
          </label>
          <textarea
            id={`${uid}-note`}
            className={inputCls}
            rows={4}
            maxLength={REJECT_NOTE_MAX}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="What should change next time?"
            autoFocus
          />
          <p className="mt-1 text-right text-xs text-text-tertiary">
            {note.length}/{REJECT_NOTE_MAX}
          </p>
        </div>
        {error && (
          <div className={errorBox} role="alert">
            {error}
          </div>
        )}
        <div className="flex justify-end gap-2">
          <button type="button" className={secondaryBtn} onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button type="submit" className={dangerBtn} disabled={busy}>
            {busy ? "Working…" : confirmLabel}
          </button>
        </div>
      </form>
    </div>
  );
};

export default RejectDialog;
