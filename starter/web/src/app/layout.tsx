import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";
import { AuthStatus } from "@/components/AuthStatus";
import { BrowserTelemetry } from "@/components/BrowserTelemetry";
import "./globals.css";

// Read telemetry env vars per request so a single prebuilt image accepts runtime configuration.
export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "Starter App",
  description: "Minimal Next.js frontend for the infra2-sdk starter template.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  const env = process.env;
  return (
    <html lang="en">
      <body>
        <main>
          <header>
            <Link href="/">
              <strong>Starter App</strong>
            </Link>
            <AuthStatus />
          </header>
          {children}
        </main>
        <BrowserTelemetry
          otelEndpoint={env.NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT ?? ""}
          otelEnvironment={env.NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT ?? ""}
          gitSha={env.NEXT_PUBLIC_GIT_SHA ?? ""}
          serviceName={env.OTEL_SERVICE_NAME ?? "starter-web"}
          openpanelClientId={env.OPENPANEL_CLIENT_ID ?? ""}
          openpanelApiUrl={env.OPENPANEL_API_URL ?? ""}
          openpanelEnvironment={env.OPENPANEL_ENVIRONMENT ?? ""}
        />
      </body>
    </html>
  );
}
