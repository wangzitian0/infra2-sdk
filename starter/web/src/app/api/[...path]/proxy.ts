// Shared, framework-free proxy helpers for /api/* forwarding.
// Uses erasable TypeScript syntax so Node's native test runner can import it directly.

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

const RESPONSE_STRIP_HEADERS = ["content-encoding", "transfer-encoding", "connection"];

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
