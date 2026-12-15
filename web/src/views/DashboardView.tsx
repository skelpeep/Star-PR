import {
  Activity,
  ArrowUpRight,
  CheckCircle2,
  Coins,
  ShieldAlert,
} from "lucide-react";
import type { DashboardSummary, PRRunItem } from "../api/client";
import { DecisionBadge, ModeBadge, RiskBadge, StatusBadge } from "../components/Badges";

interface DashboardViewProps {
  summary: DashboardSummary | null;
  recentRuns: PRRunItem[];
  loading: boolean;
  onSelectRun: (runId: string) => void;
}

function formatPct(rate: number): string {
  return `${(rate * 100).toFixed(1)}%`;
}

function formatTime(iso: string): string {
  try {
    return new Date(iso).toLocaleString();
  } catch {
    return iso;
  }
}

export function DashboardView({
  summary,
  recentRuns,
  loading,
  onSelectRun,
}: DashboardViewProps) {
  if (loading && !summary) {
    return (
      <div className="flex h-64 items-center justify-center text-sm text-slate-400">
        Loading governance metrics...
      </div>
    );
  }

  const total = summary?.total_runs ?? 0;
  const riskDist = summary?.risk_distribution ?? { LOW: 0, MEDIUM: 0, HIGH: 0, UNCLASSIFIED: 0 };
  const decDist = summary?.decision_distribution ?? {
    AUTO_APPROVE: 0,
    REQUEST_CHANGES: 0,
    ESCALATE_TO_HUMAN: 0,
    PENDING: 0,
  };
  const modeDist = summary?.mode_distribution ?? { observe: 0, enforce: 0 };

  const riskRows = [
    { key: "LOW", label: "LOW (Auto-Eligible)", color: "bg-emerald-500", count: riskDist.LOW ?? 0 },
    {
      key: "MEDIUM",
      label: "MEDIUM (Standard / Auto w/ CI)",
      color: "bg-amber-500",
      count: riskDist.MEDIUM ?? 0,
    },
    {
      key: "HIGH",
      label: "HIGH (Mandatory Human Gate)",
      color: "bg-rose-500",
      count: riskDist.HIGH ?? 0,
    },
    ...((riskDist.UNCLASSIFIED ?? 0) > 0
      ? [
          {
            key: "UNCLASSIFIED",
            label: "UNCLASSIFIED (In Progress / Failed)",
            color: "bg-slate-500",
            count: riskDist.UNCLASSIFIED ?? 0,
          },
        ]
      : []),
  ];

  const decisionRows = [
    { key: "AUTO_APPROVE", label: "AUTO_APPROVE", color: "bg-emerald-500", count: decDist.AUTO_APPROVE ?? 0 },
    {
      key: "REQUEST_CHANGES",
      label: "REQUEST_CHANGES",
      color: "bg-orange-500",
      count: decDist.REQUEST_CHANGES ?? 0,
    },
    {
      key: "ESCALATE_TO_HUMAN",
      label: "ESCALATE_TO_HUMAN",
      color: "bg-rose-500",
      count: decDist.ESCALATE_TO_HUMAN ?? 0,
    },
    { key: "PENDING", label: "PENDING", color: "bg-slate-500", count: decDist.PENDING ?? 0 },
  ];

  return (
    <div className="space-y-6">
      {/* KPI Cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>TOTAL PR RUNS</span>
            <Activity className="h-4 w-4 text-sky-400" />
          </div>
          <div className="mt-2 text-3xl font-semibold text-white">{total}</div>
          <div className="mt-2 flex items-center gap-2 text-xs text-slate-400">
            <span>Observe: {modeDist.observe ?? 0}</span>
            <span>·</span>
            <span>Enforce: {modeDist.enforce ?? 0}</span>
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>AUTO-APPROVE RATE</span>
            <CheckCircle2 className="h-4 w-4 text-emerald-400" />
          </div>
          <div className="mt-2 text-3xl font-semibold text-emerald-300">
            {formatPct(summary?.auto_approve_rate ?? 0)}
          </div>
          <div className="mt-2 text-xs text-slate-400">
            {decDist.AUTO_APPROVE ?? 0} PR(s) eligible for automated sign-off
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>HUMAN ESCALATIONS</span>
            <ShieldAlert className="h-4 w-4 text-rose-400" />
          </div>
          <div className="mt-2 text-3xl font-semibold text-rose-300">
            {summary?.escalated_runs ?? 0}
          </div>
          <div className="mt-2 text-xs text-slate-400">
            {formatPct(summary?.human_escalation_rate ?? 0)} escalated to @CodeOwner
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex items-center justify-between text-xs font-medium text-slate-400">
            <span>TOKEN &amp; COST AUDIT</span>
            <Coins className="h-4 w-4 text-indigo-400" />
          </div>
          <div className="mt-2 text-3xl font-semibold text-white">
            {(summary?.total_tokens ?? 0).toLocaleString()}
          </div>
          <div className="mt-2 text-xs text-slate-400">
            Est. ${(summary?.total_cost_usd ?? 0).toFixed(4)} total · avg{" "}
            {summary?.avg_tokens_per_run ?? 0} tok/PR
          </div>
        </div>
      </div>

      {/* Risk & Decision Charts */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="text-sm font-semibold text-white">Risk Tier Distribution</h2>
          <p className="mt-0.5 text-xs text-slate-400">
            Deterministic rules + escalation-only semantic classification
          </p>
          <div className="mt-5 space-y-4">
            {riskRows.map((row) => {
              const pct = total > 0 ? Math.round((row.count / total) * 100) : 0;
              return (
                <div key={row.key}>
                  <div className="mb-1.5 flex items-center justify-between text-xs">
                    <span className="font-medium text-slate-200">{row.label}</span>
                    <span className="text-slate-400">
                      {row.count} ({pct}%)
                    </span>
                  </div>
                  <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-800">
                    <div
                      className={`h-full rounded-full transition-all ${row.color}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="text-sm font-semibold text-white">Approval Gatekeeper Outcomes</h2>
          <p className="mt-0.5 text-xs text-slate-400">
            Separation of duties: Steward never approves; Approver never edits
          </p>
          <div className="mt-5 space-y-4">
            {decisionRows.map((row) => {
              const pct = total > 0 ? Math.round((row.count / total) * 100) : 0;
              return (
                <div key={row.key}>
                  <div className="mb-1.5 flex items-center justify-between text-xs">
                    <span className="font-medium text-slate-200">{row.label}</span>
                    <span className="text-slate-400">
                      {row.count} ({pct}%)
                    </span>
                  </div>
                  <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-800">
                    <div
                      className={`h-full rounded-full transition-all ${row.color}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {/* Repositories Table */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <h2 className="text-sm font-semibold text-white">Connected Repositories</h2>
        <p className="mt-0.5 text-xs text-slate-400">
          Governance mode and automation coverage per repository
        </p>
        {!summary || summary.repositories.length === 0 ? (
          <div className="mt-4 rounded-lg border border-dashed border-slate-800 p-6 text-center text-xs text-slate-400">
            No PR runs recorded yet. Send a GitHub webhook to <code>POST /webhooks/github</code> or
            run the shadow backtest in the Policy &amp; Evals tab.
          </div>
        ) : (
          <div className="mt-4 overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-800 text-slate-400">
                <tr>
                  <th className="py-2 pr-4 font-medium">Repository</th>
                  <th className="py-2 pr-4 font-medium">Mode</th>
                  <th className="py-2 pr-4 font-medium">Runs</th>
                  <th className="py-2 pr-4 font-medium">Auto-Approved</th>
                  <th className="py-2 pr-4 font-medium">Changes Req.</th>
                  <th className="py-2 pr-4 font-medium">Escalated</th>
                  <th className="py-2 font-medium">Last Run</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70 text-slate-200">
                {summary.repositories.map((repo) => (
                  <tr key={repo.repo_full_name} className="hover:bg-slate-800/30">
                    <td className="py-2.5 pr-4 font-mono text-sky-300">{repo.repo_full_name}</td>
                    <td className="py-2.5 pr-4">
                      <ModeBadge value={repo.latest_mode} />
                    </td>
                    <td className="py-2.5 pr-4">{repo.total_runs}</td>
                    <td className="py-2.5 pr-4 text-emerald-300">{repo.auto_approved}</td>
                    <td className="py-2.5 pr-4 text-orange-300">{repo.changes_requested}</td>
                    <td className="py-2.5 pr-4 text-rose-300">{repo.escalated}</td>
                    <td className="py-2.5 text-slate-400">{formatTime(repo.last_run_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Recent PR Runs */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-sm font-semibold text-white">Recent PR Governance Runs</h2>
            <p className="mt-0.5 text-xs text-slate-400">
              Click any run to inspect its full multi-agent trajectory, traces, and audit logs
            </p>
          </div>
        </div>

        {recentRuns.length === 0 ? (
          <div className="mt-4 rounded-lg border border-dashed border-slate-800 p-6 text-center text-xs text-slate-400">
            No PR runs yet.
          </div>
        ) : (
          <div className="mt-4 overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-800 text-slate-400">
                <tr>
                  <th className="py-2 pr-4 font-medium">PR</th>
                  <th className="py-2 pr-4 font-medium">Mode</th>
                  <th className="py-2 pr-4 font-medium">Risk</th>
                  <th className="py-2 pr-4 font-medium">Decision</th>
                  <th className="py-2 pr-4 font-medium">Status</th>
                  <th className="py-2 pr-4 font-medium text-right">Tokens</th>
                  <th className="py-2 font-medium text-right">Inspect</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70 text-slate-200">
                {recentRuns.map((run) => (
                  <tr
                    key={run.id}
                    onClick={() => onSelectRun(run.id)}
                    className="cursor-pointer transition hover:bg-slate-800/40"
                  >
                    <td className="py-3 pr-4">
                      <div className="font-medium text-white">
                        {run.repo_full_name}#{run.pr_number}
                      </div>
                      <div className="mt-0.5 max-w-md truncate text-slate-400">
                        {run.title || "(untitled PR)"} · @{run.author || "unknown"}
                      </div>
                    </td>
                    <td className="py-3 pr-4">
                      <ModeBadge value={run.mode} />
                    </td>
                    <td className="py-3 pr-4">
                      <RiskBadge value={run.risk_level} />
                    </td>
                    <td className="py-3 pr-4">
                      <DecisionBadge value={run.decision} />
                    </td>
                    <td className="py-3 pr-4">
                      <StatusBadge value={run.status} />
                    </td>
                    <td className="py-3 pr-4 text-right font-mono text-slate-300">
                      {run.total_tokens.toLocaleString()}
                    </td>
                    <td className="py-3 text-right">
                      <span className="inline-flex items-center gap-1 text-indigo-300">
                        Replay <ArrowUpRight className="h-3.5 w-3.5" />
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
