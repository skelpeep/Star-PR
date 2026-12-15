import { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckSquare,
  Clock,
  Cpu,
  GitBranch,
  Search,
  ShieldCheck,
  ShieldX,
  Square,
} from "lucide-react";
import {
  ApiHttpError,
  apiClient,
  type PRRunItem,
  type PRRunTimeline,
} from "../api/client";
import {
  DecisionBadge,
  ModeBadge,
  RiskBadge,
  StatusBadge,
  TierBadge,
} from "../components/Badges";
import { DiffViewer } from "../components/DiffViewer";

interface ReplayViewProps {
  runs: PRRunItem[];
  selectedRunId: string | null;
  onSelectRun: (runId: string) => void;
  authVersion?: number;
  onAuthError?: (err: ApiHttpError) => void;
}

const STATE_PIPELINE = [
  "RECEIVED",
  "POLICY_EVAL",
  "REVIEWING",
  "STEWARD_FIXING",
  "DECIDING",
  "TERMINAL",
] as const;

export function ReplayView({
  runs,
  selectedRunId,
  onSelectRun,
  authVersion = 0,
  onAuthError,
}: ReplayViewProps) {
  const [riskFilter, setRiskFilter] = useState<string>("ALL");
  const [query, setQuery] = useState("");
  const [timeline, setTimeline] = useState<PRRunTimeline | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [checkedItems, setCheckedItems] = useState<Record<number, boolean>>({});

  const filteredRuns = runs.filter((r) => {
    if (riskFilter !== "ALL" && (r.risk_level ?? "UNCLASSIFIED") !== riskFilter) {
      return false;
    }
    if (query.trim()) {
      const q = query.toLowerCase();
      return (
        r.repo_full_name.toLowerCase().includes(q) ||
        r.title.toLowerCase().includes(q) ||
        String(r.pr_number).includes(q)
      );
    }
    return true;
  });

  const activeId =
    selectedRunId && filteredRuns.some((r) => r.id === selectedRunId)
      ? selectedRunId
      : (filteredRuns[0]?.id ?? null);

  useEffect(() => {
    if (!activeId) {
      setTimeline(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    setCheckedItems({});
    apiClient
      .getRunTimeline(activeId)
      .then((data) => {
        if (!cancelled) setTimeline(data);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiHttpError && (err.status === 401 || err.status === 403)) {
          onAuthError?.(err);
        }
        setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [activeId, authVersion, onAuthError]);

  const stageReached = (stage: string): boolean => {
    if (!timeline) return false;
    const actions = new Set(timeline.audit_logs.map((a) => a.action));
    const traceStages = new Set(timeline.traces.map((t) => t.stage));
    const currentStatus = timeline.run.status;

    if (stage === "RECEIVED") return true;
    if (stage === "POLICY_EVAL") {
      return (
        currentStatus === "POLICY_EVAL" ||
        actions.has("policy_evaluated") ||
        traceStages.has("POLICY_EVAL")
      );
    }
    if (stage === "REVIEWING") {
      return (
        currentStatus === "REVIEWING" ||
        actions.has("review_completed") ||
        traceStages.has("REVIEWING")
      );
    }
    if (stage === "STEWARD_FIXING") {
      return (
        currentStatus === "STEWARD_FIXING" ||
        timeline.run.steward_retries > 0 ||
        traceStages.has("STEWARD_FIXING") ||
        actions.has("steward_started") ||
        actions.has("steward_escalated") ||
        actions.has("steward_escalated_terminal") ||
        actions.has("guardrail_blocked") ||
        actions.has("steward_patch_verified")
      );
    }
    if (stage === "DECIDING") {
      return (
        currentStatus === "DECIDING" ||
        actions.has("decision_made") ||
        traceStages.has("DECIDING")
      );
    }
    if (stage === "TERMINAL") {
      return ["COMPLETED", "ESCALATE_TO_HUMAN", "FAILED"].includes(currentStatus);
    }
    return false;
  };

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
      {/* Left Run Selector */}
      <div className="space-y-3 lg:col-span-4">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-2.5 h-3.5 w-3.5 text-slate-400" />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter repo, PR #, or title..."
              className="w-full rounded-lg border border-slate-700 bg-slate-950 py-1.5 pl-8 pr-3 text-xs text-slate-100 placeholder:text-slate-500 focus:border-indigo-500 focus:outline-none"
            />
          </div>
          <div className="mt-3 flex flex-wrap gap-1.5">
            {["ALL", "LOW", "MEDIUM", "HIGH"].map((level) => (
              <button
                key={level}
                type="button"
                onClick={() => setRiskFilter(level)}
                className={`rounded-md px-2.5 py-1 text-[11px] font-medium transition ${
                  riskFilter === level
                    ? "bg-indigo-500 text-white"
                    : "bg-slate-800 text-slate-300 hover:bg-slate-700"
                }`}
              >
                {level}
              </button>
            ))}
          </div>
        </div>

        <div className="max-h-[70vh] space-y-2 overflow-y-auto pr-1">
          {filteredRuns.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-800 p-6 text-center text-xs text-slate-400">
              No matching PR runs.
            </div>
          ) : (
            filteredRuns.map((run) => {
              const selected = run.id === activeId;
              return (
                <button
                  key={run.id}
                  type="button"
                  onClick={() => onSelectRun(run.id)}
                  className={`w-full rounded-xl border p-3.5 text-left transition ${
                    selected
                      ? "border-indigo-500/70 bg-indigo-500/10"
                      : "border-slate-800 bg-slate-900/60 hover:border-slate-700"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-xs font-semibold text-sky-300">
                      {run.repo_full_name}#{run.pr_number}
                    </span>
                    <RiskBadge value={run.risk_level} />
                  </div>
                  <div className="mt-1 truncate text-xs text-white">
                    {run.title || "(untitled PR)"}
                  </div>
                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    <DecisionBadge value={run.decision} />
                    <ModeBadge value={run.mode} />
                    <span className="ml-auto font-mono text-[11px] text-slate-400">
                      {run.total_tokens} tok
                    </span>
                  </div>
                </button>
              );
            })
          )}
        </div>
      </div>

      {/* Right Detail Trajectory */}
      <div className="space-y-5 lg:col-span-8">
        {loading && (
          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-8 text-center text-xs text-slate-400">
            Loading PR trajectory...
          </div>
        )}

        {error && (
          <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 p-4 text-xs text-rose-200">
            Failed to load timeline: {error}
          </div>
        )}

        {!loading && !timeline && !error && (
          <div className="rounded-xl border border-dashed border-slate-800 p-10 text-center text-xs text-slate-400">
            Select a PR run on the left to inspect its multi-agent trajectory.
          </div>
        )}

        {timeline && (
          <>
            {/* Run Header */}
            <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex items-center gap-2 font-mono text-xs text-sky-300">
                    <span>
                      {timeline.run.repo_full_name}#{timeline.run.pr_number}
                    </span>
                    <span className="text-slate-600">·</span>
                    <span className="text-slate-400">Run {timeline.run.id.slice(0, 8)}</span>
                  </div>
                  <h2 className="mt-1 text-lg font-semibold text-white">
                    {timeline.run.title || "(untitled PR)"}
                  </h2>
                  <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-slate-400">
                    <span className="inline-flex items-center gap-1">
                      <GitBranch className="h-3.5 w-3.5" />
                      <code>{timeline.run.head_branch || "head"}</code> →{" "}
                      <code>{timeline.run.base_branch}</code>
                    </span>
                    <span>
                      Head: <code>{timeline.run.head_sha.slice(0, 10)}</code>
                    </span>
                    {timeline.run.base_sha && (
                      <span>
                        Policy Pin: <code>{timeline.run.base_sha.slice(0, 10)}</code>
                      </span>
                    )}
                    {timeline.ci_status?.state && (
                      <span>
                        Remote CI:{" "}
                        <strong className="text-slate-200">{timeline.ci_status.state}</strong> (
                        {timeline.ci_status.passed_checks ?? 0}/{timeline.ci_status.total_checks ?? 0})
                      </span>
                    )}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <ModeBadge value={timeline.run.mode} />
                  <RiskBadge value={timeline.run.risk_level} />
                  <DecisionBadge value={timeline.run.decision} />
                  <StatusBadge value={timeline.run.status} />
                </div>
              </div>

              {/* State Machine Stepper */}
              <div className="mt-5 grid grid-cols-2 gap-2 sm:grid-cols-6">
                {STATE_PIPELINE.map((stage) => {
                  const reached = stageReached(stage);
                  const isTerminalStatus = ["COMPLETED", "ESCALATE_TO_HUMAN", "FAILED"].includes(
                    timeline.run.status,
                  );
                  const displayLabel =
                    stage === "TERMINAL"
                      ? !isTerminalStatus
                        ? "FINAL"
                        : timeline.run.status === "ESCALATE_TO_HUMAN"
                          ? "ESCALATE"
                          : timeline.run.status
                      : stage.replace("_", " ");
                  const isEscalatedTerminal =
                    stage === "TERMINAL" && timeline.run.status === "ESCALATE_TO_HUMAN";
                  const isFailedTerminal =
                    stage === "TERMINAL" && timeline.run.status === "FAILED";

                  let pillCls = "border-slate-800 bg-slate-950/60 text-slate-500";
                  if (isEscalatedTerminal) {
                    pillCls = "border-rose-500/40 bg-rose-500/15 text-rose-200";
                  } else if (isFailedTerminal) {
                    pillCls = "border-red-500/50 bg-red-500/20 text-red-200";
                  } else if (reached) {
                    pillCls = "border-emerald-500/40 bg-emerald-500/10 text-emerald-200";
                  }

                  return (
                    <div
                      key={stage}
                      className={`rounded-lg border px-2.5 py-2 text-center text-[11px] font-semibold ${pillCls}`}
                    >
                      {displayLabel}
                    </div>
                  );
                })}
              </div>

              {/* Policy Reasons */}
              {timeline.policy_reasons.length > 0 && (
                <div className="mt-4 rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                  <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                    Policy Engine Evaluation
                  </div>
                  <ul className="mt-1.5 list-disc space-y-1 pl-4 text-xs text-slate-200">
                    {timeline.policy_reasons.map((r, i) => (
                      <li key={i}>{r}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>

            {/* Guardrail Alert + Discarded Diff */}
            {(timeline.guardrail_violations.length > 0 || timeline.discarded_diff_snapshot) && (
              <div className="space-y-3 rounded-xl border border-rose-500/35 bg-rose-950/20 p-5">
                <div className="flex items-center gap-2 text-sm font-semibold text-rose-200">
                  <ShieldX className="h-4 w-4 text-rose-400" />
                  <span>Anti-Cheat Guardrail Triggered — Steward Patch Discarded</span>
                </div>
                <div className="space-y-2">
                  {timeline.guardrail_violations.map((v, idx) => (
                    <div
                      key={idx}
                      className="rounded-lg border border-rose-500/20 bg-slate-950/70 p-3 text-xs"
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="rounded bg-rose-500/20 px-1.5 py-0.5 font-mono text-[11px] text-rose-200">
                          {v.category}
                        </span>
                        <span className="font-mono text-rose-300">{v.rule_id}</span>
                        <span className="font-mono text-slate-400">{v.file}</span>
                      </div>
                      <p className="mt-1 text-slate-200">{v.reason}</p>
                      {v.line_content && (
                        <code className="mt-1 block text-[11px] text-rose-300">
                          {v.line_content}
                        </code>
                      )}
                    </div>
                  ))}
                </div>
                {timeline.discarded_diff_snapshot && (
                  <DiffViewer diffText={timeline.discarded_diff_snapshot} />
                )}
              </div>
            )}

            {/* Human Deep Review Checklist */}
            {timeline.human_review_checklist.length > 0 && (
              <div className="rounded-xl border border-amber-500/30 bg-amber-950/15 p-5">
                <div className="flex items-center gap-2 text-sm font-semibold text-amber-200">
                  <AlertTriangle className="h-4 w-4 text-amber-400" />
                  <span>Human Deep Review Checklist (@CodeOwner)</span>
                </div>
                <div className="mt-3 space-y-2.5">
                  {timeline.human_review_checklist.map((item, idx) => {
                    const checked = Boolean(checkedItems[idx]);
                    return (
                      <button
                        key={idx}
                        type="button"
                        onClick={() =>
                          setCheckedItems((prev) => ({ ...prev, [idx]: !prev[idx] }))
                        }
                        className="flex w-full items-start gap-3 rounded-lg border border-amber-500/20 bg-slate-950/70 p-3 text-left transition hover:border-amber-500/40"
                      >
                        {checked ? (
                          <CheckSquare className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
                        ) : (
                          <Square className="mt-0.5 h-4 w-4 shrink-0 text-amber-300" />
                        )}
                        <div className="space-y-1 text-xs">
                          <div className="font-semibold text-white">{item.area}</div>
                          <div className={checked ? "text-slate-500 line-through" : "text-slate-200"}>
                            {item.question}
                          </div>
                          <div className="text-[11px] text-amber-300/80">{item.risk_reason}</div>
                          {item.files && item.files.length > 0 && (
                            <div className="flex flex-wrap gap-1 pt-0.5">
                              {item.files.map((f) => (
                                <span
                                  key={f}
                                  className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-sky-300"
                                >
                                  {f}
                                </span>
                              ))}
                            </div>
                          )}
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Agent Traces */}
            <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2 text-sm font-semibold text-white">
                  <Cpu className="h-4 w-4 text-indigo-400" />
                  <span>Agent Execution Traces ({timeline.traces.length})</span>
                </div>
                <span className="font-mono text-xs text-slate-400">
                  Total: {timeline.run.total_tokens.toLocaleString()} tok · $
                  {timeline.run.total_cost_usd.toFixed(5)}
                </span>
              </div>

              {timeline.traces.length === 0 ? (
                <div className="mt-3 text-xs text-slate-400">
                  No LLM traces recorded (resolved purely by deterministic policy/gates).
                </div>
              ) : (
                <div className="mt-4 space-y-3">
                  {timeline.traces.map((trace) => (
                    <div
                      key={trace.id}
                      className="rounded-lg border border-slate-800 bg-slate-950/70 p-3.5 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="font-semibold text-white">{trace.agent_name}</span>
                          <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[11px] text-slate-300">
                            {trace.stage}
                          </span>
                          {trace.model_tier && <TierBadge value={trace.model_tier} />}
                          {trace.model_name && (
                            <code className="text-[11px] text-slate-400">{trace.model_name}</code>
                          )}
                        </div>
                        <div className="flex items-center gap-3 font-mono text-[11px] text-slate-400">
                          <span>{trace.total_tokens} tok</span>
                          <span>${trace.cost_usd.toFixed(5)}</span>
                          <span className="inline-flex items-center gap-1">
                            <Clock className="h-3 w-3" />
                            {trace.latency_ms.toFixed(1)}ms
                          </span>
                        </div>
                      </div>
                      {trace.output_payload && (
                        <details className="mt-2">
                          <summary className="cursor-pointer text-[11px] text-indigo-300 hover:underline">
                            Inspect structured output
                          </summary>
                          <pre className="mt-2 max-h-48 overflow-auto rounded bg-slate-900 p-2.5 text-[11px] text-slate-300">
                            {JSON.stringify(trace.output_payload, null, 2)}
                          </pre>
                        </details>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Audit Log Stream */}
            <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
              <div className="flex items-center gap-2 text-sm font-semibold text-white">
                <ShieldCheck className="h-4 w-4 text-emerald-400" />
                <span>Immutable Audit Trail ({timeline.audit_logs.length})</span>
              </div>
              <div className="mt-4 space-y-2">
                {timeline.audit_logs.map((log) => (
                  <div
                    key={log.id}
                    className="rounded-lg border border-slate-800/80 bg-slate-950/60 px-3 py-2.5 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[11px] text-sky-300">
                          {log.actor}
                        </span>
                        <span className="font-mono font-medium text-white">{log.action}</span>
                        {log.decision && <DecisionBadge value={log.decision} />}
                      </div>
                      <span className="font-mono text-[11px] text-slate-500">
                        {new Date(log.created_at).toLocaleTimeString()}
                      </span>
                    </div>
                    {log.details && Object.keys(log.details).length > 0 && (
                      <details className="mt-1.5">
                        <summary className="cursor-pointer text-[11px] text-slate-400 hover:text-slate-200">
                          Details
                        </summary>
                        <pre className="mt-1.5 max-h-40 overflow-auto rounded bg-slate-900 p-2 text-[11px] text-slate-300">
                          {JSON.stringify(log.details, null, 2)}
                        </pre>
                      </details>
                    )}
                  </div>
                ))}
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
