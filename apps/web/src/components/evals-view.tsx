"use client";

import { useQuery } from "@tanstack/react-query";
import {
  BarChart3,
  ChevronDown,
  ChevronRight,
  Loader2,
  RefreshCw,
  TriangleAlert,
} from "lucide-react";
import { useMemo, useState } from "react";

import { ApiError, listEvalRuns, type EvalRunResponse, type RetrievalMode } from "@/lib/api";
import { formatCostUsd, formatTimestamp, formatTokens, shortSha } from "@/lib/format";

const RETRIEVAL_MODES: readonly RetrievalMode[] = ["vector", "lexical", "hybrid"];

function readMetricNumber(metrics: Record<string, unknown>, keys: readonly string[]): number | null {
  for (const key of keys) {
    const value = metrics[key];
    if (typeof value === "number" && Number.isFinite(value)) {
      return value;
    }
  }
  return null;
}

function readMetricString(metrics: Record<string, unknown>, keys: readonly string[]): string | null {
  for (const key of keys) {
    const value = metrics[key];
    if (typeof value === "string" && value.trim().length > 0) {
      return value.trim();
    }
  }
  return null;
}

function formatPercent(value: number | null): string {
  if (value === null) {
    return "—";
  }
  const normalized = value <= 1 ? value * 100 : value;
  return `${normalized.toFixed(1)}%`;
}

function modeBadgeClasses(mode: string): string {
  if (mode === "hybrid") {
    return "border-emerald-500/30 bg-emerald-500/10 text-emerald-300";
  }
  if (mode === "vector") {
    return "border-sky-500/30 bg-sky-500/10 text-sky-300";
  }
  if (mode === "lexical") {
    return "border-amber-500/30 bg-amber-500/10 text-amber-300";
  }
  return "border-zinc-700 bg-zinc-800 text-zinc-300";
}

function modeBarClasses(mode: RetrievalMode): string {
  if (mode === "hybrid") {
    return "bg-emerald-500/80";
  }
  if (mode === "vector") {
    return "bg-sky-500/80";
  }
  return "bg-amber-500/80";
}

function EvalRunRow({ run }: { run: EvalRunResponse }) {
  const [expanded, setExpanded] = useState(false);
  const recall5 = readMetricNumber(run.metrics, ["recall_at_5", "recall@5"]);
  const pass1 = readMetricNumber(run.metrics, ["pass_at_1", "pass@1"]);
  const regressionRate = readMetricNumber(run.metrics, ["regression_rate"]);

  return (
    <>
      <tr className="transition-colors hover:bg-zinc-800/40">
        <td className="px-4 py-3">
          <button
            type="button"
            onClick={() => setExpanded((prev) => !prev)}
            className="inline-flex items-center gap-1.5 text-left font-medium text-zinc-100 hover:text-white"
          >
            {expanded ? (
              <ChevronDown className="h-3.5 w-3.5 text-zinc-400" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5 text-zinc-400" />
            )}
            {run.name}
          </button>
        </td>
        <td className="px-4 py-3 font-mono text-zinc-300">{run.dataset_name}</td>
        <td className="px-4 py-3">
          <span
            className={`inline-flex rounded-full border px-2 py-0.5 font-mono text-[11px] font-medium ${modeBadgeClasses(run.retrieval_mode)}`}
          >
            {run.retrieval_mode}
          </span>
        </td>
        <td className="px-4 py-3 font-mono text-zinc-400" title={run.commit_sha ?? undefined}>
          {shortSha(run.commit_sha, 10)}
        </td>
        <td className="px-4 py-3 font-mono text-zinc-200">{formatPercent(recall5)}</td>
        <td className="px-4 py-3 font-mono text-zinc-200">{formatPercent(pass1)}</td>
        <td className="px-4 py-3 font-mono text-zinc-300">{formatPercent(regressionRate)}</td>
        <td className="px-4 py-3 font-mono text-[11px] text-zinc-400">
          {formatTimestamp(run.created_at)}
        </td>
      </tr>
      {expanded ? (
        <tr className="bg-zinc-950/70">
          <td colSpan={8} className="px-4 py-3">
            <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-zinc-500">
              Raw Metrics JSON
            </div>
            <pre className="max-h-64 overflow-auto rounded-md border border-zinc-800 bg-zinc-950 p-3 font-mono text-[11px] text-zinc-300">
              {JSON.stringify(run.metrics, null, 2)}
            </pre>
          </td>
        </tr>
      ) : null}
    </>
  );
}

export function EvalsView() {
  const [datasetFilter, setDatasetFilter] = useState("");
  const [modeFilter, setModeFilter] = useState<RetrievalMode | "">("");

  const evalsQuery = useQuery({
    queryKey: [
      "eval-runs",
      { datasetName: datasetFilter || undefined, retrievalMode: modeFilter || undefined },
    ],
    queryFn: () =>
      listEvalRuns({
        datasetName: datasetFilter.trim() || undefined,
        retrievalMode: modeFilter || undefined,
        limit: 100,
      }),
  });

  const evalRuns = useMemo(() => evalsQuery.data ?? [], [evalsQuery.data]);

  const ablationByMode = useMemo(() => {
    const map = new Map<RetrievalMode, number>();
    for (const mode of RETRIEVAL_MODES) {
      const match = evalRuns.find(
        (run) =>
          run.retrieval_mode === mode &&
          readMetricNumber(run.metrics, ["recall_at_5", "recall@5"]) !== null,
      );
      if (match) {
        const value = readMetricNumber(match.metrics, ["recall_at_5", "recall@5"]);
        if (value !== null) {
          map.set(mode, value <= 1 ? value * 100 : value);
        }
      }
    }
    return map;
  }, [evalRuns]);

  const headlineRun = useMemo(() => {
    const hybridWithPass = evalRuns.find(
      (run) =>
        run.retrieval_mode === "hybrid" &&
        readMetricNumber(run.metrics, ["pass_at_1", "pass@1"]) !== null,
    );
    if (hybridWithPass) {
      return hybridWithPass;
    }
    const anyWithPass = evalRuns.find(
      (run) => readMetricNumber(run.metrics, ["pass_at_1", "pass@1"]) !== null,
    );
    if (anyWithPass) {
      return anyWithPass;
    }
    return evalRuns.find((run) => run.retrieval_mode === "hybrid") ?? evalRuns[0] ?? null;
  }, [evalRuns]);

  const ablationEmbeddingModel = useMemo(() => {
    for (const mode of RETRIEVAL_MODES) {
      const match = evalRuns.find(
        (run) =>
          run.retrieval_mode === mode &&
          readMetricNumber(run.metrics, ["recall_at_5", "recall@5"]) !== null,
      );
      if (match) {
        const model = readMetricString(match.metrics, ["embedding_model"]);
        if (model !== null) {
          return model;
        }
      }
    }
    return null;
  }, [evalRuns]);

  const headlineExecutionMode = headlineRun
    ? readMetricString(headlineRun.metrics, ["execution_mode"])
    : null;
  const headlineLlmModel = headlineRun
    ? readMetricString(headlineRun.metrics, ["llm_model"])
    : null;
  const headlineCasesEvaluated = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["cases_evaluated"])
    : null;

  const passAt1 = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["pass_at_1", "pass@1"])
    : null;
  const patchSuccess = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["patch_success_rate"])
    : null;
  const regressionRate = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["regression_rate"])
    : null;
  const medianLatency = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["median_resolution_seconds", "median_latency_s"])
    : null;
  const p95Latency = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["p95_resolution_seconds", "p95_latency_s"])
    : null;
  const avgTokens = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["avg_tokens", "avg_tokens_per_issue"])
    : null;
  const avgCostUsd = headlineRun
    ? readMetricNumber(headlineRun.metrics, ["avg_cost_usd", "cost_usd_per_issue"])
    : null;

  return (
    <div className="mx-auto max-w-6xl space-y-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="space-y-1.5">
          <h1 className="text-2xl font-semibold tracking-tight text-zinc-50">Benchmarks</h1>
          <p className="text-sm text-zinc-400">
            3-way <code className="font-mono text-zinc-300">Recall@5</code> retrieval ablation
            (vector vs lexical vs hybrid AST+RRF) and end-to-end resolution metrics.
          </p>
        </div>

        <button
          type="button"
          onClick={() => void evalsQuery.refetch()}
          disabled={evalsQuery.isFetching}
          className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-800/80 px-3 text-xs font-medium text-zinc-200 transition-colors hover:bg-zinc-700 disabled:opacity-60"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${evalsQuery.isFetching ? "animate-spin" : ""}`} />
          Refresh
        </button>
      </header>

      <section className="flex flex-wrap items-center gap-3 rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
        <div className="flex items-center gap-2">
          <label htmlFor="evals-dataset" className="text-xs text-zinc-400">
            Dataset
          </label>
          <input
            id="evals-dataset"
            type="text"
            value={datasetFilter}
            onChange={(event) => setDatasetFilter(event.target.value)}
            placeholder="All datasets"
            className="h-8 w-48 rounded-md border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-xs text-zinc-200 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none"
          />
        </div>

        <div className="flex items-center gap-2">
          <label htmlFor="evals-mode" className="text-xs text-zinc-400">
            Retrieval Mode
          </label>
          <select
            id="evals-mode"
            value={modeFilter}
            onChange={(event) => {
              const value = event.target.value;
              setModeFilter(value === "" ? "" : (value as RetrievalMode));
            }}
            className="h-8 rounded-md border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-xs text-zinc-200 focus:border-zinc-500 focus:outline-none"
          >
            <option value="">All modes</option>
            {RETRIEVAL_MODES.map((mode) => (
              <option key={mode} value={mode}>
                {mode}
              </option>
            ))}
          </select>
        </div>

        {datasetFilter || modeFilter ? (
          <button
            type="button"
            onClick={() => {
              setDatasetFilter("");
              setModeFilter("");
            }}
            className="text-xs text-zinc-400 hover:text-zinc-200"
          >
            Clear filters
          </button>
        ) : null}
      </section>

      {evalsQuery.isLoading ? (
        <div className="flex items-center gap-2 rounded-xl border border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading evaluation runs...
        </div>
      ) : evalsQuery.isError ? (
        <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-red-500/30 bg-red-500/10 p-6 text-sm text-red-300">
          <span className="inline-flex items-center gap-2">
            <TriangleAlert className="h-4 w-4 shrink-0" />
            {evalsQuery.error instanceof ApiError
              ? evalsQuery.error.detail
              : "Could not reach FastAPI GET /api/evals."}
          </span>
          <button
            type="button"
            onClick={() => void evalsQuery.refetch()}
            className="rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-xs font-medium text-zinc-200 hover:bg-zinc-700"
          >
            Retry
          </button>
        </div>
      ) : evalRuns.length === 0 ? (
        <div className="rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-10 text-center">
          <BarChart3 className="mx-auto h-6 w-6 text-zinc-500" />
          <h2 className="mt-3 text-sm font-medium text-zinc-200">No evaluation runs recorded</h2>
          <p className="mt-1 text-xs text-zinc-500">
            Run <code className="font-mono text-zinc-300">evals/run_ablation.py --persist</code>,{" "}
            <code className="font-mono text-zinc-300">evals/run_benchmark.py --persist</code>, or{" "}
            <code className="font-mono text-zinc-300">evals/seed_eval_runs.py</code> to populate{" "}
            <code className="font-mono text-zinc-300">eval_runs</code>.
          </p>
        </div>
      ) : (
        <>
          <section className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-zinc-100">
                  3-Way Recall@5 Retrieval Ablation
                </h2>
                <p className="mt-0.5 text-xs text-zinc-400">
                  Latest recorded <code className="font-mono text-zinc-300">recall_at_5</code> per
                  retrieval strategy.
                </p>
              </div>
              {ablationEmbeddingModel !== null ? (
                <span className="inline-flex items-center rounded-full border border-zinc-700 bg-zinc-950 px-2.5 py-0.5 font-mono text-[11px] text-zinc-300">
                  embedding: {ablationEmbeddingModel}
                </span>
              ) : null}
            </div>
            <div className="mt-4 space-y-3">
              {RETRIEVAL_MODES.map((mode) => {
                const percent = ablationByMode.get(mode) ?? null;
                const widthPct = percent !== null ? Math.min(100, Math.max(0, percent)) : 0;
                return (
                  <div key={mode} className="space-y-1">
                    <div className="flex items-center justify-between text-xs">
                      <span className="font-mono uppercase text-zinc-300">{mode}</span>
                      <span className="font-mono text-zinc-200">
                        {percent !== null ? `${percent.toFixed(1)}%` : "No data"}
                      </span>
                    </div>
                    <div className="h-3 overflow-hidden rounded-full bg-zinc-800">
                      <div
                        className={`h-full rounded-full transition-all ${modeBarClasses(mode)}`}
                        style={{ width: `${widthPct}%` }}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          </section>

          <section className="space-y-3">
            {headlineExecutionMode !== null ||
            headlineLlmModel !== null ||
            headlineCasesEvaluated !== null ? (
              <div className="flex flex-wrap items-center gap-2 text-[11px]">
                {headlineExecutionMode !== null ? (
                  <span className="inline-flex items-center rounded-full border border-amber-500/30 bg-amber-500/10 px-2.5 py-0.5 font-mono text-amber-200">
                    mode: {headlineExecutionMode}
                  </span>
                ) : null}
                {headlineLlmModel !== null ? (
                  <span className="inline-flex items-center rounded-full border border-zinc-700 bg-zinc-950 px-2.5 py-0.5 font-mono text-zinc-300">
                    llm: {headlineLlmModel}
                  </span>
                ) : null}
                {headlineCasesEvaluated !== null ? (
                  <span className="inline-flex items-center rounded-full border border-zinc-700 bg-zinc-950 px-2.5 py-0.5 font-mono text-zinc-300">
                    cases: {Math.round(headlineCasesEvaluated)}
                  </span>
                ) : null}
              </div>
            ) : null}
            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-5">
            <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
              <div className="text-xs text-zinc-400">Pass@1</div>
              <div className="mt-1.5 font-mono text-xl font-semibold text-emerald-300">
                {formatPercent(passAt1)}
              </div>
            </div>
            <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
              <div className="text-xs text-zinc-400">Patch Success</div>
              <div className="mt-1.5 font-mono text-xl font-semibold text-zinc-100">
                {formatPercent(patchSuccess)}
              </div>
            </div>
            <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
              <div className="text-xs text-zinc-400">Regression Rate</div>
              <div className="mt-1.5 font-mono text-xl font-semibold text-zinc-100">
                {formatPercent(regressionRate)}
              </div>
            </div>
            <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
              <div className="text-xs text-zinc-400">Median / p95 Time</div>
              <div className="mt-1.5 font-mono text-sm font-semibold text-zinc-100">
                {medianLatency !== null ? `${medianLatency.toFixed(1)}s` : "—"} /{" "}
                {p95Latency !== null ? `${p95Latency.toFixed(1)}s` : "—"}
              </div>
            </div>
            <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
              <div className="text-xs text-zinc-400">Avg Tokens / Cost</div>
              <div className="mt-1.5 font-mono text-sm font-semibold text-zinc-100">
                {avgTokens !== null ? formatTokens(avgTokens) : "—"} /{" "}
                {avgCostUsd !== null ? formatCostUsd(avgCostUsd) : "—"}
              </div>
            </div>
            </div>
          </section>

          <section className="overflow-hidden rounded-xl border border-zinc-800 bg-zinc-900/50">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[780px] border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-zinc-800 bg-zinc-950/60 text-[11px] uppercase tracking-wide text-zinc-500">
                    <th className="px-4 py-3 font-medium">Name</th>
                    <th className="px-4 py-3 font-medium">Dataset</th>
                    <th className="px-4 py-3 font-medium">Mode</th>
                    <th className="px-4 py-3 font-medium">Commit</th>
                    <th className="px-4 py-3 font-medium">Recall@5</th>
                    <th className="px-4 py-3 font-medium">Pass@1</th>
                    <th className="px-4 py-3 font-medium">Regression</th>
                    <th className="px-4 py-3 font-medium">Created</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-800/70">
                  {evalRuns.map((run) => (
                    <EvalRunRow key={run.id} run={run} />
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  );
}
