import { useEffect, useState } from "react";
import { AlertCircle, CheckCircle2, Play, Shield, Sparkles } from "lucide-react";
import {
  ApiHttpError,
  apiClient,
  type EvalSummaryReport,
  type PolicyValidateResponse,
} from "../api/client";
import { DecisionBadge, RiskBadge } from "../components/Badges";

interface PolicyEvalsViewProps {
  authVersion?: number;
  onAuthError?: (err: ApiHttpError) => void;
}

export function PolicyEvalsView({ authVersion = 0, onAuthError }: PolicyEvalsViewProps) {
  const [yamlText, setYamlText] = useState("");
  const [sourceLabel, setSourceLabel] = useState(
    ".pr-policy.example.yaml (local example template)",
  );
  const [immutablePaths, setImmutablePaths] = useState<string[]>([".pr-policy.yaml"]);
  const [serverFloor, setServerFloor] = useState<boolean>(true);
  const [validation, setValidation] = useState<PolicyValidateResponse | null>(null);
  const [evalReport, setEvalReport] = useState<EvalSummaryReport | null>(null);
  const [validating, setValidating] = useState(false);
  const [runningEval, setRunningEval] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    Promise.allSettled([
      apiClient.getPolicyExample(),
      apiClient.getLatestEvalReport(),
    ]).then(([policyResult, evalResult]) => {
      if (cancelled) return;
      let firstError: unknown = null;

      if (policyResult.status === "fulfilled") {
        const policyEx = policyResult.value;
        setYamlText(policyEx.raw_yaml);
        setSourceLabel(policyEx.source_label);
        setImmutablePaths(policyEx.immutable_high_risk_paths);
        setServerFloor(policyEx.server_enforce_forbid_test_deletion);
      } else {
        firstError = policyResult.reason;
      }

      if (evalResult.status === "fulfilled") {
        setEvalReport(evalResult.value);
      } else if (
        !(evalResult.reason instanceof ApiHttpError && evalResult.reason.status === 404)
      ) {
        firstError = firstError ?? evalResult.reason;
      }

      if (firstError instanceof ApiHttpError && (firstError.status === 401 || firstError.status === 403)) {
        onAuthError?.(firstError);
        setError(firstError.message);
      } else if (firstError) {
        setError(firstError instanceof Error ? firstError.message : String(firstError));
      }
    });
    return () => {
      cancelled = true;
    };
  }, [authVersion, onAuthError]);

  const handleValidate = async () => {
    setValidating(true);
    setError(null);
    try {
      const res = await apiClient.validatePolicy(yamlText);
      setValidation(res);
    } catch (err) {
      if (err instanceof ApiHttpError && (err.status === 401 || err.status === 403)) {
        onAuthError?.(err);
      }
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setValidating(false);
    }
  };

  const handleRunBacktest = async () => {
    setRunningEval(true);
    setError(null);
    try {
      const val = await apiClient.validatePolicy(yamlText);
      setValidation(val);
      if (!val.valid) return;
      const report = await apiClient.runShadowEval(yamlText);
      setEvalReport(report);
    } catch (err) {
      if (err instanceof ApiHttpError && (err.status === 401 || err.status === 403)) {
        onAuthError?.(err);
      }
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunningEval(false);
    }
  };

  return (
    <div className="grid grid-cols-1 gap-6 xl:grid-cols-12">
      {/* Left: Policy Editor & Validator */}
      <div className="space-y-4 xl:col-span-5">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-white">
                Policy Sandbox (Example Template)
              </h2>
              <p className="mt-0.5 text-xs text-slate-400">
                Local example template for syntax validation &amp; offline shadow backtesting (not
                live repository base_sha policy)
              </p>
            </div>
            <span className="rounded-md border border-slate-700 bg-slate-800 px-2 py-0.5 font-mono text-[10px] text-slate-300">
              {sourceLabel}
            </span>
          </div>

          <div className="mt-3 rounded-lg border border-indigo-500/25 bg-indigo-500/10 p-3 text-xs text-indigo-200">
            <div className="flex items-center gap-1.5 font-semibold">
              <Shield className="h-3.5 w-3.5 text-indigo-400" />
              <span>Server-Enforced Security Floors</span>
            </div>
            <div className="mt-1 text-[11px] text-indigo-200/80">
              Immutable HIGH-risk paths: <code>{immutablePaths.join(", ")}</code> ·{" "}
              <code>forbid_test_deletion={String(serverFloor)}</code>
            </div>
          </div>

          <textarea
            value={yamlText}
            onChange={(e) => setYamlText(e.target.value)}
            rows={18}
            spellCheck={false}
            className="mt-3 w-full rounded-lg border border-slate-700 bg-slate-950 p-3 font-mono text-xs leading-5 text-slate-100 focus:border-indigo-500 focus:outline-none"
          />

          <div className="mt-3 flex flex-wrap gap-2">
            <button
              type="button"
              onClick={handleValidate}
              disabled={validating}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-slate-700 disabled:opacity-50"
            >
              <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
              {validating ? "Validating..." : "Validate Policy"}
            </button>

            <button
              type="button"
              onClick={handleRunBacktest}
              disabled={runningEval}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" />
              {runningEval ? "Running Shadow Backtest..." : "Run Shadow Backtest"}
            </button>
          </div>

          {error && (
            <div className="mt-3 rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-200">
              {error}
            </div>
          )}

          {validation && (
            <div
              className={`mt-3 rounded-lg border p-3 text-xs ${
                validation.valid
                  ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200"
                  : "border-rose-500/30 bg-rose-500/10 text-rose-200"
              }`}
            >
              <div className="flex items-center gap-1.5 font-semibold">
                {validation.valid ? (
                  <>
                    <CheckCircle2 className="h-4 w-4 text-emerald-400" />
                    <span>Policy YAML is valid</span>
                  </>
                ) : (
                  <>
                    <AlertCircle className="h-4 w-4 text-rose-400" />
                    <span>Validation failed</span>
                  </>
                )}
              </div>
              {validation.error && (
                <pre className="mt-1.5 whitespace-pre-wrap text-[11px] text-rose-200">
                  {validation.error}
                </pre>
              )}
              {validation.warnings.length > 0 && (
                <ul className="mt-2 list-disc space-y-1 pl-4 text-[11px] text-amber-200">
                  {validation.warnings.map((w, i) => (
                    <li key={i}>{w}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Right: Offline Backtest Evaluation Report */}
      <div className="space-y-4 xl:col-span-7">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-white">Offline Shadow Evaluation Report</h2>
              <p className="mt-0.5 text-xs text-slate-400">
                Simulate policy thresholds against historical PR benchmarks before switching to enforce
              </p>
            </div>
            {evalReport && (
              <span className="inline-flex items-center gap-1 rounded-md border border-sky-500/30 bg-sky-500/10 px-2 py-0.5 text-[11px] font-medium text-sky-300">
                <Sparkles className="h-3 w-3" />
                {evalReport.eval_mode === "offline_mock"
                  ? "offline_mock (rule consistency)"
                  : "live_llm"}
              </span>
            )}
          </div>

          {!evalReport ? (
            <div className="mt-6 rounded-lg border border-dashed border-slate-800 p-8 text-center text-xs text-slate-400">
              No evaluation report loaded yet. Click &ldquo;Run Shadow Backtest&rdquo; to execute.
            </div>
          ) : (
            <>
              <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3">
                <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                  <div className="text-[11px] text-slate-400">Risk Accuracy</div>
                  <div className="mt-1 text-xl font-semibold text-emerald-300">
                    {(evalReport.risk_accuracy * 100).toFixed(1)}%
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                  <div className="text-[11px] text-slate-400">HIGH-Risk Recall</div>
                  <div className="mt-1 text-xl font-semibold text-emerald-300">
                    {(evalReport.high_risk_recall * 100).toFixed(1)}%
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                  <div className="text-[11px] text-slate-400">False Positive Rate</div>
                  <div className="mt-1 text-xl font-semibold text-sky-300">
                    {(evalReport.false_positive_rate * 100).toFixed(1)}%
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                  <div className="text-[11px] text-slate-400">Decision Accuracy</div>
                  <div className="mt-1 text-xl font-semibold text-white">
                    {(evalReport.decision_accuracy * 100).toFixed(1)}%
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                  <div className="text-[11px] text-slate-400">Auto-Approve Rate</div>
                  <div className="mt-1 text-xl font-semibold text-indigo-300">
                    {(evalReport.auto_approve_rate * 100).toFixed(1)}%
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3">
                  <div className="text-[11px] text-slate-400">Avg Tokens / PR</div>
                  <div className="mt-1 text-xl font-semibold text-white">
                    {evalReport.avg_tokens_per_pr.toFixed(0)}
                  </div>
                </div>
              </div>

              <div className="mt-5 overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-slate-800 text-slate-400">
                    <tr>
                      <th className="py-2 pr-3 font-medium">Case</th>
                      <th className="py-2 pr-3 font-medium">Expected Risk</th>
                      <th className="py-2 pr-3 font-medium">Predicted Risk</th>
                      <th className="py-2 pr-3 font-medium">Predicted Decision</th>
                      <th className="py-2 font-medium text-right">Tokens</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/70 text-slate-200">
                    {evalReport.cases.map((c) => (
                      <tr key={c.case_id} className="hover:bg-slate-800/30">
                        <td className="py-2.5 pr-3">
                          <div className="font-mono text-sky-300">{c.case_id}</div>
                          <div className="max-w-xs truncate text-[11px] text-slate-400">
                            {c.title}
                          </div>
                        </td>
                        <td className="py-2.5 pr-3">
                          <RiskBadge value={c.expected_risk} />
                        </td>
                        <td className="py-2.5 pr-3">
                          <RiskBadge value={c.predicted_risk} />
                        </td>
                        <td className="py-2.5 pr-3">
                          <DecisionBadge value={c.predicted_decision} />
                        </td>
                        <td className="py-2.5 text-right font-mono text-slate-300">
                          {c.total_tokens}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
