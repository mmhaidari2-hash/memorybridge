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
import { afterEach, describe, expect, it, vi } from "vitest";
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

const fetchMock = globalThis.fetch as unknown as Mock;

/* The setup.ts default: every fetch answers "not ok". Tests below
   install their own implementation and restore this one afterwards
   (clearAllMocks clears call history, not implementations). */
function restoreDefaultFetch(): void {
  fetchMock.mockImplementation(
    async () =>
      ({ ok: false, status: 404, json: async () => null }) as unknown as Response,
  );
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

/* ------------------------------------------------------------------ */
/* PR-G — pricing copy follows the live billing config                */
/*   The plan cards and the comparison table said "(coming soon)" /   */
/*   "Soon" unconditionally while the headline already switched on    */
/*   stripe_enabled. With checkout live they must say so; without      */
/*   Stripe keys the honest "coming soon" wording stays. Prices are   */
/*   owner-fixed ($0/$49/$199) and must not move.                     */
/* ------------------------------------------------------------------ */
describe("pricing copy follows stripe_enabled (PR-G)", () => {
  afterEach(() => {
    restoreDefaultFetch();
  });

  function mockBillingConfig(stripeEnabled: boolean, paidCheckoutEnabled = stripeEnabled): void {
    fetchMock.mockImplementation(async (input: unknown) => {
      if (String(input).includes("/v1/billing/config")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            stripe_enabled: stripeEnabled,
            paid_checkout_enabled: paidCheckoutEnabled,
          }),
        } as unknown as Response;
      }
      return { ok: false, status: 404, json: async () => null } as unknown as Response;
    });
  }

  it("stripe_enabled=false keeps the honest 'coming soon' wording on cards and table", async () => {
    mockBillingConfig(false);
    render(<App />);
    const plans = screen.getByRole("listbox", { name: "Pricing plans" });
    expect(within(plans).getAllByText("Card checkout via Stripe (coming soon)")).toHaveLength(2);
    expect(within(plans).getByText(/\$0/)).toBeInTheDocument();
    expect(within(plans).getByText(/\$49/)).toBeInTheDocument();
    expect(within(plans).getByText(/\$199/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Compare all features" }));
    const dialog = screen.getByRole("dialog", { name: "Compare all features" });
    expect(within(dialog).getByText("Card checkout via Stripe (coming soon)")).toBeInTheDocument();
    expect(within(dialog).getAllByText("Soon")).toHaveLength(2);
  });

  it("gate closed: stripe on but paid_checkout_enabled=false says checkout is temporarily closed, never live", async () => {
    mockBillingConfig(true, false);
    const { container } = render(<App />);
    await waitFor(() =>
      expect(
        screen.getByText(/Paid checkout is temporarily closed/),
      ).toBeInTheDocument(),
    );
    expect(container.textContent ?? "").not.toMatch(/Card checkout is live/);
    const plans = screen.getByRole("listbox", { name: "Pricing plans" });
    expect(within(plans).getAllByText("Card checkout via Stripe (coming soon)")).toHaveLength(2);
  });

  it("stripe_enabled=true renders no 'coming soon'/'Soon' anywhere in pricing", async () => {
    mockBillingConfig(true);
    const { container } = render(<App />);
    await waitFor(() =>
      expect(
        screen.getByText("Card checkout is live. Create a tenant and pay with Stripe."),
      ).toBeInTheDocument(),
    );
    const plans = screen.getByRole("listbox", { name: "Pricing plans" });
    expect(within(plans).getAllByText("Card checkout via Stripe")).toHaveLength(2);
    expect(within(plans).getByText(/\$49/)).toBeInTheDocument();
    expect(within(plans).getByText(/\$199/)).toBeInTheDocument();
    expect(container.textContent ?? "").not.toMatch(/coming soon/i);

    fireEvent.click(screen.getByRole("button", { name: "Compare all features" }));
    const dialog = screen.getByRole("dialog", { name: "Compare all features" });
    expect(within(dialog).getByText("Card checkout via Stripe")).toBeInTheDocument();
    expect(within(dialog).getAllByText("Included")).toHaveLength(2);
    expect(within(dialog).queryByText("Soon")).not.toBeInTheDocument();
    expect(dialog.textContent ?? "").not.toMatch(/coming soon/i);
  });
});

/* ------------------------------------------------------------------ */
/* PR-G — signup survives a non-JSON response                         */
/*   response.json() on a proxy 502 HTML body threw "Unexpected       */
/*   token '<'" into the form. The body is now read as text and       */
/*   parsed defensively; JSON error details keep working.             */
/* ------------------------------------------------------------------ */
describe("signup submit — non-JSON guard (PR-G)", () => {
  afterEach(() => {
    restoreDefaultFetch();
  });

  function mockSignupResponse(response: Partial<Response>): void {
    fetchMock.mockImplementation(async (input: unknown) => {
      if (String(input).includes("/v1/billing/signup")) {
        return response as Response;
      }
      return { ok: false, status: 404, json: async () => null } as unknown as Response;
    });
  }

  function openSignupAndFill(): void {
    render(<App />);
    fireEvent.click(screen.getAllByRole("button", { name: "Sign up free" })[0]);
    const dialog = screen.getByRole("dialog", { name: "Create your MemoryBridge tenant" });
    fireEvent.change(within(dialog).getByLabelText(/Company name/), {
      target: { value: "Acme" },
    });
    fireEvent.change(within(dialog).getByLabelText(/Work email/), {
      target: { value: "ops@acme.example" },
    });
  }

  it("a non-JSON 502 shows a readable error naming the status, never 'Unexpected token'", async () => {
    mockSignupResponse({
      ok: false,
      status: 502,
      text: async () => "<html><head><title>502 Bad Gateway</title></head></html>",
      json: async () => {
        throw new SyntaxError("Unexpected token '<', \"<html>...\" is not valid JSON");
      },
    } as unknown as Response);
    openSignupAndFill();
    fireEvent.click(screen.getByRole("button", { name: "Create free tenant" }));
    expect(
      await screen.findByText(
        "The server returned an unexpected response (502). Please try again.",
      ),
    ).toBeInTheDocument();
    expect(document.body.textContent ?? "").not.toContain("Unexpected token");
  });

  it("a JSON error still shows the server detail (contract preserved)", async () => {
    const body = JSON.stringify({ detail: "Slug already taken" });
    mockSignupResponse({
      ok: false,
      status: 409,
      text: async () => body,
      json: async () => JSON.parse(body) as unknown,
    } as unknown as Response);
    openSignupAndFill();
    fireEvent.click(screen.getByRole("button", { name: "Create free tenant" }));
    expect(await screen.findByText("Slug already taken")).toBeInTheDocument();
  });

  it("a JSON success still renders the issued key (contract preserved)", async () => {
    const body = JSON.stringify({
      tenant_id: "t-1",
      slug: "acme",
      plan_code: "free",
      api_key: "mbs_test_key_shown_once",
      message: "Tenant created.",
    });
    mockSignupResponse({
      ok: true,
      status: 201,
      text: async () => body,
      json: async () => JSON.parse(body) as unknown,
    } as unknown as Response);
    openSignupAndFill();
    fireEvent.click(screen.getByRole("button", { name: "Create free tenant" }));
    expect(await screen.findByText("Tenant created.")).toBeInTheDocument();
    expect(screen.getByLabelText("Your API key")).toHaveValue("mbs_test_key_shown_once");
  });
});

/* ------------------------------------------------------------------ */
/* PR-G — InfoPage nav works from any route                           */
/*   Bare "#features" links only changed the info page's own hash.    */
/*   Header links are now "/#features" etc., brand/Home "/", and the  */
/*   landing page scrolls to the anchor on a fresh load.              */
/* ------------------------------------------------------------------ */
describe("InfoPage navigation (PR-G)", () => {
  it.each(["/terms", "/privacy", "/security", "/status", "/verify"])(
    "header links on %s point at /#anchors and /",
    (path) => {
      goTo(path);
      render(<App />);
      expect(screen.getByRole("link", { name: "Features" })).toHaveAttribute("href", "/#features");
      expect(screen.getByRole("link", { name: "Pricing" })).toHaveAttribute("href", "/#pricing");
      expect(screen.getByRole("link", { name: "Docs" })).toHaveAttribute("href", "/#docs");
      expect(screen.getByRole("link", { name: "Home" })).toHaveAttribute("href", "/");
    },
  );

  it("landing scrolls to the anchor on a fresh load with a hash (/#pricing)", async () => {
    scrollIntoViewMock().mockClear();
    goTo("/#pricing");
    render(<App />);
    expect(
      screen.getByRole("heading", { name: "Deploy your way. Pay for what you use." }),
    ).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock()).toHaveBeenCalled());
    const targets = scrollIntoViewMock().mock.instances as Element[];
    expect(targets.some((el) => el.id === "pricing")).toBe(true);
  });
});

/* ------------------------------------------------------------------ */
/* PR-G — per-route title / meta                                      */
/*   One index.html serves every route; App applies the route's       */
/*   title, description, og tags and canonical on mount and on route  */
/*   change. jsdom starts with an empty head, so the tags asserted    */
/*   here are the ones applyRouteMeta created/updated.                */
/* ------------------------------------------------------------------ */
describe("per-route title and meta (PR-G)", () => {
  function metaContent(selector: string): string | null {
    return document.head.querySelector(selector)?.getAttribute("content") ?? null;
  }
  function canonicalHref(): string | null {
    return document.head.querySelector('link[rel="canonical"]')?.getAttribute("href") ?? null;
  }

  it("/verify sets its own title, description, og tags and canonical", () => {
    goTo("/verify");
    render(<App />);
    expect(document.title).toBe("Verify a Receipt — MemoryBridge");
    expect(metaContent('meta[name="description"]')).toContain("without an API key");
    expect(metaContent('meta[property="og:title"]')).toBe("Verify a Receipt — MemoryBridge");
    expect(metaContent('meta[property="og:description"]')).toContain("without an API key");
    expect(metaContent('meta[property="og:type"]')).toBe("website");
    expect(canonicalHref()).toBe(`${window.location.origin}/verify`);
    expect(metaContent('meta[property="og:url"]')).toBe(`${window.location.origin}/verify`);
  });

  it("home keeps the static index.html title and canonical", () => {
    goTo("/");
    render(<App />);
    expect(document.title).toBe(
      "MemoryBridge — The Permanent Memory Infrastructure for AI Agents",
    );
    expect(metaContent('meta[name="description"]')).toContain(
      "the permanent memory infrastructure for AI agents",
    );
    expect(canonicalHref()).toBe(`${window.location.origin}/`);
  });

  it("a hash change to an info page updates the title (and canonicalises to the pathname)", () => {
    render(<App />);
    expect(document.title).toContain("Permanent Memory Infrastructure");
    goTo("/#/privacy");
    fireEvent(window, new Event("hashchange"));
    expect(document.title).toBe("Privacy Policy — MemoryBridge");
    expect(metaContent('meta[name="description"]')).toContain("Draft pending legal review");
    expect(canonicalHref()).toBe(`${window.location.origin}/privacy`);
  });

  it("/signin and /login share the sign-in title; /login canonicalises to /signin", () => {
    goTo("/signin");
    const first = render(<App />);
    expect(document.title).toBe("Sign in — MemoryBridge");
    expect(canonicalHref()).toBe(`${window.location.origin}/signin`);
    first.unmount();

    goTo("/login");
    render(<App />);
    expect(document.title).toBe("Sign in — MemoryBridge");
    expect(canonicalHref()).toBe(`${window.location.origin}/signin`);
  });
});
