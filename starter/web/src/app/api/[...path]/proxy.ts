// Shared, framework-free proxy helpers for /api/* forwarding.
// Uses erasable TypeScript syntax so Node's native test runner can import it directly.

import { Buffer } from "node:buffer";
import { timingSafeEqual } from "node:crypto";
import { lookup as dnsLookup } from "node:dns/promises";
import { BlockList, isIP } from "node:net";

const HOP_BY_HOP_HEADERS = [
  "host",
  "connection",
  "expect",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
];

// Never forward client-supplied proxy/IP headers: Next.js keeps an incoming
// `X-Forwarded-For` (`x-forwarded-for ??=`), so trusting it would let clients
// forge their IP and evade sign-in rate limits.
const UNTRUSTED_FORWARDING_HEADERS = [
  "x-forwarded-for",
  "x-forwarded-host",
  "x-forwarded-proto",
  "x-real-ip",
  "forwarded",
];

const PEER_HEADER_PREFIX = "x-starter-";
const PEER_IP_HEADER = "x-starter-peer-ip";
const RAW_XFF_HEADER = "x-starter-raw-xff";
const PEER_TOKEN_HEADER = "x-starter-peer-token";
const PEER_TOKEN_SYMBOL = Symbol.for("starter.proxyPeerToken");
const DNS_CACHE_TTL_MS = 2000;

const RESPONSE_STRIP_HEADERS = ["content-encoding", "transfer-encoding", "connection"];

export type LookupFn = (host: string) => Promise<string[]>;

export type ResolveClientIpOptions = {
  forwardedAllowIps?: string;
  expectedToken?: string;
  lookup?: LookupFn;
  now?: () => number;
};

type ParsedAllowList = {
  trustAll: boolean;
  hasRules: boolean;
  literalIps: Set<string>;
  blockList: BlockList;
  hostnames: string[];
};

type DnsCacheEntry = {
  expiresAt: number;
  ips: string[];
};

const defaultLookup: LookupFn = async (host: string): Promise<string[]> => {
  const entries = await dnsLookup(host, { all: true, verbatim: true });
  return entries.map((entry) => entry.address);
};

const dnsCaches = new WeakMap<LookupFn, Map<string, DnsCacheEntry>>();

function getDnsCache(lookupFn: LookupFn): Map<string, DnsCacheEntry> {
  let cache = dnsCaches.get(lookupFn);
  if (!cache) {
    cache = new Map();
    dnsCaches.set(lookupFn, cache);
  }
  return cache;
}

function normalizeIp(raw: string): string | null {
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed) return null;
  if (trimmed.startsWith("::ffff:")) {
    const v4 = trimmed.slice(7);
    if (isIP(v4) === 4) return v4;
  }
  return isIP(trimmed) === 0 ? null : trimmed;
}

function tokensMatch(expected: string, actual: string): boolean {
  const a = Buffer.from(expected, "utf8");
  const b = Buffer.from(actual, "utf8");
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

function parseAllowList(raw: string): ParsedAllowList {
  let trustAll = false;
  const literalIps = new Set<string>();
  const blockList = new BlockList();
  const hostnameSet = new Set<string>();

  for (const part of raw.split(",")) {
    const entry = part.trim();
    if (!entry) continue;
    if (entry === "*") {
      trustAll = true;
      continue;
    }
    const ip = normalizeIp(entry);
    if (ip !== null) {
      literalIps.add(ip);
      continue;
    }
    const slash = entry.indexOf("/");
    if (slash > 0 && slash === entry.lastIndexOf("/")) {
      const baseRaw = entry.slice(0, slash).trim().toLowerCase();
      const prefixRaw = entry.slice(slash + 1).trim();
      if (/^\d+$/.test(prefixRaw)) {
        const prefix = Number(prefixRaw);
        if (baseRaw.startsWith("::ffff:") && isIP(baseRaw.slice(7)) === 4 && prefix >= 96 && prefix <= 128) {
          blockList.addSubnet(baseRaw.slice(7), prefix - 96, "ipv4");
          continue;
        }
        const family = isIP(baseRaw);
        if (family === 4 && prefix >= 0 && prefix <= 32) {
          blockList.addSubnet(baseRaw, prefix, "ipv4");
          continue;
        }
        if (family === 6 && prefix >= 0 && prefix <= 128) {
          blockList.addSubnet(baseRaw, prefix, "ipv6");
          continue;
        }
      }
      continue;
    }
    hostnameSet.add(entry);
  }

  const hostnames = [...hostnameSet];
  const hasRules = trustAll || literalIps.size > 0 || blockList.rules.length > 0 || hostnames.length > 0;
  return { trustAll, hasRules, literalIps, blockList, hostnames };
}

function isTrustedStatic(ip: string, allow: ParsedAllowList): boolean {
  if (allow.trustAll || allow.literalIps.has(ip)) return true;
  const family = isIP(ip);
  if (family === 4) return allow.blockList.check(ip, "ipv4");
  if (family === 6) return allow.blockList.check(ip, "ipv6");
  return false;
}

async function resolveHostnames(
  hostnames: string[],
  lookupFn: LookupFn,
  nowFn: () => number,
): Promise<Set<string>> {
  const cache = getDnsCache(lookupFn);
  const now = nowFn();
  const resolved = new Set<string>();
  for (const host of hostnames) {
    const cached = cache.get(host);
    if (cached && cached.expiresAt > now) {
      for (const ip of cached.ips) resolved.add(ip);
      continue;
    }
    let normalized: string[] = [];
    try {
      const addresses = await lookupFn(host);
      normalized = addresses
        .map((addr) => normalizeIp(addr))
        .filter((addr): addr is string => addr !== null);
    } catch {
      normalized = [];
    }
    cache.set(host, { expiresAt: now + DNS_CACHE_TTL_MS, ips: normalized });
    for (const ip of normalized) resolved.add(ip);
  }
  return resolved;
}

export async function resolveClientIp(
  incoming: Headers,
  options: ResolveClientIpOptions = {},
): Promise<string | null> {
  const globalStore = globalThis as Record<symbol, unknown>;
  const expectedToken =
    options.expectedToken !== undefined
      ? options.expectedToken
      : typeof globalStore[PEER_TOKEN_SYMBOL] === "string"
        ? (globalStore[PEER_TOKEN_SYMBOL] as string)
        : "";
  const actualToken = incoming.get(PEER_TOKEN_HEADER) ?? "";
  if (!expectedToken || !actualToken || !tokensMatch(expectedToken, actualToken)) {
    return null;
  }

  const peerIp = normalizeIp(incoming.get(PEER_IP_HEADER) ?? "");
  if (peerIp === null) return null;

  const allowRaw = options.forwardedAllowIps ?? process.env.FORWARDED_ALLOW_IPS ?? "";
  const allow = parseAllowList(allowRaw);
  if (!allow.hasRules) return peerIp;

  const lookupFn = options.lookup ?? defaultLookup;
  const nowFn = options.now ?? Date.now;
  let resolvedHosts: Set<string> | null = null;

  let peerTrusted = isTrustedStatic(peerIp, allow);
  if (!peerTrusted && allow.hostnames.length > 0) {
    resolvedHosts = await resolveHostnames(allow.hostnames, lookupFn, nowFn);
    peerTrusted = resolvedHosts.has(peerIp);
  }
  if (!peerTrusted) return peerIp;

  const rawXff = incoming.get(RAW_XFF_HEADER) ?? "";
  if (!rawXff) return peerIp;

  const candidates = rawXff
    .split(",")
    .map((part) => part.trim())
    .filter((part) => part.length > 0);
  let lastValid: string | null = null;
  for (let i = candidates.length - 1; i >= 0; i -= 1) {
    const addr = normalizeIp(candidates[i]);
    if (addr === null) break;
    lastValid = addr;
    let trusted = isTrustedStatic(addr, allow);
    if (!trusted && allow.hostnames.length > 0) {
      if (resolvedHosts === null) {
        resolvedHosts = await resolveHostnames(allow.hostnames, lookupFn, nowFn);
      }
      trusted = resolvedHosts.has(addr);
    }
    if (!trusted) return addr;
  }
  return lastValid ?? peerIp;
}

export function buildUpstreamUrl(
  pathname: string,
  search: string,
  apiUrl = "http://app:8000",
): URL {
  if (pathname !== "/api" && !pathname.startsWith("/api/")) {
    throw new Error(`Refusing to proxy non-API path: ${pathname}`);
  }
  const target = new URL(apiUrl);
  if (target.protocol !== "http:" && target.protocol !== "https:") {
    throw new Error(`Unsupported API_URL protocol: ${target.protocol}`);
  }
  // Only pathname and query come from the request; origin always comes from API_URL.
  target.pathname = pathname;
  target.search = search;
  target.hash = "";
  return target;
}

export function buildUpstreamHeaders(incoming: Headers): Headers {
  const headers = new Headers(incoming);
  for (const name of HOP_BY_HOP_HEADERS) headers.delete(name);
  for (const name of UNTRUSTED_FORWARDING_HEADERS) headers.delete(name);
  for (const name of [...headers.keys()]) {
    if (name.toLowerCase().startsWith(PEER_HEADER_PREFIX)) headers.delete(name);
  }
  return headers;
}

export function buildDownstreamHeaders(upstream: Headers): Headers {
  const headers = new Headers();
  upstream.forEach((value, key) => {
    const lower = key.toLowerCase();
    if (lower === "set-cookie") return;
    if (RESPONSE_STRIP_HEADERS.includes(lower)) return;
    headers.append(key, value);
  });
  const cookies = typeof upstream.getSetCookie === "function" ? upstream.getSetCookie() : [];
  for (const cookie of cookies) {
    headers.append("set-cookie", cookie);
  }
  if (cookies.length === 0) {
    const single = upstream.get("set-cookie");
    if (single !== null) headers.append("set-cookie", single);
  }
  return headers;
}

export async function forwardRequest(
  request: Request,
  pathname: string,
  search: string,
  apiUrl: string,
  fetchImpl: typeof fetch = fetch,
  options?: ResolveClientIpOptions,
): Promise<Response> {
  let target: URL;
  try {
    target = buildUpstreamUrl(pathname, search, apiUrl);
  } catch (error) {
    console.error("Invalid proxy request:", error);
    return Response.json(
      { error_id: "invalid_proxy_target", detail: "Invalid API proxy request." },
      { status: 400 },
    );
  }

  const headers = buildUpstreamHeaders(request.headers);
  const clientIp = await resolveClientIp(request.headers, options);
  if (clientIp !== null) {
    headers.set("x-forwarded-for", clientIp);
  }
  const method = request.method.toUpperCase();
  const hasBody = method !== "GET" && method !== "HEAD";

  try {
    const init: RequestInit & { duplex?: "half" } = {
      method,
      headers,
      redirect: "manual",
      ...(hasBody && request.body ? { body: request.body, duplex: "half" as const } : {}),
    };
    const answer = await fetchImpl(target, init);
    const body =
      answer.status === 204 || answer.status === 205 || answer.status === 304
        ? null
        : answer.body;
    return new Response(body, {
      status: answer.status,
      headers: buildDownstreamHeaders(answer.headers),
    });
  } catch (error) {
    console.error("The API did not answer:", error);
    return Response.json(
      {
        error_id: "service_unavailable",
        detail: "The server is not reachable. Try again in a moment.",
      },
      { status: 503 },
    );
  }
}
