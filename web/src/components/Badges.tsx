interface BadgeProps {
  value: string | null | undefined;
}

export function RiskBadge({ value }: BadgeProps) {
  const norm = (value ?? "UNCLASSIFIED").toUpperCase();
  const styles: Record<string, string> = {
    LOW: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
    MEDIUM: "bg-amber-500/15 text-amber-300 border-amber-500/30",
    HIGH: "bg-rose-500/15 text-rose-300 border-rose-500/30",
    UNCLASSIFIED: "bg-slate-700/40 text-slate-300 border-slate-600/50",
  };
  return (
    <span
      className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-semibold tracking-wide ${
        styles[norm] ?? styles.UNCLASSIFIED
      }`}
    >
      {norm}
    </span>
  );
}

export function DecisionBadge({ value }: BadgeProps) {
  const norm = (value ?? "PENDING").toUpperCase();
  const styles: Record<string, string> = {
    AUTO_APPROVE: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
    REQUEST_CHANGES: "bg-orange-500/15 text-orange-300 border-orange-500/30",
    ESCALATE_TO_HUMAN: "bg-rose-500/15 text-rose-300 border-rose-500/30",
    PENDING: "bg-slate-700/40 text-slate-300 border-slate-600/50",
  };
  return (
    <span
      className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium ${
        styles[norm] ?? styles.PENDING
      }`}
    >
      {norm}
    </span>
  );
}

export function ModeBadge({ value }: BadgeProps) {
  const norm = (value ?? "observe").toLowerCase();
  const cls =
    norm === "enforce"
      ? "bg-indigo-500/15 text-indigo-300 border-indigo-500/30"
      : "bg-sky-500/15 text-sky-300 border-sky-500/30";
  return (
    <span className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium ${cls}`}>
      {norm}
    </span>
  );
}

export function StatusBadge({ value }: BadgeProps) {
  const norm = (value ?? "RECEIVED").toUpperCase();
  const styles: Record<string, string> = {
    COMPLETED: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
    ESCALATE_TO_HUMAN: "bg-rose-500/15 text-rose-300 border-rose-500/30",
    FAILED: "bg-red-500/20 text-red-300 border-red-500/40",
    STEWARD_FIXING: "bg-violet-500/15 text-violet-300 border-violet-500/30",
    REVIEWING: "bg-sky-500/15 text-sky-300 border-sky-500/30",
    DECIDING: "bg-indigo-500/15 text-indigo-300 border-indigo-500/30",
  };
  return (
    <span
      className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium ${
        styles[norm] ?? "bg-slate-700/40 text-slate-300 border-slate-600/50"
      }`}
    >
      {norm}
    </span>
  );
}

export function TierBadge({ value }: BadgeProps) {
  const norm = (value ?? "fast").toLowerCase();
  const styles: Record<string, string> = {
    fast: "bg-teal-500/15 text-teal-300 border-teal-500/30",
    balanced: "bg-blue-500/15 text-blue-300 border-blue-500/30",
    reasoning: "bg-purple-500/15 text-purple-300 border-purple-500/30",
  };
  return (
    <span
      className={`inline-flex items-center rounded-md border px-2 py-0.5 text-[11px] font-medium uppercase ${
        styles[norm] ?? "bg-slate-700/40 text-slate-300 border-slate-600/50"
      }`}
    >
      {norm}
    </span>
  );
}
