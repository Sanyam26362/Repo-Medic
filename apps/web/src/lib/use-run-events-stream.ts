"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { buildRunEventsStreamUrl, type RunEventResponse } from "@/lib/api";

export type SseConnectionStatus = "connecting" | "live" | "reconnecting" | "closed";

/**
 * All named SSE event types emitted by FastAPI `stream_run_events` (`pubsub.py`).
 * Native `EventSource.onmessage` does NOT fire for named `event:` frames, so each
 * event type must be registered explicitly via `addEventListener`.
 */
export const REPOMEDIC_SSE_EVENT_TYPES = [
  "run.queued",
  "run.state_changed",
  "worker.indexing_job_received",
  "worker.indexing_completed",
  "worker.agent_job_received",
  "agent.verification_passed",
  "github.pr_created",
  "github.pr_synchronized",
  "github.pr_closed",
  "github.pr_reopened",
  "github.pr_merged",
  "github.pr_checks_failed",
  "github.pr_checks_passed",
] as const;

interface StreamState {
  runId: string;
  status: SseConnectionStatus;
  liveEvents: RunEventResponse[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseRunEventJson(raw: string): RunEventResponse | null {
  let decoded: unknown;
  try {
    decoded = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isRecord(decoded)) {
    return null;
  }
  const { id, run_id, seq, event_type, payload, created_at } = decoded;
  if (
    typeof id !== "number" ||
    typeof run_id !== "string" ||
    typeof seq !== "number" ||
    typeof event_type !== "string" ||
    !isRecord(payload) ||
    typeof created_at !== "string"
  ) {
    return null;
  }
  return {
    id,
    run_id,
    seq,
    event_type,
    payload,
    created_at,
  };
}

function mergeEventsBySeq(
  initialEvents: readonly RunEventResponse[],
  liveEvents: readonly RunEventResponse[],
  runId: string,
): RunEventResponse[] {
  const bySeq = new Map<number, RunEventResponse>();
  for (const ev of initialEvents) {
    if (ev.run_id === runId) {
      bySeq.set(ev.seq, ev);
    }
  }
  for (const ev of liveEvents) {
    if (ev.run_id === runId) {
      bySeq.set(ev.seq, ev);
    }
  }
  return Array.from(bySeq.values()).sort((a, b) => a.seq - b.seq);
}

export interface UseRunEventsStreamResult {
  events: RunEventResponse[];
  connectionStatus: SseConnectionStatus;
  lastSeq: number;
}

export function useRunEventsStream(
  runId: string,
  initialEvents: readonly RunEventResponse[],
  options?: { enabled?: boolean },
): UseRunEventsStreamResult {
  const enabled = options?.enabled ?? true;
  const queryClient = useQueryClient();
  const [streamState, setStreamState] = useState<StreamState>({
    runId,
    status: enabled && runId ? "connecting" : "closed",
    liveEvents: [],
  });

  useEffect(() => {
    if (!enabled || !runId || typeof EventSource === "undefined") {
      return;
    }

    const url = buildRunEventsStreamUrl(runId);
    const source = new EventSource(url);

    const handleOpen = () => {
      setStreamState((prev) => ({
        runId,
        status: "live",
        liveEvents: prev.runId === runId ? prev.liveEvents : [],
      }));
    };

    const handleError = () => {
      const nextStatus: SseConnectionStatus =
        source.readyState === EventSource.CLOSED ? "closed" : "reconnecting";
      setStreamState((prev) => ({
        runId,
        status: nextStatus,
        liveEvents: prev.runId === runId ? prev.liveEvents : [],
      }));
    };

    const handleEvent = (event: MessageEvent<string>) => {
      if (typeof event.data !== "string") {
        return;
      }
      const parsed = parseRunEventJson(event.data);
      if (!parsed || parsed.run_id !== runId) {
        return;
      }

      setStreamState((prev) => {
        const current = prev.runId === runId ? prev.liveEvents : [];
        const exists = current.some((item) => item.seq === parsed.seq);
        const nextEvents = exists ? current : [...current, parsed];
        return {
          runId,
          status: "live",
          liveEvents: nextEvents,
        };
      });

      void queryClient.invalidateQueries({ queryKey: ["run", runId] });
      void queryClient.invalidateQueries({ queryKey: ["run-steps", runId] });
      void queryClient.invalidateQueries({ queryKey: ["run-patches", runId] });
      void queryClient.invalidateQueries({ queryKey: ["run-pr", runId] });
      void queryClient.invalidateQueries({ queryKey: ["run-events", runId] });
    };

    source.onopen = handleOpen;
    source.onerror = handleError;
    source.onmessage = handleEvent;
    for (const eventType of REPOMEDIC_SSE_EVENT_TYPES) {
      source.addEventListener(eventType, handleEvent as EventListener);
    }

    return () => {
      source.onopen = null;
      source.onerror = null;
      source.onmessage = null;
      for (const eventType of REPOMEDIC_SSE_EVENT_TYPES) {
        source.removeEventListener(eventType, handleEvent as EventListener);
      }
      source.close();
    };
  }, [enabled, queryClient, runId]);

  const effectiveStatus: SseConnectionStatus = !enabled || !runId
    ? "closed"
    : streamState.runId === runId
      ? streamState.status
      : "connecting";

  const events = useMemo(
    () =>
      mergeEventsBySeq(
        initialEvents,
        streamState.runId === runId ? streamState.liveEvents : [],
        runId,
      ),
    [initialEvents, runId, streamState.liveEvents, streamState.runId],
  );

  const lastSeq = events.length > 0 ? events[events.length - 1].seq : 0;

  return {
    events,
    connectionStatus: effectiveStatus,
    lastSeq,
  };
}
