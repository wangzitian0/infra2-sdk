// Content-Security-Policy is set per request in src/proxy.ts so runtime telemetry origins work.
const headers = [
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
  headers: async () => [
    { source: "/:path*", headers },
    {
      source: "/api/:path*",
      headers: [
        { key: "Content-Security-Policy", value: "default-src 'none'; frame-ancestors 'none'" },
      ],
    },
  ],
};

export default nextConfig;
