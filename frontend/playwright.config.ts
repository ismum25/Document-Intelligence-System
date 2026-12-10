import { defineConfig } from "@playwright/test";

// Runs against the full stack through Caddy (`make up`); BASE_URL overrides the origin.
export default defineConfig({
  testDir: "tests/e2e",
  timeout: 120_000,
  expect: { timeout: 30_000 },
  fullyParallel: false,
  workers: 1,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: process.env.BASE_URL ?? "https://localhost",
    ignoreHTTPSErrors: true, // Caddy's local CA in dev
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
});
