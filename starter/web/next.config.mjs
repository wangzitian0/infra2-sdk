/* global process */
const evaluated = process.env.NODE_ENV === "development" ? " 'unsafe-eval'" : "";
const policy = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${evaluated}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join("; ");

const headers = [
  { key: "Content-Security-Policy", value: policy },
  { key: "X-Frame-Options", value: "DENY" },
  { key: "X-Content-Type-Options", value: "nosniff" },
  // Do not use `no-referrer`: browsers then send `Origin: null` on same-origin writes.
  { key: "Referrer-Policy", value: "same-origin" },
];

/** @type {import('next').NextConfig} */
const nextConfig = {
  output: "standalone",
  images: { unoptimized: true },
  poweredByHeader: false,
  headers: async () => [{ source: "/:path*", headers }],
};

export default nextConfig;
