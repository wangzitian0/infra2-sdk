import { NextResponse } from "next/server";
import { buildCspHeader } from "@/lib/telemetry";

// Set Content-Security-Policy per request so runtime telemetry endpoints injected into
// a prebuilt container image are allowed in connect-src without baking them at build time.
export function proxy(): NextResponse {
  const response = NextResponse.next();
  response.headers.set(
    "Content-Security-Policy",
    buildCspHeader({
      isDev: process.env.NODE_ENV === "development",
      otelEndpoint: process.env.NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT,
      openpanelApiUrl: process.env.OPENPANEL_API_URL,
    }),
  );
  return response;
}

export const config = {
  matcher: ["/((?!api/|_next/static|_next/image|favicon.ico).*)"],
};
