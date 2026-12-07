import React, { useCallback, useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, Trash, UploadSimple } from "@phosphor-icons/react";
import { buttonClasses, focusRing } from "../../components/buttonClasses";
import {
  Clip,
  MediaItem,
  Project,
  RESOLUTIONS,
  Render,
  WeVideoStatus,
  formatBytes,
  putWithProgress,
  wevideoApi,
} from "./api";

type Tab = "projects" | "media" | "editor";

const MAX_UPLOAD_BYTES = 2 * 1024 ** 3;
const POLL_MS = 5000;
const DEFAULT_CLIP_MS = 5000;

const panel = "rounded-ds-lg border border-[color:var(--color-divider)] bg-surface-2 p-4 sm:p-5";
const errorBox = "rounded-lg border-2 border-danger/70 bg-danger/10 px-3 py-2 text-sm text-danger";

function ErrorNote({ error }: { error: string | null }) {
  return error ? (
    <div role="alert" className={errorBox}>
      {error}
    </div>
  ) : null;
}

function Tabs({ value, onChange }: { value: Tab; onChange: (t: Tab) => void }) {
  const tabs: { id: Tab; label: string }[] = [
    { id: "projects", label: "Projects" },
    { id: "media", label: "Media library" },
    { id: "editor", label: "Editor" },
  ];
  return (
    <div role="tablist" aria-label="WeVideo sections" className="inline-flex gap-1 rounded-ds-md border border-border-default bg-surface-0 p-1">
      {tabs.map((t) => (
        <button
          key={t.id}
          role="tab"
          type="button"
          aria-selected={value === t.id}
          onClick={() => onChange(t.id)}
          className={`min-h-10 rounded-ds-sm px-4 text-sm font-semibold ${focusRing} ${
            value === t.id ? "bg-accent text-on-accent" : "text-text-secondary hover:bg-surface-3 hover:text-text-primary"
          }`}
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}

/* ── Media library ────────────────────────────────────────────────── */

interface UploadState {
  name: string;
  progress: number;
  error?: string;
}

function MediaLibrary({ media, reload }: { media: MediaItem[]; reload: () => Promise<void> }) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [uploads, setUploads] = useState<UploadState[]>([]);
  const [error, setError] = useState<string | null>(null);

  const uploadOne = async (file: File, idx: number) => {
    const set = (patch: Partial<UploadState>) =>
      setUploads((prev) => prev.map((u, i) => (i === idx ? { ...u, ...patch } : u)));
    try {
      if (!/^(video|image|audio)\//.test(file.type) || file.type === "image/svg+xml") {
        throw new Error("Only video, image and audio files are allowed");
      }
      if (file.size > MAX_UPLOAD_BYTES) throw new Error("File is larger than 2 GB");
      const { mediaId, uploadUrl, headers } = await wevideoApi.uploadUrl(file.name, file.type, file.size);
      await putWithProgress(uploadUrl, file, headers, (p) => set({ progress: p }));
      await wevideoApi.completeUpload(mediaId);
      set({ progress: 100 });
    } catch (e: any) {
      set({ error: e?.message || "Upload failed" });
    }
  };

  const onFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const list = Array.from(files);
    const start = uploads.length;
    setUploads((prev) => [...prev, ...list.map((f) => ({ name: f.name, progress: 0 }))]);
    await Promise.all(list.map((f, i) => uploadOne(f, start + i)));
    if (inputRef.current) inputRef.current.value = "";
    await reload();
  };

  const remove = async (m: MediaItem) => {
    if (!window.confirm(`Delete ${m.filename}?`)) return;
    setError(null);
    try {
      await wevideoApi.deleteMedia(m.mediaId);
      await reload();
    } catch (e: any) {
      setError(e?.message || "Delete failed");
    }
  };

  return (
    <section className="space-y-4" aria-labelledby="wev-media-heading">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 id="wev-media-heading" className="font-heading text-[20px] font-semibold text-text-primary">
          Media library
        </h2>
        <input
          ref={inputRef}
          type="file"
          multiple
          accept="video/*,image/*,audio/*"
          className="hidden"
          onChange={(e) => onFiles(e.target.files)}
        />
        <button type="button" className={buttonClasses("primary", "md")} onClick={() => inputRef.current?.click()}>
          <UploadSimple size={18} aria-hidden="true" /> Upload files
        </button>
      </div>
      <ErrorNote error={error} />
      {uploads.length > 0 && (
        <ul className="space-y-2">
          {uploads.map((u, i) => (
            <li key={i} className={`${panel} !p-3 text-sm`}>
              <div className="flex justify-between gap-2">
                <span className="truncate font-semibold text-text-primary">{u.name}</span>
                <span className={u.error ? "text-danger" : "text-text-secondary"}>{u.error || `${u.progress}%`}</span>
              </div>
              {!u.error && (
                <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-surface-3" aria-hidden="true">
                  <div className="h-full bg-accent" style={{ width: `${u.progress}%` }} />
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
      {media.length === 0 ? (
        <p className="text-sm text-text-secondary">No media yet. Upload videos, images or audio to use in projects.</p>
      ) : (
        <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {media.map((m) => (
            <li key={m.mediaId} className={`${panel} !p-3 space-y-2`}>
              {m.previewUrl && m.kind === "image" && (
                <img src={m.previewUrl} alt="" className="h-32 w-full rounded-ds-sm object-cover" />
              )}
              {m.previewUrl && m.kind === "video" && (
                <video src={m.previewUrl} controls preload="metadata" className="h-32 w-full rounded-ds-sm bg-black" />
              )}
              {m.previewUrl && m.kind === "audio" && <audio src={m.previewUrl} controls className="w-full" />}
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <p className="truncate text-sm font-semibold text-text-primary" title={m.filename}>
                    {m.filename}
                  </p>
                  <p className="text-xs text-text-secondary">
                    {m.kind} · {formatBytes(m.size)}
                    {m.status !== "ready" && " · upload incomplete"}
                  </p>
                </div>
                <button
                  type="button"
                  className={buttonClasses("ghost", "sm")}
                  onClick={() => remove(m)}
                  aria-label={`Delete ${m.filename}`}
                >
                  <Trash size={16} aria-hidden="true" />
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/* ── Project detail ───────────────────────────────────────────────── */

function RenderRow({ render }: { render: Render }) {
  return (
    <li className="flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle py-2 text-sm first:border-t-0">
      <div className="min-w-0">
        <span
          className={`font-semibold ${
            render.status === "COMPLETED" ? "text-success" : render.status === "PROCESSING" ? "text-text-primary" : "text-danger"
          }`}
        >
          {render.status === "PROCESSING" ? "Rendering…" : render.status}
        </span>
        <span className="ml-2 text-xs text-text-secondary">
          {new Date(render.createdAt).toLocaleString()} {render.resolution ? `· ${render.resolution}` : ""}
        </span>
        {render.error && <p className="break-words text-xs text-danger">{render.error}</p>}
      </div>
      <div className="flex items-center gap-2">
        {render.thumbnailUrl && <img src={render.thumbnailUrl} alt="" className="h-10 w-16 rounded object-cover" />}
        {render.downloadUrl && (
          <a href={render.downloadUrl} className={buttonClasses("secondary", "sm")}>
            Download MP4
          </a>
        )}
        {render.youtubeUrl && (
          <a href={render.youtubeUrl} target="_blank" rel="noreferrer" className={buttonClasses("ghost", "sm")}>
            YouTube
          </a>
        )}
      </div>
    </li>
  );
}

function ProjectDetail({
  projectId,
  media,
  onBack,
  onDeleted,
}: {
  projectId: string;
  media: MediaItem[];
  onBack: () => void;
  onDeleted: () => void;
}) {
  const [project, setProject] = useState<Project | null>(null);
  const [title, setTitle] = useState("");
  const [clips, setClips] = useState<Clip[]>([]);
  const [resolution, setResolution] = useState("480p");
  const [showXml, setShowXml] = useState(false);
  const [xml, setXml] = useState("");
  const [renders, setRenders] = useState<Render[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const load = useCallback(async () => {
    try {
      const p = await wevideoApi.getProject(projectId);
      setProject(p);
      setTitle(p.title);
      setClips(p.clips || []);
      setResolution(p.resolution || "480p");
      setXml(p.timelineXml || "");
      setShowXml(!!p.timelineXml);
      setRenders(p.renders || []);
    } catch (e: any) {
      setError(e?.message || "Could not load project");
    }
  }, [projectId]);

  useEffect(() => {
    load();
  }, [load]);

  // Poll every in-flight render until it settles.
  useEffect(() => {
    const pending = renders.filter((r) => r.status === "PROCESSING");
    if (pending.length === 0) return;
    const t = window.setTimeout(async () => {
      const updated = await Promise.all(
        pending.map((r) => wevideoApi.getRender(projectId, r.jobId).catch(() => r))
      );
      setRenders((prev) => prev.map((r) => updated.find((u) => u.jobId === r.jobId) || r));
    }, POLL_MS);
    return () => window.clearTimeout(t);
  }, [renders, projectId]);

  const readyMedia = media.filter((m) => m.status === "ready");
  const mediaById = new Map(media.map((m) => [m.mediaId, m]));

  const save = async () => {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const p = await wevideoApi.updateProject(projectId, {
        title,
        clips: clips.map(({ mediaId, durationMs }) => ({ mediaId, durationMs })),
        resolution,
        timelineXml: showXml ? xml : null,
      });
      setProject(p);
      setClips(p.clips || []);
      setSaved(true);
      return true;
    } catch (e: any) {
      setError(e?.message || "Save failed");
      return false;
    } finally {
      setBusy(false);
    }
  };

  const render = async () => {
    if (!(await save())) return;
    setBusy(true);
    setError(null);
    try {
      const r = await wevideoApi.render(projectId, { resolution });
      setRenders((prev) => [r, ...prev]);
    } catch (e: any) {
      setError(e?.message || "Render failed to start");
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    if (!window.confirm("Delete this project and its renders?")) return;
    try {
      await wevideoApi.deleteProject(projectId);
      onDeleted();
    } catch (e: any) {
      setError(e?.message || "Delete failed");
    }
  };

  const move = (i: number, d: number) =>
    setClips((prev) => {
      const next = [...prev];
      const j = i + d;
      if (j < 0 || j >= next.length) return prev;
      [next[i], next[j]] = [next[j], next[i]];
      return next;
    });

  if (!project) {
    return (
      <div className="space-y-3">
        <button type="button" className={buttonClasses("ghost", "sm")} onClick={onBack}>
          ← All projects
        </button>
        <ErrorNote error={error} />
      </div>
    );
  }

  return (
    <section className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button type="button" className={buttonClasses("ghost", "sm")} onClick={onBack}>
          ← All projects
        </button>
        <button type="button" className={buttonClasses("ghost", "sm")} onClick={remove}>
          <Trash size={16} aria-hidden="true" /> Delete project
        </button>
      </div>

      <div className={`${panel} space-y-4`}>
        <div>
          <label htmlFor="wev-title" className="mb-1.5 block text-xs font-semibold text-text-primary">
            Title
          </label>
          <input id="wev-title" className="input-field" value={title} maxLength={200} onChange={(e) => setTitle(e.target.value)} />
        </div>

        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold text-text-primary">Clips (play in order)</h3>
            <select
              aria-label="Add media to the timeline"
              className="input-field !w-auto"
              value=""
              onChange={(e) => {
                const m = mediaById.get(e.target.value);
                if (m) setClips((prev) => [...prev, { mediaId: m.mediaId, durationMs: DEFAULT_CLIP_MS, kind: m.kind }]);
              }}
            >
              <option value="">+ Add media…</option>
              {readyMedia.map((m) => (
                <option key={m.mediaId} value={m.mediaId}>
                  {m.kind}: {m.filename}
                </option>
              ))}
            </select>
          </div>
          {clips.length === 0 ? (
            <p className="text-sm text-text-secondary">
              No clips yet. Videos and images play one after another; audio plays underneath.
            </p>
          ) : (
            <ol className="space-y-2">
              {clips.map((c, i) => {
                const m = mediaById.get(c.mediaId);
                return (
                  <li key={`${c.mediaId}-${i}`} className="flex flex-wrap items-center gap-2 rounded-ds-md border border-border-subtle bg-surface-0 p-2 text-sm">
                    <span className="w-6 text-right text-text-tertiary">{i + 1}.</span>
                    <span className="min-w-0 flex-1 truncate text-text-primary">
                      {m ? `${m.kind}: ${m.filename}` : "(deleted media)"}
                    </span>
                    <label className="flex items-center gap-1 text-xs text-text-secondary">
                      seconds
                      <input
                        type="number"
                        min={0.1}
                        max={3600}
                        step={0.1}
                        className="input-field !w-24"
                        value={c.durationMs / 1000}
                        onChange={(e) => {
                          const v = Math.round(parseFloat(e.target.value) * 1000);
                          setClips((prev) => prev.map((x, j) => (j === i ? { ...x, durationMs: Number.isFinite(v) ? v : 0 } : x)));
                        }}
                      />
                    </label>
                    <button type="button" className={buttonClasses("ghost", "sm")} onClick={() => move(i, -1)} aria-label="Move up">
                      <ArrowUp size={14} aria-hidden="true" />
                    </button>
                    <button type="button" className={buttonClasses("ghost", "sm")} onClick={() => move(i, 1)} aria-label="Move down">
                      <ArrowDown size={14} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      className={buttonClasses("ghost", "sm")}
                      onClick={() => setClips((prev) => prev.filter((_, j) => j !== i))}
                      aria-label="Remove clip"
                    >
                      <Trash size={14} aria-hidden="true" />
                    </button>
                  </li>
                );
              })}
            </ol>
          )}
        </div>

        <div>
          <label className="flex items-center gap-2 text-sm text-text-secondary">
            <input type="checkbox" checked={showXml} onChange={(e) => setShowXml(e.target.checked)} />
            Advanced: use a raw WeVideo timeline XML instead of the clip list
          </label>
          {showXml && (
            <div className="mt-2 space-y-1">
              <textarea
                aria-label="Timeline XML"
                className="input-field min-h-40 font-mono text-xs"
                value={xml}
                onChange={(e) => setXml(e.target.value)}
                placeholder={'<timeline version="1"><layers><layer><video src="media://MEDIA_ID" duration="5000"/></layer></layers></timeline>'}
              />
              <p className="text-xs text-text-secondary">
                Reference your library with <code>media://&lt;mediaId&gt;</code>; it is swapped for a private link at render time.
              </p>
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-end gap-3">
          <div>
            <label htmlFor="wev-res" className="mb-1.5 block text-xs font-semibold text-text-primary">
              Resolution
            </label>
            <select id="wev-res" className="input-field !w-auto" value={resolution} onChange={(e) => setResolution(e.target.value)}>
              {RESOLUTIONS.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
              {!RESOLUTIONS.includes(resolution) && <option value={resolution}>{resolution}</option>}
            </select>
          </div>
          <button type="button" className={buttonClasses("secondary", "md")} disabled={busy} onClick={save}>
            Save
          </button>
          <button type="button" className={buttonClasses("primary", "md")} disabled={busy} onClick={render}>
            {busy ? "Working…" : "Render video"}
          </button>
          {saved && !error && <span className="text-xs text-success">Saved</span>}
        </div>
        <ErrorNote error={error} />
      </div>

      <div className={panel}>
        <h3 className="mb-2 text-sm font-semibold text-text-primary">Renders</h3>
        {renders.length === 0 ? (
          <p className="text-sm text-text-secondary">No renders yet.</p>
        ) : (
          <ul>
            {renders.map((r) => (
              <RenderRow key={r.jobId} render={r} />
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

/* ── Projects list ────────────────────────────────────────────────── */

function Projects({ media }: { media: MediaItem[] }) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [openId, setOpenId] = useState<string | null>(null);
  const [newTitle, setNewTitle] = useState("");
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setProjects(await wevideoApi.listProjects());
    } catch (e: any) {
      setError(e?.message || "Could not load projects");
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  if (openId) {
    return (
      <ProjectDetail
        projectId={openId}
        media={media}
        onBack={() => {
          setOpenId(null);
          load();
        }}
        onDeleted={() => {
          setOpenId(null);
          load();
        }}
      />
    );
  }

  const create: React.FormEventHandler = async (e) => {
    e.preventDefault();
    setError(null);
    try {
      const p = await wevideoApi.createProject(newTitle.trim() || "Untitled project");
      setNewTitle("");
      setOpenId(p.projectId);
    } catch (err: any) {
      setError(err?.message || "Could not create project");
    }
  };

  return (
    <section className="space-y-4" aria-labelledby="wev-projects-heading">
      <h2 id="wev-projects-heading" className="font-heading text-[20px] font-semibold text-text-primary">
        Projects
      </h2>
      <form onSubmit={create} className="flex flex-wrap gap-2">
        <input
          className="input-field !w-auto flex-1"
          placeholder="New project title"
          aria-label="New project title"
          value={newTitle}
          maxLength={200}
          onChange={(e) => setNewTitle(e.target.value)}
        />
        <button type="submit" className={buttonClasses("primary", "md")}>
          Create project
        </button>
      </form>
      <ErrorNote error={error} />
      {projects.length === 0 ? (
        <p className="text-sm text-text-secondary">No projects yet.</p>
      ) : (
        <ul className="grid gap-3 sm:grid-cols-2">
          {projects.map((p) => (
            <li key={p.projectId}>
              <button
                type="button"
                onClick={() => setOpenId(p.projectId)}
                className={`${panel} block w-full text-left hover:bg-surface-3/50 ${focusRing}`}
              >
                <p className="font-semibold text-text-primary">{p.title}</p>
                <p className="text-xs text-text-secondary">
                  {(p.clips || []).length} clip{(p.clips || []).length === 1 ? "" : "s"} · {p.resolution} · updated{" "}
                  {new Date(p.updatedAt).toLocaleDateString()}
                </p>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/* ── Embedded editor ──────────────────────────────────────────────── */

function Editor() {
  const [session, setSession] = useState<{ loginUrl: string; editorUrl: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const open = async () => {
    setBusy(true);
    setError(null);
    try {
      const s = await wevideoApi.embedSession();
      // Redeem the one-time token so WeVideo sets its session cookie. The
      // response is opaque (no-cors); if the browser blocks third-party
      // cookies the iframe will show WeVideo's login -- use the new-tab link.
      await fetch(s.loginUrl, { credentials: "include", mode: "no-cors" }).catch(() => undefined);
      setSession(s);
    } catch (e: any) {
      setError(e?.message || "Could not start a WeVideo session");
    } finally {
      setBusy(false);
    }
  };

  const openInNewTab = async () => {
    // Login tokens are single-use, so mint a fresh one for the new tab.
    setError(null);
    const win = window.open("about:blank", "_blank");
    try {
      const s = await wevideoApi.embedSession();
      if (win) {
        win.opener = null;
        win.location.href = s.loginUrl;
      }
    } catch (e: any) {
      win?.close();
      setError(e?.message || "Could not start a WeVideo session");
    }
  };

  return (
    <section className="space-y-4" aria-labelledby="wev-editor-heading">
      <h2 id="wev-editor-heading" className="font-heading text-[20px] font-semibold text-text-primary">
        WeVideo editor
      </h2>
      <p className="text-sm text-text-secondary">
        Opens the full WeVideo editor signed in as you. Some browsers block the cookies an embedded editor needs; if the
        frame asks you to log in, open it in a new tab instead.
      </p>
      <div className="flex flex-wrap gap-2">
        <button type="button" className={buttonClasses("primary", "md")} disabled={busy} onClick={open}>
          {busy ? "Starting…" : session ? "Reconnect editor" : "Open editor here"}
        </button>
        <button type="button" className={buttonClasses("secondary", "md")} onClick={openInNewTab}>
          Open WeVideo in new tab
        </button>
      </div>
      <ErrorNote error={error} />
      {session && (
        <iframe
          title="WeVideo editor"
          src={session.editorUrl}
          allow="microphone; camera; fullscreen"
          allowFullScreen
          className="h-[75vh] min-h-[480px] w-full rounded-ds-lg border border-border-default bg-surface-0"
        />
      )}
    </section>
  );
}

/* ── Page ─────────────────────────────────────────────────────────── */

const WeVideoPage: React.FC = () => {
  const [status, setStatus] = useState<WeVideoStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>("projects");
  const [media, setMedia] = useState<MediaItem[]>([]);

  const loadMedia = useCallback(async () => {
    try {
      setMedia(await wevideoApi.listMedia());
    } catch {
      /* shown per-section */
    }
  }, []);

  useEffect(() => {
    wevideoApi
      .status()
      .then(setStatus)
      .catch((e) => setStatusError(e?.message || "Could not reach the WeVideo service"));
  }, []);

  useEffect(() => {
    if (status?.configured) loadMedia();
  }, [status, loadMedia]);

  return (
    <div className="space-y-6">
      <header className="space-y-1">
        <h1 className="font-heading text-[28px] font-semibold text-text-primary">WeVideo Studio</h1>
        <p className="text-sm text-text-secondary">Assemble clips, render MP4s, or jump into the full WeVideo editor.</p>
      </header>

      {statusError && <ErrorNote error={statusError} />}
      {!status && !statusError && (
        <div className="flex min-h-[20vh] items-center justify-center" role="status" aria-label="Loading">
          <div className="h-8 w-8 rounded-full border-2 border-accent border-t-transparent motion-safe:animate-spin" />
        </div>
      )}
      {status && !status.configured && (
        <div className={panel}>
          <p className="font-semibold text-text-primary">WeVideo isn't connected yet</p>
          <p className="text-sm text-text-secondary">
            An administrator needs to add the WeVideo partner API credentials before projects can be rendered. Check back soon.
          </p>
        </div>
      )}
      {status?.configured && (
        <>
          <Tabs value={tab} onChange={setTab} />
          {tab === "projects" && <Projects media={media} />}
          {tab === "media" && <MediaLibrary media={media} reload={loadMedia} />}
          {tab === "editor" && <Editor />}
        </>
      )}
    </div>
  );
};

export default WeVideoPage;
