/**
 * Verify a Receipt page (/verify) — web/src/VerifyPage.tsx + App.tsx routing.
 *
 * Follows the App.test.tsx patterns: render the real <App/>, navigate
 * (pathname or hash), drive the form the way a browser does, mock global
 * fetch. The live `valid` verdict against a real server is NOT asserted
 * here — vite preview has no backend; that probe belongs to the
 * integration piece. These tests pin the page, the client-side parsing,
 * and every verdict/error rendering from mocked fetch responses.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";

import App from "./App";
import { SAMPLE_RECEIPT } from "./sampleReceipt";

// The Three.js hero needs WebGL; stub it (same as App.test.tsx).
vi.mock("./HeroScene", () => ({
  default: () => <div data-testid="hero-scene-stub" aria-hidden="true" />,
}));

const fetchMock = globalThis.fetch as unknown as Mock;

function goTo(path: string): void {
  window.history.pushState(null, "", path);
}

function mockResponse(
  status: number,
  body: unknown,
  retryAfter?: string,
): void {
  fetchMock.mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    headers: {
      get: (name: string) =>
        name === "Retry-After" ? (retryAfter ?? null) : null,
    },
    json: async () => body,
  } as unknown as Response);
}

const RECEIPT = {
  memory_id: "11111111-2222-3333-4444-555555555555",
  content_sha256: "a".repeat(64),
  signature: "b".repeat(64),
  key_id: "receipt-v1",
  issued_at: "2026-01-02T00:00:00.000000Z",
  algorithm: "hmac-sha256-v1",
};

function verdictResponse(
  status: "valid" | "superseded" | "tampered" | "no_receipt" | "key_unknown" | "unverifiable",
  overrides: Record<string, unknown> = {},
) {
  return {
    memory_id: RECEIPT.memory_id,
    status,
    content_hash_match: status === "valid" ? true : null,
    signature_valid: status === "valid" ? true : null,
    content_sha256: RECEIPT.content_sha256,
    key_id: RECEIPT.key_id,
    issued_at: RECEIPT.issued_at,
    ...overrides,
  };
}

function renderVerify(path = "/verify") {
  goTo(path);
  render(<App />);
  expect(
    screen.getByRole("heading", { name: "Verify a Receipt" }),
  ).toBeInTheDocument();
}

function pasteReceipt(receipt: unknown) {
  const textarea = screen.getByLabelText("Receipt JSON") as HTMLTextAreaElement;
  fireEvent.change(textarea, {
    target: { value: typeof receipt === "string" ? receipt : JSON.stringify(receipt) },
  });
  return textarea;
}

async function submit() {
  fireEvent.click(screen.getByRole("button", { name: "Verify receipt" }));
}

describe("VerifyPage routing", () => {
  it.each(["/verify", "/verify/", "/#/verify"])(
    "renders the page for %s",
    (path) => {
      renderVerify(path);
    },
  );

  it("follows a hash change from the landing page to /verify", () => {
    render(<App />);
    expect(
      screen.getByRole("heading", {
        name: "The Permanent Memory Infrastructure for AI Agents",
      }),
    ).toBeInTheDocument();
    goTo("/#/verify");
    fireEvent(window, new Event("hashchange"));
    expect(
      screen.getByRole("heading", { name: "Verify a Receipt" }),
    ).toBeInTheDocument();
  });
});

describe("VerifyPage copy", () => {
  it("renders the heading, the honest-limits explainer and the no-key note", () => {
    renderVerify();
    expect(screen.getByText(/No API key or account is needed/)).toBeInTheDocument();
    // DESIGN.md §9, condensed: what valid proves…
    expect(
      screen.getByText(/byte-identical to the bytes the server received/),
    ).toBeInTheDocument();
    // …and what it does not prove.
    expect(screen.getByText(/Nothing about who wrote the content/)).toBeInTheDocument();
    expect(screen.getByText(/fully compromised server/)).toBeInTheDocument();
    expect(screen.getByText(/No proof to a third party/)).toBeInTheDocument();
    expect(screen.getByText(/stored before receipts existed/)).toBeInTheDocument();
    expect(screen.getByText(/content hash is not secrecy/)).toBeInTheDocument();
    expect(screen.getByText(/not “tamper-proof”/)).toBeInTheDocument();
  });
});

describe("VerifyPage receipt parsing", () => {
  it("pasting valid receipt JSON parses it, fills the Memory ID and shows read-only chips", () => {
    renderVerify();
    pasteReceipt(RECEIPT);
    expect(
      (screen.getByLabelText("Memory ID") as HTMLInputElement).value,
    ).toBe(RECEIPT.memory_id);
    const chips = screen.getByLabelText("Parsed receipt fields");
    expect(chips).toHaveTextContent(`Key ID: ${RECEIPT.key_id}`);
    expect(chips).toHaveTextContent(`Algorithm: ${RECEIPT.algorithm}`);
    expect(chips).toHaveTextContent(`Issued at: ${RECEIPT.issued_at}`);
    expect(chips).toHaveTextContent(`Content hash: ${RECEIPT.content_sha256}`);
    expect(chips).toHaveTextContent(`Signature: ${RECEIPT.signature}`);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("invalid JSON shows a client-side parse error and does not call fetch", async () => {
    renderVerify();
    pasteReceipt("{not json");
    expect(screen.getByRole("alert")).toHaveTextContent(/not valid JSON/);
    await submit();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("a receipt missing fields names the missing fields and does not call fetch", async () => {
    renderVerify();
    const { signature: _signature, ...partial } = RECEIPT;
    pasteReceipt(partial);
    expect(screen.getByRole("alert")).toHaveTextContent(/missing "signature"/);
    await submit();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("an empty form does not call fetch", async () => {
    renderVerify();
    await submit();
    expect(screen.getByRole("alert")).toHaveTextContent(/Paste a receipt first/);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("VerifyPage verdicts (mocked fetch)", () => {
  it("valid renders green with both checks shown, and posts the receipt fields", async () => {
    renderVerify();
    mockResponse(200, verdictResponse("valid"));
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(/Valid receipt/),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/memory/public-verify");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      memory_id: RECEIPT.memory_id,
      content_sha256: RECEIPT.content_sha256,
      signature: RECEIPT.signature,
      key_id: RECEIPT.key_id,
      issued_at: RECEIPT.issued_at,
      algorithm: RECEIPT.algorithm,
    });
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent(/Content hash: match/);
    expect(status).toHaveTextContent(/Signature: match/);
    expect(status).toHaveTextContent(RECEIPT.memory_id);
  });

  it("superseded explains the memory was updated after issuance", async () => {
    renderVerify();
    mockResponse(
      200,
      verdictResponse("superseded", {
        content_hash_match: false,
        signature_valid: true,
      }),
    );
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(/Superseded/),
    );
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent(/updated after it was issued/);
    expect(status).toHaveTextContent(/Signature: match/);
    expect(status).toHaveTextContent(/Content hash: mismatch/);
  });

  it("tampered with a content-hash mismatch says which check failed", async () => {
    renderVerify();
    mockResponse(
      200,
      verdictResponse("tampered", {
        content_hash_match: false,
        signature_valid: true,
      }),
    );
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/Tampered/),
    );
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/Content hash: mismatch/);
    expect(alert).toHaveTextContent(/Signature: match/);
  });

  it("tampered with a bad signature says the signature failed", async () => {
    renderVerify();
    mockResponse(
      200,
      verdictResponse("tampered", {
        content_hash_match: true,
        signature_valid: false,
      }),
    );
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/Tampered/),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/Signature: mismatch/);
  });

  it("no_receipt explains the memory has no receipt or does not exist", async () => {
    renderVerify();
    mockResponse(200, verdictResponse("no_receipt"));
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        /No receipt for this memory/,
      ),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      /stored before receipts existed/,
    );
  });

  it("unverifiable explains the receipt cannot be checked, without claiming tampering", async () => {
    renderVerify();
    mockResponse(200, verdictResponse("unverifiable"));
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/Cannot check this receipt right now/),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/not proof that the memory was tampered/);
  });

  it("key_unknown explains the signing key version was retired", async () => {
    renderVerify();
    mockResponse(200, verdictResponse("key_unknown"));
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/Signing key retired/),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/receipt-v1/);
  });
});

describe("VerifyPage sample receipt", () => {
  it("fills the form from sampleReceipt.ts (real sample values)", () => {
    renderVerify();
    fireEvent.click(screen.getByRole("button", { name: "Try the sample receipt" }));
    expect(
      (screen.getByLabelText("Memory ID") as HTMLInputElement).value,
    ).toBe(SAMPLE_RECEIPT.memory_id);
    expect(
      (screen.getByLabelText("Receipt JSON") as HTMLTextAreaElement).value,
    ).toContain(SAMPLE_RECEIPT.content_sha256);
    const chips = screen.getByLabelText("Parsed receipt fields");
    expect(chips).toHaveTextContent(`Key ID: ${SAMPLE_RECEIPT.key_id}`);
  });

  it("a no_receipt answer for the sample says it was issued by a different server", async () => {
    renderVerify();
    mockResponse(
      200,
      verdictResponse("no_receipt", {
        memory_id: SAMPLE_RECEIPT.memory_id,
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Try the sample receipt" }));
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        /This sample was issued by a different server/,
      ),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      /a sample receipt only verifies on the server that issued it/,
    );
  });
});

describe("VerifyPage transport errors (mocked fetch)", () => {
  it("429 renders the rate-limit message with the Retry-After seconds", async () => {
    renderVerify();
    mockResponse(429, { detail: "rate limited" }, "30");
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/Rate limited/),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/30 seconds/);
  });

  it("503 renders the signing-not-configured message", async () => {
    renderVerify();
    mockResponse(503, { detail: { error: "receipt_signing_unavailable" } });
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        /Receipt signing is not configured on this server/,
      ),
    );
  });

  it("422 renders the malformed-receipt message", async () => {
    renderVerify();
    mockResponse(422, { detail: "content_sha256 must be 64-char hex" });
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        /The receipt was malformed/,
      ),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      /content_sha256 must be 64-char hex/,
    );
  });

  it("a rejected fetch renders a plain network-error message", async () => {
    renderVerify();
    fetchMock.mockRejectedValue(new Error("network down"));
    pasteReceipt(RECEIPT);
    await submit();
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        /Could not reach the server/,
      ),
    );
  });
});
