"use client";

import { useQuery } from "@tanstack/react-query";
import {
  CheckCircle2,
  Database,
  RefreshCw,
  Server,
  TriangleAlert,
  XCircle,
} from "lucide-react";

import { API_BASE_URL, fetchHealth, fetchReadiness } from "@/lib/api";

function StatusPill({ status }: { status: "ok" | "degraded" | "loading" | "offline" }) {
  if (status === "ok") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-0.5 text-xs font-medium text-emerald-400">
        <CheckCircle2 className="h-3.5 w-3.5" />
        Healthy
      </span>
    );
  }
  if (status === "degraded") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/30 bg-amber-500/10 px-2.5 py-0.5 text-xs font-medium text-amber-400">
        <TriangleAlert className="h-3.5 w-3.5" />
        Degraded
      </span>
    );
  }
  if (status === "loading") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-zinc-700 bg-zinc-800/60 px-2.5 py-0.5 text-xs font-medium text-zinc-400">
        Checking...
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-red-500/30 bg-red-500/10 px-2.5 py-0.5 text-xs font-medium text-red-400">
      <XCircle className="h-3.5 w-3.5" />
      Unreachable
    </span>
  );
}

export function SystemHealthCard() {
  const healthQuery = useQuery({
    queryKey: ["api-health"],
    queryFn: fetchHealth,
    refetchInterval: 5_000,
  });

  const readyQuery = useQuery({
    queryKey: ["api-readiness"],
    queryFn: fetchReadiness,
    refetchInterval: 5_000,
  });

  const isRefreshing = healthQuery.isFetching || readyQuery.isFetching;

  const handleRefresh = () => {
    void healthQuery.refetch();
    void readyQuery.refetch();
  };

  const apiStatus = healthQuery.isLoading
    ? "loading"
    : healthQuery.isError
      ? "offline"
      : "ok";

  const pgComponent = readyQuery.data?.data.components.postgres;
  const redisComponent = readyQuery.data?.data.components.redis;

  const pgStatus = readyQuery.isLoading
    ? "loading"
    : readyQuery.isError
      ? "offline"
      : pgComponent?.status === "ok"
        ? "ok"
        : "degraded";

  const redisStatus = readyQuery.isLoading
    ? "loading"
    : readyQuery.isError
      ? "offline"
      : redisComponent?.status === "ok"
        ? "ok"
        : "degraded";

  return (
    <section className="rounded-xl border border-zinc-800 bg-zinc-900/60 p-6">
      <div className="flex flex-wrap items-start justify-between gap-4 border-b border-zinc-800 pb-4">
        <div>
          <h2 className="text-base font-semibold text-zinc-100">Backend & Infrastructure Health</h2>
          <p className="mt-1 text-xs text-zinc-400">
            Live-polling FastAPI <code className="font-mono text-zinc-300">/healthz</code> and{" "}
            <code className="font-mono text-zinc-300">/readyz</code> every 5s via TanStack Query.
          </p>
        </div>

        <button
          type="button"
          onClick={handleRefresh}
          disabled={isRefreshing}
          className="inline-flex items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-xs font-medium text-zinc-200 transition-colors hover:bg-zinc-700 disabled:opacity-60"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`} />
          Refresh
        </button>
      </div>

      <div className="mt-5 grid gap-4 md:grid-cols-3">
        <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-medium text-zinc-200">
              <Server className="h-4 w-4 text-zinc-400" />
              FastAPI
            </div>
            <StatusPill status={apiStatus} />
          </div>
          <p className="mt-3 font-mono text-[11px] text-zinc-500">
            {healthQuery.data
              ? `${healthQuery.data.service} · status=${healthQuery.data.status}`
              : healthQuery.isError
                ? "Could not reach /healthz"
                : "Connecting..."}
          </p>
        </div>

        <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-medium text-zinc-200">
              <Database className="h-4 w-4 text-zinc-400" />
              PostgreSQL
            </div>
            <StatusPill status={pgStatus} />
          </div>
          <p className="mt-3 font-mono text-[11px] text-zinc-500">
            {pgComponent
              ? `pgvector=${String(pgComponent.pgvector_enabled ?? false)}${pgComponent.detail ? ` · ${pgComponent.detail}` : ""}`
              : readyQuery.isError
                ? "Waiting for API /readyz"
                : "Checking extension..."}
          </p>
        </div>

        <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-medium text-zinc-200">
              <Database className="h-4 w-4 text-zinc-400" />
              Redis
            </div>
            <StatusPill status={redisStatus} />
          </div>
          <p className="mt-3 font-mono text-[11px] text-zinc-500">
            {redisComponent
              ? redisComponent.detail ?? "PING ok (Streams & Pub/Sub ready)"
              : readyQuery.isError
                ? "Waiting for API /readyz"
                : "Checking PING..."}
          </p>
        </div>
      </div>

      <div className="mt-5 flex flex-wrap items-center justify-between gap-2 border-t border-zinc-800 pt-4 text-xs text-zinc-500">
        <span>
          API Base URL: <code className="font-mono text-zinc-300">{API_BASE_URL}</code>
        </span>
        <span>
          Readiness HTTP:{" "}
          <code className="font-mono text-zinc-300">
            {readyQuery.data ? `${readyQuery.data.httpStatus} (${readyQuery.data.data.status})` : "—"}
          </code>
        </span>
      </div>
    </section>
  );
}
