"use client";

import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileDiff,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  XCircle,
} from "lucide-react";
import { useState } from "react";

import type { PatchResponse } from "@/lib/api";
import { formatTimestamp, shortSha } from "@/lib/format";

interface StaticValidationInfo {
  valid: boolean;
  additions: number;
  deletions: number;
  diffBytes: number;
  protectedViolations: string[];
  errors: string[];
}

interface StageArtifactInfo {
  stage: string;
  executed: boolean;
  exitCode: number | null;
  passed: number;
  failed: number;
  errors: number;
  durationMs: number;
  timedOut: boolean;
  testPaths: string[];
  stdoutTail: string;
  stderrTail: string;
  passedStage: boolean;
  verdictReason: string;
}

interface ParsedVerificationLogs {
  staticValidation: StaticValidationInfo | null;
  reproBase: StageArtifactInfo | null;
  reproPatched: StageArtifactInfo | null;
  regression: StageArtifactInfo | null;
  summaryReasons: string[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter((item): item is string => typeof item === "string");
}

function readNumber(value: unknown, fallback = 0): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function parseStageArtifact(raw: unknown, defaultStage: string): StageArtifactInfo | null {
  if (!isRecord(raw)) {
    return null;
  }
  return {
    stage: typeof raw.stage === "string" ? raw.stage : defaultStage,
    executed: raw.executed === true,
    exitCode: typeof raw.exit_code === "number" ? raw.exit_code : null,
    passed: readNumber(raw.passed),
    failed: readNumber(raw.failed),
    errors: readNumber(raw.errors),
    durationMs: readNumber(raw.duration_ms),
    timedOut: raw.timed_out === true,
    testPaths: readStringArray(raw.test_paths),
    stdoutTail: typeof raw.stdout_tail === "string" ? raw.stdout_tail : "",
    stderrTail: typeof raw.stderr_tail === "string" ? raw.stderr_tail : "",
    passedStage: raw.passed_stage === true,
    verdictReason: typeof raw.verdict_reason === "string" ? raw.verdict_reason : "",
  };
}

function parseVerificationLogs(raw: PatchResponse["verification_logs"]): ParsedVerificationLogs {
  if (!isRecord(raw)) {
    return {
      staticValidation: null,
      reproBase: null,
      reproPatched: null,
      regression: null,
      summaryReasons: [],
    };
  }
  let staticValidation: StaticValidationInfo | null = null;
  if (isRecord(raw.static_validation)) {
    const sv = raw.static_validation;
    staticValidation = {
      valid: sv.valid === true,
      additions: readNumber(sv.additions),
      deletions: readNumber(sv.deletions),
      diffBytes: readNumber(sv.diff_bytes),
      protectedViolations: readStringArray(sv.protected_violations),
      errors: readStringArray(sv.errors),
    };
  }
  return {
    staticValidation,
    reproBase: parseStageArtifact(raw.repro_base, "repro_base"),
    reproPatched: parseStageArtifact(raw.repro_patched, "repro_patched"),
    regression: parseStageArtifact(raw.regression, "regression"),
    summaryReasons: readStringArray(raw.summary_reasons),
  };
}

function VerdictBadge({ passed, label }: { passed: boolean | null; label: string }) {
  if (passed === true) {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-0.5 font-mono text-[11px] font-medium text-emerald-300">
        <CheckCircle2 className="h-3.5 w-3.5" />
        {label}: PASS
      </span>
    );
  }
  if (passed === false) {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-red-500/30 bg-red-500/10 px-2.5 py-0.5 font-mono text-[11px] font-medium text-red-300">
        <XCircle className="h-3.5 w-3.5" />
        {label}: FAIL
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-zinc-700 bg-zinc-800/80 px-2.5 py-0.5 font-mono text-[11px] font-medium text-zinc-400">
      {label}: PENDING
    </span>
  );
}

function StageCard({ title, artifact }: { title: string; artifact: StageArtifactInfo | null }) {
  const [logsOpen, setLogsOpen] = useState(false);

  if (!artifact) {
    return (
      <div className="rounded-lg border border-zinc-800 bg-zinc-950/50 p-4">
        <div className="flex items-center justify-between">
          <h4 className="font-mono text-xs font-medium text-zinc-300">{title}</h4>
          <VerdictBadge passed={null} label="Stage" />
        </div>
        <p className="mt-2 text-xs text-zinc-500">No artifact recorded for this stage.</p>
      </div>
    );
  }

  const hasLogs = artifact.stdoutTail.length > 0 || artifact.stderrTail.length > 0;

  return (
    <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="space-y-0.5">
          <h4 className="font-mono text-xs font-semibold text-zinc-200">{title}</h4>
          <p className="font-mono text-[11px] text-zinc-500">
            exit={artifact.exitCode ?? "—"} · passed={artifact.passed} · failed={artifact.failed} ·
            errors={artifact.errors} · {artifact.durationMs}ms
            {artifact.timedOut ? " · TIMED_OUT" : ""}
          </p>
        </div>
        <VerdictBadge passed={artifact.executed ? artifact.passedStage : null} label="Stage" />
      </div>

      {artifact.verdictReason ? (
        <p className="mt-2 text-xs text-zinc-400">{artifact.verdictReason}</p>
      ) : null}

      {artifact.testPaths.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-1">
          {artifact.testPaths.map((testPath) => (
            <span
              key={testPath}
              className="rounded border border-zinc-800 bg-zinc-900 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400"
            >
              {testPath}
            </span>
          ))}
        </div>
      ) : null}

      {hasLogs ? (
        <div className="mt-3 border-t border-zinc-800/80 pt-2">
          <button
            type="button"
            onClick={() => setLogsOpen((prev) => !prev)}
            className="inline-flex items-center gap-1.5 text-[11px] font-medium text-zinc-400 hover:text-zinc-200"
          >
            {logsOpen ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            <Terminal className="h-3 w-3" />
            {logsOpen ? "Hide logs" : "Show stdout / stderr tail"}
          </button>
          {logsOpen ? (
            <div className="mt-2 space-y-2">
              {artifact.stdoutTail ? (
                <div>
                  <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-zinc-500">
                    stdout_tail
                  </div>
                  <pre className="max-h-64 overflow-auto rounded-md border border-zinc-800 bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-zinc-300">
                    {artifact.stdoutTail}
                  </pre>
                </div>
              ) : null}
              {artifact.stderrTail ? (
                <div>
                  <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-red-400/80">
                    stderr_tail
                  </div>
                  <pre className="max-h-64 overflow-auto rounded-md border border-red-500/20 bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-red-200/90">
                    {artifact.stderrTail}
                  </pre>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function diffLineClasses(line: string): string {
  if (line.startsWith("+++") || line.startsWith("---")) {
    return "bg-zinc-900/90 font-semibold text-zinc-300";
  }
  if (line.startsWith("@@")) {
    return "bg-sky-500/10 text-sky-300";
  }
  if (line.startsWith("+")) {
    return "bg-emerald-500/10 text-emerald-300";
  }
  if (line.startsWith("-")) {
    return "bg-red-500/10 text-red-300";
  }
  return "text-zinc-300";
}

function UnifiedDiffViewer({ diff }: { diff: string }) {
  const lines = diff.replace(/\r\n/g, "\n").split("\n");
  if (!diff.trim()) {
    return <p className="text-xs text-zinc-500">Unified diff is empty.</p>;
  }
  return (
    <div className="overflow-x-auto rounded-lg border border-zinc-800 bg-zinc-950">
      <div className="min-w-max py-2 font-mono text-[11px] leading-5">
        {lines.map((line, index) => (
          <div key={index} className={`flex gap-3 px-3 ${diffLineClasses(line)}`}>
            <span className="w-8 shrink-0 select-none text-right text-zinc-600">{index + 1}</span>
            <span className="whitespace-pre">{line.length > 0 ? line : " "}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

export function DiffVerificationPanel({ patches }: { patches: readonly PatchResponse[] }) {
  const [selectedPatchId, setSelectedPatchId] = useState<string>("");

  if (patches.length === 0) {
    return (
      <div className="rounded-xl border border-dashed border-zinc-800 bg-zinc-900/40 p-10 text-center">
        <FileDiff className="mx-auto h-6 w-6 text-zinc-500" />
        <h3 className="mt-3 text-sm font-medium text-zinc-200">No patches staged yet</h3>
        <p className="mt-1 text-xs text-zinc-500">
          Patches, static diff checks, and Fail-to-Pass / Pass-to-Pass logs appear once the run
          passes the Confidence Gate and enters PATCHING / VERIFYING.
        </p>
      </div>
    );
  }

  const activePatch = patches.find((patch) => patch.id === selectedPatchId) ?? patches[0];
  const parsedLogs = parseVerificationLogs(activePatch.verification_logs);
  const protectedViolations = parsedLogs.staticValidation?.protectedViolations ?? [];

  return (
    <div className="space-y-6">
      <section className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-5">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-zinc-800 pb-4">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <FileDiff className="h-4 w-4 text-zinc-400" />
              <h3 className="text-sm font-semibold text-zinc-100">Patch Artifact</h3>
              <span
                className="rounded border border-zinc-700 bg-zinc-950 px-2 py-0.5 font-mono text-[10px] text-zinc-400"
                title={activePatch.diff_sha256}
              >
                sha256: {shortSha(activePatch.diff_sha256, 12)}
              </span>
            </div>
            <p className="font-mono text-[11px] text-zinc-500">
              Pinned commit {shortSha(activePatch.commit_sha, 10)} · created{" "}
              {formatTimestamp(activePatch.created_at)}
            </p>
          </div>

          {patches.length > 1 ? (
            <div className="flex items-center gap-2">
              <label htmlFor="patch-selector" className="text-xs text-zinc-400">
                Attempt
              </label>
              <select
                id="patch-selector"
                value={activePatch.id}
                onChange={(event) => setSelectedPatchId(event.target.value)}
                className="h-8 rounded-md border border-zinc-700 bg-zinc-950 px-2.5 font-mono text-xs text-zinc-200 focus:border-zinc-500 focus:outline-none"
              >
                {patches.map((patch, idx) => (
                  <option key={patch.id} value={patch.id}>
                    #{patches.length - idx} · {shortSha(patch.diff_sha256, 8)} (
                    {patch.fail_to_pass_passed && patch.pass_to_pass_passed ? "PASS" : "CHECK"})
                  </option>
                ))}
              </select>
            </div>
          ) : null}
        </div>

        <div className="mt-4 flex flex-wrap items-center gap-2">
          <span className="text-[11px] text-zinc-500">Files changed:</span>
          {activePatch.files_changed.map((file) => (
            <span
              key={file}
              className="rounded border border-zinc-700/80 bg-zinc-950 px-2 py-0.5 font-mono text-[11px] text-zinc-200"
            >
              {file}
            </span>
          ))}
        </div>

        <div className="mt-4 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-xs font-medium text-zinc-200">
              {activePatch.static_valid ? (
                <ShieldCheck className="h-4 w-4 text-emerald-400" />
              ) : (
                <ShieldAlert className="h-4 w-4 text-red-400" />
              )}
              Static Pre-Flight Diff Validation
            </div>
            <VerdictBadge passed={activePatch.static_valid} label="Static" />
          </div>

          {parsedLogs.staticValidation ? (
            <p className="mt-2 font-mono text-[11px] text-zinc-400">
              +{parsedLogs.staticValidation.additions} / -{parsedLogs.staticValidation.deletions}{" "}
              lines · {parsedLogs.staticValidation.diffBytes} bytes
            </p>
          ) : null}

          {protectedViolations.length > 0 ? (
            <div className="mt-2 rounded-md border border-red-500/30 bg-red-500/10 p-2.5 text-xs text-red-300">
              <div className="font-medium">Protected path violations:</div>
              <ul className="mt-1 list-inside list-disc font-mono text-[11px]">
                {protectedViolations.map((violation) => (
                  <li key={violation}>{violation}</li>
                ))}
              </ul>
            </div>
          ) : null}

          {activePatch.static_errors.length > 0 ? (
            <ul className="mt-2 list-inside list-disc space-y-0.5 font-mono text-[11px] text-red-300">
              {activePatch.static_errors.map((err) => (
                <li key={err}>{err}</li>
              ))}
            </ul>
          ) : null}
        </div>

        <div className="mt-4">
          <div className="mb-2 text-xs font-medium text-zinc-300">Unified Diff</div>
          <UnifiedDiffViewer diff={activePatch.unified_diff} />
        </div>
      </section>

      <section className="space-y-4 rounded-xl border border-zinc-800 bg-zinc-900/50 p-5">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-zinc-800 pb-4">
          <div>
            <h3 className="text-sm font-semibold text-zinc-100">Two-Stage Verification</h3>
            <p className="mt-0.5 text-xs text-zinc-400">
              Fail-to-Pass reproduction proof and Pass-to-Pass regression proof inside hardened
              ephemeral Docker containers.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <VerdictBadge passed={activePatch.fail_to_pass_passed} label="Fail-to-Pass" />
            <VerdictBadge passed={activePatch.pass_to_pass_passed} label="Pass-to-Pass" />
          </div>
        </div>

        {parsedLogs.summaryReasons.length > 0 ? (
          <ul className="list-inside list-disc space-y-0.5 rounded-lg border border-zinc-800 bg-zinc-950/60 p-3 text-xs text-zinc-300">
            {parsedLogs.summaryReasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        ) : null}

        <div className="space-y-3">
          <StageCard title="repro_base (unpatched + repro test)" artifact={parsedLogs.reproBase} />
          <StageCard
            title="repro_patched (patched + repro test)"
            artifact={parsedLogs.reproPatched}
          />
          <StageCard title="regression (full suite)" artifact={parsedLogs.regression} />
        </div>
      </section>
    </div>
  );
}
