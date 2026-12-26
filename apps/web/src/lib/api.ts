/**
 * Thin typed HTTP client pointing exclusively at the FastAPI backend.
 *
 * ARCHITECTURAL RULE: Never import database drivers, Redis clients, GitHub
 * webhook handlers, or LLM SDKs into apps/web. All data flows via FastAPI REST/SSE.
 */

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/+$/, "") ?? "http://localhost:8000";

export interface HealthResponse {
  status: "ok";
  service: string;
}

export interface ComponentHealth {
  status: "ok" | "degraded";
  detail?: string | null;
  pgvector_enabled?: boolean | null;
}

export interface ReadyResponse {
  status: "ready" | "degraded";
  service: string;
  version: string;
  components: {
    postgres: ComponentHealth;
    redis: ComponentHealth;
  };
}

export async function fetchHealth(): Promise<HealthResponse> {
  const response = await fetch(`${API_BASE_URL}/healthz`, {
    method: "GET",
    cache: "no-store",
  });

  if (!response.ok) {
    throw new Error(`GET /healthz failed with HTTP ${response.status}`);
  }

  return (await response.json()) as HealthResponse;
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
    throw new Error(`GET /readyz failed with HTTP ${response.status}`);
  }

  const data = (await response.json()) as ReadyResponse;
  return { httpStatus: response.status, data };
}
