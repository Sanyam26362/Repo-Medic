import type { RunState, SnapshotStatus } from "@/lib/api";

export const ALL_RUN_STATES: readonly RunState[] = [
  "QUEUED",
  "INDEXING",
  "RETRIEVING",
  "DIAGNOSING",
  "PATCHING",
  "VERIFYING",
  "PR_CREATED",
  "FAILED",
  "BUDGET_EXCEEDED",
  "TIMED_OUT",
  "LOW_CONFIDENCE",
];

export const ACTIVE_RUN_STATES: ReadonlySet<string> = new Set<RunState>([
  "QUEUED",
  "INDEXING",
  "RETRIEVING",
  "DIAGNOSING",
  "PATCHING",
  "VERIFYING",
]);

export const ALL_SNAPSHOT_STATUSES: readonly SnapshotStatus[] = [
  "PENDING",
  "INDEXING",
  "READY",
  "FAILED",
];

interface BadgeStyle {
  label: string;
  classes: string;
  dot: string;
}

const RUN_STATE_STYLES: Record<RunState, BadgeStyle> = {
  QUEUED: {
    label: "QUEUED",
    classes: "border-zinc-700 bg-zinc-800/80 text-zinc-300",
    dot: "bg-zinc-400",
  },
  INDEXING: {
    label: "INDEXING",
    classes: "border-sky-500/30 bg-sky-500/10 text-sky-300",
    dot: "bg-sky-400",
  },
  RETRIEVING: {
    label: "RETRIEVING",
    classes: "border-cyan-500/30 bg-cyan-500/10 text-cyan-300",
    dot: "bg-cyan-400",
  },
  DIAGNOSING: {
    label: "DIAGNOSING",
    classes: "border-indigo-500/30 bg-indigo-500/10 text-indigo-300",
    dot: "bg-indigo-400",
  },
  PATCHING: {
    label: "PATCHING",
    classes: "border-violet-500/30 bg-violet-500/10 text-violet-300",
    dot: "bg-violet-400",
  },
  VERIFYING: {
    label: "VERIFYING",
    classes: "border-amber-500/30 bg-amber-500/10 text-amber-300",
    dot: "bg-amber-400",
  },
  PR_CREATED: {
    label: "PR_CREATED",
    classes: "border-emerald-500/30 bg-emerald-500/10 text-emerald-300",
    dot: "bg-emerald-400",
  },
  FAILED: {
    label: "FAILED",
    classes: "border-red-500/30 bg-red-500/10 text-red-300",
    dot: "bg-red-400",
  },
  BUDGET_EXCEEDED: {
    label: "BUDGET_EXCEEDED",
    classes: "border-orange-500/30 bg-orange-500/10 text-orange-300",
    dot: "bg-orange-400",
  },
  TIMED_OUT: {
    label: "TIMED_OUT",
    classes: "border-rose-500/30 bg-rose-500/10 text-rose-300",
    dot: "bg-rose-400",
  },
  LOW_CONFIDENCE: {
    label: "LOW_CONFIDENCE",
    classes: "border-yellow-500/30 bg-yellow-500/10 text-yellow-300",
    dot: "bg-yellow-400",
  },
};

const SNAPSHOT_STATUS_STYLES: Record<SnapshotStatus, BadgeStyle> = {
  PENDING: {
    label: "PENDING",
    classes: "border-zinc-700 bg-zinc-800/80 text-zinc-300",
    dot: "bg-zinc-400",
  },
  INDEXING: {
    label: "INDEXING",
    classes: "border-sky-500/30 bg-sky-500/10 text-sky-300",
    dot: "bg-sky-400",
  },
  READY: {
    label: "READY",
    classes: "border-emerald-500/30 bg-emerald-500/10 text-emerald-300",
    dot: "bg-emerald-400",
  },
  FAILED: {
    label: "FAILED",
    classes: "border-red-500/30 bg-red-500/10 text-red-300",
    dot: "bg-red-400",
  },
};

const FALLBACK_STYLE: BadgeStyle = {
  label: "UNKNOWN",
  classes: "border-zinc-700 bg-zinc-800/80 text-zinc-300",
  dot: "bg-zinc-400",
};

function isRunState(value: string): value is RunState {
  return value in RUN_STATE_STYLES;
}

function isSnapshotStatus(value: string): value is SnapshotStatus {
  return value in SNAPSHOT_STATUS_STYLES;
}

export function RunStateBadge({ state }: { state: string }) {
  const style = isRunState(state) ? RUN_STATE_STYLES[state] : { ...FALLBACK_STYLE, label: state };
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 font-mono text-[11px] font-medium whitespace-nowrap ${style.classes}`}
    >
      <span className={`h-1.5 w-1.5 rounded-full ${style.dot}`} />
      {style.label}
    </span>
  );
}

export function SnapshotStatusBadge({ status }: { status: string }) {
  const style = isSnapshotStatus(status)
    ? SNAPSHOT_STATUS_STYLES[status]
    : { ...FALLBACK_STYLE, label: status };
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 font-mono text-[11px] font-medium whitespace-nowrap ${style.classes}`}
    >
      <span className={`h-1.5 w-1.5 rounded-full ${style.dot}`} />
      {style.label}
    </span>
  );
}
