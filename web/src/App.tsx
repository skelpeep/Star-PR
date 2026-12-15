import { useCallback, useEffect, useState } from "react";
import {
  FileCode2,
  GitPullRequest,
  KeyRound,
  LayoutDashboard,
  RefreshCw,
  ShieldCheck,
} from "lucide-react";
import {
  ApiHttpError,
  apiClient,
  getStoredApiToken,
  setStoredApiToken,
  type DashboardSummary,
  type PRRunItem,
} from "./api/client";
import { ModeBadge } from "./components/Badges";
import { DashboardView } from "./views/DashboardView";
import { PolicyEvalsView } from "./views/PolicyEvalsView";
import { ReplayView } from "./views/ReplayView";

type TabKey = "dashboard" | "replay" | "policy";

export default function App() {
  const [activeTab, setActiveTab] = useState<TabKey>("dashboard");
  const [windowDays, setWindowDays] = useState<number | null>(null);
  const [summary, setSummary] = useState<DashboardSummary | null>(null);
  const [runs, setRuns] = useState<PRRunItem[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [health, setHealth] = useState<{
    status: string;
    provider: string;
    default_mode: string;
  } | null>(null);
  const [loading, setLoading] = useState(true);
  const [authRequired, setAuthRequired] = useState(false);
  const [authVersion, setAuthVersion] = useState(0);
  const [showTokenBar, setShowTokenBar] = useState(false);
  const [tokenInput, setTokenInput] = useState(() => getStoredApiToken());
  const [apiError, setApiError] = useState<string | null>(null);

  const handleAuthError = useCallback((err: ApiHttpError) => {
    setAuthRequired(true);
    setShowTokenBar(true);
    setApiError(
      err.status === 401
        ? "Dashboard API requires a valid Bearer token (401 Unauthorized)."
        : "Current token lacks permission for this action (403 Forbidden).",
    );
  }, []);

  const loadData = useCallback(async () => {
    setLoading(true);
    setApiError(null);
    try {
      const h = await apiClient.getHealth();
      setHealth(h);

      const [s, r] = await Promise.all([
        apiClient.getDashboardSummary(windowDays),
        apiClient.listRuns({ days: windowDays, limit: 50 }),
      ]);
      setAuthRequired(false);
      setSummary(s);
      setRuns(r.items);
      setSelectedRunId((prev) =>
        prev && r.items.some((item) => item.id === prev) ? prev : (r.items[0]?.id ?? null),
      );
    } catch (err) {
      if (err instanceof ApiHttpError && (err.status === 401 || err.status === 403)) {
        handleAuthError(err);
      } else {
        setApiError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setLoading(false);
    }
  }, [windowDays, handleAuthError]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const handleSaveToken = () => {
    setStoredApiToken(tokenInput);
    setShowTokenBar(false);
    setAuthVersion((v) => v + 1);
    void loadData();
  };

  const handleOpenRun = (runId: string) => {
    setSelectedRunId(runId);
    setActiveTab("replay");
  };

  const navItems: { key: TabKey; label: string; icon: typeof LayoutDashboard }[] = [
    { key: "dashboard", label: "Governance Dashboard", icon: LayoutDashboard },
    { key: "replay", label: "PR Trajectory Replay", icon: GitPullRequest },
    { key: "policy", label: "Policy & Offline Evals", icon: FileCode2 },
  ];

  return (
    <div className="flex min-h-screen bg-slate-950 text-slate-100">
      {/* Sidebar */}
      <aside className="hidden w-64 shrink-0 border-r border-slate-800/80 bg-slate-950 p-5 md:flex md:flex-col">
        <div className="flex items-center gap-2.5">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-indigo-600/20 text-indigo-400 ring-1 ring-indigo-500/40">
            <ShieldCheck className="h-5 w-5" />
          </div>
          <div>
            <div className="text-sm font-bold tracking-tight text-white">MergeGate</div>
            <div className="text-[11px] text-slate-400">Multi-Agent PR Gatekeeper</div>
          </div>
        </div>

        <nav className="mt-8 flex-1 space-y-1">
          {navItems.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.key;
            return (
              <button
                key={item.key}
                type="button"
                onClick={() => setActiveTab(item.key)}
                className={`flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-xs font-medium transition ${
                  active
                    ? "bg-indigo-600/20 text-indigo-200 ring-1 ring-indigo-500/40"
                    : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
                }`}
              >
                <Icon className="h-4 w-4" />
                <span>{item.label}</span>
              </button>
            );
          })}
        </nav>

        <div className="space-y-2 rounded-lg border border-slate-800 bg-slate-900/60 p-3 text-[11px] text-slate-400">
          <div className="flex items-center justify-between">
            <span>Backend API</span>
            <span
              className={`font-semibold ${
                health?.status === "ok" ? "text-emerald-400" : "text-rose-400"
              }`}
            >
              {health?.status === "ok" ? "Connected" : "Offline"}
            </span>
          </div>
          {health && (
            <div className="flex items-center justify-between">
              <span>Provider: {health.provider}</span>
              <ModeBadge value={health.default_mode} />
            </div>
          )}
          <button
            type="button"
            onClick={() => setShowTokenBar((v) => !v)}
            className="flex w-full items-center justify-center gap-1.5 rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-[11px] text-slate-300 transition hover:bg-slate-800"
          >
            <KeyRound className="h-3 w-3 text-indigo-400" />
            <span>{getStoredApiToken() ? "Update API Token" : "Set API Token"}</span>
          </button>
        </div>
      </aside>

      {/* Main Content */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 bg-slate-950/90 px-6 py-4 backdrop-blur">
          <div>
            <h1 className="text-base font-semibold text-white">
              {navItems.find((n) => n.key === activeTab)?.label}
            </h1>
            <p className="text-xs text-slate-400">
              Separation of duties · Observe-first · Escalation-only risk grading
            </p>
          </div>
          <div className="flex items-center gap-2">
            {activeTab === "dashboard" && (
              <div className="flex items-center gap-1 rounded-lg border border-slate-800 bg-slate-900 p-0.5 text-[11px]">
                {[
                  { label: "All", value: null },
                  { label: "30d", value: 30 },
                  { label: "7d", value: 7 },
                ].map((opt) => (
                  <button
                    key={opt.label}
                    type="button"
                    onClick={() => setWindowDays(opt.value)}
                    className={`rounded-md px-2 py-1 font-medium transition ${
                      windowDays === opt.value
                        ? "bg-indigo-600 text-white"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
            )}
            <div className="flex gap-1 md:hidden">
              {navItems.map((item) => (
                <button
                  key={item.key}
                  type="button"
                  onClick={() => setActiveTab(item.key)}
                  className={`rounded-md px-2.5 py-1 text-xs ${
                    activeTab === item.key
                      ? "bg-indigo-600 text-white"
                      : "bg-slate-800 text-slate-300"
                  }`}
                >
                  {item.label.split(" ")[0]}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={() => void loadData()}
              disabled={loading}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-slate-800 disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              Refresh
            </button>
          </div>
        </header>

        <main className="flex-1 p-6">
          {(showTokenBar || authRequired) && (
            <div className="mb-5 flex flex-wrap items-center gap-2 rounded-xl border border-indigo-500/35 bg-indigo-950/25 p-4 text-xs">
              <KeyRound className="h-4 w-4 text-indigo-400" />
              <span className="font-medium text-indigo-200">Console Bearer Token:</span>
              <input
                type="password"
                value={tokenInput}
                onChange={(e) => setTokenInput(e.target.value)}
                placeholder="Paste MERGEGATE_DASHBOARD_API_TOKEN..."
                className="min-w-64 flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-xs text-slate-100 focus:border-indigo-500 focus:outline-none"
              />
              <button
                type="button"
                onClick={handleSaveToken}
                className="rounded-lg bg-indigo-600 px-3 py-1.5 font-semibold text-white hover:bg-indigo-500"
              >
                Authenticate
              </button>
            </div>
          )}

          {apiError && (
            <div className="mb-5 rounded-xl border border-amber-500/30 bg-amber-500/10 p-4 text-xs text-amber-200">
              {apiError}
            </div>
          )}

          {activeTab === "dashboard" && (
            <DashboardView
              summary={summary}
              recentRuns={runs}
              loading={loading}
              onSelectRun={handleOpenRun}
            />
          )}
          {activeTab === "replay" && (
            <ReplayView
              runs={runs}
              selectedRunId={selectedRunId}
              onSelectRun={(id) => setSelectedRunId(id)}
              authVersion={authVersion}
              onAuthError={handleAuthError}
            />
          )}
          {activeTab === "policy" && (
            <PolicyEvalsView
              authVersion={authVersion}
              onAuthError={handleAuthError}
            />
          )}
        </main>
      </div>
    </div>
  );
}
