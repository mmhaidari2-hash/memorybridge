/**
 * G14 — the web frontend's first tests.
 *
 * Everything here pins behaviour the polish PR (M3 / TS recall / M5)
 * verified only with manual Playwright probes, by rendering the real
 * <App/> and driving it the way a browser does: navigate (pathname or
 * hash), click a tab, scroll a scroller. No product code is exported or
 * changed for these tests — ScrollHint and pageFromLocation stay
 * module-private in App.tsx; the tests reach them through the UI.
 *
 * Line references are to web/src/App.tsx at merge commit 2640100.
 *
 * What jsdom cannot do is stated in each test: real layout (the
 * scrollWidth/clientWidth/scrollLeft values come from the mocks in
 * ./test/layout.ts) and real 320px layout (the stylesheet rule is
 * pinned from the shipped index.css, and the true viewport check lives
 * in the Playwright smoke test, e2e/spa-smoke.spec.ts).
 */
import { readFileSync } from "node:fs";

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";

import App from "./App";
import { setLayoutMode } from "./test/layout";

// The shipped stylesheet, read as text: the 320px test pins the .sheet
// width rule from it. (Vitest stubs CSS imports — ?raw included — so the
// file is read with node:fs; "node" was added to tsconfig.app.json types
// for exactly this test import. Vitest runs with web/ as cwd.)
const sheetCss = readFileSync("src/index.css", "utf-8");

// The Three.js hero needs WebGL; the tests are about routing, hints and
// copy, not the hero scene — stub it (test-side only).
vi.mock("./HeroScene", () => ({
  default: () => <div data-testid="hero-scene-stub" aria-hidden="true" />,
}));

function goTo(path: string): void {
  window.history.pushState(null, "", path);
}

function scrollIntoViewMock(): Mock {
  return Element.prototype.scrollIntoView as unknown as Mock;
}

/* ------------------------------------------------------------------ */
/* ScrollHint (M3) — App.tsx:471-513                                   */
/*   update(): overflows = scrollWidth > clientWidth + 1;              */
/*   atEnd = scrollLeft + clientWidth >= scrollWidth - 4;              */
/*   chip + fade render only when overflows && !atEnd (:505-511).      */
/*   The landing page has four ScrollHints: Quickstart <pre>,          */
/*   payload <pre>, audit table, dashboard inspector table.            */
/* ------------------------------------------------------------------ */
describe("ScrollHint (M3)", () => {
  it("renders a 'Scroll →' chip + fade on every overflowing scroller", () => {
    const { container } = render(<App />);
    expect(screen.getAllByText("Scroll →")).toHaveLength(4);
    expect(container.querySelectorAll(".scroll-hint-fade")).toHaveLength(4);
  });

  it("renders no chip or fade when everything fits", () => {
    setLayoutMode("fits");
    const { container } = render(<App />);
    expect(screen.queryByText("Scroll →")).not.toBeInTheDocument();
    expect(container.querySelector(".scroll-hint-fade")).toBeNull();
  });

  it("hides the chip once a scroller reaches the end, and only for that scroller", () => {
    const { container } = render(<App />);
    expect(screen.getAllByText("Scroll →")).toHaveLength(4);
    const scroller = container.querySelector(
      ".audit-table-wrap .scroll-hint-scroll",
    ) as HTMLElement;
    expect(scroller).not.toBeNull();
    // Mocked geometry is scrollWidth 800 / clientWidth 300, so
    // scrollLeft 500 puts it at the end: 500 + 300 >= 800 - 4.
    scroller.scrollLeft = 500;
    fireEvent.scroll(scroller);
    expect(screen.getAllByText("Scroll →")).toHaveLength(3);
    expect(container.querySelectorAll(".scroll-hint-fade")).toHaveLength(3);
  });

  it("keeps the chip on the host, not inside the scroller, so it never scrolls away", () => {
    const { container } = render(<App />);
    const chip = screen.getAllByText("Scroll →")[0];
    expect(chip.parentElement).toHaveClass("scroll-hint-host");
    expect(container.querySelector(".scroll-hint-scroll .scroll-hint")).toBeNull();
  });
});

/* ------------------------------------------------------------------ */
/* pageFromLocation + App routing — App.tsx:865-885, 1123-1173          */
/*   Hash (#/terms …) wins; pathname /terms … with a trailing slash   */
/*   ignored; /quickstart and /dashboard scroll to a section;          */
/*   /signin and /login open the sign-in sheet; /billing/* renders    */
/*   the payment result page.                                          */
/* ------------------------------------------------------------------ */
describe("pageFromLocation — pathname deep-linking", () => {
  const pages = [
    { path: "/terms", title: "Terms of Service" },
    { path: "/privacy", title: "Privacy Policy" },
    { path: "/security", title: "Security Disclosure" },
    { path: "/status", title: "System Status" },
  ] as const;

  it.each(pages)("renders $title for $path (and $path with a trailing slash)", ({ path, title }) => {
    goTo(path);
    const first = render(<App />);
    expect(screen.getByRole("heading", { name: title })).toBeInTheDocument();
    first.unmount();

    goTo(`${path}/`);
    render(<App />);
    expect(screen.getByRole("heading", { name: title })).toBeInTheDocument();
  });

  it("marks the legal pages as drafts pending legal review", () => {
    goTo("/terms");
    render(<App />);
    expect(screen.getByRole("note")).toHaveTextContent(/Draft — pending legal review/);
  });

  it("shows the live health check on the status page", async () => {
    goTo("/status");
    render(<App />);
    // fetch is stubbed to answer "not ok", so the check reports unreachable
    // once the promise settles (it starts as "checking…").
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(/API: unreachable from this browser/),
    );
  });
});

describe("pageFromLocation — hash routing preserved", () => {
  const pages = [
    { hash: "#/terms", title: "Terms of Service" },
    { hash: "#/privacy", title: "Privacy Policy" },
    { hash: "#/security", title: "Security Disclosure" },
    { hash: "#/status", title: "System Status" },
  ] as const;

  it.each(pages)("renders $title for $hash", ({ hash, title }) => {
    goTo(`/${hash}`);
    render(<App />);
    expect(screen.getByRole("heading", { name: title })).toBeInTheDocument();
  });

  it("follows a hash change from the landing page to an InfoPage", () => {
    render(<App />);
    expect(
      screen.getByRole("heading", { name: "The Permanent Memory Infrastructure for AI Agents" }),
    ).toBeInTheDocument();
    goTo("/#/privacy");
    fireEvent(window, new Event("hashchange"));
    expect(screen.getByRole("heading", { name: "Privacy Policy" })).toBeInTheDocument();
  });
});

describe("App routing — scroll targets, sign-in sheet, billing", () => {
  it("/quickstart lands on the landing page scrolled to the Quick Start section", async () => {
    scrollIntoViewMock().mockClear();
    goTo("/quickstart");
    render(<App />);
    expect(screen.getByRole("heading", { name: "Quick Start" })).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock()).toHaveBeenCalled());
    const target = scrollIntoViewMock().mock.instances[0] as Element;
    expect(target.id).toBe("quickstart");
  });

  it("/dashboard lands on the landing page scrolled to the dashboard", async () => {
    scrollIntoViewMock().mockClear();
    goTo("/dashboard");
    render(<App />);
    expect(
      screen.getByRole("heading", { name: "Agent Management Dashboard" }),
    ).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock()).toHaveBeenCalled());
    const target = scrollIntoViewMock().mock.instances[0] as Element;
    expect(target.id).toBe("dashboard");
  });

  it("/billing/success and /billing/cancel render the payment result pages", () => {
    goTo("/billing/success");
    const first = render(<App />);
    expect(screen.getByRole("heading", { name: "Payment received." })).toBeInTheDocument();
    first.unmount();

    goTo("/billing/cancel");
    render(<App />);
    expect(screen.getByRole("heading", { name: "Checkout canceled." })).toBeInTheDocument();
  });

  it("renders the landing page for an unknown pathname (the server 404s these before the SPA loads)", () => {
    goTo("/no-such-page");
    render(<App />);
    expect(
      screen.getByRole("heading", { name: "The Permanent Memory Infrastructure for AI Agents" }),
    ).toBeInTheDocument();
  });
});

/* ------------------------------------------------------------------ */
/* Sign-in modal copy — App.tsx:2561-2570                              */
/*   Verbatim key-loss text: a lost key can be replaced with Key ID +  */
/*   one recovery code; the old key itself can never come back. The    */
/*   320px fit is a CSS property (index.css:780-784: the    */
/*   sheet is `width: min(620px, 100%)`); jsdom has no layout engine,  */
/*   so the test pins the shipped rule + the absence of any fixed      */
/*   inline width, and the real 320px viewport check is the Playwright */
/*   smoke test.                                                       */
/* ------------------------------------------------------------------ */
describe("sign-in modal", () => {
  const KEY_LOSS_COPY =
    "There is no “forgot password”, but a lost key can be replaced: " +
    "with your Key ID + one recovery code you get a new key — the old " +
    "key itself can never come back, and your memories stay untouched.";

  it.each(["/signin", "/login"])("opens the sign-in sheet for %s with the honest key-loss text", (path) => {
    goTo(path);
    render(<App />);
    const dialog = screen.getByRole("dialog", { name: "Sign in — with your API key" });
    const text = (dialog.textContent ?? "").replace(/\s+/g, " ");
    expect(text).toContain(KEY_LOSS_COPY);
    expect(within(dialog).getByText("Lost your key?")).toBeInTheDocument();
    expect(within(dialog).getByText("Sign up once")).toBeInTheDocument();
    expect(within(dialog).getByText("Send the key as a header")).toBeInTheDocument();
  });

  it("links the docs button at /docs (the real Swagger reference, not #docs)", () => {
    goTo("/signin");
    render(<App />);
    const dialog = screen.getByRole("dialog", { name: "Sign in — with your API key" });
    expect(within(dialog).getByRole("link", { name: "Read the API docs" })).toHaveAttribute(
      "href",
      "/docs",
    );
    expect(
      within(dialog).getByRole("button", { name: "Create a tenant (free)" }),
    ).toBeInTheDocument();
  });

  it("fits a 320px viewport: the sheet is width min(620px, 100%), never a fixed width", () => {
    const sheetRule = /\.sheet \{[^}]*\}/.exec(sheetCss)?.[0] ?? "";
    expect(sheetRule).toContain("width: min(620px, 100%)");
    expect(sheetRule).not.toMatch(/width: \d+px/);

    Object.defineProperty(window, "innerWidth", { value: 320, configurable: true });
    goTo("/signin");
    render(<App />);
    const dialog = screen.getByRole("dialog", { name: "Sign in — with your API key" });
    expect(dialog).toBeInTheDocument();
    const fixedWidths = [...dialog.querySelectorAll("[style]")].filter((el) =>
      /width:\s*\d+px/.test((el as HTMLElement).style.cssText),
    );
    expect(fixedWidths).toHaveLength(0);
  });
});

/* ------------------------------------------------------------------ */
/* TS Quickstart recall step — App.tsx:147-160 (TS_SNIPPET step 3)     */
/*   The polish PR added step 3 to the TypeScript tab, same-named as   */
/*   Python/cURL: POST /v1/memory/recall with the stored               */
/*   session_token, then console.log(recalled.summary). The API itself */
/*   is backend-tested; this pins the rendered copy only.              */
/* ------------------------------------------------------------------ */
describe("TS Quickstart recall step", () => {
  function codeBodyText(): string {
    return document.querySelector(".code-body")?.textContent ?? "";
  }

  it("shows the 3-step TypeScript quickstart with the recall step in order", async () => {
    render(<App />);
    fireEvent.click(screen.getByRole("tab", { name: "TypeScript" }));
    await waitFor(() => expect(codeBodyText()).toContain("// 3. Recall it"));
    const text = codeBodyText();
    expect(text.indexOf("// 1. Create a user")).toBeLessThan(text.indexOf("// 2. Store a memory"));
    expect(text.indexOf("// 2. Store a memory")).toBeLessThan(text.indexOf("// 3. Recall it"));
    expect(text).toContain("/v1/memory/recall");
    expect(text).toContain("user_token: token");
    expect(text).toContain("session_token: memory.session_token");
    expect(text).toContain("console.log(recalled.summary);");
  });

  it("matches the Python tab's recall shape (same step 3, client form)", () => {
    render(<App />);
    // The Python snippet carries no "// 3. Recall it" comment — the step
    // is the mb.recall call itself (App.tsx PY_SNIPPET).
    expect(codeBodyText()).toContain('memory = mb.recall(token, stored["session_token"])');
    expect(codeBodyText()).toContain('print(memory["summary"])');
  });

  it("matches the cURL tab's recall shape (same step 3, curl form)", async () => {
    render(<App />);
    fireEvent.click(screen.getByRole("tab", { name: "cURL" }));
    await waitFor(() => expect(codeBodyText()).toContain("# 3. Recall it"));
    expect(codeBodyText()).toContain("/v1/memory/recall");
    expect(codeBodyText()).toContain("sess_…");
  });
});
