import assert from "node:assert/strict";
import { test } from "node:test";
import {
  buildCspHeader,
  normalizeHttpUrl,
  resolveConnectOrigins,
  resolveOtlpTracesUrl,
} from "../src/lib/telemetry.ts";

test("normalizeHttpUrl accepts clean http/https URLs and rejects invalid ones", () => {
  assert.equal(normalizeHttpUrl("https://otel.example.test///"), "https://otel.example.test");
  assert.equal(normalizeHttpUrl("http://127.0.0.1:24318/"), "http://127.0.0.1:24318");
  assert.equal(normalizeHttpUrl("http://localhost:4318"), "http://localhost:4318");
  assert.equal(normalizeHttpUrl("http://[::1]:4318"), "http://[::1]:4318");
  assert.equal(normalizeHttpUrl(""), null);
  assert.equal(normalizeHttpUrl(undefined), null);
  assert.equal(normalizeHttpUrl("ftp://otel.example.test"), null);
  assert.equal(normalizeHttpUrl("https://user:pass@otel.example.test"), null);
  assert.equal(normalizeHttpUrl("https://otel.example.test?a=1"), null);
  assert.equal(normalizeHttpUrl("http://127.0.0.1:4318/v1/traces?"), null);
  assert.equal(normalizeHttpUrl("https://otel.example.test#frag"), null);
  assert.equal(normalizeHttpUrl("https://otel.example.test#"), null);
  assert.equal(normalizeHttpUrl("http://*"), null);
  assert.equal(normalizeHttpUrl("http://*.example.com"), null);
  assert.equal(normalizeHttpUrl("http://example.com%3B"), null);
  assert.equal(normalizeHttpUrl("http://example.com,http://evil.com"), null);
  assert.equal(normalizeHttpUrl("http://a'b"), null);
  assert.equal(normalizeHttpUrl("http://example..com"), null);
});

test("resolveOtlpTracesUrl appends /v1/traces once", () => {
  assert.equal(
    resolveOtlpTracesUrl("http://127.0.0.1:24318/"),
    "http://127.0.0.1:24318/v1/traces",
  );
  assert.equal(
    resolveOtlpTracesUrl("https://otel.example.test/v1/traces/"),
    "https://otel.example.test/v1/traces",
  );
  assert.equal(resolveOtlpTracesUrl(""), null);
});

test("resolveConnectOrigins deduplicates valid origins", () => {
  assert.deepEqual(
    resolveConnectOrigins([
      "http://127.0.0.1:24318/v1/traces",
      "http://127.0.0.1:24318",
      "http://127.0.0.1:24400/",
      "not-a-url",
      "",
    ]),
    ["http://127.0.0.1:24318", "http://127.0.0.1:24400"],
  );
});

test("buildCspHeader keeps connect-src 'self' when unset and allows configured origins", () => {
  const closed = buildCspHeader({ isDev: false });
  assert.match(closed, /connect-src 'self';/);
  assert.doesNotMatch(closed, /unsafe-eval/);

  const open = buildCspHeader({
    isDev: false,
    otelEndpoint: "http://127.0.0.1:24318",
    openpanelApiUrl: "http://127.0.0.1:24400",
  });
  assert.match(open, /connect-src 'self' http:\/\/127\.0\.0\.1:24318 http:\/\/127\.0\.0\.1:24400;/);
});
