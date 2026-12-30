// Shared, framework-free helpers for browser telemetry and runtime CSP.
// Uses erasable TypeScript syntax so Node's native test runner can import it directly.

const IPV6_HOSTNAME = /^\[[0-9a-fA-F:.]+\]$/;
const DNS_LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i;

function isValidHostname(hostname: string): boolean {
  if (!hostname) return false;
  if (IPV6_HOSTNAME.test(hostname)) return hostname.includes(":");
  if (hostname.length > 253) return false;
  const labels = hostname.split(".");
  if (labels.some((label) => !DNS_LABEL.test(label))) return false;
  if (labels.length === 4 && labels.every((label) => /^\d+$/.test(label))) {
    return labels.every((label) => Number(label) <= 255);
  }
  return true;
}

export function normalizeHttpUrl(raw: string | undefined): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.includes("?") || trimmed.includes("#")) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (!isValidHostname(parsed.hostname)) return null;
    return parsed.toString().replace(/\/+$/, "");
  } catch {
    return null;
  }
}

export function resolveOtlpTracesUrl(endpoint: string | undefined): string | null {
  const clean = normalizeHttpUrl(endpoint);
  if (!clean) return null;
  return clean.endsWith("/v1/traces") ? clean : `${clean}/v1/traces`;
}

export function resolveConnectOrigins(endpoints: Array<string | undefined>): string[] {
  const origins = new Set<string>();
  for (const endpoint of endpoints) {
    const clean = normalizeHttpUrl(endpoint);
    if (!clean) continue;
    origins.add(new URL(clean).origin);
  }
  return [...origins];
}

export function buildCspHeader(options: {
  isDev: boolean;
  otelEndpoint?: string;
  openpanelApiUrl?: string;
}): string {
  const evaluated = options.isDev ? " 'unsafe-eval'" : "";
  const connectSources = [
    "'self'",
    ...resolveConnectOrigins([options.otelEndpoint, options.openpanelApiUrl]),
  ];
  return [
    "default-src 'self'",
    `script-src 'self' 'unsafe-inline'${evaluated}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    `connect-src ${connectSources.join(" ")}`,
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}
