import { OverviewMetrics } from "@/components/overview-metrics";
import { SystemHealthCard } from "@/components/system-health-card";

export default function OverviewPage() {
  return (
    <div className="mx-auto max-w-5xl space-y-8">
      <header className="space-y-2">
        <div className="inline-flex items-center rounded-md border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1 text-[11px] font-medium uppercase tracking-wider text-emerald-300">
          Phase 6 · Observability Dashboard
        </div>
        <h1 className="text-2xl font-semibold tracking-tight text-zinc-50">
          RepoMedic Control Plane
        </h1>
        <p className="max-w-2xl text-sm text-zinc-400">
          Deterministic Issue-to-PR engineering dashboard for Python repositories using Pytest.
          All data flows through FastAPI REST and SSE endpoints with strict OpenAPI-typed
          contracts.
        </p>
      </header>

      <OverviewMetrics />

      <SystemHealthCard />

      <section className="grid gap-4 md:grid-cols-3">
        <div className="rounded-xl border border-zinc-800 bg-zinc-900/40 p-5">
          <h3 className="text-sm font-medium text-zinc-200">Commit-Pinned Retrieval</h3>
          <p className="mt-1.5 text-xs leading-relaxed text-zinc-500">
            Tree-sitter Python AST chunking fused with pgvector and tsvector via RRF (Phase 2).
          </p>
        </div>
        <div className="rounded-xl border border-zinc-800 bg-zinc-900/40 p-5">
          <h3 className="text-sm font-medium text-zinc-200">Hardened Sandbox</h3>
          <p className="mt-1.5 text-xs leading-relaxed text-zinc-500">
            Ephemeral non-root containers with network isolation for Fail-to-Pass and Pass-to-Pass
            verification (Phase 4).
          </p>
        </div>
        <div className="rounded-xl border border-zinc-800 bg-zinc-900/40 p-5">
          <h3 className="text-sm font-medium text-zinc-200">Live SSE Traces</h3>
          <p className="mt-1.5 text-xs leading-relaxed text-zinc-500">
            Postgres event replay plus Redis Pub/Sub streamed to run, diff, and benchmark views
            (Phase 6).
          </p>
        </div>
      </section>
    </div>
  );
}
