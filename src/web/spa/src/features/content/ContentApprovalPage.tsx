import React, { useCallback, useEffect, useId, useState } from "react";
import { useAuth, canAccessContent } from "../../shell/AuthContext";
import { Draft, DraftStatus, IGAccount, listAccounts, listDrafts } from "./api";
import ContentNav from "./ContentNav";
import DraftCard from "./DraftCard";
import ScheduledList from "./ScheduledList";
import { errorBox, errorText, inputCls, labelCls, noticeBox, secondaryBtn } from "./ui";

const QUEUE_STATUSES: DraftStatus[] = ["pending_approval"];
const SCHEDULED_STATUSES: DraftStatus[] = ["approved", "scheduled", "published", "failed"];

const ContentApprovalPage: React.FC = () => {
  const uid = useId();
  const { user } = useAuth();
  const canAccess = canAccessContent(user);

  const [accounts, setAccounts] = useState<IGAccount[]>([]);
  const [accountId, setAccountId] = useState("");
  const [queue, setQueue] = useState<Draft[]>([]);
  const [scheduled, setScheduled] = useState<Draft[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Accounts only feed the filter + handle lookup; a failure here shouldn't hide the drafts.
  useEffect(() => {
    if (!canAccess) return;
    listAccounts()
      .then(setAccounts)
      .catch((e) => setError(errorText(e)));
  }, [canAccess]);

  const load = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      setError(null);
      try {
        const filter = accountId ? { accountId } : {};
        const [q, s] = await Promise.all([
          listDrafts({ ...filter, status: QUEUE_STATUSES }),
          listDrafts({ ...filter, status: SCHEDULED_STATUSES }),
        ]);
        setQueue(q);
        setScheduled(s);
      } catch (e) {
        setError(errorText(e));
      } finally {
        setLoading(false);
      }
    },
    [accountId],
  );

  useEffect(() => {
    if (canAccess) void load();
  }, [canAccess, load]);

  if (!user) {
    return (
      <div className="space-y-4">
        <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio</h1>
        <p className="text-text-secondary">Sign in to review your content drafts.</p>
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

  const accountLabel = (id: string) => {
    const a = accounts.find((x) => x.accountId === id);
    return a ? `@${a.handle}` : `Account ${id.slice(0, 8)}…`;
  };
  // Draft mutations are owner-only (the API 404s anyone else), so admins viewing others' drafts get read-only cards.
  const canAct = (d: Draft) => d.ownerSub === user.userId;
  const onChanged = (msg: string) => {
    setNotice(msg);
    void load(true);
  };

  return (
    <div className="space-y-6">
      <ContentNav />
      <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-4">
        <div>
          <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio · Approvals</h1>
          <p className="text-text-secondary mt-1">
            Review generated drafts before they're scheduled to Instagram.
          </p>
        </div>
        <div className="flex items-end gap-2">
          <div className="min-w-[12rem]">
            <label className={labelCls} htmlFor={`${uid}-account`}>
              Account
            </label>
            <select
              id={`${uid}-account`}
              className={inputCls}
              value={accountId}
              onChange={(e) => {
                setNotice(null);
                setAccountId(e.target.value);
              }}
            >
              <option value="">All accounts</option>
              {accounts.map((a) => (
                <option key={a.accountId} value={a.accountId}>
                  @{a.handle}
                </option>
              ))}
            </select>
          </div>
          <button type="button" className={secondaryBtn} onClick={() => void load()} disabled={loading}>
            Refresh
          </button>
        </div>
      </div>

      {error && (
        <div className={errorBox} role="alert">
          {error}
        </div>
      )}
      {notice && !error && <div className={noticeBox}>{notice}</div>}

      <section className="space-y-3">
        <h2 className="text-lg font-semibold text-text-primary">
          Approval queue{!loading && queue.length > 0 ? ` (${queue.length})` : ""}
        </h2>
        {loading ? (
          <p className="text-text-secondary">Loading…</p>
        ) : queue.length === 0 ? (
          <p className="text-text-secondary">Nothing waiting for approval.</p>
        ) : (
          <ul className="space-y-4">
            {queue.map((d) => (
              <DraftCard
                key={d.draftId}
                draft={d}
                accountLabel={accountLabel(d.accountId)}
                canAct={canAct(d)}
                onChanged={onChanged}
              />
            ))}
          </ul>
        )}
      </section>

      <section className="space-y-3">
        <h2 className="text-lg font-semibold text-text-primary">Scheduled &amp; published</h2>
        {loading ? (
          <p className="text-text-secondary">Loading…</p>
        ) : scheduled.length === 0 ? (
          <p className="text-text-secondary">No scheduled or published posts yet.</p>
        ) : (
          <ScheduledList drafts={scheduled} accountLabel={accountLabel} canAct={canAct} onChanged={onChanged} />
        )}
      </section>
    </div>
  );
};

export default ContentApprovalPage;
