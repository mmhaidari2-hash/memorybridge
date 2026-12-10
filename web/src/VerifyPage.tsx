import { useState } from "react";
import type { FormEvent } from "react";
import { apiUrl } from "./api";
import { SAMPLE_RECEIPT } from "./sampleReceipt";

/**
 * Verify a Receipt — the /verify page content (rendered inside InfoPage's
 * shell in App.tsx, next to the other info pages).
 *
 * Honest-limits copy is a condensed DESIGN.md §9: what "valid" proves and
 * what it does NOT prove. No API key or account is needed — the endpoint
 * POST /v1/memory/public-verify is public by design. The page never
 * returns memory content and never invents a verdict: every outcome is
 * rendered from the server's response (or from a transport error).
 *
 * The sample receipt (sampleReceipt.ts) holds REAL values issued by the
 * local probe server for the public demo memory: it verifies `valid`
 * on the server that issued it, and on any other server it comes back
 * `no_receipt` and the page says so.
 */

export type ReceiptFields = {
  content_sha256: string;
  signature: string;
  key_id: string;
  issued_at: string;
  algorithm?: string;
};

type VerifyVerdict = {
  memory_id: string;
  status: "valid" | "superseded" | "tampered" | "no_receipt" | "key_unknown" | "unverifiable";
  content_hash_match: boolean | null;
  signature_valid: boolean | null;
  content_sha256: string | null;
  key_id: string | null;
  issued_at: string | null;
};

type Result =
  | { kind: "verdict"; verdict: VerifyVerdict }
  | { kind: "rate-limited"; retryAfter: string | null }
  | { kind: "signing-unavailable" }
  | { kind: "malformed"; detail: string | null }
  | { kind: "http-error"; status: number }
  | { kind: "network-error" }
  | { kind: "client-error"; message: string };

const RECEIPT_FIELDS: Array<keyof ReceiptFields> = [
  "content_sha256",
  "signature",
  "key_id",
  "issued_at",
];

function parseReceiptJson(
  text: string,
): { receipt: ReceiptFields | null; error: string | null } {
  const trimmed = text.trim();
  if (trimmed === "") return { receipt: null, error: null };
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return { receipt: null, error: "That is not valid JSON — check the pasted receipt and try again." };
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return { receipt: null, error: "The receipt must be a JSON object, not an array or a bare value." };
  }
  const obj = parsed as Record<string, unknown>;
  const missing = RECEIPT_FIELDS.filter(
    (f) => typeof obj[f] !== "string" || (obj[f] as string).trim() === "",
  );
  if (missing.length > 0) {
    return {
      receipt: null,
      error: `The receipt is missing ${missing.map((f) => `"${f}"`).join(", ")} — paste the whole receipt object as returned by store or recall.`,
    };
  }
  const receipt: ReceiptFields = {
    content_sha256: obj.content_sha256 as string,
    signature: obj.signature as string,
    key_id: obj.key_id as string,
    issued_at: obj.issued_at as string,
  };
  if (typeof obj.algorithm === "string" && obj.algorithm.trim() !== "") {
    receipt.algorithm = obj.algorithm as string;
  }
  return { receipt, error: null };
}

function CheckRow({ label, ok }: { label: string; ok: boolean | null }) {
  if (ok === null) return null;
  return (
    <li>
      <span className={ok ? "tick" : "cross"}>{ok ? "✓" : "✗"}</span> {label}:{" "}
      <strong>{ok ? "match" : "mismatch"}</strong>
    </li>
  );
}

export function VerifyPageContent() {
  const [memoryId, setMemoryId] = useState("");
  const [receiptText, setReceiptText] = useState("");
  const [parsed, setParsed] = useState<ReceiptFields | null>(null);
  const [parseError, setParseError] = useState<string | null>(null);
  const [usedSample, setUsedSample] = useState(false);
  const [result, setResult] = useState<Result | null>(null);
  const [submitting, setSubmitting] = useState(false);

  function onReceiptTextChange(text: string) {
    setReceiptText(text);
    setUsedSample(false);
    const { receipt, error } = parseReceiptJson(text);
    setParsed(receipt);
    setParseError(error);
    // The receipt object carries its own memory_id; fill the Memory ID
    // box from it when the box is empty, so a pasted receipt is enough.
    if (receipt) {
      try {
        const raw = JSON.parse(text) as Record<string, unknown>;
        if (typeof raw.memory_id === "string" && raw.memory_id.trim() !== "") {
          setMemoryId((current) => (current.trim() === "" ? (raw.memory_id as string) : current));
        }
      } catch {
        /* parse already failed above; nothing to fill */
      }
    }
    setResult(null);
  }

  function fillSample() {
    const sample = {
      memory_id: SAMPLE_RECEIPT.memory_id,
      content_sha256: SAMPLE_RECEIPT.content_sha256,
      signature: SAMPLE_RECEIPT.signature,
      key_id: SAMPLE_RECEIPT.key_id,
      issued_at: SAMPLE_RECEIPT.issued_at,
      algorithm: SAMPLE_RECEIPT.algorithm,
    };
    setReceiptText(JSON.stringify(sample, null, 2));
    setParsed({
      content_sha256: sample.content_sha256,
      signature: sample.signature,
      key_id: sample.key_id,
      issued_at: sample.issued_at,
      algorithm: sample.algorithm,
    });
    setParseError(null);
    setMemoryId(sample.memory_id);
    setUsedSample(true);
    setResult(null);
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (parseError) {
      setResult({ kind: "client-error", message: parseError });
      return;
    }
    if (!parsed) {
      setResult({
        kind: "client-error",
        message: "Paste a receipt first — the Receipt JSON box is empty.",
      });
      return;
    }
    if (memoryId.trim() === "") {
      setResult({
        kind: "client-error",
        message: "Enter a Memory ID — it is part of the receipt, or type it in the box above.",
      });
      return;
    }
    setSubmitting(true);
    setResult(null);
    try {
      const response = await fetch(apiUrl("/v1/memory/public-verify"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          memory_id: memoryId.trim(),
          content_sha256: parsed.content_sha256,
          signature: parsed.signature,
          key_id: parsed.key_id,
          issued_at: parsed.issued_at,
          ...(parsed.algorithm ? { algorithm: parsed.algorithm } : {}),
        }),
      });
      if (response.status === 429) {
        setResult({
          kind: "rate-limited",
          retryAfter: response.headers.get("Retry-After"),
        });
        return;
      }
      if (response.status === 503) {
        setResult({ kind: "signing-unavailable" });
        return;
      }
      if (response.status === 422) {
        let detail: string | null = null;
        try {
          const body = (await response.json()) as unknown;
          if (typeof body === "object" && body !== null && "detail" in body) {
            const d = (body as Record<string, unknown>).detail;
            detail = typeof d === "string" ? d : JSON.stringify(d);
          }
        } catch {
          /* no usable body — generic message below */
        }
        setResult({ kind: "malformed", detail });
        return;
      }
      if (!response.ok) {
        setResult({ kind: "http-error", status: response.status });
        return;
      }
      const verdict = (await response.json()) as VerifyVerdict;
      setResult({ kind: "verdict", verdict });
    } catch {
      setResult({ kind: "network-error" });
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <>
      <p className="section-lead">
        Paste a memory&apos;s receipt — the object returned by store or recall — and
        this page asks the server to check it.{" "}
        <strong>No API key or account is needed.</strong> Verification never
        returns the memory&apos;s content.
      </p>

      <section className="info-section">
        <h3>What &ldquo;valid&rdquo; proves</h3>
        <p>
          The bytes stored under this memory are byte-identical to the bytes the
          server received when the memory was stored (or last updated), for this
          record. The receipt was issued by a holder of the signing key — this
          server — at the recorded time. A receipt from before an update comes
          back as &ldquo;superseded&rdquo;: still genuine, and it still proves
          what the memory contained when that receipt was issued.
        </p>
      </section>

      <section className="info-section">
        <h3>What it does NOT prove</h3>
        <ul className="verify-limits">
          <li>
            Nothing about who wrote the content. There is no client signing: the
            server signs what it received. A malicious client can store any
            content and get a valid receipt for it — a receipt attests to
            storage, not to truth or authorship.
          </li>
          <li>
            Nothing against a fully compromised server. The signing key is held
            by the same server that stores the data, so an operator with the key
            and database access can rewrite both the content and the receipt.
            This detects accidental corruption and tampering by someone{" "}
            <em>without</em> the key. Receipts are not &ldquo;tamper-proof&rdquo;.
          </li>
          <li>
            No proof to a third party. HMAC is symmetric: anyone with the key can
            both sign and verify, so a receipt cannot prove to someone else{" "}
            <em>which</em> key-holder signed it.
          </li>
          <li>
            Nothing about memories stored before receipts existed. They have no
            receipt, and this feature cannot certify them retroactively.
          </li>
          <li>
            A content hash is not secrecy. For short, predictable summaries
            (&ldquo;yes&rdquo;, &ldquo;call mum&rdquo;) the hash can be guessed by
            dictionary attack.
          </li>
        </ul>
      </section>

      <section className="info-section">
        <h3>Check a receipt</h3>
        <form className="signup-form verify-form" onSubmit={onSubmit}>
          <label>
            Memory ID
            <input
              value={memoryId}
              onChange={(e) => {
                setMemoryId(e.target.value);
                setUsedSample(false);
                setResult(null);
              }}
              placeholder="00000000-0000-0000-0000-000000000000"
              autoComplete="off"
              spellCheck={false}
            />
          </label>
          <label>
            Receipt JSON
            <textarea
              value={receiptText}
              onChange={(e) => onReceiptTextChange(e.target.value)}
              placeholder='{"content_sha256": "…", "signature": "…", "key_id": "receipt-v1", "issued_at": "…"}'
              rows={8}
              spellCheck={false}
              aria-describedby={parseError ? "verify-parse-error" : undefined}
            />
          </label>
          {parseError ? (
            <p className="form-error" id="verify-parse-error" role="alert">
              {parseError}
            </p>
          ) : null}
          {parsed ? (
            <div className="verify-chips" aria-label="Parsed receipt fields">
              <span className="verify-chip">
                Key ID: <code>{parsed.key_id}</code>
              </span>
              {parsed.algorithm ? (
                <span className="verify-chip">
                  Algorithm: <code>{parsed.algorithm}</code>
                </span>
              ) : null}
              <span className="verify-chip">
                Issued at: <code>{parsed.issued_at}</code>
              </span>
              <span className="verify-chip">
                Content hash: <code>{parsed.content_sha256}</code>
              </span>
              <span className="verify-chip">
                Signature: <code>{parsed.signature}</code>
              </span>
            </div>
          ) : null}
          <div className="cta-row">
            <button type="submit" className="btn btn-glow" disabled={submitting}>
              {submitting ? "Verifying…" : "Verify receipt"}
            </button>
            <button
              type="button"
              className="btn btn-glass"
              onClick={fillSample}
              disabled={submitting}
            >
              Try the sample receipt
            </button>
          </div>
        </form>

        {result?.kind === "client-error" ? (
          <p className="form-error" role="alert">
            {result.message}
          </p>
        ) : null}

        {result?.kind === "verdict" ? (
          <VerifyResult verdict={result.verdict} usedSample={usedSample} />
        ) : null}

        {result?.kind === "rate-limited" ? (
          <div className="verify-result verify-result-amber" role="alert">
            <p>
              <strong>Rate limited.</strong> Too many verification attempts — please
              wait
              {result.retryAfter ? ` ${result.retryAfter} seconds` : " a moment"}{" "}
              and try again.
            </p>
          </div>
        ) : null}

        {result?.kind === "signing-unavailable" ? (
          <div className="verify-result verify-result-amber" role="alert">
            <p>
              <strong>Receipt signing is not configured on this server.</strong>{" "}
              Verification needs the signing key, which this server does not have
              set up.
            </p>
          </div>
        ) : null}

        {result?.kind === "malformed" ? (
          <div className="verify-result verify-result-amber" role="alert">
            <p>
              <strong>The receipt was malformed.</strong> The server could not
              read one or more fields — check the Memory ID and the receipt
              fields and try again.
              {result.detail ? (
                <>
                  {" "}
                  Server detail: <code>{result.detail}</code>
                </>
              ) : null}
            </p>
          </div>
        ) : null}

        {result?.kind === "http-error" ? (
          <div className="verify-result verify-result-amber" role="alert">
            <p>
              <strong>Verification failed.</strong> The server answered with
              HTTP {result.status}. Please try again later.
            </p>
          </div>
        ) : null}

        {result?.kind === "network-error" ? (
          <div className="verify-result verify-result-amber" role="alert">
            <p>
              <strong>Could not reach the server.</strong> Check your connection
              and try again.
            </p>
          </div>
        ) : null}
      </section>
    </>
  );
}

function VerifyResult({
  verdict,
  usedSample,
}: {
  verdict: VerifyVerdict;
  usedSample: boolean;
}) {
  if (verdict.status === "valid") {
    return (
      <div className="verify-result verify-result-valid" role="status">
        <p>
          <strong>Valid receipt.</strong> The stored bytes match what the server
          received for this memory.
        </p>
        <ul>
          <CheckRow label="Content hash" ok={verdict.content_hash_match} />
          <CheckRow label="Signature" ok={verdict.signature_valid} />
        </ul>
        <p className="verify-meta">
          Memory <code>{verdict.memory_id}</code>
          {verdict.key_id ? (
            <>
              {" · "}Key <code>{verdict.key_id}</code>
            </>
          ) : null}
          {verdict.issued_at ? (
            <>
              {" · "}Issued <code>{verdict.issued_at}</code>
            </>
          ) : null}
        </p>
      </div>
    );
  }
  if (verdict.status === "superseded") {
    return (
      <div className="verify-result verify-result-amber" role="status">
        <p>
          <strong>Superseded.</strong> This receipt is genuine — its signature
          checks out — but the memory was updated after it was issued, so the
          stored content no longer matches it. The receipt still proves what
          the memory contained at the time it was issued.
        </p>
        <ul>
          <CheckRow label="Signature" ok={verdict.signature_valid} />
          <CheckRow label="Content hash" ok={verdict.content_hash_match} />
        </ul>
        <p className="verify-meta">
          Memory <code>{verdict.memory_id}</code>
          {verdict.key_id ? (
            <>
              {" · "}Key <code>{verdict.key_id}</code>
            </>
          ) : null}
          {verdict.issued_at ? (
            <>
              {" · "}Issued <code>{verdict.issued_at}</code>
            </>
          ) : null}
        </p>
      </div>
    );
  }
  if (verdict.status === "tampered") {
    return (
      <div className="verify-result verify-result-tampered" role="alert">
        <p>
          <strong>Tampered.</strong> This receipt does not check out — its
          signature is invalid, or the stored content no longer matches its
          own current receipt.
        </p>
        <ul>
          <CheckRow
            label="Content hash"
            ok={verdict.content_hash_match}
          />
          <CheckRow
            label="Signature"
            ok={verdict.signature_valid}
          />
        </ul>
      </div>
    );
  }
  if (verdict.status === "unverifiable") {
    return (
      <div className="verify-result verify-result-amber" role="alert">
        <p>
          <strong>Cannot check this receipt right now.</strong> The stored
          content of this memory could not be read by the server, so the
          receipt cannot be checked either way. This is a server-side data
          problem — it is not proof that the memory was tampered with.
        </p>
      </div>
    );
  }
  if (verdict.status === "key_unknown") {
    return (
      <div className="verify-result verify-result-amber" role="alert">
        <p>
          <strong>Signing key retired.</strong> The key version that signed this
          receipt
          {verdict.key_id ? (
            <>
              {" "}(<code>{verdict.key_id}</code>)
            </>
          ) : null}{" "}
          is no longer held by this server, so the receipt can no longer be
          checked. The memory itself is unaffected.
        </p>
      </div>
    );
  }
  // no_receipt — the server answers the same way whether the memory has
  // no receipt or does not exist at all.
  return (
    <div className="verify-result verify-result-amber" role="alert">
      <p>
        <strong>No receipt for this memory.</strong> Either this memory was
        stored before receipts existed, or there is no memory with this id —
        the server answers the same way for both, so this page cannot tell
        them apart.
      </p>
      {usedSample ? (
        <p>
          This sample was issued by a different server — a sample receipt only
          verifies on the server that issued it.
        </p>
      ) : null}
    </div>
  );
}
