"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileDiff,
  GitPullRequest,
  Loader2,
  Radio,
  ShieldCheck,
  TriangleAlert,
  XCircle,
} from "lucide-react";
import { useMemo, useState } from "react";

import { DiffVerificationPanel } from "@/components/diff-verification-panel";
import { RunStateBadge } from "@/components/status-badge";
import { Button } from "@/components/ui/button";
import {
  ApiError,
  getRepository,
  getRun,
  getRunIssue,
  getRunPullRequest,
  listRunEvents,
  listRunPatches,
  listRunSteps,
  type RunEventResponse,
  type RunState,
  type RunStepResponse,
} from "@/lib/api";
import { formatCostUsd, formatTimestamp, formatTokens, shortSha } from "@/lib/format";
import { useRunEventsStream, type SseConnectionStatus } from "@/lib/use-run-events-stream";

const HAPPY_PATH_STATES: readonly RunState[] = [
  "QUEUED",
  "INDEXING",
  "RETRIEVING",
  "DIAGNOSING",
  "PATCHING",
  "VERIFYING",
  "PR_CREATED",
];

const FAILURE_TERMINAL_STATES: ReadonlySet<string> = new Set<RunState>([
  "FAILED",
  "BUDGET_EXCEEDED",
  "TIMED_OUT",
  "LOW_CONFIDENCE",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isSafeHttpUrl(raw: string | null | undefined): string | null {
  if (!raw) {
    return null;
  }
  try {
    const parsed = new URL(raw);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.toString();
    }
  } catch {
    return null;
  }
  return null;
}

interface ConfidenceEvidenceRef {
  filePath: string;
  startLine: number;
  endLine: number;
  symbolName: string | null;
  rationale: string;
}

interface ParsedConfidencePayload {
  passed: boolean | null;
  confidenceScore: number | null;
  rootCause: string | null;
  affectedFiles: string[];
  evidenceRefs: ConfidenceEvidenceRef[];
  reproductionPlan: string | null;
  rejectionReasons: string[];
}

function parseConfidencePayload(raw: Record<string, unknown> | null): ParsedConfidencePayload | null {
  if (!raw) {
    return null;
  }
  const assessment = isRecord(raw.assessment) ? raw.assessment : raw;
  const affectedFiles = Array.isArray(assessment.affected_files)
    ? assessment.affected_files.filter((item): item is string => typeof item === "string")
    : [];
  const rejectionReasons = Array.isArray(raw.rejection_reasons)
    ? raw.rejection_reasons.filter((item): item is string => typeof item === "string")
    : [];

  const evidenceRefs: ConfidenceEvidenceRef[] = [];
  if (Array.isArray(assessment.evidence_refs)) {
    for (const item of assessment.evidence_refs) {
      if (!isRecord(item)) {
        continue;
      }
      if (
        typeof item.file_path === "string" &&
        typeof item.start_line === "number" &&
        typeof item.end_line === "number" &&
        typeof item.rationale === "string"
      ) {
        evidenceRefs.push({
          filePath: item.file_path,
          startLine: item.start_line,
          endLine: item.end_line,
          symbolName: typeof item.symbol_name === "string" ? item.symbol_name : null,
          rationale: item.rationale,
        });
      }
    }
  }

  return {
    passed: typeof raw.passed === "boolean" ? raw.passed : null,
    confidenceScore:
      typeof assessment.confidence_score === "number" &&
      Number.isFinite(assessment.confidence_score)
        ? assessment.confidence_score
        : null,
    rootCause: typeof assessment.root_cause === "string" ? assessment.root_cause : null,
    affectedFiles,
    evidenceRefs,
    reproductionPlan:
      typeof assessment.reproduction_plan === "string" && assessment.reproduction_plan.trim()
        ? assessment.reproduction_plan
        : null,
    rejectionReasons,
  };
}

function SseStatusPill({
  status,
  lastSeq,
}: {
  status: SseConnectionStatus;
  lastSeq: number;
}) {
  if (status === "live") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-0.5 font-mono text-[11px] font-medium text-emerald-300">
        <Radio className="h-3 w-3 animate-pulse" />
        Live SSE · seq #{lastSeq}
      </span>
    );
  }
  if (status === "reconnecting") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/30 bg-amber-500/10 px-2.5 py-0.5 font-mono text-[11px] font-medium text-amber-300">
        <Loader2 className="h-3 w-3 animate-spin" />
        Reconnecting...
      </span>
    );
  }
  if (status === "connecting") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-zinc-700 bg-zinc-800 px-2.5 py-0.5 font-mono text-[11px] font-medium text-zinc-300">
        <Loader2 className="h-3 w-3 animate-spin" />
        Connecting SSE...
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-zinc-700 bg-zinc-900 px-2.5 py-0.5 font-mono text-[11px] font-medium text-zinc-400">
      SSE Closed · seq #{lastSeq}
    </span>
  );
}

function prStatusClasses(status: string): string {
  if (status === "MERGED") {
    return "border-violet-500/30 bg-violet-500/10 text-violet-300";
  }
  if (status === "OPEN") {
    return "border-emerald-500/30 bg-emerald-500/10 text-emerald-300";
  }
  return "border-zinc-700 bg-zinc-800 text-zinc-300";
}

function stepStatusClasses(status: string): string {
  if (status === "SUCCEEDED") {
    return "border-emerald-500/30 bg-emerald-500/10 text-emerald-300";
  }
  if (status === "FAILED") {
    return "border-red-500/30 bg-red-500/10 text-red-300";
  }
  if (status === "SKIPPED") {
    return "border-zinc-700 bg-zinc-800 text-zinc-400";
  }
  return "border-amber-500/30 bg-amber-500/10 text-amber-300";
}

function StepTimelineItem({ step }: { step: RunStepResponse }) {
  const [expanded, setExpanded] = useState(false);
  const hasPayload = step.input_payload !== null || step.output_payload !== null;

  return (
    <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-zinc-200">
            #{step.step_number}
          </span>
          <RunStateBadge state={step.state} />
          <span className="font-mono text-xs font-medium text-zinc-100">
            {step.tool_name ?? "LLM Reasoning"}
          </span>
          <span
            className={`rounded-full border px-2 py-0.5 font-mono text-[10px] font-medium ${stepStatusClasses(step.status)}`}
          >
            {step.status}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-zinc-400">
          {step.duration_ms !== null ? <span>{step.duration_ms}ms</span> : null}
          <span>
            {formatTokens(step.input_tokens)}↑ / {formatTokens(step.output_tokens)}↓
          </span>
          <span>{formatCostUsd(step.cost_usd)}</span>
        </div>
      </div>

      <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-[11px] text-zinc-500">
        <div className="flex flex-wrap items-center gap-3 font-mono">
          {step.args_hash ? (
            <span title={step.args_hash}>args_hash: {shortSha(step.args_hash, 12)}</span>
          ) : null}
          <span>{formatTimestamp(step.created_at)}</span>
        </div>
        {hasPayload ? (
          <button
            type="button"
            onClick={() => setExpanded((prev) => !prev)}
            className="inline-flex items-center gap-1 font-sans text-[11px] text-zinc-400 hover:text-zinc-200"
          >
            {expanded ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            {expanded ? "Hide JSON" : "Inspect JSON"}
          </button>
        ) : null}
      </div>

      {expanded && hasPayload ? (
        <div className="mt-3 grid gap-3 border-t border-zinc-800/80 pt-3 md:grid-cols-2">
          <div>
            <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-zinc-500">
              input_payload
            </div>
            <pre className="max-h-60 overflow-auto rounded-md border border-zinc-800 bg-zinc-950 p-2.5 font-mono text-[11px] text-zinc-300">
              {JSON.stringify(step.input_payload, null, 2)}
            </pre>
          </div>
          <div>
            <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-zinc-500">
              output_payload
            </div>
            <pre className="max-h-60 overflow-auto rounded-md border border-zinc-800 bg-zinc-950 p-2.5 font-mono text-[11px] text-zinc-300">
              {JSON.stringify(step.output_payload, null, 2)}
            </pre>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function EventFeedItem({ event }: { event: RunEventResponse }) {
  const [expanded, setExpanded] = useState(false);

  return (
    <div className="rounded-lg border border-zinc-800/90 bg-zinc-950/60 px-3.5 py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-mono text-[11px] font-semibold text-zinc-400">
            #{event.seq}
          </span>
          <span className="rounded border border-zinc-700 bg-zinc-900 px-1.5 py-0.5 font-mono text-[11px] text-zinc-200">
            {event.event_type}
          </span>
        </div>
        <div className="flex items-center gap-3">
          <span className="font-mono text-[11px] text-zinc-500">
            {formatTimestamp(event.created_at)}
          </span>
          <button
            type="button"
            onClick={() => setExpanded((prev) => !prev)}
            className="inline-flex items-center gap-1 text-[11px] text-zinc-400 hover:text-zinc-200"
          >
            {expanded ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            Payload
          </button>
        </div>
      </div>

      {expanded ? (
        <pre className="mt-2 max-h-56 overflow-auto rounded-md border border-zinc-800 bg-zinc-950 p-2.5 font-mono text-[11px] text-zinc-300">
          {JSON.stringify(event.payload, null, 2)}
        </pre>
      ) : null}
    </div>
  );
}

export function RunDetailView() {
  const params = useParams<{ id: string }>();
  const runId = typeof params.id === "string" ? params.id : "";
  const [activeTab, setActiveTab] = useState<"trace" | "diff">("trace");
  const [newestEventsFirst, setNewestEventsFirst] = useState(true);

  const runQuery = useQuery({
    queryKey: ["run", runId],
    queryFn: () => getRun(runId),
    enabled: Boolean(runId),
  });

  const issueQuery = useQuery({
    queryKey: ["run-issue", runId],
    queryFn: () => getRunIssue(runId),
    enabled: Boolean(runId),
  });

  const repoQuery = useQuery({
    queryKey: ["repository", runQuery.data?.repository_id],
    queryFn: () => getRepository(runQuery.data?.repository_id ?? ""),
    enabled: Boolean(runQuery.data?.repository_id),
  });

  const stepsQuery = useQuery({
    queryKey: ["run-steps", runId],
    queryFn: () => listRunSteps(runId, { limit: 500 }),
    enabled: Boolean(runId),
  });

  const patchesQuery = useQuery({
    queryKey: ["run-patches", runId],
    queryFn: () => listRunPatches(runId, { limit: 50 }),
    enabled: Boolean(runId),
  });

  const eventsQuery = useQuery({
    queryKey: ["run-events", runId],
    queryFn: () => listRunEvents(runId, { limit: 1000 }),
    enabled: Boolean(runId),
  });

  const prQuery = useQuery({
    queryKey: ["run-pr", runId],
    queryFn: () => getRunPullRequest(runId),
    enabled: Boolean(runId),
  });

  const stream = useRunEventsStream(runId, eventsQuery.data ?? [], {
    enabled: Boolean(runId) && !runQuery.isError,
  });

  const orderedEvents = useMemo(() => {
    return newestEventsFirst ? [...stream.events].reverse() : stream.events;
  }, [newestEventsFirst, stream.events]);

  const confidence = useMemo(
    () => parseConfidencePayload(runQuery.data?.confidence_payload ?? null),
    [runQuery.data?.confidence_payload],
  );

  if (runQuery.isLoading) {
    return (
      <div className="mx-auto max-w-6xl space-y-4">
        <Link
          href="/runs"
          className="inline-flex items-center gap-1.5 text-xs text-zinc-400 hover:text-zinc-200"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back to Runs
        </Link>
        <div className="flex items-center gap-2 rounded-xl border border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading run details...
        </div>
      </div>
    );
  }

  if (runQuery.isError || !runQuery.data) {
    const isNotFound = runQuery.error instanceof ApiError && runQuery.error.status === 404;
    return (
      <div className="mx-auto max-w-6xl space-y-4">
        <Link
          href="/runs"
          className="inline-flex items-center gap-1.5 text-xs text-zinc-400 hover:text-zinc-200"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back to Runs
        </Link>
        <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-red-500/30 bg-red-500/10 p-6 text-sm text-red-300">
          <span className="inline-flex items-center gap-2">
            <TriangleAlert className="h-4 w-4 shrink-0" />
            {isNotFound
              ? `Run ${runId} was not found.`
              : runQuery.error instanceof ApiError
                ? runQuery.error.detail
                : "Could not reach FastAPI to load this run."}
          </span>
          {!isNotFound ? (
            <Button type="button" variant="outline" size="sm" onClick={() => void runQuery.refetch()}>
              Retry
            </Button>
          ) : null}
        </div>
      </div>
    );
  }

  const run = runQuery.data;
  const issue = issueQuery.data;
  const repo = repoQuery.data;
  const steps = stepsQuery.data ?? [];
  const patches = patchesQuery.data ?? [];
  const pr = prQuery.data ?? null;
  const issueHref = isSafeHttpUrl(issue?.url);
  const prHref = isSafeHttpUrl(pr?.pr_url);
  const isFailureTerminal = FAILURE_TERMINAL_STATES.has(run.state);
  const currentHappyIndex = HAPPY_PATH_STATES.indexOf(run.state as RunState);

  return (
    <div className="mx-auto max-w-6xl space-y-6">
      <header className="space-y-3">
        <Link
          href="/runs"
          className="inline-flex items-center gap-1.5 text-xs text-zinc-400 hover:text-zinc-200"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back to Runs
        </Link>

        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-1.5">
            <div className="flex flex-wrap items-center gap-2.5">
              <RunStateBadge state={run.state} />
              <SseStatusPill status={stream.connectionStatus} lastSeq={stream.lastSeq} />
            </div>
            <h1 className="text-xl font-semibold tracking-tight text-zinc-50">
              {issue ? (
                <>
                  <span className="font-mono text-zinc-400">#{issue.issue_number}</span>{" "}
                  {issue.title}
                </>
              ) : (
                <span className="font-mono">Run {shortSha(run.id, 12)}</span>
              )}
            </h1>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-xs text-zinc-400">
              <span>{repo ? `${repo.owner}/${repo.name}` : shortSha(run.repository_id, 8)}</span>
              <span title={run.commit_sha}>commit: {shortSha(run.commit_sha, 10)}</span>
              <span>v{run.version}</span>
              {issueHref ? (
                <a
                  href={issueHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-sans text-sky-400 hover:text-sky-300"
                >
                  Open issue
                  <ExternalLink className="h-3 w-3" />
                </a>
              ) : null}
            </div>
          </div>
        </div>
      </header>

      <section className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
        <div className="mb-3 text-[11px] font-medium uppercase tracking-wider text-zinc-500">
          State Machine Progression
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {HAPPY_PATH_STATES.map((stage, index) => {
            const isCurrent = run.state === stage;
            const isCompleted =
              currentHappyIndex > index ||
              (run.state === "PR_CREATED" && stage === "PR_CREATED");
            return (
              <div key={stage} className="flex items-center gap-2">
                <span
                  className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-mono text-[11px] font-medium ${
                    isCurrent
                      ? "border-sky-400/60 bg-sky-500/15 text-sky-200"
                      : isCompleted
                        ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                        : "border-zinc-800 bg-zinc-950/60 text-zinc-500"
                  }`}
                >
                  {isCompleted ? <CheckCircle2 className="h-3 w-3" /> : null}
                  {stage}
                </span>
                {index < HAPPY_PATH_STATES.length - 1 ? (
                  <span className="text-zinc-600">→</span>
                ) : null}
              </div>
            );
          })}
        </div>

        {isFailureTerminal ? (
          <div className="mt-4 flex items-start gap-2.5 rounded-lg border border-red-500/30 bg-red-500/10 p-3 text-xs text-red-200">
            <XCircle className="mt-0.5 h-4 w-4 shrink-0 text-red-400" />
            <div>
              <div className="font-mono font-semibold">Terminal state: {run.state}</div>
              {run.error_message ? (
                <p className="mt-1 whitespace-pre-wrap text-red-200/90">{run.error_message}</p>
              ) : (
                <p className="mt-1 text-red-200/70">No error message recorded.</p>
              )}
            </div>
          </div>
        ) : null}
      </section>

      <section className="grid gap-4 lg:grid-cols-3">
        <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
          <h2 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
            Budget & Cost Meter
          </h2>
          <dl className="mt-3 space-y-2 text-xs">
            <div className="flex items-center justify-between">
              <dt className="text-zinc-400">Steps</dt>
              <dd className="font-mono text-zinc-100">
                {run.steps_used} / {run.max_steps}
              </dd>
            </div>
            <div className="flex items-center justify-between">
              <dt className="text-zinc-400">Tokens</dt>
              <dd className="font-mono text-zinc-100">
                {formatTokens(run.tokens_used)}
                {run.max_tokens !== null ? ` / ${formatTokens(run.max_tokens)}` : ""}
              </dd>
            </div>
            <div className="flex items-center justify-between">
              <dt className="text-zinc-400">Cost (USD)</dt>
              <dd className="font-mono text-zinc-100">
                {formatCostUsd(run.cost_usd)}
                {run.max_cost_usd !== null ? ` / ${formatCostUsd(run.max_cost_usd)}` : ""}
              </dd>
            </div>
            <div className="border-t border-zinc-800 pt-2 text-[11px]">
              <div className="flex items-center justify-between text-zinc-500">
                <dt>Started</dt>
                <dd className="font-mono">{formatTimestamp(run.started_at)}</dd>
              </div>
              <div className="mt-1 flex items-center justify-between text-zinc-500">
                <dt>Completed</dt>
                <dd className="font-mono">{formatTimestamp(run.completed_at)}</dd>
              </div>
            </div>
          </dl>
        </div>

        <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
              Confidence Gate
            </h2>
            {confidence?.passed === true ? (
              <span className="inline-flex items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 font-mono text-[10px] text-emerald-300">
                <ShieldCheck className="h-3 w-3" />
                PASSED
              </span>
            ) : confidence?.passed === false ? (
              <span className="inline-flex items-center gap-1 rounded-full border border-yellow-500/30 bg-yellow-500/10 px-2 py-0.5 font-mono text-[10px] text-yellow-300">
                <XCircle className="h-3 w-3" />
                REJECTED
              </span>
            ) : null}
          </div>

          {!confidence ? (
            <p className="mt-3 text-xs text-zinc-500">No root-cause assessment recorded yet.</p>
          ) : (
            <div className="mt-3 space-y-2 text-xs">
              {confidence.confidenceScore !== null ? (
                <div className="font-mono text-zinc-200">
                  Score: {(confidence.confidenceScore * 100).toFixed(0)}%
                </div>
              ) : null}
              {confidence.rootCause ? (
                <p className="line-clamp-3 text-zinc-300">{confidence.rootCause}</p>
              ) : null}
              {confidence.affectedFiles.length > 0 ? (
                <div className="flex flex-wrap gap-1 pt-1">
                  {confidence.affectedFiles.map((file) => (
                    <span
                      key={file}
                      className="rounded border border-zinc-700 bg-zinc-950 px-1.5 py-0.5 font-mono text-[10px] text-zinc-300"
                    >
                      {file}
                    </span>
                  ))}
                </div>
              ) : null}
              {confidence.rejectionReasons.length > 0 ? (
                <ul className="list-inside list-disc text-[11px] text-yellow-300">
                  {confidence.rejectionReasons.map((reason) => (
                    <li key={reason}>{reason}</li>
                  ))}
                </ul>
              ) : null}
              {confidence.evidenceRefs.length > 0 ? (
                <div className="text-[11px] text-zinc-500">
                  {confidence.evidenceRefs.length} evidence ref(s) cited
                </div>
              ) : null}
            </div>
          )}
        </div>

        <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-4">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
              Tracked Pull Request
            </h2>
            {pr ? (
              <span
                className={`rounded-full border px-2 py-0.5 font-mono text-[10px] font-medium ${prStatusClasses(pr.status)}`}
              >
                {pr.status}
              </span>
            ) : null}
          </div>

          {!pr ? (
            <div className="mt-3 flex items-center gap-2 text-xs text-zinc-500">
              <GitPullRequest className="h-4 w-4 shrink-0" />
              No PR opened yet
            </div>
          ) : (
            <div className="mt-3 space-y-2 text-xs">
              <div className="font-mono text-sm font-semibold text-zinc-100">
                PR #{pr.pr_number}
              </div>
              <div className="font-mono text-[11px] text-zinc-400">{pr.branch_name}</div>
              {prHref ? (
                <a
                  href={prHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 text-sky-400 hover:text-sky-300"
                >
                  Open Pull Request
                  <ExternalLink className="h-3 w-3" />
                </a>
              ) : null}
            </div>
          )}
        </div>
      </section>

      <section className="space-y-4">
        <div className="flex flex-wrap items-center gap-2 border-b border-zinc-800">
          <button
            type="button"
            onClick={() => setActiveTab("trace")}
            className={`inline-flex items-center gap-1.5 border-b-2 px-4 py-2.5 text-sm font-medium transition-colors ${
              activeTab === "trace"
                ? "border-emerald-400 text-zinc-50"
                : "border-transparent text-zinc-400 hover:text-zinc-200"
            }`}
          >
            <Activity className="h-4 w-4" />
            Live Run Trace ({steps.length} steps · {stream.events.length} events)
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("diff")}
            className={`inline-flex items-center gap-1.5 border-b-2 px-4 py-2.5 text-sm font-medium transition-colors ${
              activeTab === "diff"
                ? "border-emerald-400 text-zinc-50"
                : "border-transparent text-zinc-400 hover:text-zinc-200"
            }`}
          >
            <FileDiff className="h-4 w-4" />
            Diff & Verification ({patches.length})
          </button>
        </div>

        {activeTab === "trace" ? (
          <div className="grid gap-6 lg:grid-cols-2">
            <div className="space-y-3">
              <h3 className="flex items-center gap-2 text-sm font-semibold text-zinc-100">
                Agent Steps
                <code className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[10px] font-normal text-zinc-400">
                  step_number ASC
                </code>
              </h3>
              {stepsQuery.isLoading ? (
                <div className="flex items-center gap-2 text-xs text-zinc-400">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  Loading steps...
                </div>
              ) : steps.length === 0 ? (
                <p className="rounded-lg border border-dashed border-zinc-800 p-6 text-xs text-zinc-500">
                  No steps recorded yet.
                </p>
              ) : (
                <div className="space-y-2.5">
                  {steps.map((step) => (
                    <StepTimelineItem key={step.id} step={step} />
                  ))}
                </div>
              )}
            </div>

            <div className="space-y-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-zinc-100">
                  Live Event Log ({stream.events.length})
                </h3>
                <button
                  type="button"
                  onClick={() => setNewestEventsFirst((prev) => !prev)}
                  className="rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 text-[11px] text-zinc-300 hover:bg-zinc-800"
                >
                  {newestEventsFirst ? "Newest first" : "Oldest first"}
                </button>
              </div>
              {eventsQuery.isLoading && stream.events.length === 0 ? (
                <div className="flex items-center gap-2 text-xs text-zinc-400">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  Loading events...
                </div>
              ) : orderedEvents.length === 0 ? (
                <p className="rounded-lg border border-dashed border-zinc-800 p-6 text-xs text-zinc-500">
                  Waiting for run events...
                </p>
              ) : (
                <div className="space-y-2">
                  {orderedEvents.map((event) => (
                    <EventFeedItem key={`${event.run_id}-${event.seq}`} event={event} />
                  ))}
                </div>
              )}
            </div>
          </div>
        ) : (
          <DiffVerificationPanel patches={patches} />
        )}
      </section>
    </div>
  );
}
