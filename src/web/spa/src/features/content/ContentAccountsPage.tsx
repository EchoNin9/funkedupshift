import React, { useCallback, useEffect, useId, useState } from "react";
import { useAuth, canAccessContent } from "../../shell/AuthContext";
import {
  ApiError,
  AccountInput,
  ContentSchedule,
  DAYS,
  DEFAULT_SCHEDULE,
  IGAccount,
  createAccount,
  deleteAccount,
  importSocialAccounts,
  listAccounts,
  setAccessToken,
  updateAccount,
} from "./api";
import ContentNav from "./ContentNav";
import { dangerBtn, errorText, inputCls, labelCls, primaryBtn, secondaryBtn } from "./ui";

function emptyInput(): AccountInput {
  return {
    handle: "",
    igUserId: "",
    displayName: "",
    styleProfile: { notes: "", referencePostUrls: [] },
    schedule: JSON.parse(JSON.stringify(DEFAULT_SCHEDULE)) as ContentSchedule,
    autoPublish: false,
    driveFolderId: "",
  };
}

function inputFromAccount(a: IGAccount): AccountInput {
  return {
    handle: a.handle,
    igUserId: a.igUserId ?? "",
    displayName: a.displayName ?? "",
    styleProfile: {
      notes: a.styleProfile?.notes ?? "",
      referencePostUrls: [...(a.styleProfile?.referencePostUrls ?? [])],
    },
    schedule: JSON.parse(JSON.stringify(a.schedule ?? DEFAULT_SCHEDULE)) as ContentSchedule,
    autoPublish: !!a.autoPublish,
    driveFolderId: a.driveFolderId ?? "",
  };
}

/* ── Account form (add / edit) ────────────────────────────────────── */

interface AccountFormProps {
  initial: AccountInput;
  submitLabel: string;
  saving: boolean;
  /** Only the account owner may change auto-publish (the API 403s anyone else). */
  canSetAutoPublish: boolean;
  onSubmit: (input: AccountInput) => void;
  onCancel: () => void;
}

const AccountForm: React.FC<AccountFormProps> = ({ initial, submitLabel, saving, canSetAutoPublish, onSubmit, onCancel }) => {
  const uid = useId();
  const [form, setForm] = useState<AccountInput>(initial);
  const [urlsText, setUrlsText] = useState(initial.styleProfile.referencePostUrls.join("\n"));
  const [windowsText, setWindowsText] = useState(initial.schedule.reels.windows.join(", "));

  const sched = form.schedule;
  const setSched = (s: ContentSchedule) => setForm((f) => ({ ...f, schedule: s }));

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const referencePostUrls = urlsText
      .split(/\r?\n/)
      .map((u) => u.trim())
      .filter(Boolean);
    const windows = windowsText
      .split(/[,\n]/)
      .map((w) => w.trim())
      .filter(Boolean);
    onSubmit({
      ...form,
      styleProfile: { ...form.styleProfile, referencePostUrls },
      schedule: { ...sched, reels: { ...sched.reels, windows } },
    });
  };

  const toggleDay = (d: (typeof DAYS)[number]) => {
    const has = sched.reels.days.includes(d);
    const days = has ? sched.reels.days.filter((x) => x !== d) : [...sched.reels.days, d];
    setSched({ ...sched, reels: { ...sched.reels, days: DAYS.filter((x) => days.includes(x)) } });
  };

  return (
    <form onSubmit={submit} className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2">
        <div>
          <label className={labelCls} htmlFor={`${uid}-handle`}>Instagram handle *</label>
          <input
            id={`${uid}-handle`}
            className={inputCls}
            value={form.handle}
            onChange={(e) => setForm({ ...form, handle: e.target.value })}
            placeholder="@yourbrand"
            required
            maxLength={31}
          />
        </div>
        <div>
          <label className={labelCls} htmlFor={`${uid}-name`}>Display name</label>
          <input
            id={`${uid}-name`}
            className={inputCls}
            value={form.displayName}
            onChange={(e) => setForm({ ...form, displayName: e.target.value })}
            maxLength={100}
          />
        </div>
        <div>
          <label className={labelCls} htmlFor={`${uid}-iguid`}>Instagram user ID</label>
          <input
            id={`${uid}-iguid`}
            className={inputCls}
            value={form.igUserId}
            onChange={(e) => setForm({ ...form, igUserId: e.target.value.replace(/\D/g, "") })}
            inputMode="numeric"
            placeholder="17841400000000000"
          />
        </div>
        <div>
          <label className={labelCls} htmlFor={`${uid}-drive`}>Google Drive folder ID</label>
          <input
            id={`${uid}-drive`}
            className={inputCls}
            value={form.driveFolderId}
            onChange={(e) => setForm({ ...form, driveFolderId: e.target.value })}
            maxLength={128}
          />
        </div>
      </div>

      <fieldset className="space-y-3">
        <legend className="text-sm font-semibold text-text-secondary mb-1">Style</legend>
        <div>
          <label className={labelCls} htmlFor={`${uid}-notes`}>Style notes</label>
          <textarea
            id={`${uid}-notes`}
            className={inputCls}
            rows={3}
            maxLength={4000}
            value={form.styleProfile.notes}
            onChange={(e) => setForm({ ...form, styleProfile: { ...form.styleProfile, notes: e.target.value } })}
            placeholder="Tone, colours, recurring themes…"
          />
        </div>
        <div>
          <label className={labelCls} htmlFor={`${uid}-urls`}>Reference post URLs (https, one per line, up to 20)</label>
          <textarea
            id={`${uid}-urls`}
            className={inputCls}
            rows={3}
            value={urlsText}
            onChange={(e) => setUrlsText(e.target.value)}
            placeholder="https://www.instagram.com/p/…"
          />
        </div>
      </fieldset>

      <fieldset className="space-y-3">
        <legend className="text-sm font-semibold text-text-secondary mb-1">Schedule</legend>
        <div className="grid gap-3 sm:grid-cols-2">
          <div>
            <label className={labelCls} htmlFor={`${uid}-tz`}>Timezone</label>
            <input
              id={`${uid}-tz`}
              className={inputCls}
              value={sched.timezone}
              onChange={(e) => setSched({ ...sched, timezone: e.target.value })}
              placeholder="America/Vancouver"
            />
          </div>
          <div>
            <label className={labelCls} htmlFor={`${uid}-windows`}>Reel windows (HH:MM-HH:MM, comma separated)</label>
            <input
              id={`${uid}-windows`}
              className={inputCls}
              value={windowsText}
              onChange={(e) => setWindowsText(e.target.value)}
              placeholder="11:00-12:00, 18:00-19:00"
            />
          </div>
        </div>
        <div>
          <span className={labelCls}>Reel days</span>
          <div className="flex flex-wrap gap-3">
            {DAYS.map((d) => (
              <label key={d} className="flex items-center gap-1 text-sm text-text-primary">
                <input type="checkbox" checked={sched.reels.days.includes(d)} onChange={() => toggleDay(d)} />
                {d}
              </label>
            ))}
          </div>
        </div>
        <div className="grid gap-3 sm:grid-cols-3">
          <div>
            <label className={labelCls} htmlFor={`${uid}-car`}>Carousels per week</label>
            <input
              id={`${uid}-car`}
              type="number"
              min={0}
              max={50}
              className={inputCls}
              value={sched.carousels.perWeek}
              onChange={(e) => setSched({ ...sched, carousels: { perWeek: Math.max(0, parseInt(e.target.value || "0", 10) || 0) } })}
            />
          </div>
          <div>
            <label className={labelCls} htmlFor={`${uid}-img`}>Images per week</label>
            <input
              id={`${uid}-img`}
              type="number"
              min={0}
              max={50}
              className={inputCls}
              value={sched.images.perWeek}
              onChange={(e) => setSched({ ...sched, images: { perWeek: Math.max(0, parseInt(e.target.value || "0", 10) || 0) } })}
            />
          </div>
          <label className="flex items-center gap-2 text-sm text-text-primary sm:mt-6">
            <input
              type="checkbox"
              checked={sched.stories.onPostDays}
              onChange={(e) => setSched({ ...sched, stories: { onPostDays: e.target.checked } })}
            />
            Stories on post days
          </label>
        </div>
      </fieldset>

      {canSetAutoPublish ? (
        <div className="space-y-1">
          <label className="flex items-center gap-2 text-sm text-text-primary">
            <input
              type="checkbox"
              checked={form.autoPublish}
              onChange={(e) => setForm({ ...form, autoPublish: e.target.checked })}
              aria-describedby={`${uid}-autopub-help`}
            />
            Auto-publish (skip the approval queue)
          </label>
          <p id={`${uid}-autopub-help`} className="text-xs text-text-tertiary">
            When on, new drafts for this account skip the approval queue and are scheduled automatically.
          </p>
          {form.autoPublish && (
            <p className="text-xs text-danger">
              Warning: with auto-publish on, generated posts are published to Instagram without your approval.
            </p>
          )}
        </div>
      ) : (
        <p className="text-xs text-text-tertiary">
          Auto-publish is {form.autoPublish ? "on" : "off"}. Only the account owner can change it.
        </p>
      )}

      <div className="flex gap-2">
        <button type="submit" className={primaryBtn} disabled={saving}>
          {saving ? "Saving…" : submitLabel}
        </button>
        <button type="button" className={secondaryBtn} onClick={onCancel} disabled={saving}>
          Cancel
        </button>
      </div>
    </form>
  );
};

/* ── Write-only token field ───────────────────────────────────────── */

const TokenForm: React.FC<{ account: IGAccount; onSaved: () => void }> = ({ account, onSaved }) => {
  const uid = useId();
  // Never pre-filled: the API has no way to return a token, and this value is cleared after saving.
  const [value, setValue] = useState("");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!value.trim()) return;
    setSaving(true);
    setMsg(null);
    try {
      await setAccessToken(account.accountId, value.trim(), account.ownerSub);
      setValue("");
      setMsg("Token saved.");
      onSaved();
    } catch (err) {
      setValue("");
      setMsg(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={save} className="space-y-2">
      <label className={labelCls} htmlFor={`${uid}-token`}>Set access token (write-only)</label>
      <div className="flex gap-2">
        <input
          id={`${uid}-token`}
          type="password"
          autoComplete="new-password"
          className={inputCls}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder={
            account.hasToken === null
              ? "Token status unknown; paste a token to set or replace it"
              : account.hasToken
                ? "Replace the stored token"
                : "Paste an Instagram access token"
          }
        />
        <button type="submit" className={primaryBtn} disabled={saving || !value.trim()}>
          {saving ? "Saving…" : "Save token"}
        </button>
      </div>
      {msg && <p className="text-xs text-text-secondary">{msg}</p>}
    </form>
  );
};

/* ── Page ─────────────────────────────────────────────────────────── */

type DeleteState = { account: IGAccount; pendingMessage?: string } | null;

const ContentAccountsPage: React.FC = () => {
  const { user } = useAuth();
  const canAccess = canAccessContent(user);
  const isAdmin = user?.role === "superadmin";

  const [accounts, setAccounts] = useState<IGAccount[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [adding, setAdding] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [importing, setImporting] = useState(false);
  const [deleting, setDeleting] = useState<DeleteState>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    setError(null);
    try {
      setAccounts(await listAccounts({ all: isAdmin && showAll }));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, [isAdmin, showAll]);

  useEffect(() => {
    if (canAccess) void load();
  }, [canAccess, load]);

  if (!user) {
    return (
      <div className="space-y-4">
        <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio</h1>
        <p className="text-text-secondary">Sign in to manage your Instagram accounts.</p>
      </div>
    );
  }
  if (!canAccess) {
    return (
      <div className="space-y-4">
        <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio</h1>
        <p className="text-text-secondary">
          You need to be in the Content group to access this section. Contact an admin to be added.
        </p>
      </div>
    );
  }

  const handleCreate = async (input: AccountInput) => {
    setSaving(true);
    setError(null);
    try {
      await createAccount(input);
      setAdding(false);
      setNotice(`Added @${input.handle.replace(/^@/, "").toLowerCase()}.`);
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSaving(false);
    }
  };

  const handleUpdate = async (account: IGAccount, input: AccountInput) => {
    setSaving(true);
    setError(null);
    try {
      // Non-owners (admins editing someone else's account) never send autoPublish: the API 403s it.
      const { autoPublish, ...rest } = input;
      const payload: Partial<AccountInput> = user.userId === account.ownerSub ? { ...rest, autoPublish } : rest;
      await updateAccount(account.accountId, payload, account.ownerSub);
      setEditingId(null);
      setNotice(`Saved @${account.handle}.`);
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSaving(false);
    }
  };

  const handleImport = async () => {
    setImporting(true);
    setError(null);
    try {
      const r = await importSocialAccounts();
      setNotice(
        `Import done: ${r.created.length} created, ${r.updated.length} updated` +
          (r.skipped.length ? `, ${r.skipped.length} skipped (${r.skipped.map((s) => s.reason).join("; ")})` : "") +
          ".",
      );
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setImporting(false);
    }
  };

  const runDelete = async (force: boolean) => {
    if (!deleting) return;
    setDeleteBusy(true);
    setError(null);
    try {
      await deleteAccount(deleting.account.accountId, { force, ownerSub: deleting.account.ownerSub });
      setNotice(`Deleted @${deleting.account.handle}.`);
      setDeleting(null);
      await load();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setDeleting({ account: deleting.account, pendingMessage: e.message });
      } else {
        setError(errorText(e));
        setDeleting(null);
      }
    } finally {
      setDeleteBusy(false);
    }
  };

  return (
    <div className="space-y-6">
      <ContentNav />
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio · Accounts</h1>
          <p className="text-text-secondary mt-1">
            Instagram accounts you manage. Each account is private to you{isAdmin ? " (admins can view all)" : ""}.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {isAdmin && (
            <>
              <label className="flex items-center gap-2 text-sm text-text-secondary">
                <input type="checkbox" checked={showAll} onChange={(e) => setShowAll(e.target.checked)} />
                All owners
              </label>
              <button type="button" className={secondaryBtn} onClick={handleImport} disabled={importing}>
                {importing ? "Importing…" : "Import social accounts"}
              </button>
            </>
          )}
          {!adding && (
            <button
              type="button"
              className={primaryBtn}
              onClick={() => {
                setAdding(true);
                setEditingId(null);
              }}
            >
              + Add account
            </button>
          )}
        </div>
      </div>

      {error && (
        <div className="rounded-md border border-danger bg-danger/10 px-4 py-2 text-sm text-danger" role="alert">
          {error}
        </div>
      )}
      {notice && !error && (
        <div className="rounded-md border border-border-hover bg-surface-2 px-4 py-2 text-sm text-text-secondary">
          {notice}
        </div>
      )}

      {adding && (
        <div className="rounded-lg border border-border-hover bg-surface-2 p-4">
          <h2 className="text-sm font-semibold text-text-secondary mb-3">Add Instagram account</h2>
          <AccountForm
            initial={emptyInput()}
            submitLabel="Add account"
            saving={saving}
            canSetAutoPublish
            onSubmit={handleCreate}
            onCancel={() => setAdding(false)}
          />
        </div>
      )}

      {loading ? (
        <p className="text-text-secondary">Loading…</p>
      ) : accounts.length === 0 ? (
        <p className="text-text-secondary">No accounts yet. Add one to get started.</p>
      ) : (
        <ul className="space-y-3">
          {accounts.map((a) => (
            <li key={a.accountId} className="rounded-lg border border-border-hover bg-surface-2 p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <p className="font-semibold text-text-primary">
                    @{a.handle}
                    {a.displayName && <span className="ml-2 font-normal text-text-secondary">{a.displayName}</span>}
                  </p>
                  <div className="mt-1 flex flex-wrap gap-2 text-xs">
                    {a.hasToken === null ? (
                      <span className="rounded bg-surface-3 px-2 py-0.5 text-text-tertiary">Token: Unknown</span>
                    ) : a.hasToken ? (
                      <span className="rounded bg-surface-3 px-2 py-0.5 text-text-primary">Has token</span>
                    ) : a.source === "social-import" ? (
                      <span className="rounded bg-surface-3 px-2 py-0.5 text-text-secondary">Uses social module token</span>
                    ) : (
                      <span className="rounded bg-surface-3 px-2 py-0.5 text-text-tertiary">No token</span>
                    )}
                    {a.source === "social-import" && (
                      <span className="rounded bg-surface-3 px-2 py-0.5 text-text-secondary">Imported from social</span>
                    )}
                    {a.autoPublish && <span className="rounded bg-danger/10 px-2 py-0.5 text-danger">Auto-publish on</span>}
                    {isAdmin && showAll && user.userId !== a.ownerSub && (
                      <span className="rounded bg-surface-3 px-2 py-0.5 text-text-tertiary">Owner {a.ownerSub.slice(0, 8)}…</span>
                    )}
                  </div>
                  <p className="mt-1 text-xs text-text-tertiary">
                    Reels {a.schedule.reels.days.join(", ") || "—"} · {a.schedule.reels.windows.join(", ") || "no windows"} ·{" "}
                    {a.schedule.timezone}
                  </p>
                </div>
                <div className="flex gap-2">
                  <button
                    type="button"
                    className={secondaryBtn}
                    onClick={() => {
                      setEditingId(editingId === a.accountId ? null : a.accountId);
                      setAdding(false);
                    }}
                  >
                    {editingId === a.accountId ? "Close" : "Edit"}
                  </button>
                  <button type="button" className={dangerBtn} onClick={() => setDeleting({ account: a })}>
                    Delete
                  </button>
                </div>
              </div>

              {deleting?.account.accountId === a.accountId && (
                <div className="mt-3 rounded-md border border-danger bg-danger/5 p-3 text-sm space-y-2" role="alertdialog">
                  {deleting.pendingMessage ? (
                    <>
                      <p className="text-danger">{deleting.pendingMessage}</p>
                      <div className="flex gap-2">
                        <button type="button" className={dangerBtn} disabled={deleteBusy} onClick={() => runDelete(true)}>
                          {deleteBusy ? "Deleting…" : "Force delete account, ideas and drafts"}
                        </button>
                        <button type="button" className={secondaryBtn} onClick={() => setDeleting(null)}>
                          Cancel
                        </button>
                      </div>
                    </>
                  ) : (
                    <>
                      <p className="text-text-primary">
                        Delete @{a.handle}? Its stored access token and any finished ideas/drafts are deleted too.
                      </p>
                      <div className="flex gap-2">
                        <button type="button" className={dangerBtn} disabled={deleteBusy} onClick={() => runDelete(false)}>
                          {deleteBusy ? "Deleting…" : "Delete"}
                        </button>
                        <button type="button" className={secondaryBtn} onClick={() => setDeleting(null)}>
                          Cancel
                        </button>
                      </div>
                    </>
                  )}
                </div>
              )}

              {editingId === a.accountId && (
                <div className="mt-4 space-y-6 border-t border-border-hover pt-4">
                  <AccountForm
                    initial={inputFromAccount(a)}
                    submitLabel="Save changes"
                    saving={saving}
                    canSetAutoPublish={user.userId === a.ownerSub}
                    onSubmit={(input) => handleUpdate(a, input)}
                    onCancel={() => setEditingId(null)}
                  />
                  <div className="border-t border-border-hover pt-4">
                    <TokenForm account={a} onSaved={() => void load(true)} />
                  </div>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
};

export default ContentAccountsPage;
