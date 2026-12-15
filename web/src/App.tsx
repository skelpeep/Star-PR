import { useCallback, useEffect, useState } from "react";
import {
  FileCode2,
  GitPullRequest,
  LayoutDashboard,
  RefreshCw,
  ShieldCheck,
} from "lucide-react";
import { apiClient, type DashboardSummary, type PRRunItem } from "./api/client";
import { ModeBadge } from "./components/Badges";
import { DashboardView } from "./views/DashboardView";
import { PolicyEvalsView } from "./views/PolicyEvalsView";
import { ReplayView } from "./views/ReplayView";

type TabKey = "dashboard" | "replay" | "policy";

export default function App() {
  const [activeTab, setActiveTab] = useState<TabKey>("dashboard");
  const [summary, setSummary] = useState<DashboardSummary | null>(null);
  const [runs, setRuns] = useState<PRRunItem[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [health, setHealth] = useState<{
    status: string;
    provider: string;
    default_mode: string;
  } | null>(null);
  const [loading, setLoading] = useState(true);
  const [apiError, setApiError] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    setApiError(null);
    try {
      const [h, s, r] = await Promise.all([
        apiClient.getHealth(),
        apiClient.getDashboardSummary(),
        apiClient.listRuns({ limit: 50 }),
      ]);
      setHealth(h);
      setSummary(s);
      setRuns(r.items);
      setSelectedRunId((prev) => prev ?? r.items[0]?.id ?? null);
    } catch (err) {
      setApiError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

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

        <div className="rounded-lg border border-slate-800 bg-slate-900/60 p-3 text-[11px] text-slate-400">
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
            <div className="mt-2 flex items-center justify-between">
              <span>Provider: {health.provider}</span>
              <ModeBadge value={health.default_mode} />
            </div>
          )}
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
            {/* Mobile tab switcher */}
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
          {apiError && (
            <div className="mb-5 rounded-xl border border-amber-500/30 bg-amber-500/10 p-4 text-xs text-amber-200">
              Unable to reach MergeGate FastAPI backend ({apiError}). Start it with{" "}
              <code>uvicorn app.main:app --reload</code> to view live data.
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
            />
          )}
          {activeTab === "policy" && <PolicyEvalsView />}
        </main>
      </div>
    </div>
  );
}
