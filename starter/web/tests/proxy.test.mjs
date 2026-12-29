/* global Headers, Request, Response */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  buildDownstreamHeaders,
  buildUpstreamHeaders,
  buildUpstreamUrl,
  forwardRequest,
} from "../src/app/api/[...path]/proxy.ts";

test("buildUpstreamHeaders strips forged forwarding and hop-by-hop headers while preserving auth headers", () => {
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
