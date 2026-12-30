"use client";

import { OpenPanel } from "@openpanel/nextjs";
import { trace } from "@opentelemetry/api";
import { OTLPTraceExporter } from "@opentelemetry/exporter-trace-otlp-http";
import { resourceFromAttributes } from "@opentelemetry/resources";
import { BatchSpanProcessor } from "@opentelemetry/sdk-trace-base";
import { WebTracerProvider } from "@opentelemetry/sdk-trace-web";
import { useEffect, useRef } from "react";
import { normalizeHttpUrl, resolveOtlpTracesUrl } from "@/lib/telemetry";

export interface BrowserTelemetryProps {
  otelEndpoint: string;
  otelEnvironment: string;
  gitSha: string;
  serviceName: string;
  openpanelClientId: string;
  openpanelApiUrl: string;
  openpanelEnvironment: string;
}

export function BrowserTelemetry(props: BrowserTelemetryProps): null {
  const startedRef = useRef(false);

  useEffect(() => {
    if (startedRef.current) return;
    startedRef.current = true;

    const serviceName = props.serviceName.trim() || "starter-web";

    const tracesUrl = resolveOtlpTracesUrl(props.otelEndpoint);
    if (tracesUrl) {
      try {
        const attributes: Record<string, string> = { "service.name": serviceName };
        const environment = props.otelEnvironment.trim();
        if (environment) attributes["deployment.environment.name"] = environment;
        const gitSha = props.gitSha.trim();
        if (gitSha) attributes["git.commit.sha"] = gitSha;

        const provider = new WebTracerProvider({
          resource: resourceFromAttributes(attributes),
          spanProcessors: [new BatchSpanProcessor(new OTLPTraceExporter({ url: tracesUrl }))],
        });
        provider.register();

        const span = trace.getTracer(serviceName).startSpan("browser.page_load", {
          attributes: { "url.path": window.location.pathname || "/" },
        });
        span.end();
        void provider.forceFlush();
      } catch (error) {
        console.warn("[telemetry] failed to initialize OpenTelemetry:", error);
      }
    }

    const clientId = props.openpanelClientId.trim();
    const apiUrl = normalizeHttpUrl(props.openpanelApiUrl);
    if (clientId && apiUrl) {
      try {
        const client = new OpenPanel({
          clientId,
          apiUrl,
          sdk: "nextjs",
          trackScreenViews: true,
        });
        const globals: Record<string, unknown> = {
          service: serviceName,
          source: "frontend",
        };
        const environment = props.openpanelEnvironment.trim();
        if (environment) globals.deployment_environment = environment;
        client.setGlobalProperties(globals);
      } catch (error) {
        console.warn("[telemetry] failed to initialize OpenPanel:", error);
      }
    }
  }, [
    props.otelEndpoint,
    props.otelEnvironment,
    props.gitSha,
    props.serviceName,
    props.openpanelClientId,
    props.openpanelApiUrl,
    props.openpanelEnvironment,
  ]);

  return null;
}
