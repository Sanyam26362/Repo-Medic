/**
 * Pure formatting helpers for SHAs, USD Decimal strings, token counts, and timestamps.
 */

export function shortSha(sha: string | null | undefined, length = 7): string {
  if (!sha) {
    return "—";
  }
  return sha.slice(0, length);
}

export function formatCostUsd(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") {
    return "$0.0000";
  }
  const numeric = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(numeric)) {
    return "$0.0000";
  }
  return `$${numeric.toFixed(4)}`;
}

export function formatTokens(tokens: number | null | undefined): string {
  if (tokens === null || tokens === undefined || !Number.isFinite(tokens)) {
    return "0";
  }
  return new Intl.NumberFormat("en-US").format(Math.max(0, Math.trunc(tokens)));
}

export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}
