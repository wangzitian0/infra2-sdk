// Same-origin proxy: forwards /api/* to API_URL (default http://app:8000).
// Preserves Sec-Fetch-Site, Origin, Cookie, Authorization, Content-Type, and Set-Cookie,
// strips hop-by-hop headers, and strips client-supplied X-Forwarded-For so forged headers
// cannot bypass auth rate limits.

import type { NextRequest } from "next/server";
import { forwardRequest } from "./proxy";

async function forward(request: NextRequest): Promise<Response> {
  const apiUrl = process.env.API_URL ?? "http://app:8000";
  return forwardRequest(request, request.nextUrl.pathname, request.nextUrl.search, apiUrl);
}

export { forward as DELETE, forward as GET, forward as HEAD, forward as PATCH, forward as POST, forward as PUT };
