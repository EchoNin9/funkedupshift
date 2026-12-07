import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { useAuth, canAccessContent } from "../../shell/AuthContext";
import ContentNav from "./ContentNav";
import {
  ApiError,
  Integrations,
  MUSIC_TYPES,
  MachineToken,
  MusicTrack,
  createToken,
  deleteMusic,
  getIntegrations,
  listMusic,
  listTokens,
  requestMusicUpload,
  revokeToken,
  uploadToPresigned,
} from "./api";

const inputCls =
  "rounded-md border border-border-hover bg-surface-3 px-3 py-2 text-sm text-text-primary placeholder-text-tertiary w-full";
const labelCls = "block text-xs font-medium text-text-secondary mb-1";
const primaryBtn =
  "rounded-md bg-accent-500 px-4 py-2 text-sm font-medium text-white hover:bg-accent-600 disabled:opacity-50";
const secondaryBtn =
  "rounded-md border border-border-hover bg-surface-3 px-4 py-2 text-sm text-text-primary hover:bg-surface-3/80 disabled:opacity-50";
const dangerBtn = "rounded-md border border-danger px-4 py-2 text-sm text-danger hover:bg-danger/10 disabled:opacity-50";
const badgeCls = "rounded px-2 py-0.5 text-xs";
const cardCls = "rounded-lg border border-border-hover bg-surface-2 p-4 space-y-3";

function errorText(e: unknown): string {
  if (e instanceof ApiError && e.errors?.length) return e.errors.join(" ");
  return e instanceof Error ? e.message : String(e);
}

function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function formatBytes(n: number): string {
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${n} B`;
}

const ErrorBox: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div className="rounded-md border border-danger bg-danger/10 px-4 py-2 text-sm text-danger" role="alert">
    {children}
  </div>
);

/* ── Integrations ─────────────────────────────────────────────────── */

const ConfiguredBadge: React.FC<{ value: boolean | null }> = ({ value }) =>
  value === true ? (
    <span className={`${badgeCls} bg-success/10 text-success`}>configured</span>
  ) : value === false ? (
    <span className={`${badgeCls} bg-warning/10 text-warning`}>not configured</span>
  ) : (
    <span className={`${badgeCls} bg-surface-3 text-text-tertiary`}>unknown</span>
  );

const IntegrationsSection: React.FC = () => {
  const [data, setData] = useState<Integrations | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await getIntegrations());
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const row = (label: string, value: boolean | null, param: string, help: string) => (
    <li className="flex flex-col gap-1 sm:flex-row sm:items-start sm:justify-between">
      <div>
        <p className="text-sm text-text-primary">
          {label}: <ConfiguredBadge value={value} />
        </p>
        <p className="text-xs text-text-tertiary">{help}</p>
      </div>
      {value !== true && param && (
        <p className="text-xs text-text-secondary">
          SSM parameter: <code className="break-all">{param}</code>
        </p>
      )}
    </li>
  );

  return (
    <section className={cardCls}>
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-text-secondary">Integrations</h2>
        <button type="button" className={secondaryBtn} onClick={() => void load()} disabled={loading}>
          Refresh
        </button>
      </div>
      {error && <ErrorBox>{error}</ErrorBox>}
      {loading && !data ? (
        <p className="text-sm text-text-secondary">Loading…</p>
      ) : data ? (
        <ul className="space-y-3">
          {row(
            "Google Drive",
            data.googleDrive.configured,
            data.googleDrive.param,
            "Polls each account's Drive folder for new media and turns it into ideas.",
          )}
          {row("Pexels", data.pexels.configured, data.pexels.param, "Stock b-roll for Reels when your own media runs short.")}
          <li className="text-sm text-text-primary">
            Lip-sync:{" "}
            <span className={`${badgeCls} bg-surface-3 text-text-secondary`}>{data.lipsync.enabled ? "on" : "off"}</span>
          </li>
          <li className="text-sm text-text-primary">
            LLM provider: <span className={`${badgeCls} bg-surface-3 text-text-secondary`}>{data.llm.provider || "—"}</span>
          </li>
        </ul>
      ) : null}
      <p className="text-xs text-text-tertiary">
        To configure an integration, create the SSM parameter shown above (SecureString) in the deployment account.
      </p>
    </section>
  );
};

/* ── Machine API tokens ───────────────────────────────────────────── */

/** Shows a freshly created token ONCE. The value lives only in this dialog's props and is dropped on close. */
const NewTokenDialog: React.FC<{ name: string; token: string; note?: string; onClose: () => void }> = ({
  name,
  token,
  note,
  onClose,
}) => {
  const uid = useId();
  const [copied, setCopied] = useState<string | null>(null);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(token);
      setCopied("Copied.");
    } catch {
      setCopied("Couldn't copy automatically; select the field and copy it manually.");
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby={`${uid}-title`}
    >
      <div className="w-full max-w-lg space-y-3 rounded-lg border border-border-hover bg-surface-2 p-5 shadow-xl">
        <h3 id={`${uid}-title`} className="text-lg font-semibold text-text-primary">
          Token created: {name}
        </h3>
        <p className="rounded-md border border-warning bg-warning/10 px-3 py-2 text-sm text-warning">
          Copy it now. It won't be shown again.
        </p>
        <label className={labelCls} htmlFor={`${uid}-tok`}>Token</label>
        <div className="flex gap-2">
          <input
            id={`${uid}-tok`}
            className={`${inputCls} font-mono`}
            value={token}
            readOnly
            autoComplete="off"
            spellCheck={false}
            onFocus={(e) => e.currentTarget.select()}
          />
          <button type="button" className={primaryBtn} onClick={() => void copy()}>
            Copy
          </button>
        </div>
        {copied && <p className="text-xs text-text-secondary">{copied}</p>}
        {note && <p className="text-xs text-text-tertiary">{note}</p>}
        <div className="flex justify-end">
          <button type="button" className={secondaryBtn} onClick={onClose}>
            Done
          </button>
        </div>
      </div>
    </div>
  );
};

const TokensSection: React.FC = () => {
  const uid = useId();
  const [tokens, setTokens] = useState<MachineToken[]>([]);
  const [scopes, setScopes] = useState<string[]>([]);
  const [maxActive, setMaxActive] = useState(5);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [chosen, setChosen] = useState<string[]>([]);
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<{ name: string; token: string; note?: string } | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);
  const [revokeBusy, setRevokeBusy] = useState(false);

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    setError(null);
    try {
      const r = await listTokens();
      setTokens(r.tokens);
      setScopes(r.scopes);
      setMaxActive(r.maxActive);
      // Default to all scopes the first time they're known.
      setChosen((c) => (c.length ? c : r.scopes));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const activeCount = tokens.filter((t) => !t.revoked).length;
  const atLimit = activeCount >= maxActive;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !chosen.length) return;
    setCreating(true);
    setError(null);
    try {
      const r = await createToken(name.trim(), chosen);
      setCreated({ name: r.record?.name ?? name.trim(), token: r.token, note: r.note });
      setName("");
      await load(true);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCreating(false);
    }
  };

  const runRevoke = async (tokenId: string) => {
    setRevokeBusy(true);
    setError(null);
    try {
      await revokeToken(tokenId);
      setRevoking(null);
      await load(true);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setRevokeBusy(false);
    }
  };

  return (
    <section className={cardCls}>
      <div>
        <h2 className="text-sm font-semibold text-text-secondary">Machine API tokens</h2>
        <p className="mt-1 text-xs text-text-tertiary">
          Used by your script routine to read ideas and submit script packs and media. {activeCount}/{maxActive} active.
        </p>
      </div>
      {error && <ErrorBox>{error}</ErrorBox>}

      <form onSubmit={submit} className="space-y-2">
        <div className="grid gap-3 sm:grid-cols-2">
          <div>
            <label className={labelCls} htmlFor={`${uid}-name`}>Token name *</label>
            <input
              id={`${uid}-name`}
              className={inputCls}
              value={name}
              onChange={(e) => setName(e.target.value)}
              maxLength={100}
              placeholder="e.g. Script routine"
              required
            />
          </div>
          <fieldset>
            <legend className={labelCls}>Scopes</legend>
            <div className="flex flex-wrap gap-3">
              {scopes.map((s) => (
                <label key={s} className="flex items-center gap-1 text-sm text-text-primary">
                  <input
                    type="checkbox"
                    checked={chosen.includes(s)}
                    onChange={() =>
                      setChosen((c) => (c.includes(s) ? c.filter((x) => x !== s) : scopes.filter((x) => c.includes(x) || x === s)))
                    }
                  />
                  <code className="text-xs">{s}</code>
                </label>
              ))}
            </div>
          </fieldset>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <button type="submit" className={primaryBtn} disabled={creating || atLimit || !name.trim() || !chosen.length}>
            {creating ? "Creating…" : "Create token"}
          </button>
          {atLimit && (
            <p className="text-xs text-warning">You have {maxActive} active tokens. Revoke one to create another.</p>
          )}
        </div>
      </form>

      {loading ? (
        <p className="text-sm text-text-secondary">Loading…</p>
      ) : tokens.length === 0 ? (
        <p className="text-sm text-text-tertiary">No tokens yet.</p>
      ) : (
        <ul className="space-y-2">
          {tokens.map((t) => (
            <li key={t.tokenId} className="rounded-md border border-border-hover bg-surface-3 p-3">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                  <p className="text-sm font-medium text-text-primary">
                    {t.name}{" "}
                    <code className="ml-1 text-xs font-normal text-text-tertiary">{t.prefix}…</code>
                  </p>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {t.scopes.map((s) => (
                      <span key={s} className={`${badgeCls} bg-surface-2 text-text-secondary`}>
                        {s}
                      </span>
                    ))}
                    {t.revoked && <span className={`${badgeCls} bg-danger/10 text-danger`}>revoked</span>}
                  </div>
                  <p className="mt-1 text-xs text-text-tertiary">
                    Created {formatDate(t.createdAt)} · Last used {t.lastUsedAt ? formatDate(t.lastUsedAt) : "never"}
                    {t.revoked && t.revokedAt ? ` · Revoked ${formatDate(t.revokedAt)}` : ""}
                  </p>
                </div>
                {!t.revoked && revoking !== t.tokenId && (
                  <button type="button" className={dangerBtn} onClick={() => setRevoking(t.tokenId)}>
                    Revoke
                  </button>
                )}
              </div>
              {revoking === t.tokenId && (
                <div className="mt-2 space-y-2 rounded-md border border-danger bg-danger/5 p-3 text-sm" role="alertdialog">
                  <p className="text-text-primary">
                    Revoke “{t.name}”? Anything using it stops working immediately.
                  </p>
                  <div className="flex gap-2">
                    <button
                      type="button"
                      className={dangerBtn}
                      disabled={revokeBusy}
                      onClick={() => void runRevoke(t.tokenId)}
                    >
                      {revokeBusy ? "Revoking…" : "Revoke"}
                    </button>
                    <button type="button" className={secondaryBtn} onClick={() => setRevoking(null)}>
                      Cancel
                    </button>
                  </div>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}

      {created && (
        <NewTokenDialog
          name={created.name}
          token={created.token}
          note={created.note}
          onClose={() => setCreated(null)}
        />
      )}
    </section>
  );
};

/* ── Music beds ───────────────────────────────────────────────────── */

/** Normalise browser-reported audio types (they vary) to the ones the API accepts. */
const AUDIO_ALIASES: Record<string, string> = {
  "audio/mp3": "audio/mpeg",
  "audio/x-m4a": "audio/mp4",
  "audio/m4a": "audio/mp4",
  "audio/wave": "audio/wav",
  "audio/vnd.wave": "audio/wav",
};
const AUDIO_EXT: Record<string, string> = { mp3: "audio/mpeg", m4a: "audio/mp4", aac: "audio/aac", wav: "audio/wav" };

function audioContentType(file: File): string {
  if (file.type) return AUDIO_ALIASES[file.type] ?? file.type;
  const ext = file.name.split(".").pop()?.toLowerCase() ?? "";
  return AUDIO_EXT[ext] ?? "";
}

interface UploadItem {
  key: string;
  name: string;
  state: "queued" | "uploading" | "done" | "error";
  progress: number;
  message?: string;
}

const MusicSection: React.FC = () => {
  const uid = useId();
  // Always mounted (CLAUDE.md gotcha #4).
  const fileRef = useRef<HTMLInputElement>(null);
  const [tracks, setTracks] = useState<MusicTrack[]>([]);
  const [maxTracks, setMaxTracks] = useState(20);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [items, setItems] = useState<UploadItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    setError(null);
    try {
      const r = await listMusic();
      setTracks(r.tracks);
      setMaxTracks(r.maxTracks);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const patch = (key: string, p: Partial<UploadItem>) =>
    setItems((prev) => prev.map((it) => (it.key === key ? { ...it, ...p } : it)));

  const onPick = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files ?? []);
    if (fileRef.current) fileRef.current.value = "";
    if (!files.length) return;

    const batch = files.map((f, i) => {
      const contentType = audioContentType(f);
      const rule = MUSIC_TYPES[contentType];
      const item: UploadItem = { key: `${Date.now()}-${i}-${f.name}`, name: f.name, state: "queued", progress: 0 };
      if (!rule) {
        item.state = "error";
        item.message = `Unsupported type${contentType ? ` (${contentType})` : ""}. Use MP3, M4A/AAC or WAV.`;
      } else if (f.size <= 0) {
        item.state = "error";
        item.message = "File is empty.";
      } else if (f.size > rule.maxBytes) {
        item.state = "error";
        item.message = `Too large (${formatBytes(f.size)}); max ${formatBytes(rule.maxBytes)}.`;
      }
      return { file: f, contentType, item };
    });
    setItems((prev) => [...batch.map((b) => b.item), ...prev]);

    const todo = batch.filter((b) => b.item.state === "queued");
    if (!todo.length) return;
    setBusy(true);
    let anyDone = false;
    for (const { file, contentType, item } of todo) {
      try {
        patch(item.key, { state: "uploading", progress: 0 });
        const { upload } = await requestMusicUpload({ contentType, size: file.size, filename: file.name });
        await uploadToPresigned(upload, file, (f) => patch(item.key, { progress: f }));
        anyDone = true;
        patch(item.key, { state: "done", progress: 1, message: "Uploaded." });
      } catch (err) {
        patch(item.key, { state: "error", message: errorText(err) });
      }
    }
    setBusy(false);
    if (anyDone) await load(true);
  };

  const runDelete = async (trackId: string) => {
    setDeleteBusy(true);
    setError(null);
    try {
      await deleteMusic(trackId);
      setDeleting(null);
      await load(true);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setDeleteBusy(false);
    }
  };

  const atLimit = tracks.length >= maxTracks;

  return (
    <section className={cardCls}>
      <div>
        <h2 className="text-sm font-semibold text-text-secondary">Music beds</h2>
        <p className="mt-1 text-xs text-text-tertiary">
          Royalty-free tracks only; used as the Reel music bed. {tracks.length}/{maxTracks} tracks.
        </p>
      </div>
      {error && <ErrorBox>{error}</ErrorBox>}

      <div>
        <label className={labelCls} htmlFor={`${uid}-file`}>Upload tracks (MP3, M4A/AAC, WAV; up to 30 MB each)</label>
        <input
          id={`${uid}-file`}
          ref={fileRef}
          type="file"
          multiple
          accept={[...Object.keys(MUSIC_TYPES), ".mp3", ".m4a", ".aac", ".wav"].join(",")}
          onChange={(e) => void onPick(e)}
          disabled={busy || atLimit}
          className="block w-full text-sm text-text-secondary file:mr-3 file:rounded-md file:border file:border-border-hover file:bg-surface-3 file:px-3 file:py-1.5 file:text-sm file:text-text-primary"
        />
        {atLimit && <p className="mt-1 text-xs text-warning">Track limit reached. Delete one to upload another.</p>}
      </div>

      {items.length > 0 && (
        <ul className="space-y-1 text-xs">
          {items.map((it) => (
            <li key={it.key} className="rounded-md border border-border-hover bg-surface-3 px-3 py-2">
              <div className="flex items-center justify-between gap-2">
                <span className="truncate text-text-primary">{it.name}</span>
                <span
                  className={
                    it.state === "error" ? "text-danger" : it.state === "done" ? "text-success" : "text-text-secondary"
                  }
                >
                  {it.state === "uploading"
                    ? `Uploading ${Math.round(it.progress * 100)}%`
                    : it.state === "queued"
                      ? "Queued"
                      : it.state === "done"
                        ? "Done"
                        : "Error"}
                </span>
              </div>
              {it.state === "uploading" && (
                <div className="mt-1 h-1 w-full overflow-hidden rounded bg-surface-2">
                  <div className="h-1 bg-accent-500" style={{ width: `${Math.round(it.progress * 100)}%` }} />
                </div>
              )}
              {it.message && (
                <p className={`mt-1 ${it.state === "error" ? "text-danger" : "text-text-secondary"}`}>{it.message}</p>
              )}
            </li>
          ))}
        </ul>
      )}

      {loading ? (
        <p className="text-sm text-text-secondary">Loading…</p>
      ) : tracks.length === 0 ? (
        <p className="text-sm text-text-tertiary">No tracks yet.</p>
      ) : (
        <ul className="space-y-2">
          {tracks.map((t) => (
            <li key={t.trackId} className="rounded-md border border-border-hover bg-surface-3 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                  <p className="truncate text-sm text-text-primary">{t.trackId}</p>
                  <p className="text-xs text-text-tertiary">
                    {formatBytes(t.size)} · {formatDate(t.lastModified)}
                  </p>
                </div>
                {deleting === t.trackId ? (
                  <div className="flex gap-2" role="alertdialog">
                    <button
                      type="button"
                      className={dangerBtn}
                      disabled={deleteBusy}
                      onClick={() => void runDelete(t.trackId)}
                    >
                      {deleteBusy ? "Deleting…" : "Confirm delete"}
                    </button>
                    <button type="button" className={secondaryBtn} onClick={() => setDeleting(null)}>
                      Cancel
                    </button>
                  </div>
                ) : (
                  <button type="button" className={dangerBtn} onClick={() => setDeleting(t.trackId)}>
                    Delete
                  </button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
};

/* ── Page ─────────────────────────────────────────────────────────── */

const ContentSettingsPage: React.FC = () => {
  const { user } = useAuth();
  const canAccess = canAccessContent(user);

  if (!user) {
    return (
      <div className="space-y-4">
        <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio</h1>
        <p className="text-text-secondary">Sign in to manage Content Studio settings.</p>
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

  return (
    <div className="space-y-6">
      <ContentNav />
      <div>
        <h1 className="text-2xl font-sans font-bold text-text-primary">Content Studio · Settings</h1>
        <p className="text-text-secondary mt-1">Machine API tokens, integration status and music beds.</p>
      </div>
      <IntegrationsSection />
      <TokensSection />
      <MusicSection />
    </div>
  );
};

export default ContentSettingsPage;
