interface DiffViewerProps {
  diffText: string;
  title?: string;
}

export function DiffViewer({ diffText, title = "Discarded Diff Snapshot" }: DiffViewerProps) {
  const lines = diffText.split("\n");

  return (
    <div className="overflow-hidden rounded-lg border border-rose-500/30 bg-slate-950">
      <div className="flex items-center justify-between border-b border-rose-500/20 bg-rose-500/10 px-3 py-2">
        <span className="text-xs font-semibold text-rose-200">{title}</span>
        <span className="text-[11px] text-rose-300/80">Patch discarded before export</span>
      </div>
      <pre className="max-h-72 overflow-auto p-3 text-xs leading-5">
        {lines.map((line, idx) => {
          let cls = "text-slate-300";
          if (line.startsWith("+") && !line.startsWith("+++")) {
            cls = "bg-emerald-500/15 text-emerald-200";
          } else if (line.startsWith("-") && !line.startsWith("---")) {
            cls = "bg-rose-500/15 text-rose-200";
          } else if (line.startsWith("@@") || line.startsWith("diff --git")) {
            cls = "text-sky-300 font-semibold";
          }
          return (
            <div key={idx} className={`px-1.5 ${cls}`}>
              {line || " "}
            </div>
          );
        })}
      </pre>
    </div>
  );
}
