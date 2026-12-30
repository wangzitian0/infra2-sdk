/* global Headers, Request, Response, globalThis */
import assert from "node:assert/strict";
import http from "node:http";
import { test } from "node:test";
import {
  buildDownstreamHeaders,
  buildUpstreamHeaders,
  buildUpstreamUrl,
  forwardRequest,
  resolveClientIp,
} from "../src/app/api/[...path]/proxy.ts";

test("buildUpstreamHeaders strips forged forwarding, x-starter-*, and hop-by-hop headers while preserving auth headers", () => {
  const incoming = new Headers({
    host: "web.example.test",
    connection: "keep-alive",
    expect: "100-continue",
    "keep-alive": "timeout=5",
    "transfer-encoding": "chunked",
    upgrade: "websocket",
    "x-forwarded-for": "203.0.113.99, 198.51.100.1",
    "x-forwarded-host": "evil.example.test",
    "x-forwarded-proto": "https",
    "x-real-ip": "203.0.113.99",
    forwarded: "for=203.0.113.99",
    "x-starter-peer-ip": "10.0.0.1",
    "x-starter-raw-xff": "198.51.100.2",
    "x-starter-peer-token": "secret-token",
    "x-starter-custom": "drop-me",
    "sec-fetch-site": "same-origin",
    origin: "https://app.example.test",
    cookie: "session=abc",
    authorization: "Bearer token",
    "content-type": "application/json",
  });

  const out = buildUpstreamHeaders(incoming);

  for (const stripped of [
    "host",
    "connection",
    "expect",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "forwarded",
    "x-starter-peer-ip",
    "x-starter-raw-xff",
    "x-starter-peer-token",
    "x-starter-custom",
  ]) {
    assert.equal(out.has(stripped), false, `expected ${stripped} to be stripped`);
  }

  assert.equal(out.get("sec-fetch-site"), "same-origin");
  assert.equal(out.get("origin"), "https://app.example.test");
  assert.equal(out.get("cookie"), "session=abc");
  assert.equal(out.get("authorization"), "Bearer token");
  assert.equal(out.get("content-type"), "application/json");
});

test("buildUpstreamUrl keeps /api path and query on API_URL origin and rejects non-API paths", () => {
  const url = buildUpstreamUrl("/api/items", "?limit=10", "http://app:8000");
  assert.equal(url.href, "http://app:8000/api/items?limit=10");

  assert.throws(() => buildUpstreamUrl("/health", "", "http://app:8000"), /non-API/);
  assert.throws(() => buildUpstreamUrl("/api/items", "", "file:///etc/passwd"), /protocol/);
});

test("buildDownstreamHeaders preserves multiple Set-Cookie headers", () => {
  const upstream = new Headers({ "content-type": "application/json" });
  upstream.append("set-cookie", "session=s1; HttpOnly; SameSite=Lax");
  upstream.append("set-cookie", "theme=light; Path=/");
  upstream.set("content-encoding", "gzip");

  const out = buildDownstreamHeaders(upstream);

  assert.equal(out.get("content-type"), "application/json");
  assert.equal(out.has("content-encoding"), false);
  assert.deepEqual(out.getSetCookie(), [
    "session=s1; HttpOnly; SameSite=Lax",
    "theme=light; Path=/",
  ]);
});

test("forwardRequest never forwards forged X-Forwarded-For and preserves Set-Cookie", async () => {
  let seenUrl = "";
  let seenHeaders = new Headers();

  const fakeFetch = async (input, init) => {
    seenUrl = String(input);
    seenHeaders = new Headers(init?.headers);
    const respHeaders = new Headers({ "content-type": "application/json" });
    respHeaders.append("set-cookie", "session=tok; HttpOnly; Path=/");
    return new Response(JSON.stringify([{ id: 1, title: "ok" }]), {
      status: 200,
      headers: respHeaders,
    });
  };

  const req = new Request("http://localhost:3000/api/auth/login", {
    method: "POST",
    headers: {
      "x-forwarded-for": "198.51.100.77",
      "sec-fetch-site": "same-origin",
      origin: "http://localhost:3000",
      "content-type": "application/x-www-form-urlencoded",
    },
    body: "username=a%40example.com&password=secretpassword",
  });

  const resp = await forwardRequest(req, "/api/auth/login", "", "http://app:8000", fakeFetch);

  assert.equal(seenUrl, "http://app:8000/api/auth/login");
  assert.equal(seenHeaders.has("x-forwarded-for"), false);
  assert.equal(seenHeaders.get("sec-fetch-site"), "same-origin");
  assert.equal(seenHeaders.get("origin"), "http://localhost:3000");
  assert.equal(resp.status, 200);
  assert.deepEqual(resp.headers.getSetCookie(), ["session=tok; HttpOnly; Path=/"]);
});

test("resolveClientIp verifies token and applies FORWARDED_ALLOW_IPS trust rules", async () => {
  const token = "a".repeat(64);

  // Missing or mismatched token is rejected.
  const noToken = new Headers({ "x-starter-peer-ip": "172.18.0.10" });
  assert.equal(await resolveClientIp(noToken, { expectedToken: token }), null);
  const badToken = new Headers({
    "x-starter-peer-ip": "172.18.0.10",
    "x-starter-peer-token": "b".repeat(64),
  });
  assert.equal(await resolveClientIp(badToken, { expectedToken: token }), null);

  // Empty allowlist: returns peer IP and ignores forged raw XFF.
  const forged = new Headers({
    "x-starter-peer-ip": "::ffff:172.18.0.10",
    "x-starter-raw-xff": "198.51.100.77",
    "x-starter-peer-token": token,
  });
  assert.equal(
    await resolveClientIp(forged, { expectedToken: token, forwardedAllowIps: "" }),
    "172.18.0.10",
  );

  // Untrusted peer IP is returned unchanged even with allowlist set.
  assert.equal(
    await resolveClientIp(forged, { expectedToken: token, forwardedAllowIps: "10.0.0.0/8" }),
    "172.18.0.10",
  );

  // Trusted CIDR proxy: walks right-to-left and picks rightmost untrusted valid IP.
  const chained = new Headers({
    "x-starter-peer-ip": "::ffff:10.0.0.2",
    "x-starter-raw-xff": "203.0.113.99, 198.51.100.7, 10.0.0.3",
    "x-starter-peer-token": token,
  });
  assert.equal(
    await resolveClientIp(chained, { expectedToken: token, forwardedAllowIps: "10.0.0.0/8" }),
    "198.51.100.7",
  );

  // Trailing invalid entry stops walk safely (falls back to peer IP).
  const invalidTail = new Headers({
    "x-starter-peer-ip": "10.0.0.2",
    "x-starter-raw-xff": "198.51.100.7, not-an-ip",
    "x-starter-peer-token": token,
  });
  assert.equal(
    await resolveClientIp(invalidTail, { expectedToken: token, forwardedAllowIps: "10.0.0.0/8" }),
    "10.0.0.2",
  );

  // Wildcard `*`: picks leftmost valid IP.
  assert.equal(
    await resolveClientIp(chained, { expectedToken: token, forwardedAllowIps: "*" }),
    "203.0.113.99",
  );

  // Hostname lookup with 2s TTL caching.
  let nowMs = 1000;
  let calls = 0;
  let answer = ["172.18.0.5"];
  const lookup = async (host) => {
    assert.equal(host, "proxy");
    calls += 1;
    return answer;
  };
  const fromProxy = new Headers({
    "x-starter-peer-ip": "172.18.0.5",
    "x-starter-raw-xff": "203.0.113.20",
    "x-starter-peer-token": token,
  });
  assert.equal(
    await resolveClientIp(fromProxy, {
      expectedToken: token,
      forwardedAllowIps: "proxy",
      lookup,
      now: () => nowMs,
    }),
    "203.0.113.20",
  );
  assert.equal(calls, 1);

  // Within TTL: uses cache even if answer changes.
  answer = ["172.18.0.9"];
  nowMs = 2500;
  assert.equal(
    await resolveClientIp(fromProxy, {
      expectedToken: token,
      forwardedAllowIps: "proxy",
      lookup,
      now: () => nowMs,
    }),
    "203.0.113.20",
  );
  assert.equal(calls, 1);

  // Past TTL: re-resolves and rejects old IP.
  nowMs = 3100;
  assert.equal(
    await resolveClientIp(fromProxy, {
      expectedToken: token,
      forwardedAllowIps: "proxy",
      lookup,
      now: () => nowMs,
    }),
    "172.18.0.5",
  );
  assert.equal(calls, 2);
});

test("forwardRequest sets outgoing X-Forwarded-For to resolved client IP and strips x-starter-*", async () => {
  const token = "c".repeat(64);
  let seenHeaders = new Headers();
  const fakeFetch = async (_input, init) => {
    seenHeaders = new Headers(init?.headers);
    return new Response("[]", { status: 200 });
  };
  const req = new Request("http://localhost:3000/api/auth/login", {
    method: "POST",
    headers: {
      "x-forwarded-for": "198.51.100.99",
      "x-starter-peer-ip": "172.18.0.1",
      "x-starter-raw-xff": "198.51.100.99",
      "x-starter-peer-token": token,
    },
  });

  await forwardRequest(req, "/api/auth/login", "", "http://app:8000", fakeFetch, {
    expectedToken: token,
    forwardedAllowIps: "",
  });

  assert.equal(seenHeaders.get("x-forwarded-for"), "172.18.0.1");
  assert.equal(seenHeaders.has("x-starter-peer-ip"), false);
  assert.equal(seenHeaders.has("x-starter-raw-xff"), false);
  assert.equal(seenHeaders.has("x-starter-peer-token"), false);
});

test("proxy-peer.mjs strips incoming x-starter-* headers and stamps peer IP, raw XFF, and token", async () => {
  await import("../proxy-peer.mjs");
  const expectedToken = globalThis[Symbol.for("starter.proxyPeerToken")];
  assert.equal(typeof expectedToken, "string");
  assert.ok(expectedToken.length >= 64);

  const server = http.createServer(() => {});
  const req = {
    headers: {
      "x-forwarded-for": "198.51.100.10, 10.0.0.1",
      "x-starter-peer-ip": "1.2.3.4",
      "x-starter-raw-xff": "5.6.7.8",
      "x-starter-peer-token": "spoofed",
      "x-starter-extra": "drop",
    },
    socket: { remoteAddress: "::ffff:172.18.0.99" },
  };
  let emitted = false;
  server.once("request", (incoming) => {
    emitted = true;
    assert.equal(incoming.headers["x-starter-peer-ip"], "::ffff:172.18.0.99");
    assert.equal(incoming.headers["x-starter-raw-xff"], "198.51.100.10, 10.0.0.1");
    assert.equal(incoming.headers["x-starter-peer-token"], expectedToken);
    assert.equal("x-starter-extra" in incoming.headers, false);
  });
  server.emit("request", req, {});
  assert.equal(emitted, true);
});

test("forwardRequest handles 204 null-body responses while preserving Set-Cookie", async () => {
  const fakeFetch = async () => {
    const respHeaders = new Headers();
    respHeaders.append("set-cookie", "session=s204; HttpOnly; SameSite=Lax; Secure");
    return new Response(null, { status: 204, headers: respHeaders });
  };
  const req = new Request("http://localhost:3000/api/auth/logout", { method: "POST" });
  const resp = await forwardRequest(req, "/api/auth/logout", "", "http://app:8000", fakeFetch);

  assert.equal(resp.status, 204);
  assert.deepEqual(resp.headers.getSetCookie(), ["session=s204; HttpOnly; SameSite=Lax; Secure"]);
});

test("forwardRequest returns 503 JSON when upstream is unreachable", async () => {
  const req = new Request("http://localhost:3000/api/items");
  const resp = await forwardRequest(req, "/api/items", "", "http://app:8000", async () => {
    throw new TypeError("fetch failed");
  });

  assert.equal(resp.status, 503);
  const body = await resp.json();
  assert.equal(body.error_id, "service_unavailable");
});
