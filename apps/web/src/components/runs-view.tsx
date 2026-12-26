"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  ArrowRight,
  ChevronLeft,
  ChevronRight,
  Loader2,
  RefreshCw,
  TriangleAlert,
} from "lucide-react";
import { useMemo, useState } from "react";

import { ALL_RUN_STATES, RunStateBadge } from "@/components/status-badge";
import { Button } from "@/components/ui/button";
import { ApiError, listRepositories, listRuns, type RunState } from "@/lib/api";
import { formatCostUsd, formatTimestamp, formatTokens, shortSha } from "@/lib/format";

const PAGE_SIZE = 25;

function parseInitialState(raw: string | null): RunState | "" {
  if (!raw) {
    return "";
  }
  return ALL_RUN_STATES.includes(raw as RunState) ? (raw as RunState) : "";
}

export function RunsView() {
  const searchParams = useSearchParams();
  const [repositoryId, setRepositoryId] = useState<string>(
    () => searchParams.get("repository_id") ?? "",
  );
  const [stateFilter, setStateFilter] = useState<RunState | "">(() =>
    parseInitialState(searchParams.get("state")),
  );
  const [pageIndex, setPageIndex] = useState(0);

  const reposQuery = useQuery({
    queryKey: ["repositories", { limit: 200 }],
    queryFn: () => listRepositories({ limit: 200 }),
  });

  const runsQuery = useQuery({
    queryKey: [
      "runs",
      {
        repositoryId: repositoryId || undefined,
        state: stateFilter || undefined,
        limit: PAGE_SIZE,
        offset: pageIndex * PAGE_SIZE,
      },
    ],
    queryFn: () =>
      listRuns({
        repositoryId: repositoryId || undefined,
        state: stateFilter || undefined,
        limit: PAGE_SIZE,
        offset: pageIndex * PAGE_SIZE,
      }),
    refetchInterval: 5_000,
  });

  const repoNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const repo of reposQuery.data ?? []) {
      map.set(repo.id, `${repo.owner}/${repo.name}`);
    }
    return map;
  }, [reposQuery.data]);

  const runs = runsQuery.data ?? [];
  const hasPrev = pageIndex > 0;
  const hasNext = runs.length === PAGE_SIZE;

  return (
    <div className="mx-auto max-w-6xl space-y-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="space-y-1.5">
          <h1 className="text-2xl font-semibold tracking-tight text-zinc-50">Runs</h1>
          <p className="text-sm text-zinc-400">
            Explicit PostgreSQL-backed run queue polled every 5s. Select any run to inspect its
            trace, diffs, and verification logs.
          </p>
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => void runsQuery.refetch()}
          disabled={runsQuery.isFetching}
        >
          <RefreshCw className={runsQuery.isFetching ? "animate-spin" : undefined} />
          Refresh
        </Button>
      </header>

      <section className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-2">
            <label htmlFor="runs-repo-filter" className="text-xs text-zinc-400">
              Repository
            </label>
            <select
              id="runs-repo-filter"
              value={repositoryId}
              onChange={(event) => {
                setRepositoryId(event.target.value);
                setPageIndex(0);
              }}
              className="h-8 rounded-md border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-xs text-zinc-200 focus:border-zinc-500 focus:outline-none"
            >
              <option value="">All repositories</option>
              {(reposQuery.data ?? []).map((repo) => (
                <option key={repo.id} value={repo.id}>
                  {repo.owner}/{repo.name}
                </option>
              ))}
            </select>
          </div>

          <div className="flex items-center gap-2">
            <label htmlFor="runs-state-filter" className="text-xs text-zinc-400">
              State
            </label>
            <select
              id="runs-state-filter"
              value={stateFilter}
              onChange={(event) => {
                const value = event.target.value;
                setStateFilter(value === "" ? "" : (value as RunState));
                setPageIndex(0);
              }}
              className="h-8 rounded-md border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-xs text-zinc-200 focus:border-zinc-500 focus:outline-none"
            >
              <option value="">All states</option>
              {ALL_RUN_STATES.map((state) => (
                <option key={state} value={state}>
                  {state}
                </option>
              ))}
            </select>
          </div>

          {repositoryId || stateFilter ? (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              onClick={() => {
                setRepositoryId("");
                setStateFilter("");
                setPageIndex(0);
              }}
            >
              Clear filters
            </Button>
          ) : null}
        </div>

        <div className="flex items-center gap-2 text-xs text-zinc-500">
          <span className="font-mono">Page {pageIndex + 1}</span>
          <Button
            type="button"
            variant="outline"
            size="icon-sm"
            disabled={!hasPrev || runsQuery.isFetching}
            onClick={() => setPageIndex((prev) => Math.max(0, prev - 1))}
            aria-label="Previous page"
          >
            <ChevronLeft className="h-4 w-4" />
          </Button>
          <Button
            type="button"
            variant="outline"
            size="icon-sm"
            disabled={!hasNext || runsQuery.isFetching}
            onClick={() => setPageIndex((prev) => prev + 1)}
            aria-label="Next page"
          >
            <ChevronRight className="h-4 w-4" />
          </Button>
        </div>
      </section>

      {runsQuery.isLoading ? (
        <div className="flex items-center gap-2 rounded-xl border border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading runs...
        </div>
      ) : runsQuery.isError ? (
        <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-red-500/30 bg-red-500/10 p-6 text-sm text-red-300">
          <span className="inline-flex items-center gap-2">
            <TriangleAlert className="h-4 w-4 shrink-0" />
            {runsQuery.error instanceof ApiError
              ? runsQuery.error.detail
              : "Could not reach FastAPI GET /api/runs."}
          </span>
          <Button type="button" variant="outline" size="sm" onClick={() => void runsQuery.refetch()}>
            Retry
          </Button>
        </div>
      ) : runs.length === 0 ? (
        <div className="rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-10 text-center">
          <Activity className="mx-auto h-6 w-6 text-zinc-500" />
          <h2 className="mt-3 text-sm font-medium text-zinc-200">No runs found</h2>
          <p className="mt-1 text-xs text-zinc-500">
            {repositoryId || stateFilter
              ? "Try clearing or changing your filters."
              : "Ingest a GitHub issue webhook to enqueue the first RepoMedic run."}
          </p>
        </div>
      ) : (
        <div className="overflow-hidden rounded-xl border border-zinc-800 bg-zinc-900/50">
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-zinc-800 bg-zinc-950/60 text-[11px] uppercase tracking-wide text-zinc-500">
                  <th className="px-4 py-3 font-medium">State</th>
                  <th className="px-4 py-3 font-medium">Repository</th>
                  <th className="px-4 py-3 font-medium">Commit SHA</th>
                  <th className="px-4 py-3 font-medium">Steps</th>
                  <th className="px-4 py-3 font-medium">Tokens / Cost</th>
                  <th className="px-4 py-3 font-medium">Updated</th>
                  <th className="px-4 py-3 text-right font-medium">Trace</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-800/70">
                {runs.map((run) => {
                  const repoLabel = repoNameById.get(run.repository_id) ?? shortSha(run.repository_id, 8);
                  const stepRatio = Math.min(100, Math.round((run.steps_used / Math.max(1, run.max_steps)) * 100));
                  return (
                    <tr
                      key={run.id}
                      className="transition-colors hover:bg-zinc-800/40"
                    >
                      <td className="px-4 py-3">
                        <RunStateBadge state={run.state} />
                      </td>
                      <td className="px-4 py-3 font-mono text-zinc-200">{repoLabel}</td>
                      <td className="px-4 py-3 font-mono text-zinc-300" title={run.commit_sha}>
                        {shortSha(run.commit_sha, 10)}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-zinc-200">
                            {run.steps_used}/{run.max_steps}
                          </span>
                          <div className="h-1.5 w-14 overflow-hidden rounded-full bg-zinc-800">
                            <div
                              className="h-full rounded-full bg-zinc-400"
                              style={{ width: `${stepRatio}%` }}
                            />
                          </div>
                        </div>
                      </td>
                      <td className="px-4 py-3 font-mono text-zinc-300">
                        <div>{formatTokens(run.tokens_used)} tok</div>
                        <div className="text-[11px] text-zinc-500">
                          {formatCostUsd(run.cost_usd)}
                        </div>
                      </td>
                      <td className="px-4 py-3 font-mono text-[11px] text-zinc-400">
                        <div>{formatTimestamp(run.updated_at)}</div>
                        <div className="text-zinc-600">
                          created {formatTimestamp(run.created_at)}
                        </div>
                      </td>
                      <td className="px-4 py-3 text-right">
                        <Link
                          href={`/runs/${encodeURIComponent(run.id)}`}
                          className="inline-flex h-7 items-center gap-1 rounded-md border border-zinc-700 bg-zinc-800/70 px-2.5 text-[11px] font-medium text-zinc-200 transition-colors hover:bg-zinc-700"
                        >
                          Inspect
                          <ArrowRight className="h-3 w-3" />
                        </Link>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
