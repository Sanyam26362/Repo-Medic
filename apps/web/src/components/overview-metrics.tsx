"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { Activity, FolderGit2, GitPullRequest, Loader2, PlayCircle } from "lucide-react";

import { ACTIVE_RUN_STATES } from "@/components/status-badge";
import { listRepositories, listRuns } from "@/lib/api";

export function OverviewMetrics() {
  const reposQuery = useQuery({
    queryKey: ["repositories", { limit: 200 }],
    queryFn: () => listRepositories({ limit: 200 }),
    refetchInterval: 10_000,
  });

  const runsQuery = useQuery({
    queryKey: ["runs", "overview", { limit: 200 }],
    queryFn: () => listRuns({ limit: 200 }),
    refetchInterval: 5_000,
  });

  const isLoading = reposQuery.isLoading || runsQuery.isLoading;
  const hasError = reposQuery.isError || runsQuery.isError;

  const totalRepos = reposQuery.data?.length ?? 0;
  const runs = runsQuery.data ?? [];
  const totalRuns = runs.length;
  const activeRuns = runs.filter((run) => ACTIVE_RUN_STATES.has(run.state)).length;
  const prsCreated = runs.filter((run) => run.state === "PR_CREATED").length;

  const cards = [
    {
      label: "Registered Repositories",
      value: isLoading ? null : hasError ? "—" : String(totalRepos),
      href: "/repos",
      icon: FolderGit2,
      hint: "View & register repos",
      accent: "text-zinc-200",
    },
    {
      label: "Total Runs",
      value: isLoading ? null : hasError ? "—" : String(totalRuns),
      href: "/runs",
      icon: Activity,
      hint: "Open run queue",
      accent: "text-zinc-200",
    },
    {
      label: "Active Runs",
      value: isLoading ? null : hasError ? "—" : String(activeRuns),
      href: "/runs?state=DIAGNOSING",
      icon: PlayCircle,
      hint: "In non-terminal states",
      accent: activeRuns > 0 ? "text-sky-400" : "text-zinc-200",
    },
    {
      label: "PRs Created",
      value: isLoading ? null : hasError ? "—" : String(prsCreated),
      href: "/runs?state=PR_CREATED",
      icon: GitPullRequest,
      hint: "Filter PR_CREATED",
      accent: prsCreated > 0 ? "text-emerald-400" : "text-zinc-200",
    },
  ] as const;

  return (
    <section className="space-y-2">
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {cards.map(({ label, value, href, icon: Icon, hint, accent }) => (
          <Link
            key={label}
            href={href}
            className="group rounded-xl border border-zinc-800 bg-zinc-900/50 p-4 transition-colors hover:border-zinc-700 hover:bg-zinc-900/80"
          >
            <div className="flex items-center justify-between gap-2 text-xs text-zinc-400">
              <span>{label}</span>
              <Icon className="h-4 w-4 text-zinc-500 transition-colors group-hover:text-zinc-300" />
            </div>
            <div className={`mt-2 font-mono text-2xl font-semibold tracking-tight ${accent}`}>
              {value === null ? (
                <Loader2 className="h-5 w-5 animate-spin text-zinc-500" />
              ) : (
                value
              )}
            </div>
            <p className="mt-1 text-[11px] text-zinc-500 group-hover:text-zinc-400">{hint}</p>
          </Link>
        ))}
      </div>
      {hasError ? (
        <p className="text-xs text-amber-400/90">
          Metrics unavailable — FastAPI control plane could not be reached.
        </p>
      ) : null}
    </section>
  );
}
