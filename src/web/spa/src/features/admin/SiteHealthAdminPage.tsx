import React, { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowsClockwise } from "@phosphor-icons/react";
import { useAuth, hasRole } from "../../shell/AuthContext";
import { AdminPageHeader } from "./AdminPageHeader";
import { fetchWithAuth } from "../../utils/api";
import { checkedAgo, daysSince } from "../../utils/relativeDays";
import { Alert } from "../../components";

function getApiBaseUrl(): string | null {
  if (typeof window === "undefined") return null;
  const raw = (window as any).API_BASE_URL as string | undefined;
  return raw ? raw.replace(/\/$/, "") : null;
}

type HealthStatus = "ok" | "warn" | "offline";
/** Display bucket: a row with no status, or whose URL changed since the last check, is "unchecked". */
type Bucket = HealthStatus | "unchecked";

interface HealthSite {
  id: string;
  title: string;
  url: string;
  status: HealthStatus | null;
  reason: string | null;
  httpStatus: number | null;
  finalUrl: string | null;
  latencyMs: number | null;
  checkedAt: string | null;
  changedAt: string | null;
  failCount: number;
  urlChanged: boolean;
}

interface LastRun {
  startedAt: string;
  finishedAt: string;
  checked: number;
  ok: number;
  warn: number;
  offline: number;
  batchSize: number;
  totalSites: number;
  suspect: boolean;
  stoppedEarly: boolean;
}

interface HealthResponse {
  summary: Record<Bucket | "total", number>;
  lastRun: LastRun | null;
  sites: HealthSite[];
}

function bucketOf(s: HealthSite): Bucket {
  if (s.urlChanged || !s.status) return "unchecked";
  return s.status;
}

const BUCKET_ORDER: Record<Bucket, number> = { offline: 0, warn: 1, unchecked: 2, ok: 3 };

const BUCKET_META: Record<Bucket, { label: string; dot: string; chip: string }> = {
  offline: { label: "Offline", dot: "bg-danger", chip: "border-danger/60 text-danger" },
  warn: { label: "Warn", dot: "bg-warning", chip: "border-warning/60 text-warning" },
  ok: { label: "OK", dot: "bg-success", chip: "border-success/60 text-success" },
  unchecked: { label: "Unchecked", dot: "bg-text-tertiary", chip: "border-border-default text-text-secondary" },
};

function computeSummary(sites: HealthSite[]): HealthResponse["summary"] {
  const summary = { ok: 0, warn: 0, offline: 0, unchecked: 0, total: sites.length };
  for (const s of sites) summary[bucketOf(s)] += 1;
  return summary;
}

function sortWorstFirst(a: HealthSite, b: HealthSite): number {
  const byBucket = BUCKET_ORDER[bucketOf(a)] - BUCKET_ORDER[bucketOf(b)];
  if (byBucket !== 0) return byBucket;
  // Oldest check first; never-checked rows sort before any dated row.
  const ta = a.checkedAt ? Date.parse(a.checkedAt) || 0 : 0;
  const tb = b.checkedAt ? Date.parse(b.checkedAt) || 0 : 0;
  if (ta !== tb) return ta - tb;
  return (a.title || a.url).localeCompare(b.title || b.url);
}

function agoPhrase(iso?: string | null): string {
  const days = daysSince(iso);
  if (days === null) return "at an unknown time";
  if (days === 0) return "today";
  if (days === 1) return "yesterday";
  return `${days} days ago`;
}

function formatLocal(iso?: string | null): string | undefined {
  if (!iso) return undefined;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? undefined : new Date(t).toLocaleString();
}

async function errorText(resp: Response): Promise<string> {
  const t = await resp.text().catch(() => "");
  try {
    const j = JSON.parse(t);
    if (j?.error) return String(j.error);
  } catch { /* not JSON */ }
  return t || `HTTP ${resp.status}`;
}

const StatusDot: React.FC<{ bucket: Bucket }> = ({ bucket }) => {
  const meta = BUCKET_META[bucket];
  return (
    <span className="inline-flex items-center gap-1.5 text-xs font-medium text-text-primary">
      <span className={`h-2.5 w-2.5 shrink-0 rounded-full ${meta.dot}`} aria-hidden="true" />
      {meta.label}
    </span>
  );
};

const SiteHealthAdminPage: React.FC = () => {
  const { user } = useAuth();
  const canAccess = hasRole(user ?? null, "superadmin");

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [forbidden, setForbidden] = useState(false);
  const [sites, setSites] = useState<HealthSite[]>([]);
  const [lastRun, setLastRun] = useState<LastRun | null>(null);
  const [filter, setFilter] = useState<Bucket | "all">("all");
  const [search, setSearch] = useState("");
  const [recheckingIds, setRecheckingIds] = useState<Set<string>>(new Set());
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});

  const load = async () => {
    const apiBase = getApiBaseUrl();
    if (!apiBase) {
      setError("API URL not set.");
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    setForbidden(false);
    try {
      const resp = await fetchWithAuth(`${apiBase}/admin/site-health`);
      if (resp.status === 403) {
        setForbidden(true);
        return;
      }
      if (!resp.ok) throw new Error(await errorText(resp));
      const data = (await resp.json()) as Partial<HealthResponse>;
      setSites(Array.isArray(data.sites) ? data.sites : []);
      setLastRun(data.lastRun ?? null);
    } catch (e: any) {
      setError(e?.message ?? "Failed to load site health.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (canAccess) load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canAccess]);

  const recheck = async (siteId: string) => {
    const apiBase = getApiBaseUrl();
    if (!apiBase) return;
    setRecheckingIds((prev) => new Set(prev).add(siteId));
    setRowErrors((prev) => {
      const { [siteId]: _drop, ...rest } = prev;
      return rest;
    });
    try {
      const resp = await fetchWithAuth(`${apiBase}/admin/site-health/check`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ siteId }),
      });
      if (resp.status === 403) throw new Error("Superadmin only");
      if (!resp.ok) throw new Error(await errorText(resp));
      const { site: row } = (await resp.json()) as { site: HealthSite };
      setSites((prev) => prev.map((s) => (s.id === siteId ? { ...s, ...row, id: siteId } : s)));
    } catch (e: any) {
      setRowErrors((prev) => ({ ...prev, [siteId]: e?.message ?? "Recheck failed." }));
    } finally {
      setRecheckingIds((prev) => {
        const next = new Set(prev);
        next.delete(siteId);
        return next;
      });
    }
  };

  // Summary is recomputed client-side so rechecks are reflected immediately.
  const summary = useMemo(() => computeSummary(sites), [sites]);

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    return sites
      .filter((s) => filter === "all" || bucketOf(s) === filter)
      .filter((s) => !q || (s.title || "").toLowerCase().includes(q) || (s.url || "").toLowerCase().includes(q))
      .sort(sortWorstFirst);
  }, [sites, filter, search]);

  if (!canAccess || forbidden) {
    return (
      <div className="space-y-4">
        <p className="text-sm text-text-secondary">Superadmin only</p>
      </div>
    );
  }

  const chips: { id: Bucket | "all"; label: string; count: number; cls: string; dot?: string }[] = [
    { id: "all", label: "All", count: summary.total, cls: "border-border-default text-text-primary" },
    ...(["offline", "warn", "ok", "unchecked"] as Bucket[]).map((b) => ({
      id: b,
      label: BUCKET_META[b].label,
      count: summary[b],
      cls: BUCKET_META[b].chip,
      dot: BUCKET_META[b].dot,
    })),
  ];

  return (
    <div className="space-y-6">
      <AdminPageHeader
        title="Site health"
        description="Uptime checks for every site URL."
        actions={
          <button
            type="button"
            onClick={load}
            disabled={loading}
            className="btn-secondary text-sm !px-3 !py-1.5 inline-flex items-center gap-1.5 disabled:opacity-50"
          >
            <ArrowsClockwise className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
            Refresh
          </button>
        }
      />

      {error && <Alert variant="error">{error}</Alert>}

      {loading && sites.length === 0 ? (
        <p className="text-sm text-text-tertiary">Loading…</p>
      ) : (
        <>
          {/* Summary chips double as filters */}
          <div className="flex flex-wrap gap-2" role="group" aria-label="Filter by status">
            {chips.map((c) => {
              const active = filter === c.id;
              return (
                <button
                  key={c.id}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setFilter(c.id)}
                  className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-semibold transition-colors ${c.cls} ${
                    active ? "bg-surface-3 ring-2 ring-accent" : "bg-surface-1 hover:bg-surface-2"
                  }`}
                >
                  {c.dot && <span className={`h-2 w-2 rounded-full ${c.dot}`} aria-hidden="true" />}
                  {c.id === "all" ? `All · Total ${c.count}` : `${c.label} ${c.count}`}
                </button>
              );
            })}
          </div>

          {/* Last run */}
          <div className="space-y-2 text-sm text-text-secondary">
            {lastRun ? (
              <p title={formatLocal(lastRun.finishedAt || lastRun.startedAt)}>
                Last run {agoPhrase(lastRun.finishedAt || lastRun.startedAt)} — checked {lastRun.checked} of{" "}
                {lastRun.totalSites} (batch {lastRun.batchSize})
                {lastRun.stoppedEarly && <span className="text-text-tertiary"> · stopped early</span>}
              </p>
            ) : (
              <p>No runs yet — the checker runs daily at 07:00 UTC.</p>
            )}
            {lastRun?.suspect && (
              <p className="rounded-lg border border-warning/60 bg-warning/10 px-3 py-2 text-warning">
                Last run looked like a checker-side network problem; failures in it were not counted.
              </p>
            )}
          </div>

          <input
            aria-label="Search sites"
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search by title or URL…"
            className="input-field w-full sm:max-w-md"
          />

          {visible.length === 0 ? (
            <p className="text-sm text-text-tertiary">
              {sites.length === 0 ? "No sites yet." : "No sites match."}
            </p>
          ) : (
            <ul className="space-y-2">
              {visible.map((s) => {
                const bucket = bucketOf(s);
                const busy = recheckingIds.has(s.id);
                const rowError = rowErrors[s.id];
                const detail = [s.reason, s.httpStatus != null ? `HTTP ${s.httpStatus}` : null]
                  .filter(Boolean)
                  .join(" · ");
                return (
                  <li
                    key={s.id}
                    className="rounded-lg border border-border-default bg-surface-1 px-3 py-3 text-sm"
                  >
                    <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                          <StatusDot bucket={bucket} />
                          <Link
                            to={`/admin/sites/edit/${encodeURIComponent(s.id)}`}
                            className="min-w-0 truncate font-medium text-text-primary hover:underline"
                          >
                            {s.title || s.url || s.id}
                          </Link>
                          {s.urlChanged && (
                            <span className="rounded-full border border-border-default bg-surface-3 px-2 py-0.5 text-[11px] font-medium text-text-secondary">
                              URL changed — pending
                            </span>
                          )}
                        </div>
                        {s.url && (
                          <a
                            href={s.url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="block truncate font-mono text-xs text-text-tertiary hover:text-text-primary"
                          >
                            {s.url}
                          </a>
                        )}
                        {s.finalUrl && s.finalUrl !== s.url && (
                          <p className="truncate font-mono text-xs text-text-tertiary">→ {s.finalUrl}</p>
                        )}
                        <p className="flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-text-secondary">
                          {detail && <span>{detail}</span>}
                          {s.latencyMs != null && <span>{Math.round(s.latencyMs)} ms</span>}
                          {s.failCount > 0 && (
                            <span>
                              {s.failCount} consecutive fail{s.failCount === 1 ? "" : "s"}
                            </span>
                          )}
                          <span className="text-text-tertiary" title={formatLocal(s.checkedAt)}>
                            {checkedAgo(s.checkedAt)}
                          </span>
                        </p>
                        {rowError && <p className="text-xs text-danger">{rowError}</p>}
                      </div>
                      <button
                        type="button"
                        onClick={() => recheck(s.id)}
                        disabled={busy}
                        aria-busy={busy}
                        className="btn-secondary text-xs !px-3 !py-1.5 inline-flex items-center justify-center gap-1.5 self-start disabled:opacity-50 shrink-0"
                      >
                        <ArrowsClockwise className={`h-3.5 w-3.5 ${busy ? "animate-spin" : ""}`} aria-hidden="true" />
                        {busy ? "Checking…" : "Recheck"}
                      </button>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
    </div>
  );
};

export default SiteHealthAdminPage;
