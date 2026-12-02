import { defineConfig, devices } from "@playwright/test";

// G14 Playwright smoke test: loads the BUILT dist (npm run build first)
// via `vite preview` and asserts the M5 SPA paths render the right page.
// This pins the client-side routing; the server-side fallback (FastAPI
// serving the same shell + 404 for unknown paths) is covered by the
// Python suite, tests/test_spa_fallback.py.
export default defineConfig({
  testDir: "./e2e",
  timeout: 30_000,
  fullyParallel: true,
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:4173",
  },
  webServer: {
    // --host 127.0.0.1: vite preview defaults to `localhost`, which on
    // this VM resolves to ::1 only, so a 127.0.0.1 health check never
    // connects and Playwright times out waiting for the server.
    command: "npx vite preview --host 127.0.0.1 --port 4173 --strictPort",
    url: "http://127.0.0.1:4173/",
    reuseExistingServer: false,
    timeout: 30_000,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
});
