import type { NextConfig } from "next";

// No rewrites: Caddy routes /api/* to FastAPI on the same origin. No remote images.
const config: NextConfig = {
  output: "standalone",
  poweredByHeader: false,
  reactStrictMode: true,
  typedRoutes: false,
};

export default config;
