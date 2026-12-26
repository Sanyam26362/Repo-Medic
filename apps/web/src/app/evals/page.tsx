export default function EvalsPage() {
  return (
    <div className="mx-auto max-w-5xl space-y-4">
      <h1 className="text-2xl font-semibold tracking-tight text-zinc-50">Benchmarks</h1>
      <div className="rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
        Phase 6 / Phase 8 placeholder — will visualize 3-way{" "}
        <code className="font-mono text-zinc-300">Recall@5</code> retrieval ablation,{" "}
        <code className="font-mono text-zinc-300">Pass@1</code>, regression rate, latency, and
        token/USD cost metrics.
      </div>
    </div>
  );
}
