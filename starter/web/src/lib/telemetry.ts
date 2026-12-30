// Shared, framework-free helpers for browser telemetry and runtime CSP.
// Uses erasable TypeScript syntax so Node's native test runner can import it directly.

export function normalizeHttpUrl(raw: string | undefined): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (parsed.search || parsed.hash) return null;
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
