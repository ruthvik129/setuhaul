import type { NextConfig } from "next";

const apiOrigin = process.env.SETUHAUL_API_URL ?? "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  devIndicators: false,
  // Baked in at build time, because Amplify's console variables are not available to the running server. Only
  // middleware.ts (server side) reads it, so it never reaches the browser bundle.
  env: { SETUHAUL_PROXY_KEY: process.env.SETUHAUL_PROXY_KEY ?? "" },
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${apiOrigin}/api/:path*` }];
  },
};

export default nextConfig;
