export interface RepoStatusSummary {
  repo_full_name: string;
  latest_mode: string;
  total_runs: number;
  auto_approved: number;
  escalated: number;
  changes_requested: number;
  last_run_at: string;
}

export interface DashboardSummary {
  window_days: number | null;
  total_runs: number;
  completed_runs: number;
  escalated_runs: number;
  failed_runs: number;
  in_progress_runs: number;
  risk_distribution: Record<string, number>;
  decision_distribution: Record<string, number>;
  mode_distribution: Record<string, number>;
  auto_approve_rate: number;
  human_escalation_rate: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_tokens: number;
  total_cost_usd: number;
  avg_tokens_per_run: number;
  avg_cost_usd_per_run: number;
  repositories: RepoStatusSummary[];
}

export interface PRRunItem {
  id: string;
  provider: string;
  repo_full_name: string;
  pr_number: number;
  head_sha: string;
  base_branch: string;
  base_sha: string | null;
  head_branch: string;
  title: string;
  author: string;
  mode: string;
  status: string;
  risk_level: string | null;
  decision: string | null;
  steward_retries: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_tokens: number;
  total_cost_usd: number;
  created_at: string;
  updated_at: string;
}

export interface PRRunListResponse {
  total: number;
  limit: number;
  offset: number;
  items: PRRunItem[];
}

export interface AgentTraceItem {
  id: string;
  agent_name: string;
  stage: string;
  model_tier: string | null;
  model_name: string | null;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd: number;
  latency_ms: number;
  status: string;
  output_payload: Record<string, unknown> | null;
  error_message: string | null;
  created_at: string;
}

export interface AuditLogItem {
  id: string;
  actor: string;
  action: string;
  mode: string;
  risk_level: string | null;
  decision: string | null;
  details: Record<string, unknown> | null;
  created_at: string;
}

export interface HumanChecklistItem {
  area: string;
  question: string;
  risk_reason: string;
  files?: string[];
}

export interface GuardrailViolationItem {
  category: string;
  rule_id: string;
  file: string;
  reason: string;
  line_content?: string;
}

export interface PRRunTimeline {
  run: PRRunItem;
  traces: AgentTraceItem[];
  audit_logs: AuditLogItem[];
  policy_reasons: string[];
  human_review_checklist: HumanChecklistItem[];
  guardrail_violations: GuardrailViolationItem[];
  discarded_diff_snapshot: string | null;
  ci_status: {
    state?: string;
    total_checks?: number;
    passed_checks?: number;
    failed_checks?: number;
    pending_checks?: number;
  } | null;
}

export interface PolicyExampleResponse {
  source: "example_template";
  source_label: string;
  raw_yaml: string;
  policy: Record<string, unknown>;
  immutable_high_risk_paths: string[];
  server_enforce_forbid_test_deletion: boolean;
}

export interface PolicyValidateResponse {
  valid: boolean;
  policy: Record<string, unknown> | null;
  warnings: string[];
  immutable_high_risk_paths: string[];
  server_enforce_forbid_test_deletion: boolean;
  error: string | null;
}

export interface EvalCaseResult {
  case_id: string;
  title: string;
  expected_risk: string;
  predicted_risk: string;
  risk_correct: boolean;
  expected_decision: string;
  predicted_decision: string;
  decision_correct: boolean;
  false_positive: boolean;
  missed_high_risk: boolean;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd: number;
  latency_ms: number;
}

export interface EvalSummaryReport {
  dataset_name: string;
  eval_mode: "offline_mock" | "live_llm";
  total_prs: number;
  risk_accuracy: number;
  decision_accuracy: number;
  high_risk_recall: number;
  false_positive_rate: number;
  auto_approve_rate: number;
  avg_tokens_per_pr: number;
  total_tokens: number;
  avg_cost_usd_per_pr: number;
  total_cost_usd: number;
  cases: EvalCaseResult[];
}

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "";
const TOKEN_STORAGE_KEY = "mergegate_dashboard_token";

export class ApiHttpError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export function getStoredApiToken(): string {
  try {
    return sessionStorage.getItem(TOKEN_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

export function setStoredApiToken(token: string): void {
  try {
    const trimmed = token.trim();
    if (trimmed) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, trimmed);
    } else {
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // Ignore storage unavailability in restricted browser contexts
  }
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getStoredApiToken();
  const { headers: initHeaders, ...restInit } = init ?? {};
  const mergedHeaders = new Headers(initHeaders);
  if (!mergedHeaders.has("Content-Type")) {
    mergedHeaders.set("Content-Type", "application/json");
  }
  if (token && !mergedHeaders.has("Authorization")) {
    mergedHeaders.set("Authorization", `Bearer ${token}`);
  }
  const res = await fetch(`${API_BASE}${path}`, {
    ...restInit,
    headers: mergedHeaders,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new ApiHttpError(res.status, `HTTP ${res.status}: ${text || res.statusText}`);
  }
  return (await res.json()) as T;
}

export const apiClient = {
  getHealth: () =>
    requestJson<{ status: string; app_name: string; provider: string; default_mode: string }>(
      "/health",
    ),
  getDashboardSummary: (days?: number | null) => {
    const qs = days ? `?days=${days}` : "";
    return requestJson<DashboardSummary>(`/api/v1/dashboard/summary${qs}`);
  },
  listRuns: (params?: {
    risk_level?: string;
    status?: string;
    decision?: string;
    days?: number | null;
    limit?: number;
  }) => {
    const q = new URLSearchParams();
    if (params?.risk_level) q.set("risk_level", params.risk_level);
    if (params?.status) q.set("status", params.status);
    if (params?.decision) q.set("decision", params.decision);
    if (params?.days) q.set("days", String(params.days));
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return requestJson<PRRunListResponse>(`/api/v1/runs${qs ? `?${qs}` : ""}`);
  },
  getRunTimeline: (prRunId: string) =>
    requestJson<PRRunTimeline>(`/api/v1/runs/${encodeURIComponent(prRunId)}/timeline`),
  getPolicyExample: () => requestJson<PolicyExampleResponse>("/api/v1/policy/example"),
  validatePolicy: (rawYaml: string) =>
    requestJson<PolicyValidateResponse>("/api/v1/policy/validate", {
      method: "POST",
      body: JSON.stringify({ raw_yaml: rawYaml }),
    }),
  getLatestEvalReport: () => requestJson<EvalSummaryReport>("/api/v1/evals/latest"),
  runShadowEval: (rawYaml: string | null) =>
    requestJson<EvalSummaryReport>("/api/v1/evals/run", {
      method: "POST",
      body: JSON.stringify({ raw_yaml: rawYaml }),
    }),
};
