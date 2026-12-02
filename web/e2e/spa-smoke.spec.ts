/**
 * G14 — one Playwright smoke test over the built dist.
 *
 * The 10 M5 SPA paths (main.py SITEMAP_PAGE_PATHS minus /docs, which is
 * the FastAPI Swagger UI, not a SPA page) must each answer 200 and render
 * the right page in a real browser. /billing/cancel is checked too — it
 * is the same BillingResult component as /billing/success, served by the
 * same fallback. The 320px check at the end is the only true viewport
 * test in this batch: jsdom cannot do layout, so the vitest sign-in test
 * can only pin the stylesheet rule.
 *
 * Run after `npm run build`: `npm run test:e2e`.
 * `vite preview` serves the SPA shell for these paths (SPA fallback);
 * the FastAPI fallback itself is covered by tests/test_spa_fallback.py.
 */
import { expect, test } from "@playwright/test";

// Path -> the heading that proves the right page rendered.
const SPA_PATHS: Array<{ path: string; heading: string }> = [
  { path: "/", heading: "The Permanent Memory Infrastructure for AI Agents" },
  { path: "/terms", heading: "Terms of Service" },
  { path: "/privacy", heading: "Privacy Policy" },
  { path: "/security", heading: "Security Disclosure" },
  { path: "/status", heading: "System Status" },
  { path: "/billing/success", heading: "Payment received." },
  { path: "/billing/cancel", heading: "Checkout canceled." },
];

for (const { path, heading } of SPA_PATHS) {
  test(`SPA path ${path} renders 200 + ${heading}`, async ({ page }) => {
    const response = await page.goto(path);
    expect(response?.status()).toBe(200);
    await expect(page.getByRole("heading", { name: heading }).first()).toBeVisible();
  });
}

test("/quickstart scrolls to the Quick Start section", async ({ page }) => {
  const response = await page.goto("/quickstart");
  expect(response?.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Quick Start" })).toBeVisible();
  // The page uses scroll-behavior: smooth, and under load the animated
  // scroll takes a couple of seconds to start and settle — poll generously.
  await expect
    .poll(async () => page.evaluate(() => window.scrollY), { timeout: 15000 })
    .toBeGreaterThan(100);
});

test("/dashboard scrolls to the Agent Management Dashboard", async ({ page }) => {
  const response = await page.goto("/dashboard");
  expect(response?.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Agent Management Dashboard" })).toBeVisible();
  // See the /quickstart test: smooth scroll is slow to start under load.
  await expect
    .poll(async () => page.evaluate(() => window.scrollY), { timeout: 15000 })
    .toBeGreaterThan(100);
});

for (const path of ["/signin", "/login"]) {
  test(`${path} opens the sign-in sheet with the key-loss copy`, async ({ page }) => {
    const response = await page.goto(path);
    expect(response?.status()).toBe(200);
    const dialog = page.getByRole("dialog", { name: "Sign in — with your API key" });
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText("lost key cannot be recovered");
    await expect(dialog).toContainText("Sign up again for a new tenant");
  });
}

test("TS Quickstart shows the recall step in a real browser", async ({ page }) => {
  await page.goto("/quickstart");
  await page.getByRole("tab", { name: "TypeScript" }).click();
  const code = page.locator(".code-body");
  await expect(code).toContainText("// 3. Recall it");
  await expect(code).toContainText("/v1/memory/recall");
  await expect(code).toContainText("session_token: memory.session_token");
  await expect(code).toContainText("console.log(recalled.summary);");
});

test("320px viewport: home and sign-in sheet have no horizontal overflow", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 700 });
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "The Permanent Memory Infrastructure" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);

  await page.goto("/signin");
  const dialog = page.getByRole("dialog", { name: "Sign in — with your API key" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("lost key cannot be recovered");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});
