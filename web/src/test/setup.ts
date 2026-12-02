import { cleanup } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, vi } from "vitest";

import { installLayoutMocks, setLayoutMode } from "./layout";

/**
 * Vitest setup (jsdom). The app uses browser APIs jsdom does not provide;
 * each stub below is the smallest one that lets the real component code run:
 *
 * - IntersectionObserver: Landing's reveal observer + TerminalPanel.
 *   Never fires in tests; elements simply never gain `.is-in`.
 * - ResizeObserver: ScrollHint subscribes to it on mount.
 * - scrollIntoView / scrollTo: jsdom has no scrolling; the deep-link
 *   tests assert scrollIntoView was called on the right element instead.
 * - fetch: Landing fetches /v1/billing/config, HealthCheck /health.
 *   Tests never need the network; every fetch answers "not ok".
 */
class NoopObserver {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

globalThis.IntersectionObserver = NoopObserver as unknown as typeof IntersectionObserver;
globalThis.ResizeObserver = NoopObserver as unknown as typeof ResizeObserver;
Element.prototype.scrollIntoView = vi.fn();
window.scrollTo = vi.fn();
globalThis.fetch = vi.fn(
  async () =>
    ({ ok: false, status: 404, json: async () => null }) as unknown as Response,
) as unknown as typeof fetch;

installLayoutMocks();

afterEach(() => {
  cleanup();
  // Each test starts at the home URL with overflowing scrollers.
  window.history.pushState(null, "", "/");
  setLayoutMode("overflow");
  vi.clearAllMocks();
});
