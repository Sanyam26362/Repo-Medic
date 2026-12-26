export default function ReposPage() {
  return (
    <div className="mx-auto max-w-5xl space-y-4">
      <h1 className="text-2xl font-semibold tracking-tight text-zinc-50">Repositories</h1>
      <div className="rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
        Phase 6 placeholder — will display registered Python repositories, pinned{" "}
        <code className="font-mono text-zinc-300">commit_sha</code> snapshots, and indexing status
        fetched from FastAPI.
      </div>
    </div>
  );
}
