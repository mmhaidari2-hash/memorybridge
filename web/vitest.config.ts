import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// G14: first web tests (vitest + React Testing Library, jsdom).
// Unit tests live in src/**/*.test.{ts,tsx} and render <App/> through its
// public surface only — no product code is exported or changed for tests.
export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
