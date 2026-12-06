/**
 * G14 — one Playwright smoke test over the built dist.
 *
 * The 11 SPA paths (main.py SITEMAP_PAGE_PATHS minus /docs, which is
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
  { path: "/verify", heading: "Verify a Receipt" },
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
    await expect(dialog).toContainText("lost key can be replaced");
    await expect(dialog).toContainText("the old key itself can never come back");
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
  // Flake guard (CI run 46896488274 attempt #1 measured scrollWidth 328
  // once, then passed on re-run and 3x locally): the page loads Inter /
  // JetBrains Mono from Google Fonts, and measuring before the webfonts
  // settle can catch fallback-font metrics. Wait for fonts first; the
  // assertion itself is unchanged (still <= 320, nothing weakened).
  await page.evaluate(() => document.fonts.ready);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);

  await page.goto("/signin");
  const dialog = page.getByRole("dialog", { name: "Sign in — with your API key" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("lost key can be replaced");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);

  // /verify carries the longest unbroken strings on the site (64-char hex
  // hashes in the chips) — it must not overflow at 320px either. No live
  // verdict is asserted here: vite preview has no backend, so the page is
  // checked in its unsubmitted state; the live valid verdict is the
  // integration piece's probe.
  await page.goto("/verify");
  await expect(page.getByRole("heading", { name: "Verify a Receipt" })).toBeVisible();
  await page.getByRole("button", { name: "Try the sample receipt" }).click();
  await expect(page.getByLabel("Parsed receipt fields")).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});
