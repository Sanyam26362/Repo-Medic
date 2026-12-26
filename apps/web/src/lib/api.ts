/**
 * Thin typed HTTP client pointing exclusively at the FastAPI backend.
 *
 * ARCHITECTURAL RULE: Never import database drivers, Redis clients, GitHub
 * webhook handlers, or LLM SDKs into apps/web. All data flows via FastAPI REST/SSE.
 */

import type { components } from "./api-types.generated";

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/+$/, "") ?? "http://localhost:8000";

export type HealthResponse = components["schemas"]["HealthResponse"];
export type ComponentHealth = components["schemas"]["ComponentHealth"];
export type ReadyResponse = components["schemas"]["ReadyResponse"];
export type RepositoryCreate = components["schemas"]["RepositoryCreate"];
export type RepositoryResponse = components["schemas"]["RepositoryResponse"];
export type RepoSnapshotResponse = components["schemas"]["RepoSnapshotResponse"];
export type SnapshotStatus = components["schemas"]["SnapshotStatus"];
export type IssueResponse = components["schemas"]["IssueResponse"];
export type RunResponse = components["schemas"]["RunResponse"];
export type RunState = components["schemas"]["RunState"];
export type RunEventResponse = components["schemas"]["RunEventResponse"];
export type RunStepResponse = components["schemas"]["RunStepResponse"];
export type PatchResponse = components["schemas"]["PatchResponse"];
export type PullRequestResponse = components["schemas"]["PullRequestResponse"];
export type EvalRunResponse = components["schemas"]["EvalRunResponse"];
export type RetrievalMode = components["schemas"]["RetrievalMode"];

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(`HTTP ${status}: ${detail}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

type QueryParamValue = string | number | boolean | null | undefined;

function buildUrl(path: string, params?: Record<string, QueryParamValue>): string {
  const url = `${API_BASE_URL}${path}`;
  if (!params) {
    return url;
  }
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      search.set(key, String(value));
    }
  }
  const qs = search.toString();
  return qs ? `${url}?${qs}` : url;
}

async function readErrorDetail(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail.trim().length > 0) {
      return body.detail;
    }
    if (body.detail !== undefined) {
      return JSON.stringify(body.detail);
    }
  } catch {
    // Fall back to statusText if the error body is not JSON.
  }
  return response.statusText || "Request failed";
}

async function requestJson<T>(
  path: string,
  options?: {
    method?: "GET" | "POST";
    params?: Record<string, QueryParamValue>;
    body?: unknown;
  },
): Promise<T> {
  const method = options?.method ?? "GET";
  const headers: Record<string, string> = { Accept: "application/json" };
  let encodedBody: string | undefined;
  if (options?.body !== undefined) {
    headers["Content-Type"] = "application/json";
    encodedBody = JSON.stringify(options.body);
  }

  const response = await fetch(buildUrl(path, options?.params), {
    method,
    headers,
    body: encodedBody,
    cache: "no-store",
  });

  if (!response.ok) {
    throw new ApiError(response.status, await readErrorDetail(response));
  }

  return (await response.json()) as T;
}

export async function fetchHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/healthz");
}

export async function fetchReadiness(): Promise<{
  httpStatus: number;
  data: ReadyResponse;
}> {
  const response = await fetch(`${API_BASE_URL}/readyz`, {
    method: "GET",
    cache: "no-store",
  });

  if (response.status !== 200 && response.status !== 503) {
    throw new ApiError(response.status, await readErrorDetail(response));
  }

  const data = (await response.json()) as ReadyResponse;
  return { httpStatus: response.status, data };
}

export interface PaginationParams {
  limit?: number;
  offset?: number;
}

export async function listRepositories(params?: PaginationParams): Promise<RepositoryResponse[]> {
  return requestJson<RepositoryResponse[]>("/api/repos", {
    params: {
      limit: params?.limit,
      offset: params?.offset,
    },
  });
}

export async function createRepository(payload: RepositoryCreate): Promise<RepositoryResponse> {
  return requestJson<RepositoryResponse>("/api/repos", {
    method: "POST",
    body: payload,
  });
}

export async function getRepository(repoId: string): Promise<RepositoryResponse> {
  return requestJson<RepositoryResponse>(`/api/repos/${encodeURIComponent(repoId)}`);
}

export async function listRepoSnapshots(
  repoId: string,
  params?: PaginationParams & { status?: SnapshotStatus },
): Promise<RepoSnapshotResponse[]> {
  return requestJson<RepoSnapshotResponse[]>(
    `/api/repos/${encodeURIComponent(repoId)}/snapshots`,
    {
      params: {
        status: params?.status,
        limit: params?.limit,
        offset: params?.offset,
      },
    },
  );
}

export async function listRuns(
  params?: PaginationParams & { repositoryId?: string; state?: RunState },
): Promise<RunResponse[]> {
  return requestJson<RunResponse[]>("/api/runs", {
    params: {
      repository_id: params?.repositoryId,
      state: params?.state,
      limit: params?.limit,
      offset: params?.offset,
    },
  });
}

export async function getRun(runId: string): Promise<RunResponse> {
  return requestJson<RunResponse>(`/api/runs/${encodeURIComponent(runId)}`);
}

export async function getRunIssue(runId: string): Promise<IssueResponse> {
  return requestJson<IssueResponse>(`/api/runs/${encodeURIComponent(runId)}/issue`);
}

export async function listRunSteps(
  runId: string,
  params?: PaginationParams,
): Promise<RunStepResponse[]> {
  return requestJson<RunStepResponse[]>(`/api/runs/${encodeURIComponent(runId)}/steps`, {
    params: {
      limit: params?.limit,
      offset: params?.offset,
    },
  });
}

export async function listRunPatches(
  runId: string,
  params?: PaginationParams,
): Promise<PatchResponse[]> {
  return requestJson<PatchResponse[]>(`/api/runs/${encodeURIComponent(runId)}/patches`, {
    params: {
      limit: params?.limit,
      offset: params?.offset,
    },
  });
}

export async function listRunEvents(
  runId: string,
  params?: { afterSeq?: number; limit?: number },
): Promise<RunEventResponse[]> {
  return requestJson<RunEventResponse[]>(`/api/runs/${encodeURIComponent(runId)}/events`, {
    params: {
      after_seq: params?.afterSeq,
      limit: params?.limit,
    },
  });
}

export async function getRunPullRequest(runId: string): Promise<PullRequestResponse | null> {
  try {
    return await requestJson<PullRequestResponse>(
      `/api/runs/${encodeURIComponent(runId)}/pull-request`,
    );
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) {
      return null;
    }
    throw err;
  }
}

export async function listEvalRuns(
  params?: PaginationParams & { datasetName?: string; retrievalMode?: RetrievalMode },
): Promise<EvalRunResponse[]> {
  return requestJson<EvalRunResponse[]>("/api/evals", {
    params: {
      dataset_name: params?.datasetName,
      retrieval_mode: params?.retrievalMode,
      limit: params?.limit,
      offset: params?.offset,
    },
  });
}

export async function getEvalRun(evalRunId: string): Promise<EvalRunResponse> {
  return requestJson<EvalRunResponse>(`/api/evals/${encodeURIComponent(evalRunId)}`);
}

export function buildRunEventsStreamUrl(
  runId: string,
  options?: { afterSeq?: number; closeOnTerminal?: boolean },
): string {
  return buildUrl(`/api/runs/${encodeURIComponent(runId)}/events/stream`, {
    after_seq: options?.afterSeq,
    close_on_terminal: options?.closeOnTerminal,
  });
}
