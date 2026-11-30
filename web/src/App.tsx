import { useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { apiUrl } from "./api";

type PlanId = "free" | "starter" | "growth";

type Plan = {
  id: PlanId;
  name: string;
  price: string;
  blurb: string;
  features: string[];
  cta: string;
};

type SignupResult = {
  tenant_id: string;
  slug: string;
  plan_code: string;
  api_key: string;
  checkout_url?: string | null;
  message: string;
};

const API_URL = "https://memorybridge-api-production.up.railway.app";
const REPO_URL = "https://github.com/mmhaidari2-hash/memorybridge";

const PLANS: Plan[] = [
  {
    id: "free",
    name: "Free",
    price: "$0",
    blurb: "Try it on your own project.",
    features: [
      "1,000 ops / month",
      "100 encrypted memories",
      "Single tenant",
      "AES-256-GCM on every plan",
      "Append-only audit",
    ],
    cta: "Start free",
  },
  {
    id: "starter",
    name: "Starter",
    price: "$49",
    blurb: "For products with real users.",
    features: [
      "50,000 ops / month",
      "10,000 memories",
      "Revocable + rotatable API keys",
      "Stripe checkout",
      "Everything in Free",
    ],
    cta: "Choose Starter",
  },
  {
    id: "growth",
    name: "Growth",
    price: "$199",
    blurb: "For teams shipping AI to many customers.",
    features: [
      "500,000 ops / month",
      "100,000 memories",
      "Everything in Starter",
      "Stripe checkout",
      "Highest quotas in the range",
    ],
    cta: "Choose Growth",
  },
];

/* ---------------- code snippets (real API usage, from memorybridge_client.py) ---------------- */

const PY_SNIPPET = [
  "from memorybridge_client import MemoryBridgeClient",
  "",
  "mb = MemoryBridgeClient(",
  '    "https://memorybridge-api-production.up.railway.app",',
  '    service_api_key="mb_live_…",',
  ")",
  "",
  'user = mb.create_user("Mahdi")',
  'token = user["user_token"]',
  "",
  'stored = mb.store(token, summary="Prefers Farsi docs.",',
  '                  stage="onboarding")',
  'memory = mb.recall(token, stored["session_token"])',
  'print(memory["summary"])',
];

const CURL_SNIPPET = [
  "# 1. Create a user (returns a user_token)",
  "curl -X POST $MB_URL/v1/auth/token \\",
  '  -H "X-MemoryBridge-Key: $MB_KEY" \\',
  '  -d \'{"full_name": "Mahdi"}\'',
  "",
  "# 2. Store a memory",
  "curl -X POST $MB_URL/v1/memory/store \\",
  '  -H "X-MemoryBridge-Key: $MB_KEY" \\',
  '  -d \'{"user_token": "usr_…", "summary": "Prefers Farsi docs.",',
  '       "stage": "onboarding"}\'',
  "",
  "# 3. Recall it",
  "curl -X POST $MB_URL/v1/memory/recall \\",
  '  -H "X-MemoryBridge-Key: $MB_KEY" \\',
  '  -d \'{"user_token": "usr_…", "session_token": "ses_…"}\'',
];

const TOKEN_RE =
  /("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|#[^\n]*|\b(?:from|import|as|def|return|print)\b|\b\d[\d_]*\b)/g;

function highlight(line: string, prefix: string): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let i = 0;
  for (const m of line.matchAll(TOKEN_RE)) {
    const idx = m.index ?? 0;
    if (idx > last) out.push(line.slice(last, idx));
    const tok = m[0];
    const cls =
      tok.startsWith('"') || tok.startsWith("'")
        ? "tok-str"
        : tok.startsWith("#")
          ? "tok-com"
          : /^\d/.test(tok)
            ? "tok-num"
            : "tok-kw";
    out.push(
      <span key={`${prefix}-${i}`} className={cls}>
        {tok}
      </span>,
    );
    last = idx + tok.length;
    i += 1;
  }
  if (last < line.length) out.push(line.slice(last));
  return out;
}

function slugify(value: string): string {
  return value
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 100);
}

function utcNow(): string {
  return `${new Date().toISOString().replace("T", " ").slice(0, 19)} UTC`;
}

function estimateTokens(text: string): number {
  // Rough, labelled estimate (chars ÷ 4) — the same rule the demo states.
  return Math.max(1, Math.ceil(text.length / 4));
}

function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <rect width="64" height="64" rx="14" fill="#211b11" />
      <path d="M14 34c8-14 28-14 36 0" stroke="#c2400c" strokeWidth="4" strokeLinecap="round" />
      <path d="M18 40c6-10 22-10 28 0" stroke="#f5f1e6" strokeWidth="3" strokeLinecap="round" opacity=".75" />
      <circle cx="32" cy="24" r="4" fill="#c2400c" />
    </svg>
  );
}

/* The seal: the one ownable mark. A wax-seal ring, text on a circle,
   turning slowly. It stamps every stored memory in the demo. */
function SealStamp() {
  return (
    <svg className="seal-stamp" viewBox="0 0 100 100" aria-hidden="true">
      <defs>
        <path id="seal-circle" d="M50,50 m-36,0 a36,36 0 1,1 72,0 a36,36 0 1,1 -72,0" fill="none" />
      </defs>
      <circle cx="50" cy="50" r="48" fill="none" stroke="#c2400c" strokeWidth="1.5" />
      <circle cx="50" cy="50" r="26" fill="none" stroke="#f5f1e6" strokeWidth="1" opacity="0.5" />
      <text fill="#f5f1e6" fontSize="10.5" fontFamily="IBM Plex Mono, monospace" letterSpacing="2.5">
        <textPath href="#seal-circle">MEMORYBRIDGE · APPEND-ONLY ·</textPath>
      </text>
      <path d="M38 56c6-10 18-10 24 0" stroke="#c2400c" strokeWidth="3" fill="none" strokeLinecap="round" />
      <circle cx="50" cy="42" r="3.5" fill="#c2400c" />
    </svg>
  );
}

/* Packed value, drawn to scale — from app/security.py: nonce is 12 fresh
   random bytes, AES-GCM appends a 16-byte tag, and the stored value is
   base64(nonce ‖ ciphertext ‖ tag). For a summary of N bytes the packed
   value is 12 + N + 16 bytes, i.e. 4·ceil((28 + N) / 3) base64 chars. */
function PackedBar({ plainBytes }: { plainBytes: number }) {
  const total = 12 + plainBytes + 16;
  const b64 = 4 * Math.ceil(total / 3);
  const pct = (n: number) => `${((n / total) * 100).toFixed(1)}%`;
  return (
    <div className="packed-bar" aria-label={`Packed value: ${total} bytes, ${b64} base64 characters`}>
      <div className="packed-segments" aria-hidden="true">
        <span className="packed-seg-nonce" style={{ width: pct(12) }} />
        <span className="packed-seg-cipher" style={{ width: pct(plainBytes) }} />
        <span className="packed-seg-tag" style={{ width: pct(16) }} />
      </div>
      <div className="packed-legend">
        <span>
          <i className="sw-nonce" /> nonce · 12 B
        </span>
        <span>
          <i className="sw-cipher" /> ciphertext · {plainBytes} B
        </span>
        <span>
          <i className="sw-tag" /> GCM tag · 16 B
        </span>
      </div>
      <p className="packed-note">
        <b>{total} bytes → {b64} base64 characters.</b> base64(nonce ‖ ciphertext ‖ tag) — that
        string, a stage and a key version are the whole row.
      </p>
    </div>
  );
}

/* Drawn glyphs for the architecture figure — each station gets its own
   drawn mark (terminal, gateway, seal, Postgres cylinder, audit scroll),
   not a stock icon and not another text box. */
function GlyphAgent() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M6 9l3 2.5L6 14" />
      <path d="M12 14h5" />
    </svg>
  );
}

function GlyphApi() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <path d="M4 20V10a8 8 0 0 1 16 0v10" />
      <path d="M9 20v-6h6v6" />
      <path d="M4 20h16" />
    </svg>
  );
}

function GlyphSeal() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <circle cx="12" cy="12" r="8.5" />
      <path d="M8.5 12.5c2-3.5 5-3.5 7 0" />
      <circle cx="12" cy="8.5" r="1" fill="currentColor" stroke="none" />
    </svg>
  );
}

function GlyphDb() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
      <ellipse cx="12" cy="5.5" rx="8" ry="2.8" />
      <path d="M4 5.5v13c0 1.6 3.6 2.8 8 2.8s8-1.2 8-2.8v-13" />
      <path d="M4 12c0 1.6 3.6 2.8 8 2.8s8-1.2 8-2.8" />
    </svg>
  );
}

function GlyphAudit() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <path d="M6 3h9l4 4v14H6z" />
      <path d="M14.5 3v5H19" />
      <path d="M9 12h6M9 15.5h4" />
    </svg>
  );
}

/* ---------------- the interactive demo: the vault ----------------
   Runs entirely in the visitor's browser. No network, nothing leaves the
   page. Field names, endpoints, status codes and audit actions match the
   real API (routers/memory.py, app/schemas.py, app/audit.py, app/security.py):
   - POST /v1/memory/store → 201 MemoryResponse {session_token, stage, summary}
   - POST /v1/memory/recall → 200 MemoryResponse
   - audit actions memory.store / memory.recall / memory.delete, outcome success
   - AAD is mb:v1:{tenant_id}:{user_id}; ciphertext is base64(nonce ‖ AES-GCM)
   The ONE honest simulation: the browser has no server key, so the
   "ciphertext" shown is a SHA-256 digest of the summary computed locally
   with crypto.subtle — labelled as a demo preview, never presented as a
   server round-trip. */

type DemoEntry = {
  no: string;
  dot: string;
  title: ReactNode;
  body: ReactNode;
  meta?: ReactNode;
};

type AuditEntry = {
  text: ReactNode;
};

type StoredMemory = {
  sessionToken: string;
  summary: string;
  stage: string;
  cipherPreview: string;
  tokens: number;
  createdAt: string;
};

const PRESETS = [
  { label: "Prefers Farsi docs.", stage: "onboarding" },
  { label: "Renewal on 14 March — do not auto-renew.", stage: "billing" },
  { label: "The user's dog is called Biscuit.", stage: "personal" },
];

const DEMO_TENANT = "acme";
const DEMO_USER = "demo-user-01";

async function cipherPreview(summary: string): Promise<string> {
  try {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(summary));
    const bytes = new Uint8Array(digest);
    let binary = "";
    bytes.forEach((b) => {
      binary += String.fromCharCode(b);
    });
    return `${btoa(binary).slice(0, 44)}…`;
  } catch {
    // Non-secure context fallback: a plain labelled hash, same length story.
    let h = 0x811c9dc5;
    for (let i = 0; i < summary.length; i += 1) {
      h = (h ^ summary.charCodeAt(i)) * 0x01000193;
    }
    return `demo-fallback-${(h >>> 0).toString(16)}…`;
  }
}

function randomSessionToken(): string {
  const bytes = new Uint8Array(9);
  crypto.getRandomValues(bytes);
  return `ses_${Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")}`;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function DemoVault() {
  const [summary, setSummary] = useState(PRESETS[0].label);
  const [stage, setStage] = useState(PRESETS[0].stage);
  const [entries, setEntries] = useState<DemoEntry[]>([]);
  const [audit, setAudit] = useState<AuditEntry[]>([]);
  const [stored, setStored] = useState<StoredMemory | null>(null);
  const [recalled, setRecalled] = useState<StoredMemory | null>(null);
  const [triedWrong, setTriedWrong] = useState(false);
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);
  const cancelledRef = useRef(false);

  useEffect(() => {
    return () => {
      cancelledRef.current = true;
    };
  }, []);

  function nextNo(list: DemoEntry[]): string {
    return `MB-${String(list.length + 1).padStart(3, "0")}`;
  }

  function pushEntry(list: DemoEntry[], entry: Omit<DemoEntry, "no">): DemoEntry[] {
    return [...list, { ...entry, no: nextNo(list) }];
  }

  async function storeNow(text: string, stg: string): Promise<StoredMemory | null> {
    const clean = text.trim();
    if (!clean || busy) return null;
    setBusy(true);
    const preview = await cipherPreview(clean);
    const token = randomSessionToken();
    const created = utcNow();
    const tokens = estimateTokens(clean);
    const plainBytes = new TextEncoder().encode(clean).length;
    const mem: StoredMemory = {
      sessionToken: token,
      summary: clean,
      stage: stg,
      cipherPreview: preview,
      tokens,
      createdAt: created,
    };
    setStored(mem);
    setRecalled(null);
    setEntries((prev) =>
      pushEntry(
        pushEntry(prev, {
          dot: "stored",
          title: (
            <>
              Stored — <code>POST /v1/memory/store</code>
              <span className="status-pill dark-ok">201</span>
            </>
          ),
          body: (
            <>
              Summary <b>“{clean}”</b>, stage <b>{stg}</b>. Returned a session token — keep it,
              it is the only way back to this memory.
            </>
          ),
          meta: (
            <>
              session_token <b>{token}</b> · tenant <b>{DEMO_TENANT}</b> · {created}
            </>
          ),
        }),
        {
          dot: "sealed",
          title: <>Sealed — AES-256-GCM, before Postgres</>,
          body: (
            <>
              On the real API the summary is encrypted with <b>AES-256-GCM</b> and the
              authenticated data binds it to tenant + user. Here, in your browser, the
              preview below is a SHA-256 digest standing in for the ciphertext — the
              shape is the same, the key is not real. The bar is the shape of the real
              packed value for this summary:
              <PackedBar plainBytes={plainBytes} />
            </>
          ),
          meta: (
            <>
              AAD <b>mb:v1:{DEMO_TENANT}:{DEMO_USER}</b> · key <b>v2</b> · ciphertext preview{" "}
              <b>{preview}</b>
            </>
          ),
        },
      ),
    );
    setAudit((prev) => [
      ...prev,
      {
        text: (
          <>
            <b>memory.store</b> · <span className="ok">success</span> · tenant={DEMO_TENANT} ·
            actor=service_key · resource=memory/{token.slice(4, 10)}…
          </>
        ),
      },
    ]);
    setBusy(false);
    return mem;
  }

  function recallNow(mem: StoredMemory | null) {
    const current = mem ?? stored;
    if (!current || busy) return;
    setRecalled(current);
    setEntries((prev) =>
      pushEntry(prev, {
        dot: "recalled",
        title: (
          <>
            Recalled — <code>POST /v1/memory/recall</code>
            <span className="status-pill dark-ok">200</span>
          </>
        ),
        body: (
          <>
            The same summary, decrypted — only for the tenant that stored it. The prompt
            carries <b>≈ {current.tokens} tokens</b> of recalled summary, not the whole
            history.
          </>
        ),
        meta: (
          <>
            session_token <b>{current.sessionToken}</b> · stage <b>{current.stage}</b> ·{" "}
            {utcNow()}
          </>
        ),
      }),
    );
    setAudit((prev) => [
      ...prev,
      {
        text: (
          <>
            <b>memory.recall</b> · <span className="ok">success</span> · tenant={DEMO_TENANT} ·
            actor=service_key · resource=memory/{current.sessionToken.slice(4, 10)}…
          </>
        ),
      },
    ]);
  }

  function wrongTenant() {
    if (!stored || busy) return;
    setTriedWrong(true);
    setEntries((prev) =>
      pushEntry(prev, {
        dot: "denied",
        title: (
          <>
            Wrong tenant — <code>POST /v1/memory/recall</code>
            <span className="status-pill dark-err">404</span>
          </>
        ),
        body: (
          <>
            Tenant <b>other</b> asks for the same session token. Nothing comes back —{" "}
            <b>“Memory session not found”</b>. Isolation is structural: there is no
            cross-tenant query to get wrong.
          </>
        ),
        meta: <>tenant other · {utcNow()}</>,
      }),
    );
    setAudit((prev) => [
      ...prev,
      {
        text: (
          <>
            <span className="no">— no audit line:</span> a miss returns nothing, so nothing is
            recorded as a recall. The trail logs actions taken, not attempts to peek.
          </>
        ),
      },
    ]);
  }

  function deleteNow() {
    if (!stored || busy) return;
    const token = stored.sessionToken;
    setStored(null);
    setRecalled(null);
    setEntries((prev) =>
      pushEntry(prev, {
        dot: "deleted",
        title: (
          <>
            Deleted — <code>POST /v1/memory/delete</code>
            <span className="status-pill dark-ok">200</span>
          </>
        ),
        body: (
          <>
            The record is gone. <b>{`{ "deleted": true }`}</b> — and the deletion itself is
            in the trail below, so a vanished memory is still accounted for.
          </>
        ),
        meta: (
          <>
            session_token <b>{token}</b> · {utcNow()}
          </>
        ),
      }),
    );
    setAudit((prev) => [
      ...prev,
      {
        text: (
          <>
            <b>memory.delete</b> · <span className="ok">success</span> · tenant={DEMO_TENANT} ·
            actor=service_key · resource=memory/{token.slice(4, 10)}…
          </>
        ),
      },
    ]);
  }

  function reset() {
    cancelledRef.current = true;
    setEntries([]);
    setAudit([]);
    setStored(null);
    setRecalled(null);
    setTriedWrong(false);
    setRunning(false);
    setBusy(false);
  }

  async function runExample() {
    if (running || busy) return;
    cancelledRef.current = false;
    reset();
    cancelledRef.current = false;
    setRunning(true);
    setSummary(PRESETS[0].label);
    setStage(PRESETS[0].stage);
    await sleep(500);
    if (cancelledRef.current) return;
    const mem = await storeNow(PRESETS[0].label, PRESETS[0].stage);
    await sleep(700);
    if (cancelledRef.current || !mem) {
      setRunning(false);
      return;
    }
    recallNow(mem);
    setRunning(false);
  }

  const canRecall = stored !== null && !running;
  const canDelete = stored !== null && !running;
  const stepStored = entries.some((e) => e.dot === "stored");
  const stepRecalled = entries.some((e) => e.dot === "recalled");

  return (
    <div className="vault" aria-label="Interactive MemoryBridge demo">
      <div className="vault-topbar">
        <span className="live-dot" aria-hidden="true" />
        <span>Live demo</span>
        <span className="vault-steps" aria-label="Demo progress">
          <span className={`vault-step${stepStored ? " is-done" : ""}`}>Store</span>
          <span className={`vault-step${stepStored ? " is-done" : ""}`}>Seal</span>
          <span className={`vault-step${stepRecalled ? " is-done" : ""}`}>Recall</span>
          <span className={`vault-step${audit.length > 0 ? " is-done" : ""}`}>Audit</span>
          <span className={`vault-step${triedWrong ? " is-wrong" : ""}`}>Wrong tenant</span>
        </span>
      </div>
      <div className="vault-head">
        <div>
          <h2>The vault, live in your browser</h2>
          <p>
            Not a screenshot. Store a memory, watch it seal, recall it — and try to steal it
            from another tenant.
          </p>
        </div>
        <SealStamp />
      </div>

      <details className="demo-note">
        <summary>
          <strong>Live demo — runs in your browser, nothing leaves this page.</strong>
        </summary>
        <p>
          Field names, endpoints and audit actions match the real API. The encryption step is
          simulated honestly: the ciphertext shown is a local SHA-256 preview, not a server
          round-trip.
        </p>
      </details>

      <div className="vault-body">
        <label className="vault-label" htmlFor="demo-summary">
          Memory — tenant <span className="demo-val">{DEMO_TENANT}</span> · user{" "}
          <span className="demo-val">{DEMO_USER}</span>
        </label>
        <textarea
          id="demo-summary"
          className="demo-input"
          value={summary}
          maxLength={500}
          onChange={(e) => setSummary(e.target.value)}
          placeholder="Write a memory — a preference, a fact, a date…"
        />
        <div className="demo-row">
          <div>
            <label className="vault-label" htmlFor="demo-stage">
              Stage
            </label>
            <select
              id="demo-stage"
              className="demo-select"
              value={stage}
              onChange={(e) => setStage(e.target.value)}
            >
              <option value="onboarding">onboarding</option>
              <option value="billing">billing</option>
              <option value="personal">personal</option>
              <option value="support">support</option>
            </select>
          </div>
          <div>
            <span className="vault-label">≈ tokens in the prompt</span>
            <div
              style={{
                fontFamily: "var(--font-mono)",
                fontSize: 14,
                padding: "10px 0",
                color: "var(--dark-text)",
              }}
            >
              ≈ {estimateTokens(summary)} tokens <span style={{ color: "var(--dark-muted)" }}>(chars ÷ 4, estimate)</span>
            </div>
          </div>
        </div>

        <div className="preset-chips" aria-label="Example memories">
          {PRESETS.map((p) => (
            <button
              key={p.label}
              type="button"
              className="preset-chip"
              onClick={() => {
                setSummary(p.label);
                setStage(p.stage);
              }}
            >
              {p.label}
            </button>
          ))}
        </div>

        <div className="demo-actions">
          <button
            type="button"
            className="btn btn-seal"
            disabled={running || busy || summary.trim().length === 0}
            onClick={() => storeNow(summary, stage)}
          >
            Store memory
          </button>
          <button type="button" className="btn btn-bone" disabled={!canRecall} onClick={() => recallNow(null)}>
            Recall it
          </button>
          <button type="button" className="btn btn-line" disabled={!canRecall} onClick={wrongTenant}>
            Try the wrong tenant
          </button>
          <button type="button" className="btn btn-line" disabled={!canDelete} onClick={deleteNow}>
            Delete
          </button>
          <button type="button" className="btn btn-line" disabled={running || busy} onClick={runExample}>
            {running ? "Running…" : "▶ Run the example"}
          </button>
        </div>

        <div className="ledger" aria-live="polite">
          <div className="ledger-head">
            <span>Ledger — one entry per step</span>
            {entries.length > 0 && (
              <button type="button" onClick={reset}>
                Clear ledger
              </button>
            )}
          </div>
          {entries.length === 0 ? (
            <p className="ledger-empty">
              The ledger is empty. Press <b>Store memory</b> — or <b>Run the example</b> to
              watch a full store → seal → recall play out.
            </p>
          ) : (
            entries.map((entry) => (
              <div className="ledger-entry" key={entry.no}>
                <span className="ledger-no">{entry.no}</span>
                <div>
                  <h4>
                    <span className={`state-dot ${entry.dot}`} aria-hidden="true" />
                    {entry.title}
                  </h4>
                  <div className="ledger-body">{entry.body}</div>
                  {entry.meta && <p className="ledger-meta">{entry.meta}</p>}
                </div>
              </div>
            ))
          )}
        </div>

        <div className="vault-panels">
          <div className="vault-panel">
            <header>
              <span>POST /v1/memory/recall — response</span>
              {recalled && <span className="status-pill dark-ok">200 OK</span>}
            </header>
            {recalled ? (
              <pre>
                {"{\n"}
                {"  "}
                <span className="json-key">"session_token"</span>
                {": "}
                <span className="json-str">"{recalled.sessionToken}"</span>
                {",\n  "}
                <span className="json-key">"stage"</span>
                {": "}
                <span className="json-str">"{recalled.stage}"</span>
                {",\n  "}
                <span className="json-key">"summary"</span>
                {": "}
                <span className="json-str">"{recalled.summary}"</span>
                {"\n}"}
              </pre>
            ) : (
              <p className="empty-note">
                Nothing recalled yet. The response will appear here — session_token, stage,
                summary — exactly as the real API returns it.
              </p>
            )}
          </div>
          <div className="vault-panel">
            <header>
              <span>Audit trail — append-only</span>
              <span>{audit.length} {audit.length === 1 ? "event" : "events"}</span>
            </header>
            {audit.length === 0 ? (
              <p className="empty-note">
                No events yet. Every store, recall and delete writes one line here — action,
                outcome, resource. Never a secret, never a memory body.
              </p>
            ) : (
              <div className="audit-lines">
                {audit.map((line, i) => (
                  <div className="audit-line" key={i}>
                    {line.text}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      <p className="vault-foot">
        Demo values are illustrative; the shapes are the real API&apos;s. The real calls —
        with a real key, a real tenant and AES-256-GCM — are in the code section below.
      </p>
    </div>
  );
}

/* ---------------- live health check: a real fetch, honest about failure ----------------
   Round 4: one slim status line, not a panel. Same live fetch, same
   honest "unreachable" state — but it no longer reads as a failure
   banner sitting under the hero call to action. */
function HealthCheck() {
  const [status, setStatus] = useState<"checking" | "live" | "unreachable">("checking");
  const [copied, setCopied] = useState(false);
  const command = `curl ${API_URL}/health`;

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 4000);
    fetch(apiUrl("/health"), { signal: controller.signal })
      .then((r) => setStatus(r.ok ? "live" : "unreachable"))
      .catch(() => setStatus("unreachable"));
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, []);

  async function copy() {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className="health" role="status">
      <span className={`health-dot ${status === "live" ? "live" : status === "unreachable" ? "down" : ""}`} aria-hidden="true" />
      <span className={`health-status ${status === "live" ? "live" : status === "unreachable" ? "down" : ""}`}>
        {status === "checking" ? "API: checking…" : status === "live" ? "API: live — 200 OK" : "API: unreachable from this browser"}
      </span>
      <code className="health-cmd" title={command}>
        <span className="prompt">$ </span>
        {command}
      </code>
      <button type="button" className="mini-btn" onClick={copy}>
        {copied ? "Copied ✓" : "Copy"}
      </button>
    </div>
  );
}

function CodeBlock() {
  const [tab, setTab] = useState<"python" | "curl">("python");
  const [copied, setCopied] = useState(false);
  const lines = tab === "python" ? PY_SNIPPET : CURL_SNIPPET;
  async function copy() {
    try {
      await navigator.clipboard.writeText(lines.join("\n"));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      setCopied(false);
    }
  }
  return (
    <div className="code-panel">
      <div className="code-tabs" role="tablist" aria-label="Code language">
        <button
          type="button"
          role="tab"
          aria-selected={tab === "python"}
          className={`code-tab${tab === "python" ? " is-active" : ""}`}
          onClick={() => setTab("python")}
        >
          Python
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "curl"}
          className={`code-tab${tab === "curl" ? " is-active" : ""}`}
          onClick={() => setTab("curl")}
        >
          cURL
        </button>
        <button type="button" className={`copy-btn${copied ? " copied" : ""}`} onClick={copy}>
          {copied ? "Copied ✓" : "Copy"}
        </button>
      </div>
      <pre className="code-body">
        {lines.map((line, i) => (
          <div key={i}>{line === "" ? " " : highlight(line, `l${i}`)}</div>
        ))}
      </pre>
    </div>
  );
}

export default function App() {
  const path = typeof window !== "undefined" ? window.location.pathname : "/";
  if (path === "/billing/success") {
    return <BillingResult kind="success" />;
  }
  if (path === "/billing/cancel") {
    return <BillingResult kind="cancel" />;
  }
  return <Landing />;
}

function BillingResult({ kind }: { kind: "success" | "cancel" }) {
  const ok = kind === "success";
  return (
    <div className="site">
      <main className="section result-page">
        <div className="wrap" style={{ maxWidth: 640 }}>
          <p className="kicker">{ok ? "Payment" : "Checkout"}</p>
          <h2>{ok ? "Payment received." : "Checkout canceled."}</h2>
          <p className="section-lead">
            {ok
              ? "Stripe confirmed the subscription. Your tenant plan upgrades automatically via webhook. Keep your API key safe."
              : "No charge was made. You can return to pricing and try again anytime."}
          </p>
          <div className="cta-row" style={{ marginTop: "1.4rem" }}>
            <a className="btn btn-seal" href="/#pricing">
              Back to pricing
            </a>
            <a className="btn btn-ghost" href="/">
              Home
            </a>
          </div>
        </div>
      </main>
    </div>
  );
}

function Landing() {
  const [activePlan, setActivePlan] = useState<PlanId>("starter");
  const [stripeEnabled, setStripeEnabled] = useState(false);
  const [signupOpen, setSignupOpen] = useState(false);
  const [company, setCompany] = useState("");
  const [slug, setSlug] = useState("");
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SignupResult | null>(null);

  useEffect(() => {
    fetch(apiUrl("/v1/billing/config"))
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.stripe_enabled) setStripeEnabled(true);
      })
      .catch(() => undefined);
  }, []);

  function openSignup(plan: PlanId) {
    setActivePlan(plan);
    setError(null);
    setResult(null);
    setSignupOpen(true);
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const response = await fetch(apiUrl("/v1/billing/signup"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          company_name: company.trim(),
          slug: slug.trim(),
          email: email.trim(),
          plan_code: activePlan,
        }),
      });
      const data = await response.json();
      if (!response.ok) {
        const detail = data?.detail;
        const message =
          typeof detail === "string"
            ? detail
            : detail?.message || "Signup failed. Check details and try again.";
        throw new Error(message);
      }
      setResult(data as SignupResult);
      if (data.checkout_url) {
        window.location.href = data.checkout_url;
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Signup failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="site">
      <header className="nav">
        <div className="wrap nav-inner">
          <a className="brand" href="#top">
            <BrandMark />
            MemoryBridge
          </a>
          <nav className="nav-links" aria-label="Main">
            <a href="#architecture">Architecture</a>
            <a href="#security">Security</a>
            <a href="#pricing">Pricing</a>
            <a href="/docs">API reference</a>
            <button type="button" className="btn btn-seal btn-sm" onClick={() => openSignup("free")}>
              Start free
            </button>
          </nav>
        </div>
      </header>

      <main>
        {/* ---------------- hero: the demo IS the product ---------------- */}
        <section className="hero" id="top">
          <div className="wrap">
            <div className="hero-grid">
              <div className="hero-copy">
                <p className="kicker">Memory infrastructure for AI agents</p>
                <h1>
                  Store it once. <span className="seal-word">Recall it exactly.</span>
                </h1>
                <p className="hero-sub">
                  MemoryBridge is the encrypted memory layer for AI agents. Your agent stores a
                  summary, the vault seals it with <code>AES-256-GCM</code>, and one call brings
                  it back — for the tenant that stored it, and no one else.
                </p>
                <div className="cta-row">
                  <button type="button" className="btn btn-seal" onClick={() => openSignup("free")}>
                    Start building — free
                  </button>
                  <a className="btn btn-ghost" href="#code">
                    See the code
                  </a>
                </div>
                <p className="hero-note">
                  <span className="tick">✓</span> No card required for Free · Self-host or use the cloud
                </p>
                <HealthCheck />
              </div>
              <DemoVault />
            </div>

            <div className="proof">
              <div className="proof-item">
                <strong>
                  256<span className="unit">-bit</span>
                </strong>
                <span>AES-GCM encryption on every record, keys versioned per tenant.</span>
              </div>
              <div className="proof-item">
                <strong>1</strong>
                <span>Postgres. No graph database, no vector database, no cache stack.</span>
              </div>
              <div className="proof-item">
                <strong>120</strong>
                <span>Requests per 60 seconds, per tenant — then a 429, not a bill.</span>
              </div>
              <div className="proof-item">
                <strong>0</strong>
                <span>Secrets stored in the audit log. Actions and outcomes only, never bodies.</span>
              </div>
            </div>
          </div>
        </section>

        {/* ---------------- architecture: the diagram ---------------- */}
        <section className="section tint" id="architecture">
          <div className="wrap">
            <div className="section-head">
              <p className="kicker">Architecture</p>
              <h2>Between your agent and Postgres, five things happen.</h2>
              <p className="section-lead">
                Nothing else sits in the path. No vector database, no graph database, no cache to
                keep in sync — one API, one database, one trail.
              </p>
            </div>
            <div className="arch-figure">
              <div className="arch-rail" aria-hidden="true" />
              <ol className="arch-stations">
                <li className="arch-station">
                  <span className="arch-glyph">
                    <GlyphAgent />
                  </span>
                  <p className="node-no">01</p>
                  <h3>Your agent</h3>
                  <p>
                    <code>POST /v1/memory/store</code>, recall, update, delete. One header,{" "}
                    <code>X-MemoryBridge-Key</code>.
                  </p>
                  <span className="node-tag">one header</span>
                </li>
                <li className="arch-station">
                  <span className="arch-glyph">
                    <GlyphApi />
                  </span>
                  <p className="node-no">02</p>
                  <h3>MemoryBridge API</h3>
                  <p>
                    Versioned REST at <code>/v1</code>. Rate limit 120 requests per 60 seconds
                    per tenant — over it, 429 + <code>Retry-After</code>. Over your plan&apos;s
                    quota, 402 with an upgrade hint.
                  </p>
                  <span className="node-tag">429 for speed, 402 for quota</span>
                </li>
                <li className="arch-station is-seal">
                  <span className="arch-glyph">
                    <GlyphSeal />
                  </span>
                  <p className="node-no">03</p>
                  <h3>AES-256-GCM</h3>
                  <p>
                    The summary is encrypted before it touches Postgres. The AAD —{" "}
                    <code>mb:v1:tenant:user</code> — binds each ciphertext to its tenant and user.
                    Keys are versioned.
                  </p>
                  <div className="enc-mini" aria-label="Encryption step">
                    <span>plaintext</span>
                    <i aria-hidden="true">→</i>
                    <span className="enc-mini-seal">AES-256-GCM</span>
                    <i aria-hidden="true">→</i>
                    <span>base64</span>
                  </div>
                  <span className="node-tag">sealed, then stored</span>
                </li>
                <li className="arch-station">
                  <span className="arch-glyph">
                    <GlyphDb />
                  </span>
                  <p className="node-no">04</p>
                  <h3>PostgreSQL</h3>
                  <p>
                    One table of records: <code>encrypted_content</code>, <code>key_version</code>,{" "}
                    <code>session_token_hash</code>. Only hashes of tokens are stored.
                  </p>
                  <span className="node-tag">1 database</span>
                </li>
                <li className="arch-station">
                  <span className="arch-glyph">
                    <GlyphAudit />
                  </span>
                  <p className="node-no">05</p>
                  <h3>Audit trail</h3>
                  <p>
                    Every store, recall, update and delete writes an event in its own transaction
                    — action, outcome, resource. No bodies, no secrets.
                  </p>
                  <span className="node-tag">append-only</span>
                </li>
              </ol>
            </div>
            <p className="flow-caption">
              <b>What Postgres actually holds:</b> a row is a hash, a stage, a ciphertext and a
              key version. The plaintext summary never reaches the disk — lose a session token
              and the row is unreadable even to us.
            </p>
            <div className="row-strip">
              <header>memory_records — one row · shapes real, values illustrative</header>
              <pre>
                <span className="k">session_token_hash</span>  hmac_sha256: 9f2c…e71a    <span className="s">← only the hash; lose the token, it&apos;s gone</span>
                {"\n"}
                <span className="k">stage</span>               &quot;onboarding&quot;
                {"\n"}
                <span className="k">encrypted_content</span>   base64(nonce ‖ ciphertext ‖ tag): &quot;3Kx9…Qm2=&quot;  <span className="s">← plaintext never reaches the disk</span>
                {"\n"}
                <span className="k">key_version</span>         2
              </pre>
            </div>
          </div>
        </section>

        {/* ---------------- the cost of forgetting ---------------- */}
        <section className="section" id="problem">
          <div className="wrap">
            <div className="section-head">
              <p className="kicker">The problem</p>
              <h2>Forgetting is a bill. Remembering badly is a leak.</h2>
              <p className="section-lead">
                Every session that starts from zero re-pays for its own history — and a shared
                store lets one customer&apos;s facts turn up in another&apos;s answers.
              </p>
            </div>
            <div className="compare">
              <div className="compare-col without">
                <h3>Without MemoryBridge</h3>
                <ul>
                  <li>Every session starts from zero — the agent re-reads the whole conversation.</li>
                  <li>Context gets stuffed into every prompt; you pay for old history on every call.</li>
                  <li>Facts leak across users — one shared store, no boundaries.</li>
                  <li>Stale facts look current — nothing is versioned, nothing is audited.</li>
                </ul>
              </div>
              <div className="compare-col with">
                <h3>
                  With MemoryBridge <span className="mark">—</span>
                </h3>
                <ul>
                  <li>One call recalls the memory — encrypted, per tenant, per user.</li>
                  <li>
                    Store once, recall on demand — the example above is <b>≈ 5 tokens</b> in the
                    prompt, not the whole history.
                  </li>
                  <li>Tenant isolation is structural — users and memories never cross tenants.</li>
                  <li>Every store, recall, update and delete lands in an append-only audit trail.</li>
                </ul>
              </div>
            </div>
            <p className="compare-note">
              <b>About that “≈ 5 tokens”:</b> it is the estimate (characters ÷ 4) for the demo
              summary “Prefers Farsi docs.” — yours will differ. The mechanism won&apos;t: one
              recall, one summary, nothing else in the prompt.
            </p>
          </div>
        </section>

        {/* ---------------- code ---------------- */}
        <section className="section" id="code">
          <div className="wrap">
            <div className="section-head">
              <p className="kicker">Quickstart</p>
              <h2>Eleven lines, then it works.</h2>
              <p className="section-lead">
                The Python client is a thin wrapper over the versioned REST API. Same calls from
                any language that can do HTTP.
              </p>
            </div>
            <div className="code-grid">
              <div>
                <CodeBlock />
                <ul className="code-points">
                  <li>Service keys are durable, revocable and rotatable — one header, one tenant.</li>
                  <li>
                    Only hashes of user and session tokens are stored. Lose a session token and
                    it cannot be recovered from the database.
                  </li>
                  <li>
                    <code>update</code>, <code>delete</code> and <code>list_sessions</code> round
                    out the same client.
                  </li>
                </ul>
              </div>
              <div className="response-panel">
                <header>
                  <span>POST /v1/memory/recall — response</span>
                  <span className="status-pill ok">200 OK</span>
                </header>
                <pre>
                  {"{\n"}
                  {"  "}
                  <span className="json-key">"session_token"</span>
                  {": "}
                  <span className="json-str">"ses_…"</span>
                  {",\n  "}
                  <span className="json-key">"stage"</span>
                  {": "}
                  <span className="json-str">"onboarding"</span>
                  {",\n  "}
                  <span className="json-key">"summary"</span>
                  {": "}
                  <span className="json-str">"Prefers Farsi docs."</span>
                  {"\n}"}
                </pre>
                <p className="response-note">
                  The response is the proof: the memory you stored comes back, decrypted, for the
                  tenant that stored it — and nothing else does.
                </p>
              </div>
            </div>
          </div>
        </section>

        {/* ---------------- security: inspect the trail ---------------- */}
        <section className="section dark-band" id="security">
          <div className="wrap">
            <div className="section-head">
              <p className="kicker">Security</p>
              <h2>Don&apos;t take our word for it. Read the trail.</h2>
              <p className="section-lead">
                The audit log is the security story: every action, its outcome, the resource it
                touched — and nothing it shouldn&apos;t contain.
              </p>
            </div>
            {/* The encryption flow, drawn step by step. Numbers are from
                app/security.py: nonce = os.urandom(12), GCM tag = 16 bytes,
                packed = base64(nonce ‖ ciphertext ‖ tag). "Prefers Farsi
                docs." is 19 characters, so its packed value is
                12 + 19 + 16 = 47 bytes → 64 base64 characters. */}
            <div className="enc-flow">
              <div className="enc-step">
                <span className="enc-no">1</span>
                <h4>Plaintext, in memory only</h4>
                <p className="enc-plain">&quot;Prefers Farsi docs.&quot; · 19 characters</p>
                <p>
                  The summary arrives over HTTPS and is never written down in the clear.
                </p>
              </div>
              <span className="enc-arrow" aria-hidden="true">
                →
              </span>
              <div className="enc-step is-core">
                <span className="enc-no">2</span>
                <h4>AES-256-GCM seals it</h4>
                <ul>
                  <li>
                    <b>Key</b> — versioned per tenant, active version <b>v2</b>
                  </li>
                  <li>
                    <b>Nonce</b> — 12 fresh random bytes, every record
                  </li>
                  <li>
                    <b>AAD</b> — <code>mb:v1:tenant:user</code>, binding the ciphertext to its
                    owner
                  </li>
                </ul>
              </div>
              <span className="enc-arrow" aria-hidden="true">
                →
              </span>
              <div className="enc-step">
                <span className="enc-no">3</span>
                <h4>Packed for Postgres</h4>
                <PackedBar plainBytes={19} />
              </div>
            </div>
            <p className="enc-fail">
              <b>Same packed bytes, different AAD:</b>{" "}
              <code>mb:v1:other:user</code> → the GCM tag check fails —{" "}
              <span className="fail-mark">decrypt fails, nothing is returned.</span> On the API a
              wrong tenant never gets that far: the lookup itself answers 404.
            </p>
            <div className="security-grid">
              <div>
                <div className="audit-board">
                  <header>
                    <span>audit_events — example lines, shapes match the real rows</span>
                    <span>append-only</span>
                  </header>
                  <div className="audit-lines">
                    <div className="audit-line">
                      <span className="ts">14:02:11Z</span> · <b>memory.store</b> ·{" "}
                      <span className="ok">success</span> · tenant=acme ·{" "}
                      actor=service_key:mb_live_…4f2a · resource=memory/9c41…
                    </div>
                    <div className="audit-line">
                      <span className="ts">14:02:14Z</span> · <b>memory.recall</b> ·{" "}
                      <span className="ok">success</span> · tenant=acme ·{" "}
                      actor=service_key:mb_live_…4f2a · resource=memory/9c41…
                    </div>
                    <div className="audit-line">
                      <span className="ts">14:03:02Z</span> · <b>memory.recall</b> ·{" "}
                      <span className="no">404 — tenant=other</span> · no audit line: a miss returns
                      nothing, so nothing is recorded as a recall
                    </div>
                    <div className="audit-line">
                      <span className="ts">14:04:40Z</span> · <b>memory.delete</b> ·{" "}
                      <span className="ok">success</span> · tenant=acme ·{" "}
                      actor=service_key:mb_live_…4f2a · resource=memory/9c41…
                    </div>
                  </div>
                </div>
                <div className="audit-fig">
                  <span className="audit-fig-label">One audit_events row holds</span>
                  <div className="field-chips">
                    <span>tenant_id</span>
                    <span>actor_type</span>
                    <span>actor_id</span>
                    <span>action</span>
                    <span>outcome</span>
                    <span>resource_type</span>
                    <span>resource_id</span>
                    <span>request_id</span>
                    <span>created_at</span>
                  </div>
                  <p>
                    Never in a row: <s>a summary</s> · <s>a token</s> · <s>a key</s>. Audit
                    writes use their own session, so a rollback of the business call cannot
                    erase the record of it.
                  </p>
                </div>
              </div>
              <div className="security-points">
                <div>
                  <h3>
                    <span>01 /</span> AES-256-GCM, tenant + user AAD
                  </h3>
                  <p>
                    Plaintext summaries never reach the database. Encryption keys are versioned,
                    and each record&apos;s authenticated data binds it to its tenant and user — a
                    record decrypted with any other tenant or user in the AAD fails the GCM tag
                    check.
                  </p>
                </div>
                <div>
                  <h3>
                    <span>02 /</span> Peppered HMAC for every credential
                  </h3>
                  <p>
                    User and session tokens, and every newly issued service key, are stored as
                    peppered HMAC-SHA256 hashes (v2). Legacy v1 service keys — plain SHA-256 —
                    still verify, so existing keys keep working.
                  </p>
                </div>
                <div>
                  <h3>
                    <span>03 /</span> Rate limits and size limits
                  </h3>
                  <p>
                    120 requests per 60 seconds per tenant, with 429 +{" "}
                    <code>Retry-After</code>. Over your plan&apos;s monthly quota the answer is
                    402, not a surprise bill. Request bodies are capped at 256 KiB by default;
                    security headers are set on every response.
                  </p>
                </div>
              </div>
            </div>
            {/* Credentials, drawn as hashes — from app/security.py and
                app/config.py. New service keys are v2 (peppered HMAC);
                legacy v1 keys are plain SHA-256 and still verify, so
                existing keys keep working. */}
            <div className="cred-flow" aria-label="How credentials are stored">
              <div className="cred-row">
                <span className="cred-who">user + session tokens</span>
                <i aria-hidden="true">→</i>
                <code>HMAC-SHA256(pepper, token)</code>
                <i aria-hidden="true">→</i>
                <span>64 hex chars, stored</span>
              </div>
              <div className="cred-row">
                <span className="cred-who">service keys · v2, new</span>
                <i aria-hidden="true">→</i>
                <code>HMAC-SHA256(pepper, key)</code>
                <i aria-hidden="true">→</i>
                <span>64 hex chars, stored</span>
              </div>
              <div className="cred-row is-legacy">
                <span className="cred-who">service keys · v1, legacy</span>
                <i aria-hidden="true">→</i>
                <code>SHA-256(key)</code>
                <i aria-hidden="true">→</i>
                <span className="cred-tag">still verifies — existing keys keep working</span>
              </div>
              <p className="cred-note">
                Rotating TOKEN_HASH_PEPPER invalidates v2 hashes and token hashes — those keys
                must be re-issued. Nothing is ever stored in a recoverable form.
              </p>
            </div>
            <p className="honest-note">
              <strong>Honest security:</strong> MemoryBridge does not claim SOC 2 or HIPAA
              certification, zero-knowledge encryption, or enterprise SSO — those need a formal
              audit and follow-on design. &ldquo;Append-only&rdquo; is a code convention, not a
              database constraint: the API has no path that deletes or rewrites an audit row.
              What it does claim is in the figures above, and the audit log is yours to inspect.
            </p>
          </div>
        </section>

        {/* ---------------- deployment ---------------- */}
        <section className="section tint" id="deploy">
          <div className="wrap">
            <div className="section-head">
              <p className="kicker">Deployment</p>
              <h2>Self-host it, or use the cloud. Same API.</h2>
              <p className="section-lead">
                Your data stays yours either way. Full database backups travel with you — the same
                API, the same encryption, wherever it runs.
              </p>
            </div>
            <div className="deploy-grid">
              <div className="deploy-card">
                <h3>Self-hosted</h3>
                <p>
                  Docker + PostgreSQL on your own infrastructure. Your keys, your database, your
                  network. Own production use is free under the licence.
                </p>
                <ul>
                  <li>One-command local bring-up</li>
                  <li>Your Postgres, your backups</li>
                  <li>No data leaves your network</li>
                </ul>
                <div className="term-snippet">
                  <span className="prompt">$ </span>./scripts/dev_up.sh
                </div>
              </div>
              <div className="deploy-card">
                <h3>Hosted cloud</h3>
                <p>
                  The managed API on Railway with Stripe billing. Create a tenant, copy the key
                  once, and start metering — paid upgrades go through Checkout automatically.
                </p>
                <ul>
                  <li>No infrastructure to run</li>
                  <li>Stripe checkout built in</li>
                  <li>Same versioned API as self-hosted</li>
                </ul>
                <div className="term-snippet">
                  <span className="prompt">$ </span>curl {API_URL}/health
                </div>
              </div>
            </div>
          </div>
        </section>

        <hr className="accent-rule" aria-hidden="true" />

        {/* ---------------- pricing ---------------- */}
        <section className="section" id="pricing">
          <div className="wrap">
            <div className="section-head">
              <p className="kicker">Pricing</p>
              <h2>Three plans. The encryption is the same on all of them.</h2>
              <p className="section-lead">
                {stripeEnabled
                  ? "Card checkout is live. Create a tenant and pay with Stripe."
                  : "Self-serve Free works now. Paid card checkout activates after Stripe keys are set on the server."}
              </p>
            </div>
            <div className="plan-grid" role="listbox" aria-label="Pricing plans">
              {PLANS.map((plan) => {
                const selected = plan.id === activePlan;
                return (
                  <div
                    key={plan.id}
                    role="option"
                    aria-selected={selected}
                    className={`plan${selected ? " is-active" : ""}${plan.id === "starter" ? " plan-featured" : ""}`}
                    onClick={() => setActivePlan(plan.id)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") setActivePlan(plan.id);
                    }}
                    tabIndex={0}
                  >
                    {plan.id === "starter" && <span className="plan-tag">Most popular</span>}
                    <p className="plan-name">{plan.name}</p>
                    <p className="plan-price">
                      {plan.price}
                      <span> / mo</span>
                    </p>
                    <p className="plan-blurb">{plan.blurb}</p>
                    <ul>
                      {plan.features.map((feature) => (
                        <li key={feature}>{feature}</li>
                      ))}
                    </ul>
                    <button
                      type="button"
                      className="btn btn-dark plan-cta"
                      onClick={(event) => {
                        event.stopPropagation();
                        openSignup(plan.id);
                      }}
                    >
                      {plan.cta}
                    </button>
                  </div>
                );
              })}
            </div>

            <div className="compare-table-wrap">
              <table className="compare-table">
                <thead>
                  <tr>
                    <th>What&apos;s included</th>
                    <th>Free</th>
                    <th>Starter</th>
                    <th>Growth</th>
                  </tr>
                </thead>
                <tbody>
                  <tr className="group-row">
                    <td colSpan={4}>Memory &amp; usage</td>
                  </tr>
                  <tr>
                    <td>Monthly operations</td>
                    <td>1,000</td>
                    <td>50,000</td>
                    <td>500,000</td>
                  </tr>
                  <tr>
                    <td>Max memories</td>
                    <td>100</td>
                    <td>10,000</td>
                    <td>100,000</td>
                  </tr>
                  <tr>
                    <td>Tenants</td>
                    <td>1</td>
                    <td>1 per signup</td>
                    <td>1 per signup</td>
                  </tr>
                  <tr className="group-row">
                    <td colSpan={4}>Security — on every plan</td>
                  </tr>
                  <tr>
                    <td>AES-256-GCM encryption</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr>
                    <td>Tenant isolation</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr>
                    <td>Append-only audit</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr>
                    <td>Revocable + rotatable API keys</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr className="group-row">
                    <td colSpan={4}>API &amp; operations</td>
                  </tr>
                  <tr>
                    <td>Versioned REST API + Python client</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr>
                    <td>Usage metering + HTTP 402 limits</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr>
                    <td>Prometheus metrics + rate limits</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr>
                    <td>Self-hosting (Docker + Postgres)</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                  <tr>
                    <td>Stripe checkout</td>
                    <td>—</td>
                    <td className="yes">✓</td>
                    <td className="yes">✓</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <div className="faq" id="faq">
              <h3 className="faq-title">Asked, answered — in the open.</h3>
              <details className="faq-item">
                <summary>What happens when I hit my quota?</summary>
                <p>
                  The API returns HTTP 402 with an upgrade hint. No silent failures, no surprise
                  bills — upgrade the tenant plan and calls resume.
                </p>
              </details>
              <details className="faq-item">
                <summary>How is my users&apos; memory encrypted?</summary>
                <p>
                  AES-256-GCM, with keys versioned per tenant and additional authenticated data
                  bound to the tenant and user. Only hashes of user and session tokens are stored —
                  lose a session token and it cannot be recovered from the database.
                </p>
              </details>
              <details className="faq-item">
                <summary>Can I self-host MemoryBridge?</summary>
                <p>
                  Yes — Docker + PostgreSQL, same API, same encryption. Run it on your laptop free,
                  or use the hosted cloud and pay with Stripe.
                </p>
              </details>
              <details className="faq-item">
                <summary>Do you train models on my data?</summary>
                <p>
                  No. MemoryBridge stores encrypted records and serves them back to your agents. It
                  does not train models on your data.
                </p>
              </details>
              <details className="faq-item">
                <summary>What does the Free plan include?</summary>
                <p>
                  1,000 API operations a month, 100 encrypted memories, one tenant — no card
                  required.
                </p>
              </details>
            </div>
          </div>
        </section>

        {/* ---------------- final CTA ---------------- */}
        <section className="close-band">
          <div className="wrap">
            <p className="kicker">Next step</p>
            <h2>Give your agents a memory.</h2>
            <p className="section-lead">
              Create a tenant, copy your API key once, and start metering. When Stripe is
              configured, paid upgrades go through Checkout automatically.
            </p>
            <div className="cta-row">
              <button type="button" className="btn btn-seal" onClick={() => openSignup("growth")}>
                Create tenant
              </button>
              <a className="btn btn-ghost" href={REPO_URL}>
                View repository
              </a>
            </div>
          </div>
        </section>
      </main>

      <footer className="footer">
        <div className="wrap">
          <div className="footer-grid">
            <div className="footer-brand">
              <a className="brand" href="#top">
                <BrandMark />
                MemoryBridge
              </a>
              <p>Encrypted memory persistence for AI companies — tenant-isolated, auditable, metered.</p>
            </div>
            <div className="footer-col">
              <h4>Product</h4>
              <ul>
                <li>
                  <a href="#architecture">Architecture</a>
                </li>
                <li>
                  <a href="#security">Security</a>
                </li>
                <li>
                  <a href="#pricing">Pricing</a>
                </li>
                <li>
                  <a href="#deploy">Deployment</a>
                </li>
              </ul>
            </div>
            <div className="footer-col">
              <h4>Developers</h4>
              <ul>
                <li>
                  <a href="/docs">API reference</a>
                </li>
                <li>
                  <a href={`${REPO_URL}/blob/main/memorybridge_client.py`}>Python client</a>
                </li>
                <li>
                  <a href="/health">API status</a>
                </li>
                <li>
                  <a href={REPO_URL}>GitHub repository</a>
                </li>
              </ul>
            </div>
            <div className="footer-col">
              <h4>Legal</h4>
              <ul>
                <li>
                  <a href={`${REPO_URL}/blob/main/LICENSE`}>Licence — BSL 1.1</a>
                </li>
                <li>
                  <a href={`${REPO_URL}/blob/main/SECURITY.md`}>Security policy</a>
                </li>
                <li>
                  <a href={`${REPO_URL}/blob/main/README.md`}>Documentation</a>
                </li>
              </ul>
            </div>
          </div>
          <div className="footer-bottom">
            <span>© {new Date().getFullYear()} MemoryBridge</span>
            <span>
              BSL 1.1 — own production use free; hosted service for third parties needs a separate
              agreement.
            </span>
          </div>
          <p className="footer-credits">
            Type: IBM Plex Sans and IBM Plex Mono, SIL Open Font License 1.1.
          </p>
        </div>
      </footer>

      {signupOpen && (
        <div className="modal-backdrop" role="presentation" onClick={() => !busy && setSignupOpen(false)}>
          <div
            className="modal"
            role="dialog"
            aria-modal="true"
            aria-label="Create tenant"
            onClick={(event) => event.stopPropagation()}
          >
            <h3>Create your MemoryBridge tenant</h3>
            <p>
              Plan: <strong>{activePlan}</strong>
              {!stripeEnabled && activePlan !== "free" ? " (card checkout needs Stripe keys on server)" : ""}
            </p>
            {result ? (
              <div className="signup-result">
                <p>{result.message}</p>
                <label>
                  API key (copy now)
                  <input readOnly value={result.api_key} />
                </label>
                <p className="key-note">Copy it now — it is shown once and never stored in plain text.</p>
                <button type="button" className="btn btn-seal" onClick={() => setSignupOpen(false)}>
                  Done
                </button>
              </div>
            ) : (
              <form onSubmit={onSubmit} className="signup-form">
                <label>
                  Company name
                  <input
                    required
                    value={company}
                    onChange={(e) => {
                      setCompany(e.target.value);
                      if (!slug || slug === slugify(company)) setSlug(slugify(e.target.value));
                    }}
                  />
                </label>
                <label>
                  Slug
                  <input required pattern="^[a-z0-9]+(?:-[a-z0-9]+)*$" value={slug} onChange={(e) => setSlug(e.target.value)} />
                </label>
                <label>
                  Work email
                  <input required type="email" value={email} onChange={(e) => setEmail(e.target.value)} />
                </label>
                {error && <p className="form-error">{error}</p>}
                <div className="cta-row">
                  <button className="btn btn-seal" type="submit" disabled={busy}>
                    {busy ? "Working…" : activePlan === "free" ? "Create free tenant" : "Continue"}
                  </button>
                  <button className="btn btn-ghost" type="button" disabled={busy} onClick={() => setSignupOpen(false)}>
                    Cancel
                  </button>
                </div>
              </form>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
