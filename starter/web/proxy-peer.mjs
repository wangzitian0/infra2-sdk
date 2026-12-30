/* global globalThis */
// Preloaded via `node --import ./proxy-peer.mjs` before Next.js starts.
// Captures the real TCP peer IP and original wire X-Forwarded-For header before
// Next.js mutates `req.headers["x-forwarded-for"]` (`??= socket.remoteAddress`),
// and stamps them with a per-process CSPRNG token so clients cannot spoof them.
import { randomBytes } from "node:crypto";
import http from "node:http";

const TOKEN_KEY = Symbol.for("starter.proxyPeerToken");
const PEER_TOKEN =
  typeof globalThis[TOKEN_KEY] === "string" && globalThis[TOKEN_KEY].length > 0
    ? globalThis[TOKEN_KEY]
    : (globalThis[TOKEN_KEY] = randomBytes(32).toString("hex"));

const PATCHED_KEY = Symbol.for("starter.proxyPeerPatched");

if (!globalThis[PATCHED_KEY]) {
  globalThis[PATCHED_KEY] = true;
  const origEmit = http.Server.prototype.emit;
  http.Server.prototype.emit = function emitWithPeer(event, ...args) {
    if (event === "request" && args[0] && args[0].headers) {
      const req = args[0];
      const headers = req.headers;
      for (const key of Object.keys(headers)) {
        if (key.toLowerCase().startsWith("x-starter-")) {
          delete headers[key];
        }
      }
      const rawXff = headers["x-forwarded-for"];
      const joinedXff = Array.isArray(rawXff) ? rawXff.join(", ") : rawXff;
      headers["x-starter-peer-ip"] = req.socket?.remoteAddress ?? "";
      if (typeof joinedXff === "string" && joinedXff.length > 0) {
        headers["x-starter-raw-xff"] = joinedXff;
      }
      headers["x-starter-peer-token"] = PEER_TOKEN;
    }
    return origEmit.call(this, event, ...args);
  };
}
