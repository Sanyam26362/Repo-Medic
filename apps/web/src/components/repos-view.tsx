"use client";

import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  ChevronDown,
  ChevronRight,
  FolderGit2,
  GitBranch,
  Layers,
  Loader2,
  Plus,
  RefreshCw,
  Shield,
  Terminal,
  TriangleAlert,
} from "lucide-react";
import { useState, type FormEvent } from "react";

import { ALL_SNAPSHOT_STATUSES, SnapshotStatusBadge } from "@/components/status-badge";
import { Button } from "@/components/ui/button";
import {
  ApiError,
  createRepository,
  listRepoSnapshots,
  listRepositories,
  type RepositoryResponse,
  type SnapshotStatus,
} from "@/lib/api";
import { formatTimestamp, shortSha } from "@/lib/format";

const DEFAULT_PROTECTED_PATHS_TEXT = ".github/workflows/, Dockerfile, .env";

function parseProtectedPaths(raw: string): string[] {
  return raw
    .split(/[,\n]/)
    .map((entry) => entry.trim())
    .filter((entry) => entry.length > 0);
}

function RepoSnapshotsPanel({ repoId }: { repoId: string }) {
  const [statusFilter, setStatusFilter] = useState<SnapshotStatus | "">("");

  const snapshotsQuery = useQuery({
    queryKey: ["repo-snapshots", repoId, { status: statusFilter || undefined }],
    queryFn: () =>
      listRepoSnapshots(repoId, {
        status: statusFilter || undefined,
        limit: 50,
      }),
  });

  return (
    <div className="mt-4 rounded-lg border border-zinc-800 bg-zinc-950/70 p-4">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-zinc-800/80 pb-3">
        <div className="flex items-center gap-2 text-xs font-medium text-zinc-200">
          <Layers className="h-3.5 w-3.5 text-zinc-400" />
          Commit-Pinned Snapshots
        </div>
        <div className="flex items-center gap-2">
          <label className="text-[11px] text-zinc-500" htmlFor={`snap-status-${repoId}`}>
            Status
          </label>
          <select
            id={`snap-status-${repoId}`}
            value={statusFilter}
            onChange={(event) => {
              const value = event.target.value;
              setStatusFilter(value === "" ? "" : (value as SnapshotStatus));
            }}
            className="h-7 rounded-md border border-zinc-700 bg-zinc-900 px-2 font-mono text-[11px] text-zinc-200 focus:border-zinc-500 focus:outline-none"
          >
            <option value="">All</option>
            {ALL_SNAPSHOT_STATUSES.map((status) => (
              <option key={status} value={status}>
                {status}
              </option>
            ))}
          </select>
          <Button
            type="button"
            variant="outline"
            size="xs"
            onClick={() => void snapshotsQuery.refetch()}
            disabled={snapshotsQuery.isFetching}
          >
            <RefreshCw className={snapshotsQuery.isFetching ? "animate-spin" : undefined} />
            Refresh
          </Button>
        </div>
      </div>

      {snapshotsQuery.isLoading ? (
        <div className="flex items-center gap-2 py-6 text-xs text-zinc-400">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          Loading snapshots...
        </div>
      ) : snapshotsQuery.isError ? (
        <div className="flex flex-wrap items-center justify-between gap-3 py-4 text-xs text-red-300">
          <span className="inline-flex items-center gap-1.5">
            <TriangleAlert className="h-3.5 w-3.5" />
            {snapshotsQuery.error instanceof ApiError
              ? snapshotsQuery.error.detail
              : "Failed to load snapshots."}
          </span>
          <Button
            type="button"
            variant="outline"
            size="xs"
            onClick={() => void snapshotsQuery.refetch()}
          >
            Retry
          </Button>
        </div>
      ) : (snapshotsQuery.data?.length ?? 0) === 0 ? (
        <p className="py-5 text-xs text-zinc-500">
          {statusFilter
            ? `No snapshots with status ${statusFilter}.`
            : "No snapshots indexed for this repository yet."}
        </p>
      ) : (
        <div className="mt-3 overflow-x-auto">
          <table className="w-full min-w-[540px] border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-zinc-800 text-[11px] uppercase tracking-wide text-zinc-500">
                <th className="py-2 pr-3 font-medium">Commit SHA</th>
                <th className="py-2 pr-3 font-medium">Status</th>
                <th className="py-2 pr-3 font-medium">Index Version</th>
                <th className="py-2 pr-3 font-medium">Indexed At</th>
                <th className="py-2 font-medium">Created At</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-800/70">
              {snapshotsQuery.data?.map((snap) => (
                <tr key={snap.id} className="text-zinc-300">
                  <td className="py-2.5 pr-3 font-mono text-zinc-200" title={snap.commit_sha}>
                    {shortSha(snap.commit_sha, 10)}
                  </td>
                  <td className="py-2.5 pr-3">
                    <SnapshotStatusBadge status={snap.status} />
                  </td>
                  <td className="py-2.5 pr-3 font-mono text-zinc-400">v{snap.index_version}</td>
                  <td className="py-2.5 pr-3 font-mono text-[11px] text-zinc-400">
                    {formatTimestamp(snap.indexed_at)}
                  </td>
                  <td className="py-2.5 font-mono text-[11px] text-zinc-500">
                    {formatTimestamp(snap.created_at)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function RepositoryCard({ repo }: { repo: RepositoryResponse }) {
  const [isExpanded, setIsExpanded] = useState(false);

  return (
    <article className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2.5">
            <FolderGit2 className="h-4 w-4 text-zinc-400" />
            <h2 className="font-mono text-sm font-semibold text-zinc-100">
              {repo.owner}/{repo.name}
            </h2>
            <span
              className={`rounded-full border px-2 py-0.5 text-[10px] font-medium uppercase tracking-wide ${
                repo.is_active
                  ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                  : "border-zinc-700 bg-zinc-800 text-zinc-400"
              }`}
            >
              {repo.is_active ? "Active" : "Inactive"}
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-zinc-400">
            <span className="inline-flex items-center gap-1.5 font-mono">
              <GitBranch className="h-3.5 w-3.5 text-zinc-500" />
              {repo.default_branch}
            </span>
            <span className="inline-flex items-center gap-1.5 font-mono">
              <Terminal className="h-3.5 w-3.5 text-zinc-500" />
              {repo.test_command}
            </span>
            <span className="text-[11px] text-zinc-500">
              Installation:{" "}
              {repo.installation_id !== null ? (
                <code className="font-mono text-zinc-300">{repo.installation_id}</code>
              ) : (
                <span className="text-amber-400/90">Webhook backfill pending</span>
              )}
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 pt-1">
            <span className="inline-flex items-center gap-1 text-[11px] text-zinc-500">
              <Shield className="h-3 w-3" />
              Protected:
            </span>
            {repo.protected_paths.length === 0 ? (
              <span className="text-[11px] text-zinc-500">Defaults only</span>
            ) : (
              repo.protected_paths.map((path) => (
                <span
                  key={path}
                  className="rounded border border-zinc-700/80 bg-zinc-950 px-1.5 py-0.5 font-mono text-[10px] text-zinc-300"
                >
                  {path}
                </span>
              ))
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Link
            href={`/runs?repository_id=${encodeURIComponent(repo.id)}`}
            className="inline-flex h-7 items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-800/80 px-2.5 text-xs font-medium text-zinc-200 transition-colors hover:bg-zinc-700"
          >
            <Activity className="h-3.5 w-3.5" />
            View Runs
          </Link>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setIsExpanded((prev) => !prev)}
            aria-expanded={isExpanded}
          >
            {isExpanded ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            Snapshots
          </Button>
        </div>
      </div>

      {isExpanded ? <RepoSnapshotsPanel repoId={repo.id} /> : null}
    </article>
  );
}

export function ReposView() {
  const queryClient = useQueryClient();
  const [formOpen, setFormOpen] = useState(false);
  const [owner, setOwner] = useState("");
  const [name, setName] = useState("");
  const [defaultBranch, setDefaultBranch] = useState("main");
  const [testCommand, setTestCommand] = useState("pytest");
  const [installationIdText, setInstallationIdText] = useState("");
  const [protectedPathsText, setProtectedPathsText] = useState(DEFAULT_PROTECTED_PATHS_TEXT);
  const [formError, setFormError] = useState<string | null>(null);

  const reposQuery = useQuery({
    queryKey: ["repositories", { limit: 100 }],
    queryFn: () => listRepositories({ limit: 100 }),
  });

  const createMutation = useMutation({
    mutationFn: createRepository,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["repositories"] });
      setOwner("");
      setName("");
      setDefaultBranch("main");
      setTestCommand("pytest");
      setInstallationIdText("");
      setProtectedPathsText(DEFAULT_PROTECTED_PATHS_TEXT);
      setFormError(null);
      setFormOpen(false);
    },
    onError: (err) => {
      if (err instanceof ApiError) {
        setFormError(`${err.status}: ${err.detail}`);
      } else {
        setFormError("Failed to register repository.");
      }
    },
  });

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setFormError(null);

    const trimmedOwner = owner.trim();
    const trimmedName = name.trim();
    const trimmedBranch = defaultBranch.trim() || "main";
    const trimmedCommand = testCommand.trim() || "pytest";

    if (!trimmedOwner || !trimmedName) {
      setFormError("Owner and repository name are required.");
      return;
    }

    let parsedInstallationId: number | null = null;
    const trimmedInstall = installationIdText.trim();
    if (trimmedInstall.length > 0) {
      if (!/^\d+$/.test(trimmedInstall)) {
        setFormError("Installation ID must be a positive integer.");
        return;
      }
      const numeric = Number(trimmedInstall);
      if (!Number.isSafeInteger(numeric) || numeric < 1) {
        setFormError("Installation ID must be a positive integer.");
        return;
      }
      parsedInstallationId = numeric;
    }

    createMutation.mutate({
      owner: trimmedOwner,
      name: trimmedName,
      default_branch: trimmedBranch,
      test_command: trimmedCommand,
      protected_paths: parseProtectedPaths(protectedPathsText),
      installation_id: parsedInstallationId,
    });
  };

  const repos = reposQuery.data ?? [];

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="space-y-1.5">
          <h1 className="text-2xl font-semibold tracking-tight text-zinc-50">Repositories</h1>
          <p className="text-sm text-zinc-400">
            Registered GitHub Python/Pytest repositories, protected-path policies, and
            commit-pinned index snapshots.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void reposQuery.refetch()}
            disabled={reposQuery.isFetching}
          >
            <RefreshCw className={reposQuery.isFetching ? "animate-spin" : undefined} />
            Refresh
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={() => {
              setFormOpen((prev) => !prev);
              setFormError(null);
            }}
          >
            <Plus />
            {formOpen ? "Close Form" : "Register Repository"}
          </Button>
        </div>
      </header>

      {formOpen ? (
        <form
          onSubmit={handleSubmit}
          className="space-y-4 rounded-xl border border-zinc-800 bg-zinc-900/70 p-5"
        >
          <div className="border-b border-zinc-800 pb-3">
            <h2 className="text-sm font-semibold text-zinc-100">Register GitHub Repository</h2>
            <p className="mt-0.5 text-xs text-zinc-400">
              Calls <code className="font-mono text-zinc-300">POST /api/repos</code> on the FastAPI
              backend. Installation ID can be left blank for webhook backfill.
            </p>
          </div>

          <div className="grid gap-4 md:grid-cols-2">
            <div className="space-y-1.5">
              <label htmlFor="repo-owner" className="text-xs font-medium text-zinc-300">
                Owner
              </label>
              <input
                id="repo-owner"
                type="text"
                required
                value={owner}
                onChange={(event) => setOwner(event.target.value)}
                placeholder="octocat"
                className="h-9 w-full rounded-md border border-zinc-700 bg-zinc-950 px-3 text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none"
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="repo-name" className="text-xs font-medium text-zinc-300">
                Repository Name
              </label>
              <input
                id="repo-name"
                type="text"
                required
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="hello-pytest"
                className="h-9 w-full rounded-md border border-zinc-700 bg-zinc-950 px-3 text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none"
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="repo-branch" className="text-xs font-medium text-zinc-300">
                Default Branch
              </label>
              <input
                id="repo-branch"
                type="text"
                value={defaultBranch}
                onChange={(event) => setDefaultBranch(event.target.value)}
                className="h-9 w-full rounded-md border border-zinc-700 bg-zinc-950 px-3 font-mono text-sm text-zinc-100 focus:border-zinc-500 focus:outline-none"
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="repo-test-cmd" className="text-xs font-medium text-zinc-300">
                Test Command
              </label>
              <input
                id="repo-test-cmd"
                type="text"
                value={testCommand}
                onChange={(event) => setTestCommand(event.target.value)}
                className="h-9 w-full rounded-md border border-zinc-700 bg-zinc-950 px-3 font-mono text-sm text-zinc-100 focus:border-zinc-500 focus:outline-none"
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="repo-install-id" className="text-xs font-medium text-zinc-300">
                GitHub Installation ID <span className="text-zinc-500">(optional)</span>
              </label>
              <input
                id="repo-install-id"
                type="text"
                inputMode="numeric"
                value={installationIdText}
                onChange={(event) => setInstallationIdText(event.target.value)}
                placeholder="e.g. 12345678"
                className="h-9 w-full rounded-md border border-zinc-700 bg-zinc-950 px-3 font-mono text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none"
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="repo-protected" className="text-xs font-medium text-zinc-300">
                Protected Paths <span className="text-zinc-500">(comma or newline separated)</span>
              </label>
              <textarea
                id="repo-protected"
                rows={2}
                value={protectedPathsText}
                onChange={(event) => setProtectedPathsText(event.target.value)}
                className="w-full rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 font-mono text-xs text-zinc-100 focus:border-zinc-500 focus:outline-none"
              />
            </div>
          </div>

          {formError ? (
            <div className="flex items-center gap-2 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-300">
              <TriangleAlert className="h-4 w-4 shrink-0" />
              <span>{formError}</span>
            </div>
          ) : null}

          <div className="flex items-center justify-end gap-2 pt-1">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => {
                setFormOpen(false);
                setFormError(null);
              }}
            >
              Cancel
            </Button>
            <Button type="submit" size="sm" disabled={createMutation.isPending}>
              {createMutation.isPending ? <Loader2 className="animate-spin" /> : null}
              Register Repository
            </Button>
          </div>
        </form>
      ) : null}

      {reposQuery.isLoading ? (
        <div className="flex items-center gap-2 rounded-xl border border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading registered repositories...
        </div>
      ) : reposQuery.isError ? (
        <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-red-500/30 bg-red-500/10 p-6 text-sm text-red-300">
          <span className="inline-flex items-center gap-2">
            <TriangleAlert className="h-4 w-4 shrink-0" />
            {reposQuery.error instanceof ApiError
              ? reposQuery.error.detail
              : "Could not reach FastAPI GET /api/repos."}
          </span>
          <Button type="button" variant="outline" size="sm" onClick={() => void reposQuery.refetch()}>
            Retry
          </Button>
        </div>
      ) : repos.length === 0 ? (
        <div className="rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-10 text-center">
          <FolderGit2 className="mx-auto h-6 w-6 text-zinc-500" />
          <h2 className="mt-3 text-sm font-medium text-zinc-200">No repositories registered</h2>
          <p className="mt-1 text-xs text-zinc-500">
            Register a Python/Pytest GitHub repository to begin tracking snapshots and issue runs.
          </p>
        </div>
      ) : (
        <div className="space-y-4">
          {repos.map((repo) => (
            <RepositoryCard key={repo.id} repo={repo} />
          ))}
        </div>
      )}
    </div>
  );
}
