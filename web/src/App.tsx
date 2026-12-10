import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { apiUrl } from "./api";
import { VerifyPageContent } from "./VerifyPage";

/* Three.js hero is code-split: the main bundle stays lean and the WebGL
   scene loads as its own chunk. */
const HeroScene = lazy(() => import("./HeroScene"));

/**
 * MemoryBridge marketing site — ROUND 9.
 *
 * Rebuilt from the owner's own mockups (redesign8-samples/): dark obsidian
 * glass, Three.js hero (agent nodes → glass bridge → MemoryBank vault),
 * architecture pipeline, docs/security, quick start, connect & release.
 * Round 9: hero scene rebuilt to match the owner's boxed sample (bigger
 * vault, thick arched bridge, 5 nodes, starfield); full footer with legal
 * pages (Terms / Privacy / Security disclosure, draft-pending-review),
 * System Status from the real /health endpoint, API-key sign-in explainer,
 * and the 6-part Agent Management Dashboard (metrics strip, node map,
 * memory inspector, encryption status, management sidebar).
 *
 * Honesty rules enforced here (see AGENTS.md + round-8 brief):
 * - Plans are Free / Starter / Growth — $0 / $49 / $199 (mockups said
 *   Pro / Enterprise; those names do not exist in the code).
 * - No SOC 2 / GDPR badges or certification claims — none exist.
 * - No invented stats: dashboard numbers (438 agents, 293 ms, 3.25k rows,
 *   10 sessions) are labelled PROMINENTLY "Sample data — illustrative
 *   only" on the metrics strip and on the inspector table.
 * - No semantic/vector search: recall is exact, by session token.
 *   Feature 3 is "Exact Recall & Provenance".
 * - No `pip install memorybridge`: the Python client is
 *   memorybridge_client.py in the repo.
 * - "Append-only" is a code convention, not a DB-enforced rule.
 * - Mockup text is layout/style only, never a text source (its AI-render
 *   gibberish — "$96mo", "AES-258", "Retriving", "Commpleted" — is never
 *   copied). All copy comes from the real code/docs.
 * - No uptime percentage is published anywhere: v0.4 runs no
 *   status-history service, and none is invented.
 */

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
  /* B6 key recovery (O-4 (a)): the key's id and 8 one-time recovery codes,
     shown once at signup. Both are optional so an older API that does not
     send them yet still renders the result fine. */
  key_id?: string;
  recovery_codes?: string[];
  checkout_url?: string | null;
  message: string;
};

const API_URL = "https://memorybridge-api-production.up.railway.app";
const REPO_URL = "https://github.com/mmhaidari2-hash/memorybridge";
const CLIENT_URL = `${REPO_URL}/blob/main/memorybridge_client.py`;

/* Card-checkout copy follows the live billing config, exactly like the
   pricing headline already did: the plan cards and the comparison
   table used to say "(coming soon)" / "Soon" unconditionally, which
   went stale the day Stripe checkout went live. PLANS carries the
   not-yet-live wording; Landing swaps in the live wording when
   /v1/billing/config reports stripe_enabled. */
const CHECKOUT_FEATURE_SOON = "Card checkout via Stripe (coming soon)";
const CHECKOUT_FEATURE_LIVE = "Card checkout via Stripe";

const PLANS: Plan[] = [
  {
    id: "free",
    name: "Free",
    price: "$0",
    blurb: "Try it on your own project.",
    features: ["1,000 ops / month", "100 encrypted memories", "Single tenant", "AES-256-GCM on every plan", "Append-only audit (code convention)"],
    cta: "Start free",
  },
  {
    id: "starter",
    name: "Starter",
    price: "$49",
    blurb: "For products with real users.",
    features: ["50,000 ops / month", "10,000 memories", "Revocable + rotatable API keys", CHECKOUT_FEATURE_SOON, "Everything in Free"],
    cta: "Choose Starter",
  },
  {
    id: "growth",
    name: "Growth",
    price: "$199",
    blurb: "For teams shipping AI to many customers.",
    features: ["500,000 ops / month", "100,000 memories", "Everything in Starter", CHECKOUT_FEATURE_SOON, "Highest quotas in the range"],
    cta: "Choose Growth",
  },
];

/* Quickstart snippets — REAL shapes from the code (routers/memory.py,
   routers/auth.py, app/schemas.py, memorybridge_client.py).
   The Python client lives in the repo; there is no published
   `memorybridge` package, so no `pip install` appears anywhere. */
const PY_SNIPPET = [
  "from memorybridge_client import MemoryBridgeClient",
  "",
  "mb = MemoryBridgeClient(",
  '    "https://memorybridge-api-production.up.railway.app",',
  '    service_api_key="mbs_…",',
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

const TS_SNIPPET = [
  'const MB_URL = "https://memorybridge-api-production.up.railway.app";',
  'const MB_KEY = "mbs_…";',
  "",
  "// 1. Create a user (returns a user_token)",
  "const userRes = await fetch(`${MB_URL}/v1/auth/token`, {",
  '  method: "POST",',
  "  headers: {",
  '    "Content-Type": "application/json",',
  '    "X-MemoryBridge-Key": MB_KEY,',
  "  },",
  '  body: JSON.stringify({ full_name: "Mahdi" }),',
  "});",
  "const user = await userRes.json();",
  "const token = user.user_token;",
  "",
  "// 2. Store a memory",
  "const res = await fetch(`${MB_URL}/v1/memory/store`, {",
  '  method: "POST",',
  "  headers: {",
  '    "Content-Type": "application/json",',
  '    "X-MemoryBridge-Key": MB_KEY,',
  "  },",
  "  body: JSON.stringify({",
  '    user_token: token,',
  '    summary: "Prefers Farsi docs.",',
  '    stage: "onboarding",',
  "  }),",
  "});",
  "",
  "const memory = await res.json();",
  '// { session_token: "sess_…", stage: "onboarding",',
  '//   summary: "Prefers Farsi docs." }',
  "",
  "// 3. Recall it",
  "const recallRes = await fetch(`${MB_URL}/v1/memory/recall`, {",
  '  method: "POST",',
  "  headers: {",
  '    "Content-Type": "application/json",',
  '    "X-MemoryBridge-Key": MB_KEY,',
  "  },",
  "  body: JSON.stringify({",
  "    user_token: token,",
  "    session_token: memory.session_token,",
  "  }),",
  "});",
  "const recalled = await recallRes.json();",
  "console.log(recalled.summary);",
];

const CURL_SNIPPET = [
  'MB_URL="https://memorybridge-api-production.up.railway.app"',
  'MB_KEY="mbs_…"',
  "",
  "# 1. Create a user (returns a user_token)",
  "curl -X POST $MB_URL/v1/auth/token \\",
  '  -H "X-MemoryBridge-Key: $MB_KEY" \\',
  '  -H "Content-Type: application/json" \\',
  '  -d \'{"full_name": "Mahdi"}\'',
  "",
  "# 2. Store a memory",
  "curl -X POST $MB_URL/v1/memory/store \\",
  '  -H "X-MemoryBridge-Key: $MB_KEY" \\',
  '  -H "Content-Type: application/json" \\',
  '  -d \'{"user_token": "mb_…", "summary": "Prefers Farsi docs.",',
  '       "stage": "onboarding"}\'',
  "",
  "# 3. Recall it",
  "curl -X POST $MB_URL/v1/memory/recall \\",
  '  -H "X-MemoryBridge-Key: $MB_KEY" \\',
  '  -H "Content-Type: application/json" \\',
  '  -d \'{"user_token": "mb_…", "session_token": "sess_…"}\'',
];

/* Payload inspector — real request/response shapes. Values illustrative,
   field names and status codes are the API's. */
type PayloadOp = {
  id: string;
  label: string;
  method: string;
  endpoint: string;
  request: string;
  response: string;
  status: string;
  note: string;
};

const PAYLOADS: PayloadOp[] = [
  {
    id: "store",
    label: "Store",
    method: "POST",
    endpoint: "/v1/memory/store",
    request: `{\n  "user_token": "mb_…",\n  "summary": "Prefers Farsi docs.",\n  "stage": "onboarding"\n}`,
    response: `{\n  "session_token": "sess_9f2c4a1be71a",\n  "stage": "onboarding",\n  "summary": "Prefers Farsi docs."\n}`,
    status: "201",
    note: "session_token is optional — omit it and the server generates sess_<random>. The token is the only way back to this memory.",
  },
  {
    id: "recall",
    label: "Recall",
    method: "POST",
    endpoint: "/v1/memory/recall",
    request: `{\n  "user_token": "mb_…",\n  "session_token": "sess_9f2c4a1be71a"\n}`,
    response: `{\n  "session_token": "sess_9f2c4a1be71a",\n  "stage": "onboarding",\n  "summary": "Prefers Farsi docs."\n}`,
    status: "200",
    note: "Exact recall by session token — the same summary back, decrypted. Unknown session → 404 {\"detail\": \"Memory session not found\"}.",
  },
  {
    id: "list",
    label: "List",
    method: "POST",
    endpoint: "/v1/memory/list",
    request: `{\n  "user_token": "mb_…",\n  "offset": 0,\n  "limit": 50\n}`,
    response: `{\n  "sessions": [\n    {\n      "memory_id": "mem_…",\n      "stage": "onboarding",\n      "created_at": "2026-11-30T10:02:11Z",\n      "updated_at": "2026-11-30T10:02:11Z"\n    }\n  ],\n  "total_count": 1\n}`,
    status: "200",
    note: "Metadata only — list never returns summaries. That is the provenance: stage plus created/updated timestamps per session.",
  },
];

/* Audit trail rows — SAMPLE data (labelled on the page). Action names and
   outcomes are the real ones from app/audit.py. */
const AUDIT_ROWS = [
  { ts: "2026-11-30 14:02:11 UTC", action: "memory.store", outcome: "success", key: "AES-256-GCM · key v2" },
  { ts: "2026-11-30 14:02:14 UTC", action: "memory.recall", outcome: "success", key: "AES-256-GCM · key v2" },
  { ts: "2026-11-30 14:03:02 UTC", action: "memory.update", outcome: "conflict", key: "AES-256-GCM · key v2" },
  { ts: "2026-11-30 14:04:47 UTC", action: "memory.list", outcome: "success", key: "— metadata only" },
  { ts: "2026-11-30 14:05:19 UTC", action: "memory.recall", outcome: "decrypt_error", key: "AES-256-GCM · key v2" },
  { ts: "2026-11-30 14:06:33 UTC", action: "memory.delete", outcome: "success", key: "AES-256-GCM · key v2" },
];

const TOKEN_RE =
  /("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|#[^\n]*|\b(?:from|import|as|def|return|print|const|await|async)\b|\b\d[\d_]*\b)/g;

function highlight(line: string, prefix: string): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let i = 0;
  for (const m of line.matchAll(TOKEN_RE)) {
    const idx = m.index ?? 0;
    if (idx > last) out.push(line.slice(last, idx));
    const tok = m[0];
    const cls = tok.startsWith('"') || tok.startsWith("'") ? "tok-str" : tok.startsWith("#") ? "tok-com" : /^\d/.test(tok) ? "tok-num" : "tok-kw";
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
  return value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 100);
}

function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <defs>
        <linearGradient id="bm-top" x1="8" y1="8" x2="56" y2="30" gradientUnits="userSpaceOnUse">
          <stop stopColor="#7DD3FC" />
          <stop offset="1" stopColor="#38BDF8" />
        </linearGradient>
        <linearGradient id="bm-left" x1="8" y1="30" x2="32" y2="56" gradientUnits="userSpaceOnUse">
          <stop stopColor="#6366F1" />
          <stop offset="1" stopColor="#312E81" />
        </linearGradient>
        <linearGradient id="bm-right" x1="56" y1="30" x2="32" y2="56" gradientUnits="userSpaceOnUse">
          <stop stopColor="#A5B4FC" />
          <stop offset="1" stopColor="#4F46E5" />
        </linearGradient>
      </defs>
      <path d="M32 10 54 21 32 32 10 21Z" fill="url(#bm-top)" />
      <path d="M10 21 32 32 32 54 10 43Z" fill="url(#bm-left)" />
      <path d="M54 21 32 32 32 54 54 43Z" fill="url(#bm-right)" />
      <rect x="27.5" y="36" width="9" height="8" rx="1.5" fill="#E0F2FE" />
      <path d="M29.5 36v-2.5a2.5 2.5 0 0 1 5 0V36" stroke="#E0F2FE" strokeWidth="1.8" fill="none" />
    </svg>
  );
}

/* 3D metallic/glass SVG icons for the feature grid (mockup style). */
function IconLock() {
  return (
    <svg viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <defs>
        <linearGradient id="ic-lock" x1="12" y1="8" x2="52" y2="56" gradientUnits="userSpaceOnUse">
          <stop stopColor="#7DD3FC" />
          <stop offset="1" stopColor="#6366F1" />
        </linearGradient>
      </defs>
      <rect x="14" y="28" width="36" height="28" rx="8" fill="url(#ic-lock)" opacity="0.9" />
      <rect x="14" y="28" width="36" height="28" rx="8" stroke="#E0F2FE" strokeOpacity="0.7" strokeWidth="1.5" />
      <path d="M22 28v-8a10 10 0 0 1 20 0v8" stroke="#BAE6FD" strokeWidth="4" strokeLinecap="round" />
      <circle cx="32" cy="40" r="3.5" fill="#060913" />
      <path d="M32 42.5V47" stroke="#060913" strokeWidth="3" strokeLinecap="round" />
    </svg>
  );
}
function IconCube() {
  return (
    <svg viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <path d="M32 8 56 20 32 32 8 20Z" fill="#7DD3FC" opacity="0.95" />
      <path d="M8 20 32 32 32 56 8 44Z" fill="#6366F1" />
      <path d="M56 20 32 32 32 56 56 44Z" fill="#A5B4FC" />
      <path d="M32 32 32 56" stroke="#E0F2FE" strokeOpacity="0.5" strokeWidth="1" />
    </svg>
  );
}
function IconRecall() {
  return (
    <svg viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <circle cx="28" cy="28" r="16" fill="#38BDF8" fillOpacity="0.25" stroke="#7DD3FC" strokeWidth="3" />
      <circle cx="28" cy="28" r="9" fill="#E0F2FE" fillOpacity="0.25" />
      <path d="M40 40 54 54" stroke="#A5B4FC" strokeWidth="5" strokeLinecap="round" />
      <path d="M22 28h12M28 22v12" stroke="#E0F2FE" strokeWidth="2.5" strokeLinecap="round" />
    </svg>
  );
}
function IconAudit() {
  return (
    <svg viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <rect x="14" y="8" width="32" height="48" rx="6" fill="#6366F1" fillOpacity="0.35" stroke="#A5B4FC" strokeWidth="2" />
      <path d="M22 20h16M22 28h16M22 36h10" stroke="#E0F2FE" strokeWidth="2.5" strokeLinecap="round" />
      <circle cx="44" cy="44" r="10" fill="#38BDF8" />
      <path d="M40 44l2.5 2.5L48 41" stroke="#060913" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

/* Bottom sheet (round 7): drag handle dismiss, backdrop tap, Escape. */
function Sheet({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  const sheetRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ startY: number; dy: number; dragging: boolean }>({ startY: 0, dy: 0, dragging: false });

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  function onPointerDown(e: React.PointerEvent) {
    dragRef.current = { startY: e.clientY, dy: 0, dragging: true };
    (e.target as HTMLElement).setPointerCapture?.(e.pointerId);
  }
  function onPointerMove(e: React.PointerEvent) {
    if (!dragRef.current.dragging || !sheetRef.current) return;
    const dy = Math.max(0, e.clientY - dragRef.current.startY);
    dragRef.current.dy = dy;
    sheetRef.current.style.transform = `translateY(${dy}px)`;
  }
  function onPointerUp() {
    if (!dragRef.current.dragging) return;
    dragRef.current.dragging = false;
    if (!sheetRef.current) return;
    if (dragRef.current.dy > 120) {
      onClose();
      return;
    }
    sheetRef.current.style.transform = "";
  }

  return (
    <div className="sheet-backdrop" role="presentation" onClick={onClose}>
      <div className="sheet" ref={sheetRef} role="dialog" aria-modal="true" aria-label={title} onClick={(e) => e.stopPropagation()}>
        <div className="sheet-handle" onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp} aria-hidden="true">
          <span />
        </div>
        <div className="sheet-head">
          <h3>{title}</h3>
          <button type="button" className="sheet-x" onClick={onClose} aria-label="Close">
            ×
          </button>
        </div>
        <div className="sheet-body">{children}</div>
      </div>
    </div>
  );
}

/* Packed value, drawn to scale — from app/security.py: nonce is 12 fresh
   random bytes, AES-GCM appends a 16-byte tag, stored value is
   base64(nonce ‖ ciphertext ‖ tag). */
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
        <span><i className="sw-nonce" /> nonce · 12 B</span>
        <span><i className="sw-cipher" /> ciphertext · {plainBytes} B</span>
        <span><i className="sw-tag" /> GCM tag · 16 B</span>
      </div>
      <p className="packed-note">
        <b>{total} bytes → {b64} base64 characters.</b> base64(nonce ‖ ciphertext ‖ tag) — that
        string, a stage and a key version are the whole row.
      </p>
    </div>
  );
}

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

/* ---------------- B6 key recovery (O-4 (a)) ---------------- */
/* The server stores only a hash of the API key, so a lost key can never
   come back — recovery is a secure RE-ISSUE: the old key is revoked, a
   new key is issued, and memories are untouched. A newly issued key is
   always shown the same way (signup result and recovery completion):
   the key itself, its Key ID, and 8 one-time recovery codes — all shown
   once, each with a Copy button. Nothing here is persisted to storage:
   the values live in React state only, like the signup key before it. */
function IssuedKeyDisplay({
  apiKey,
  keyId,
  recoveryCodes,
}: {
  apiKey: string;
  keyId?: string | null;
  recoveryCodes?: string[] | null;
}) {
  const [copiedKey, setCopiedKey] = useState(false);
  const [copiedKeyId, setCopiedKeyId] = useState(false);
  const [copiedCode, setCopiedCode] = useState<number | null>(null);
  const [copiedAll, setCopiedAll] = useState(false);

  async function copyText(text: string, done: () => void, reset: () => void) {
    try {
      await navigator.clipboard.writeText(text);
      done();
      window.setTimeout(reset, 1600);
    } catch {
      /* Clipboard unavailable — the value is still selectable in its field. */
    }
  }

  const codes = recoveryCodes && recoveryCodes.length > 0 ? recoveryCodes : null;

  return (
    <>
      <label>
        API key (copy now)
        <span className="key-copy-row">
          <input readOnly value={apiKey} aria-label="Your API key" onFocus={(e) => e.target.select()} />
          <button
            type="button"
            className="mini-btn"
            onClick={() => void copyText(apiKey, () => setCopiedKey(true), () => setCopiedKey(false))}
          >
            {copiedKey ? "Copied ✓" : "Copy"}
          </button>
        </span>
      </label>
      {keyId ? (
        <label>
          Key ID (keep this — you need it to recover a lost key)
          <span className="key-copy-row">
            <input readOnly value={keyId} aria-label="Your Key ID" onFocus={(e) => e.target.select()} />
            <button
              type="button"
              className="mini-btn"
              onClick={() => void copyText(keyId, () => setCopiedKeyId(true), () => setCopiedKeyId(false))}
            >
              {copiedKeyId ? "Copied ✓" : "Copy"}
            </button>
          </span>
        </label>
      ) : null}
      {codes ? (
        <div className="recovery-codes">
          <div className="recovery-codes-head">
            <span>Recovery codes — save these somewhere safe</span>
            <button
              type="button"
              className="mini-btn"
              onClick={() => void copyText(codes.join("\n"), () => setCopiedAll(true), () => setCopiedAll(false))}
            >
              {copiedAll ? "Copied ✓" : "Copy all"}
            </button>
          </div>
          <ul className="recovery-codes-list">
            {codes.map((code, i) => (
              <li key={code}>
                <code>{code}</code>
                <button
                  type="button"
                  className="mini-btn"
                  onClick={() => void copyText(code, () => setCopiedCode(i), () => setCopiedCode(null))}
                >
                  {copiedCode === i ? "Copied ✓" : "Copy"}
                </button>
              </li>
            ))}
          </ul>
          <p className="key-subnote">Each code works once — using one to recover a key burns it.</p>
        </div>
      ) : null}
    </>
  );
}

type RecoveryStatusValue = "awaiting_code" | "pending_delay" | "completed" | "cancelled";

type RecoveryState = {
  recovery_request_id: string;
  status: RecoveryStatusValue;
  available_at: string | null;
  failed_attempts?: number;
  locked_until?: string | null;
};

type IssuedKey = {
  api_key: string;
  key_id: string;
  recovery_codes: string[];
  message?: string;
};

type JsonRecord = { [key: string]: unknown };

function asRecord(value: unknown): JsonRecord | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as JsonRecord) : null;
}

function apiErrorMessage(data: unknown, fallback: string): string {
  const rec = asRecord(data);
  const detail = rec?.detail;
  if (typeof detail === "string") return detail;
  const detailRec = asRecord(detail);
  if (typeof detailRec?.message === "string") return detailRec.message;
  if (typeof rec?.message === "string") return rec.message;
  return fallback;
}

/* Wrong-code responses may report how many attempts are left (as
   attempts_remaining / remaining_attempts) or how many failed
   (failed_attempts, out of 5 before a 15-minute lockout). */
function attemptsRemaining(data: unknown): number | null {
  const rec = asRecord(data);
  if (!rec) return null;
  if (typeof rec.attempts_remaining === "number") return rec.attempts_remaining;
  if (typeof rec.remaining_attempts === "number") return rec.remaining_attempts;
  if (typeof rec.failed_attempts === "number") return Math.max(0, 5 - rec.failed_attempts);
  return attemptsRemaining(rec.detail);
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

/* "Lost your API key?" — three steps against /v1/key-recovery/:
   1. identify (slug + Key ID) → 2. prove (one recovery code) →
   3. wait 24 h, then collect the new key. Cancelling needs the old key
   (still working during the wait) or another recovery code. */
function KeyRecovery({ onClose }: { onClose: () => void }) {
  const [step, setStep] = useState<1 | 2 | 3>(1);
  const [slug, setSlug] = useState("");
  const [keyId, setKeyId] = useState("");
  const [requestId, setRequestId] = useState<string | null>(null);
  const [code, setCode] = useState("");
  const [status, setStatus] = useState<RecoveryState | null>(null);
  const [issued, setIssued] = useState<IssuedKey | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [showCancel, setShowCancel] = useState(false);
  const [cancelOldKey, setCancelOldKey] = useState("");
  const [cancelCode, setCancelCode] = useState("");
  const [now, setNow] = useState(() => Date.now());

  async function fetchStatus(id: string): Promise<RecoveryState | null> {
    try {
      const res = await fetch(apiUrl(`/v1/key-recovery/${id}`));
      const data: unknown = await res.json().catch(() => null);
      if (!res.ok) return null;
      const state = data as RecoveryState;
      setStatus(state);
      return state;
    } catch {
      return null;
    }
  }

  /* Step 3 polls the status so "Get my new key" enables itself once the
     24-hour wait is over — no page reload needed. The first status comes
     from the prove response; the poll only refreshes it. */
  useEffect(() => {
    if (step !== 3 || !requestId) return;
    const timer = window.setInterval(() => {
      setNow(Date.now());
      void fetchStatus(requestId);
    }, 30000);
    return () => window.clearInterval(timer);
  }, [step, requestId]);

  async function onStart(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(apiUrl("/v1/key-recovery/start"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slug: slug.trim(), key_id: keyId.trim() }),
      });
      const data: unknown = await res.json().catch(() => null);
      if (res.status === 404) {
        throw new Error("We couldn't find that tenant / Key ID combination.");
      }
      if (!res.ok) throw new Error(apiErrorMessage(data, "Something went wrong. Try again."));
      const id = asRecord(data)?.recovery_request_id;
      if (typeof id !== "string") throw new Error("Something went wrong. Try again.");
      setRequestId(id);
      setStep(2);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Something went wrong. Try again.");
    } finally {
      setBusy(false);
    }
  }

  async function onProve(event: FormEvent) {
    event.preventDefault();
    if (!requestId) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch(apiUrl(`/v1/key-recovery/${requestId}/prove`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code: code.trim() }),
      });
      const data: unknown = await res.json().catch(() => null);
      if (res.status === 401) {
        const remaining = attemptsRemaining(data);
        throw new Error(
          remaining !== null
            ? `That code didn't work. ${remaining} attempt${remaining === 1 ? "" : "s"} left before a 15-minute lockout.`
            : "That code didn't work.",
        );
      }
      if (res.status === 429 || res.status === 423) {
        const until = asRecord(data)?.locked_until ?? asRecord(asRecord(data)?.detail)?.locked_until;
        throw new Error(
          typeof until === "string"
            ? `Too many wrong codes — locked until ${formatTime(until)}.`
            : "Too many wrong codes — try again in 15 minutes.",
        );
      }
      if (!res.ok) throw new Error(apiErrorMessage(data, "Something went wrong. Try again."));
      const state = data as RecoveryState;
      setStatus(state);
      setStep(3);
      setNotice(
        `Request accepted. Your new key will be ready at ${formatTime(state.available_at)} (24-hour wait). Your old key still works until then.`,
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Something went wrong. Try again.");
    } finally {
      setBusy(false);
    }
  }

  /* The button is enabled only when the request is pending_delay AND the
     wait is over; the API still enforces it (409 before available_at). */
  const ready =
    status?.status === "pending_delay" &&
    !!status.available_at &&
    now >= new Date(status.available_at).getTime();

  async function onComplete() {
    if (!requestId) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch(apiUrl(`/v1/key-recovery/${requestId}/complete`), { method: "POST" });
      const data: unknown = await res.json().catch(() => null);
      if (res.status === 409) {
        const at = asRecord(data)?.available_at;
        throw new Error(
          `Not ready yet — available at ${formatTime(typeof at === "string" ? at : status?.available_at)}.`,
        );
      }
      if (!res.ok) throw new Error(apiErrorMessage(data, "Something went wrong. Try again."));
      const rec = asRecord(data);
      const apiKey = rec?.api_key;
      const newKeyId = rec?.key_id;
      const codes = rec?.recovery_codes;
      if (typeof apiKey !== "string" || typeof newKeyId !== "string" || !Array.isArray(codes)) {
        throw new Error("Something went wrong. Try again.");
      }
      setIssued({
        api_key: apiKey,
        key_id: newKeyId,
        recovery_codes: codes.filter((c): c is string => typeof c === "string"),
        message: typeof rec?.message === "string" ? rec.message : undefined,
      });
      void fetchStatus(requestId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Something went wrong. Try again.");
    } finally {
      setBusy(false);
    }
  }

  async function onCancel(event: FormEvent) {
    event.preventDefault();
    if (!requestId) return;
    const oldKey = cancelOldKey.trim();
    const otherCode = cancelCode.trim();
    if (!oldKey && !otherCode) {
      setError("Enter your old API key or another recovery code to cancel.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (oldKey) headers["X-MemoryBridge-Key"] = oldKey;
      const res = await fetch(apiUrl(`/v1/key-recovery/${requestId}/cancel`), {
        method: "POST",
        headers,
        body: oldKey ? undefined : JSON.stringify({ code: otherCode }),
      });
      const data: unknown = await res.json().catch(() => null);
      if (!res.ok) {
        throw new Error(apiErrorMessage(data, "Couldn't cancel the request. Check the key or code and try again."));
      }
      await fetchStatus(requestId);
      setShowCancel(false);
      setCancelOldKey("");
      setCancelCode("");
      setNotice("Request cancelled. Your old key keeps working.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't cancel the request. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Sheet title="Lost your API key?" onClose={onClose}>
      <p>
        A lost key can never come back — recovery issues you a <strong>new</strong> key
        instead. Your old key is revoked when the new one is issued, and your
        memories stay untouched.
      </p>
      {issued ? (
        <div className="signup-result">
          {issued.message ? <p>{issued.message}</p> : null}
          <IssuedKeyDisplay apiKey={issued.api_key} keyId={issued.key_id} recoveryCodes={issued.recovery_codes} />
          <p className="key-note">Your new key is shown once — copy it now, with your new Key ID and recovery codes.</p>
          <button type="button" className="btn btn-glow" onClick={onClose}>
            Done
          </button>
        </div>
      ) : step === 1 ? (
        <form onSubmit={onStart} className="signup-form">
          <p className="key-subnote">Step 1 of 3 — identify your tenant.</p>
          <label>
            Tenant slug
            <input required value={slug} onChange={(e) => setSlug(e.target.value)} placeholder="your-tenant-slug" />
          </label>
          <label>
            Key ID
            <input required value={keyId} onChange={(e) => setKeyId(e.target.value)} placeholder="Shown at signup, next to your API key" />
          </label>
          {error && <p className="form-error">{error}</p>}
          <div className="cta-row">
            <button className="btn btn-glow" type="submit" disabled={busy}>
              {busy ? "Working…" : "Continue"}
            </button>
            <button className="btn btn-glass" type="button" disabled={busy} onClick={onClose}>
              Cancel
            </button>
          </div>
        </form>
      ) : step === 2 ? (
        <form onSubmit={onProve} className="signup-form">
          <p className="key-subnote">Step 2 of 3 — prove it&apos;s yours with one recovery code. The code is used up once it works.</p>
          <label>
            One recovery code
            <input required value={code} onChange={(e) => setCode(e.target.value)} placeholder="XXXX-XXXX-XXXX-XXXX" autoComplete="off" />
          </label>
          {error && <p className="form-error">{error}</p>}
          <div className="cta-row">
            <button className="btn btn-glow" type="submit" disabled={busy}>
              {busy ? "Working…" : "Verify code"}
            </button>
            <button
              className="btn btn-glass"
              type="button"
              disabled={busy}
              onClick={() => {
                setStep(1);
                setError(null);
              }}
            >
              Back
            </button>
          </div>
        </form>
      ) : (
        <div className="signup-result">
          <p className="key-subnote">Step 3 of 3 — the 24-hour wait.</p>
          {notice && <p>{notice}</p>}
          {status && (
            <p>
              Status: <strong>{status.status}</strong>
              {status.available_at ? <> · new key ready at {formatTime(status.available_at)}</> : null}
              {status.failed_attempts ? (
                <> · {status.failed_attempts} failed attempt{status.failed_attempts === 1 ? "" : "s"}</>
              ) : null}
              {status.locked_until ? <> · locked until {formatTime(status.locked_until)}</> : null}
            </p>
          )}
          {error && <p className="form-error">{error}</p>}
          <div className="cta-row">
            <button type="button" className="btn btn-glow" disabled={busy || !ready} onClick={() => void onComplete()}>
              Get my new key
            </button>
            <button type="button" className="btn btn-glass" disabled={busy} onClick={() => void fetchStatus(requestId ?? "")}>
              Refresh status
            </button>
          </div>
          {!ready && status?.status === "pending_delay" && status.available_at ? (
            <p className="key-subnote">Not ready yet — available at {formatTime(status.available_at)}.</p>
          ) : null}
          {status?.status === "cancelled" ? <p>Request cancelled. Your old key keeps working.</p> : null}
          {status?.status === "pending_delay" || status?.status === "awaiting_code" ? (
            showCancel ? (
              <form onSubmit={onCancel} className="signup-form">
                <p className="key-subnote">Cancel with your old API key (it still works during the wait) or another recovery code.</p>
                <label>
                  Old API key
                  <input value={cancelOldKey} onChange={(e) => setCancelOldKey(e.target.value)} placeholder="mbs_…" autoComplete="off" />
                </label>
                <label>
                  Or another recovery code
                  <input value={cancelCode} onChange={(e) => setCancelCode(e.target.value)} placeholder="XXXX-XXXX-XXXX-XXXX" autoComplete="off" />
                </label>
                <div className="cta-row">
                  <button className="btn btn-glow" type="submit" disabled={busy}>
                    {busy ? "Working…" : "Cancel request"}
                  </button>
                  <button className="btn btn-glass" type="button" disabled={busy} onClick={() => setShowCancel(false)}>
                    Keep request
                  </button>
                </div>
              </form>
            ) : (
              <button type="button" className="link-quiet" onClick={() => { setShowCancel(true); setError(null); }}>
                Cancel request
              </button>
            )
          ) : null}
        </div>
      )}
    </Sheet>
  );
}

/* ---------------- API Quickstart: Python / TypeScript / cURL ---------------- */
/* M3 scroll hint — a "Scroll →" chip + fade edge that appears ONLY while
   the wrapped content actually overflows its box (audit table at 320/390,
   long code lines) and hides once the user has scrolled to the end. At
   widths where everything fits (768/1440) nothing renders. The host wraps
   exactly one scrollable child (the audit table's inner scroll div, or a
   <pre>); the hint lives on the host, not inside the scroller, so it never
   scrolls away with the content. */
function ScrollHint({ className, children }: { className?: string; children: ReactNode }) {
  const hostRef = useRef<HTMLDivElement>(null);
  const [overflows, setOverflows] = useState(false);
  const [atEnd, setAtEnd] = useState(false);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const scroller = host.firstElementChild as HTMLElement | null;
    if (!scroller) return;
    const update = () => {
      setOverflows(scroller.scrollWidth > scroller.clientWidth + 1);
      setAtEnd(scroller.scrollLeft + scroller.clientWidth >= scroller.scrollWidth - 4);
    };
    update();
    scroller.addEventListener("scroll", update, { passive: true });
    const ro = new ResizeObserver(update);
    ro.observe(scroller);
    ro.observe(host);
    return () => {
      scroller.removeEventListener("scroll", update);
      ro.disconnect();
    };
  }, []);

  return (
    <div ref={hostRef} className={className ? `scroll-hint-host ${className}` : "scroll-hint-host"}>
      {children}
      {overflows && !atEnd && (
        <>
          <span className="scroll-hint-fade" aria-hidden="true" />
          <span className="scroll-hint" aria-hidden="true">Scroll →</span>
        </>
      )}
    </div>
  );
}

function QuickstartTabs() {
  const [tab, setTab] = useState<"python" | "typescript" | "curl">("python");
  const [copied, setCopied] = useState(false);
  const lines = tab === "python" ? PY_SNIPPET : tab === "typescript" ? TS_SNIPPET : CURL_SNIPPET;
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
        {(["python", "typescript", "curl"] as const).map((t) => (
          <button
            key={t}
            type="button"
            role="tab"
            aria-selected={tab === t}
            className={`code-tab${tab === t ? " is-active" : ""}`}
            onClick={() => setTab(t)}
          >
            {t === "python" ? "Python" : t === "typescript" ? "TypeScript" : "cURL"}
          </button>
        ))}
        <button type="button" className={`copy-btn${copied ? " copied" : ""}`} onClick={copy}>
          {copied ? "Copied ✓" : "Copy"}
        </button>
      </div>
      <ScrollHint>
        <pre className="code-body">
          {lines.map((line, i) => (
            <div key={i}>{line === "" ? " " : highlight(line, `l${i}`)}</div>
          ))}
        </pre>
      </ScrollHint>
      <p className="code-note">
        The Python client is <a href={CLIENT_URL}>memorybridge_client.py in the repo</a> — copy it
        into your project. There is no published <code>memorybridge</code> package.
      </p>
      <p className="code-note">
        Retrying a store? Send an <code>Idempotency-Key</code> header with a store request; same
        key + same payload returns the original session (no duplicate); same key + a different
        payload returns 409.
      </p>
    </div>
  );
}

/* ---------------- Architecture: Inspect API Payload ---------------- */
function PayloadInspector() {
  const [opId, setOpId] = useState("store");
  const [view, setView] = useState<"request" | "response">("request");
  const op = PAYLOADS.find((p) => p.id === opId)!;
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(view === "request" ? op.request : op.response);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      setCopied(false);
    }
  }
  return (
    <div className="payload-panel">
      <div className="payload-head">
        <span className="payload-title">Inspect API Payload</span>
        <span className="payload-badge">Interactive panel</span>
      </div>
      <div className="payload-ops" role="tablist" aria-label="API operation">
        {PAYLOADS.map((p) => (
          <button
            key={p.id}
            type="button"
            role="tab"
            aria-selected={opId === p.id}
            className={`payload-op${opId === p.id ? " is-active" : ""}`}
            onClick={() => setOpId(p.id)}
          >
            {p.method} {p.endpoint}
          </button>
        ))}
      </div>
      <div className="payload-toggle" role="tablist" aria-label="Request or response">
        <button type="button" role="tab" aria-selected={view === "request"} className={view === "request" ? "is-active" : ""} onClick={() => setView("request")}>
          Request
        </button>
        <button type="button" role="tab" aria-selected={view === "response"} className={view === "response" ? "is-active" : ""} onClick={() => setView("response")}>
          Response · {op.status}
        </button>
        <button type="button" className={`copy-btn${copied ? " copied" : ""}`} onClick={copy}>
          {copied ? "Copied ✓" : "Copy"}
        </button>
      </div>
      <ScrollHint>
        <pre className="payload-body">{view === "request" ? op.request : op.response}</pre>
      </ScrollHint>
      <p className="payload-note">{op.note}</p>
    </div>
  );
}

const ARCH_STAGES = [
  { glyph: "agent", title: "AI Agent", body: "Your agent calls the API with one header: X-MemoryBridge-Key." },
  { glyph: "api", title: "Encrypted API Layer", body: "Versioned REST at /v1. Rate limit 120 requests per 60 seconds per tenant — over it, 429 + Retry-After." },
  { glyph: "gates", title: "Glass Encryption Gates", body: "AES-256 & tenant key. AAD mb:v1:tenant:user binds each ciphertext to its owner." },
  { glyph: "sync", title: "Retrieval & Context Sync", body: "Recall by session token returns the exact summary, decrypted, with stage and timestamps." },
  { glyph: "storage", title: "Isolated Storage Clusters", body: "Cloud / self-hosted. One Postgres row per memory: hash, stage, ciphertext, key version." },
];

function ArchGlyph({ kind }: { kind: string }) {
  const common = { viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", strokeWidth: 1.6, strokeLinecap: "round" as const, "aria-hidden": true };
  if (kind === "agent")
    return (
      <svg {...common}>
        <rect x="3" y="4" width="18" height="16" rx="2" /><path d="M6 9l3 2.5L6 14" /><path d="M12 14h5" />
      </svg>
    );
  if (kind === "api")
    return (
      <svg {...common}>
        <path d="M8 6 3 12l5 6M16 6l5 6-5 6M13 4l-2 16" />
      </svg>
    );
  if (kind === "gates")
    return (
      <svg {...common}>
        <rect x="5" y="11" width="14" height="9" rx="2" /><path d="M8 11V8a4 4 0 0 1 8 0v3" />
      </svg>
    );
  if (kind === "sync")
    return (
      <svg {...common}>
        <path d="M4 8h13l-3-3M20 16H7l3 3" />
      </svg>
    );
  return (
    <svg {...common}>
      <ellipse cx="12" cy="5.5" rx="8" ry="2.8" /><path d="M4 5.5v13c0 1.6 3.6 2.8 8 2.8s8-1.2 8-2.8v-13" /><path d="M4 12c0 1.6 3.6 2.8 8 2.8s8-1.2 8-2.8" />
    </svg>
  );
}

function ArchPipeline() {
  return (
    <div className="pipeline" aria-label="How it works: AI agent to isolated storage">
      {ARCH_STAGES.map((s, i) => (
        <div key={s.title} className="pipeline-stage">
          <div className="pipeline-node">
            <ArchGlyph kind={s.glyph} />
            <span className="pipeline-packet" style={{ animationDelay: `${i * 0.7}s` }} aria-hidden="true" />
          </div>
          <h3>{s.title}</h3>
          <p>{s.body}</p>
          {i < ARCH_STAGES.length - 1 && <span className="pipeline-arrow" aria-hidden="true">→</span>}
        </div>
      ))}
      <div className="pipeline-flow" aria-hidden="true">
        <span className="pipeline-dot" />
        <span className="pipeline-dot" />
        <span className="pipeline-dot" />
      </div>
    </div>
  );
}

/* ---------------- Zero-config terminal (simulated, labelled) ---------------- */
const TERM_LINES = [
  { text: "boot sequence started", cls: "term-dim" },
  { text: "AES-256 Enabled", cls: "term-ok" },
  { text: "Connection: Online", cls: "term-ok" },
];

function TerminalPanel() {
  const ref = useRef<HTMLDivElement>(null);
  const [shown, setShown] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const obs = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return;
        obs.disconnect();
        let n = 0;
        const timer = window.setInterval(() => {
          n += 1;
          setShown(n);
          if (n >= TERM_LINES.length) window.clearInterval(timer);
        }, 550);
      },
      { threshold: 0.3 },
    );
    obs.observe(el);
    return () => obs.disconnect();
  }, []);
  return (
    <div className="terminal" ref={ref} aria-label="Guided setup — simulated terminal">
      <div className="terminal-bar">
        <span className="term-dot r" />
        <span className="term-dot y" />
        <span className="term-dot g" />
        <span className="terminal-title">MB_UP v0.4</span>
      </div>
      <div className="terminal-body">
        {TERM_LINES.slice(0, shown).map((l, i) => (
          <p key={i} className={l.cls}>
            <span className="term-prompt">MB_UP v0.4 | </span>
            {l.text}
          </p>
        ))}
        {shown < TERM_LINES.length && <p className="term-cursor" aria-hidden="true">▌</p>}
      </div>
      <p className="panel-label">Guided setup — simulated terminal</p>
    </div>
  );
}

/* ---------------- Agent dashboard: sample metrics + inspector rows ----------------
   The numbers below are the mockup's invented figures (438 agents, 293 ms,
   3.25k rows, 10 sessions). They are shown ONLY with the prominent
   "Sample data — illustrative only" badge on the metrics strip and on the
   inspector table — never as real measurements. */
const DASH_NAV: Array<{ label: string; icon: string; blurb: string }> = [
  { label: "Overview", icon: "▦", blurb: "The whole tenant at a glance — agents, clusters and keys." },
  { label: "Agents", icon: "◉", blurb: "Every agent that holds a key for this tenant." },
  { label: "Memory Clusters", icon: "▤", blurb: "Logically isolated records — one tenant's rows, never another's." },
  { label: "API Keys", icon: "⚿", blurb: "Durable, revocable, rotatable. v1 plain SHA-256, v2 peppered." },
  { label: "Billing", icon: "▦", blurb: "Plan, usage counters and billing — 402, never a surprise bill." },
  { label: "Settings", icon: "⚙", blurb: "Tenant slug, suspension and key rotation." },
];

const DASH_METRICS: Array<{ label: string; value: string; unit?: string }> = [
  { label: "Total Managed Agents", value: "438" },
  { label: "Memory Retrieve Speed", value: "293", unit: "ms" },
  { label: "Encrypted Database Rows", value: "3.25k" },
  { label: "Active Sessions", value: "10" },
];

const INSPECTOR_ROWS: Array<{ session: string; type: string; status: string; time: string }> = [
  { session: "sess_9f2c…e71a", type: "Memory / Stored", status: "Stored", time: "2026-11-30 10:02:11Z" },
  { session: "sess_9f2c…e71a", type: "Memory / Updated", status: "Updated", time: "2026-11-30 10:04:37Z" },
  { session: "sess_41bd…09c3", type: "Memory / Retrieved", status: "Retrieved", time: "2026-11-30 10:05:02Z" },
  { session: "sess_77aa…c204", type: "Memory / Stored", status: "Stored", time: "2026-11-30 10:06:48Z" },
  { session: "sess_41bd…09c3", type: "Memory / Retrieved", status: "Retrieved", time: "2026-11-30 10:07:19Z" },
];

/* ---------------- Agent dashboard diagram (sample data, labelled) ---------------- */
function DashboardDiagram() {
  // Isometric 3D node topology (round 10 refactor): frosted-glass agent
  // cubes on the left send glowing fiber-optic streams through the central
  // encrypted API gateway into layered memory-bank cylinders on the right.
  const streams = [
    { d: "M86 40 C 180 40, 200 110, 266 110", dur: "1.6s", begin: "0s", x: 86, y: 40 },
    { d: "M86 110 C 180 110, 200 110, 266 110", dur: "1.9s", begin: "0.5s", x: 86, y: 110 },
    { d: "M86 180 C 180 180, 200 110, 266 110", dur: "2.2s", begin: "1s", x: 86, y: 180 },
    { d: "M318 110 C 340 60, 350 40, 386 40", dur: "1.7s", begin: "0.2s", x: 318, y: 110 },
    { d: "M318 110h42", dur: "1.5s", begin: "0.7s", x: 318, y: 110 },
    { d: "M318 110 C 340 170, 350 180, 386 180", dur: "2s", begin: "1.1s", x: 318, y: 110 },
  ];
  const isoCube = (cx: number, cy: number) => ({
    top: `${cx},${cy - 26} ${cx + 26},${cy - 13} ${cx},${cy} ${cx - 26},${cy - 13}`,
    left: `${cx - 26},${cy - 13} ${cx},${cy} ${cx},${cy + 26} ${cx - 26},${cy + 13}`,
    right: `${cx},${cy} ${cx + 26},${cy - 13} ${cx + 26},${cy + 13} ${cx},${cy + 26}`,
  });
  return (
    <div className="dash-diagram" aria-label="Agent nodes connect to memory banks (sample diagram)">
      <svg viewBox="0 0 560 220" fill="none" role="img" aria-label="AI agent nodes connect through the API to memory banks">
        <defs>
          <linearGradient id="dash-node" x1="0" y1="0" x2="1" y2="1">
            <stop stopColor="#38BDF8" />
            <stop offset="1" stopColor="#6366F1" />
          </linearGradient>
          <linearGradient id="dash-cube-top" x1="0" y1="0" x2="1" y2="1">
            <stop stopColor="#7DD3FC" stopOpacity="0.5" />
            <stop offset="1" stopColor="#38BDF8" stopOpacity="0.22" />
          </linearGradient>
          <linearGradient id="dash-cube-left" x1="0" y1="0" x2="0" y2="1">
            <stop stopColor="#38BDF8" stopOpacity="0.28" />
            <stop offset="1" stopColor="#1E3A8A" stopOpacity="0.28" />
          </linearGradient>
          <linearGradient id="dash-cube-right" x1="0" y1="0" x2="0" y2="1">
            <stop stopColor="#818CF8" stopOpacity="0.32" />
            <stop offset="1" stopColor="#312E81" stopOpacity="0.32" />
          </linearGradient>
          <linearGradient id="dash-bank" x1="0" y1="0" x2="0" y2="1">
            <stop stopColor="#38BDF8" stopOpacity="0.28" />
            <stop offset="1" stopColor="#6366F1" stopOpacity="0.12" />
          </linearGradient>
          <radialGradient id="dash-halo" cx="0.5" cy="0.5" r="0.5">
            <stop stopColor="#818CF8" stopOpacity="0.35" />
            <stop offset="1" stopColor="#818CF8" stopOpacity="0" />
          </radialGradient>
        </defs>
        {[
          { x: 60, y: 40 },
          { x: 60, y: 110 },
          { x: 60, y: 180 },
        ].map((n, i) => {
          const c = isoCube(n.x, n.y);
          return (
            <g key={i} className="dash-node">
              <polygon points={c.top} fill="url(#dash-cube-top)" stroke="#7DD3FC" strokeWidth="1.2" strokeLinejoin="round" />
              <polygon points={c.left} fill="url(#dash-cube-left)" stroke="#38BDF8" strokeWidth="1.2" strokeLinejoin="round" />
              <polygon points={c.right} fill="url(#dash-cube-right)" stroke="#818CF8" strokeWidth="1.2" strokeLinejoin="round" />
              <circle cx={n.x} cy={n.y - 2} r="6" stroke="#E0F2FE" strokeWidth="1.6" />
              <path d={`M${n.x - 7} ${n.y + 12}h14`} stroke="#E0F2FE" strokeWidth="1.6" strokeLinecap="round" />
            </g>
          );
        })}
        {/* fiber-optic streams + live packet flow */}
        {streams.map((s, i) => (
          <g key={i}>
            <path className="dash-flow" d={s.d} stroke="#38BDF8" strokeOpacity="0.55" strokeWidth="1.5" strokeDasharray="4 4" />
            <circle r="3" cx={s.x} cy={s.y} fill="#67E8F9" style={{ filter: "drop-shadow(0 0 5px #38BDF8)" }}>
              <animateMotion dur={s.dur} begin={s.begin} repeatCount="indefinite" path={s.d} />
            </circle>
          </g>
        ))}
        {/* central encrypted API gateway */}
        <circle cx="292" cy="110" r="36" fill="url(#dash-halo)" />
        <polygon points="292,84 314,97 314,123 292,136 270,123 270,97" fill="rgba(99,102,241,0.2)" stroke="#818CF8" strokeWidth="1.4" strokeLinejoin="round" />
        <path d="M282 104l-6 6 6 6M302 104l6 6-6 6" stroke="#C7D2FE" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
        {/* layered memory-bank cylinders */}
        {[
          { x: 386, y: 40 },
          { x: 386, y: 110 },
          { x: 386, y: 180 },
        ].map((n, i) => (
          <g key={i}>
            <path d={`M${n.x + 12} ${n.y - 10}v24c0 3 6 5 14 5s14-2 14-5v-24`} fill="url(#dash-bank)" stroke="#38BDF8" strokeWidth="1.2" />
            <ellipse cx={n.x + 26} cy={n.y - 10} rx="14" ry="5" fill="rgba(56,189,248,0.25)" stroke="#7DD3FC" strokeWidth="1.4" />
            <path d={`M${n.x + 12} ${n.y - 3}c0 3 6 5 14 5s14-2 14-5`} stroke="#7DD3FC" strokeWidth="1.2" />
            <path d={`M${n.x + 12} ${n.y + 4}c0 3 6 5 14 5s14-2 14-5`} stroke="#7DD3FC" strokeWidth="1.2" strokeOpacity="0.7" />
          </g>
        ))}
        <text x="60" y="212" fill="#94A3B8" fontSize="11" textAnchor="middle" fontFamily="Inter, sans-serif">AI Agent Nodes</text>
        <text x="292" y="158" fill="#94A3B8" fontSize="11" textAnchor="middle" fontFamily="Inter, sans-serif">API</text>
        <text x="412" y="212" fill="#94A3B8" fontSize="11" textAnchor="middle" fontFamily="Inter, sans-serif">Memory Banks</text>
      </svg>
    </div>
  );
}

type InfoPageId = "terms" | "privacy" | "security" | "status" | "verify";

function pageFromLocation(): InfoPageId | null {
  if (typeof window === "undefined") return null;
  const h = window.location.hash;
  if (h === "#/terms") return "terms";
  if (h === "#/privacy") return "privacy";
  if (h === "#/security") return "security";
  if (h === "#/status") return "status";
  if (h === "#/verify") return "verify";
  // Real pathnames too: the server serves the SPA at these paths (SPA
  // fallback), so /terms etc. are shareable/bookmarkable URLs, not only
  // hash-views. A trailing slash is ignored.
  const p = window.location.pathname.replace(/\/+$/, "") || "/";
  if (p === "/terms") return "terms";
  if (p === "/privacy") return "privacy";
  if (p === "/security") return "security";
  if (p === "/status") return "status";
  if (p === "/verify") return "verify";
  return null;
}

/* ---------------- Per-route title / meta (light, no SSR) ----------------
   The SPA serves one index.html for every route, so without this every
   page shared the home title and description (bad for bookmarks, tabs
   and search snippets). App applies the route's entry on mount and on
   every route change: document.title, meta description, og:title /
   og:description / og:type / og:url, and the canonical link. The
   static tags in index.html stay as the pre-JS defaults for "/".
   Descriptions describe only what each page actually contains — the
   legal pages say they are drafts, the dashboard says its numbers
   are sample data. */
type RouteMeta = { title: string; description: string; path: string };

const HOME_META: RouteMeta = {
  title: "MemoryBridge — The Permanent Memory Infrastructure for AI Agents",
  description:
    "MemoryBridge — the permanent memory infrastructure for AI agents. Encrypted, exact-recall memory with AES-256 — every operation logged to an audit trail. Deployable self-hosted or cloud-managed.",
  path: "/",
};

const ROUTE_META: Record<string, RouteMeta> = {
  "/": HOME_META,
  "/verify": {
    title: "Verify a Receipt — MemoryBridge",
    description:
      "Verify a MemoryBridge receipt: check a memory receipt's content hash and signature without an API key, and see what a valid verdict proves — and what it does not.",
    path: "/verify",
  },
  "/terms": {
    title: "Terms of Service — MemoryBridge",
    description:
      "Terms of Service for the hosted MemoryBridge service (v0.4) — encrypted memory persistence for AI agents through a versioned REST API. Draft pending legal review.",
    path: "/terms",
  },
  "/privacy": {
    title: "Privacy Policy — MemoryBridge",
    description:
      "MemoryBridge Privacy Policy: what we collect at signup, how memories are encrypted at rest, what we log, and what we never do with your data. Draft pending legal review.",
    path: "/privacy",
  },
  "/security": {
    title: "Security Disclosure — MemoryBridge",
    description:
      "MemoryBridge security disclosure: AES-256-GCM encryption, tenant isolation, audit logging, what we are not certified as, and how to report a vulnerability. Draft pending legal review.",
    path: "/security",
  },
  "/status": {
    title: "System Status — MemoryBridge",
    description:
      "MemoryBridge system status: a live check of the API /health endpoint from your browser. No uptime percentage is published.",
    path: "/status",
  },
  "/dashboard": {
    title: "Agent Management Dashboard — MemoryBridge",
    description:
      "MemoryBridge Agent Management Dashboard preview: agent nodes, memory inspector and encryption status. Sample data — illustrative only, not measurements of the live service.",
    path: "/dashboard",
  },
  "/quickstart": {
    title: "Quick Start — MemoryBridge",
    description:
      "MemoryBridge quick start: create an isolated tenant, secure your API key, and store your first encrypted memory with the REST API or the Python client.",
    path: "/quickstart",
  },
  "/signin": {
    title: "Sign in — MemoryBridge",
    description:
      "Sign in to MemoryBridge with your API key. v0.4 has no username-and-password login; your tenant is identified by its API key.",
    path: "/signin",
  },
  "/billing/success": {
    title: "Payment received — MemoryBridge",
    description:
      "Stripe confirmed the subscription. Your MemoryBridge tenant plan upgrades automatically via webhook.",
    path: "/billing/success",
  },
  "/billing/cancel": {
    title: "Checkout canceled — MemoryBridge",
    description:
      "No charge was made. You can return to MemoryBridge pricing and try again anytime.",
    path: "/billing/cancel",
  },
};

/* /login renders the same sign-in sheet as /signin; its canonical
   points at /signin so the two URLs do not compete. */
ROUTE_META["/login"] = ROUTE_META["/signin"];

function routeMetaFor(info: InfoPageId | null, path: string): RouteMeta {
  if (info) return ROUTE_META[`/${info}`] ?? HOME_META;
  return ROUTE_META[path] ?? HOME_META;
}

function setMetaTag(attr: "name" | "property", key: string, content: string): void {
  let el = document.head.querySelector<HTMLMetaElement>(`meta[${attr}="${key}"]`);
  if (!el) {
    el = document.createElement("meta");
    el.setAttribute(attr, key);
    document.head.appendChild(el);
  }
  el.setAttribute("content", content);
}

function applyRouteMeta(meta: RouteMeta): void {
  document.title = meta.title;
  setMetaTag("name", "description", meta.description);
  setMetaTag("property", "og:title", meta.title);
  setMetaTag("property", "og:description", meta.description);
  setMetaTag("property", "og:type", "website");
  const canonical = `${window.location.origin}${meta.path}`;
  setMetaTag("property", "og:url", canonical);
  let link = document.head.querySelector<HTMLLinkElement>('link[rel="canonical"]');
  if (!link) {
    link = document.createElement("link");
    link.setAttribute("rel", "canonical");
    document.head.appendChild(link);
  }
  link.setAttribute("href", canonical);
}

function InfoSection({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="info-section">
      <h3>{title}</h3>
      {children}
    </section>
  );
}

/* ---------------- Legal / status pages (hash- and path-routed, web-only) ----------------
   These pages live at BOTH /terms and #/terms (same for privacy, security,
   status, verify): the server serves the SPA at the real paths and the client reads
   window.location.pathname as well as the hash. Every page states its real
   status; the legal pages are short drafts pending legal review — no invented
   guarantees, no certifications, no uptime percentage. */
function InfoPage({ page }: { page: InfoPageId }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const titles: Record<InfoPageId, { kicker: string; title: string; draft: boolean }> = {
    terms: { kicker: "Legal", title: "Terms of Service", draft: true },
    privacy: { kicker: "Legal", title: "Privacy Policy", draft: true },
    security: { kicker: "Legal", title: "Security Disclosure", draft: true },
    status: { kicker: "Operations", title: "System Status", draft: false },
    verify: { kicker: "Provenance", title: "Verify a Receipt", draft: false },
  };
  const meta = titles[page];
  return (
    <div className="site">
      <div className="sticky-header-wrapper">
      <header className="nav is-scrolled">
        <a className="brand" href="/">
          <BrandMark />
          MemoryBridge
        </a>
        {/* Full path + hash, not bare "#features": from /terms etc. a
            bare hash only changes this page's hash and never reaches
            the landing sections. "/#features" loads the landing page,
            whose mount effect scrolls to the anchor. The brand/Home
            links use "/" for the same reason — "#/" left a pathname
            info page (e.g. /terms) on itself, because the pathname
            still resolved to the same page. */}
        <nav
          className={`nav-links${menuOpen ? " is-open" : ""}`}
          aria-label="Main"
        >
          <a href="/#features">Features</a>
          <a href="/#pricing">Pricing</a>
          <a href="/#docs">Docs</a>
        </nav>
        <div className="nav-actions">
          <a className="btn btn-glow btn-sm" href="/">
            Home
          </a>
          {/* Below 960px .nav-links is display:none unless .is-open;
              without this button the info-page links were unreachable
              on mobile (found in the 8 Dec live check). */}
          <button
            type="button"
            className="nav-menu-btn"
            aria-label="Menu"
            aria-expanded={menuOpen}
            onClick={() => setMenuOpen((v) => !v)}
          >
            ☰
          </button>
        </div>
      </header>
      </div>
      <main className="section info-page">
        <div className="wrap" style={{ maxWidth: 760 }}>
          <p className="kicker">{meta.kicker}</p>
          <h2>{meta.title}</h2>
          {meta.draft ? (
            <p className="sample-badge" role="note">
              ⚠ Draft — pending legal review. This is a short, honest draft, not a
              substitute for legal advice. Do not rely on it as a finished contract.
            </p>
          ) : null}
          {page === "terms" && (
            <>
              <p className="section-lead">
                These terms cover use of the hosted MemoryBridge service (v0.4) —
                encrypted memory persistence for AI agents through a versioned REST API.
              </p>
              <InfoSection title="1. The service">
                <p>MemoryBridge stores, recalls and lists memory records for your agents. The service is provided as-is in v0.4.</p>
              </InfoSection>
              <InfoSection title="2. The software licence">
                <p>
                  The MemoryBridge software is licensed under the Business Source License 1.1
                  (Licensor: Mohammad Mahdi Haidari). Your own production use is free; offering
                  MemoryBridge as a hosted service to third parties requires a separate
                  commercial agreement. Change Date 2030-11-30, Change License Apache 2.0.{" "}
                  <a href={`${REPO_URL}/blob/main/LICENSE`}>Read the licence</a>.
                </p>
              </InfoSection>
              <InfoSection title="3. Plans and payment">
                <p>
                  Free $0, Starter $49/month, Growth $199/month. Paid plans are billed through
                  Stripe. Checkout alone does not activate a plan — entitlement starts only
                  when the subscription itself is active.
                </p>
              </InfoSection>
              <InfoSection title="4. No uptime promise">
                <p>
                  v0.4 carries no uptime SLA and no uptime percentage is published. The live{" "}
                  <code>/health</code> endpoint is the honest status signal — see{" "}
                  <a href="/status">System Status</a>.
                </p>
              </InfoSection>
              <InfoSection title="5. Your responsibilities">
                <p>
                  Keep your API keys secret. You are responsible for what your agents store
                  and for complying with the law where you operate. Do not store credentials
                  or payment data as memories.
                </p>
              </InfoSection>
              <InfoSection title="6. Fair use and limits">
                <p>
                  Rate limit 120 requests per 60 seconds per tenant (429 + Retry-After). Over
                  your plan quota the API answers 402. Abuse may lead to suspension.
                </p>
              </InfoSection>
              <InfoSection title="7. Changes">
                <p>These terms may change as the service matures; the draft status will be lifted after legal review.</p>
              </InfoSection>
            </>
          )}
          {page === "privacy" && (
            <>
              <p className="section-lead">
                What we collect, what we encrypt, and what we never do with your data.
              </p>
              <InfoSection title="1. What we collect at signup">
                <p>Company name, tenant slug and work email — the minimum needed to create a tenant and issue an API key.</p>
              </InfoSection>
              <InfoSection title="2. What your agents store">
                <p>
                  Memory records you send us: a summary, a stage and a session token. Records
                  are encrypted at rest with AES-256-GCM and decrypted server-side when you
                  recall them. This is not zero-knowledge: the service holds the keys that
                  seal your records.
                </p>
              </InfoSection>
              <InfoSection title="3. What we log">
                <p>
                  Every operation is written to an audit log: actor, action, outcome and
                  request-id. Memory plaintext is never written to the audit log.
                </p>
              </InfoSection>
              <InfoSection title="4. What we do not do">
                <p>
                  We do not sell your data. We do not run ads. The marketing site sets no
                  tracking cookies; Stripe&apos;s checkout pages are governed by Stripe&apos;s
                  own policy.
                </p>
              </InfoSection>
              <InfoSection title="5. Retention and deletion">
                <p>
                  Audit logs are retained per plan. To request deletion of a tenant and its
                  data, open an issue on the{" "}
                  <a href={REPO_URL}>GitHub repository</a> — there is no self-serve delete
                  in v0.4.
                </p>
              </InfoSection>
              <InfoSection title="6. Where data lives">
                <p>Cloud-managed tenants run on Railway (PostgreSQL). Self-hosted tenants keep their data on their own infrastructure.</p>
              </InfoSection>
            </>
          )}
          {page === "security" && (
            <>
              <p className="section-lead">
                How to report a vulnerability, and what our security posture actually is —
                without pretending to be certified.
              </p>
              <InfoSection title="1. Current posture">
                <p>
                  AES-256-GCM + AAD on every record; v2 service keys are peppered
                  HMAC-SHA256; per-tenant logical and cryptographic isolation;
                  tamper-evident audit logs; 120 requests per 60 seconds per tenant.
                </p>
              </InfoSection>
              <InfoSection title="2. What we are not">
                <p>
                  MemoryBridge is not SOC 2 certified and holds no GDPR certification.
                  There is no bug-bounty program in v0.4. Do not present this page as a
                  compliance certificate.
                </p>
              </InfoSection>
              <InfoSection title="3. How to report">
                <p>
                  Report vulnerabilities through the process in{" "}
                  <a href={`${REPO_URL}/blob/main/SECURITY.md`}>SECURITY.md</a> in the
                  GitHub repository. Do not publish details before a fix is available.
                </p>
              </InfoSection>
              <InfoSection title="4. What happens next">
                <p>
                  We triage reports, fix confirmed issues and disclose them in the
                  repository. No fix timeline is promised in v0.4.
                </p>
              </InfoSection>
            </>
          )}
          {page === "status" && (
            <>
              <p className="section-lead">
                Live status, nothing more. This page asks the API&apos;s{" "}
                <code>/health</code> endpoint from your browser.
              </p>
              <HealthCheck />
              <InfoSection title="What this checks">
                <p>
                  <code>GET /health</code> must answer 200 <code>{"{\"status\":\"ok\"}"}</code>.
                  If it answers, the API process is up and serving. If it does not, the API
                  is unreachable from this browser — that can mean the service is down, or
                  that your network blocks it.
                </p>
              </InfoSection>
              <InfoSection title="What we do not publish">
                <p>
                  No uptime percentage, no history graph, no incident timeline. v0.4 runs no
                  status-history service, and we will not invent one. When a real status
                  history exists, it will appear here.
                </p>
              </InfoSection>
              <InfoSection title="Links">
                <p>
                  <a href="/health">/health</a> · <a href="/docs">API reference</a> ·{" "}
                  <a href={REPO_URL}>GitHub repository</a>
                </p>
              </InfoSection>
            </>
          )}
          {page === "verify" && <VerifyPageContent />}
          <p className="info-back">
            <a href="/">← Back to home</a>
            {" · "}
            <a href="/terms">Terms</a>
            {" · "}
            <a href="/privacy">Privacy</a>
            {" · "}
            <a href="/security">Security Disclosure</a>
            {" · "}
            <a href="/status">System Status</a>
            {" · "}
            <a href="/verify">Verify a Receipt</a>
          </p>
        </div>
      </main>
      <footer className="footer">
        <div className="wrap">
          <div className="footer-strip">
            <span>STABILIZING COMMERCIAL v0.4</span>
            <span className="footer-strip-sep">|</span>
            <span>SECURELY CONNECTED</span>
          </div>
          <div className="footer-bottom">
            <span>© {new Date().getFullYear()} MemoryBridge</span>
            <span>BSL 1.1 — own production use free; hosted service for third parties needs a separate agreement.</span>
          </div>
        </div>
      </footer>
    </div>
  );
}

export default function App() {
  const [info, setInfo] = useState<InfoPageId | null>(() =>
    typeof window !== "undefined" ? pageFromLocation() : null,
  );

  useEffect(() => {
    function onHash() {
      const p = pageFromLocation();
      setInfo(p);
      if (p) {
        window.scrollTo(0, 0);
      } else {
        const id = window.location.hash.slice(1);
        if (id === "/" || id === "") {
          window.scrollTo(0, 0);
        } else {
          // plain anchor (#pricing, #docs …): scroll after the landing renders
          window.setTimeout(() => document.getElementById(id)?.scrollIntoView(), 60);
        }
      }
    }
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  // Real pathnames: the server serves the SPA at these paths (SPA fallback),
  // so a direct visit / shared link lands on the right view. Hash routing
  // (#/terms etc.) keeps working exactly as before.
  const path =
    typeof window !== "undefined"
      ? window.location.pathname.replace(/\/+$/, "") || "/"
      : "/";

  /* Per-route title/meta: runs on mount and whenever the route
     changes (hash routing flips `info`; pathname routes remount the
     app on a full navigation). Hash-routed info pages canonicalise
     to their pathname form (/terms, not /#/terms). */
  useEffect(() => {
    applyRouteMeta(routeMetaFor(info, path));
  }, [info, path]);

  if (path === "/billing/success") {
    return <BillingResult kind="success" />;
  }
  if (path === "/billing/cancel") {
    return <BillingResult kind="cancel" />;
  }
  if (info) {
    return <InfoPage page={info} />;
  }
  if (path === "/quickstart") {
    return <Landing scrollToId="quickstart" />;
  }
  if (path === "/dashboard") {
    return <Landing scrollToId="dashboard" />;
  }
  if (path === "/signin" || path === "/login") {
    return <Landing initialSheet="signin" />;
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
            <a className="btn btn-glow" href="/#pricing">
              Back to pricing
            </a>
            <a className="btn btn-glass" href="/">
              Home
            </a>
          </div>
        </div>
      </main>
    </div>
  );
}

type SheetKind = "signup" | "compare" | "api" | "signin" | "recovery" | null;

function Landing({
  initialSheet = null,
  scrollToId = null,
}: {
  initialSheet?: SheetKind;
  scrollToId?: string | null;
}) {
  const [activePlan, setActivePlan] = useState<PlanId>("starter");
  const [stripeEnabled, setStripeEnabled] = useState(false);
  const [paidCheckoutEnabled, setPaidCheckoutEnabled] = useState(false);
  const [sheet, setSheet] = useState<SheetKind>(initialSheet);
  const [company, setCompany] = useState("");
  const [slug, setSlug] = useState("");
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SignupResult | null>(null);
  /* O-3 (a) confirm-then-redirect: the paid-signup key is shown first and
     the Stripe redirect happens ONLY after the customer ticks the
     acknowledgement box and clicks "Continue to payment". */
  const [keySaved, setKeySaved] = useState(false);
  const [scrolled, setScrolled] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  /* Round 11: the nav keycap that was clicked stays visibly depressed /
     locked-in (is-active) until another one is chosen. */
  const [navActive, setNavActive] = useState("");
  const [dashNav, setDashNav] = useState("Overview");

  /* Reveal flash fix: the .js class hides .reveal elements until the
     observer shows them. Adding it in useEffect ran AFTER the first paint,
     so the page flashed visible → faded out → faded back in on load. A
     layout effect runs before paint, so the first paint is already the
     hidden state and the reveal only ever fades in. */
  useLayoutEffect(() => {
    document.documentElement.classList.add("js");
  }, []);

  useEffect(() => {
    const els = Array.from(document.querySelectorAll(".reveal"));
    const obs = new IntersectionObserver(
      (entries) => {
        for (const e of entries) {
          if (e.isIntersecting) {
            e.target.classList.add("is-in");
            obs.unobserve(e.target);
          }
        }
      },
      { threshold: 0.1 },
    );
    els.forEach((el) => obs.observe(el));
    return () => obs.disconnect();
  }, []);

  /* Pathname deep-link: /quickstart and /dashboard land on the landing page
     scrolled to that section (the server serves the SPA at the real path). */
  useEffect(() => {
    if (!scrollToId) return;
    const t = window.setTimeout(
      () => document.getElementById(scrollToId)?.scrollIntoView(),
      60,
    );
    return () => window.clearTimeout(t);
  }, [scrollToId]);

  /* Anchor deep-link on a fresh load (/#pricing from an info page's
     nav, or a shared /#docs link): the browser looks for the anchor
     before React has rendered the section, so it never scrolls.
     Hash *changes* are handled by App's hashchange listener; this
     covers the initial mount only. Route hashes (#/terms) are not
     anchors — Landing never renders for those, and the "/" guard
     keeps this effect honest regardless. */
  useEffect(() => {
    const id = window.location.hash.slice(1);
    if (!id || id.startsWith("/")) return;
    const t = window.setTimeout(
      () => document.getElementById(id)?.scrollIntoView(),
      60,
    );
    return () => window.clearTimeout(t);
  }, []);

  useEffect(() => {
    fetch(apiUrl("/v1/billing/config"))
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.stripe_enabled) setStripeEnabled(true);
        if (data?.paid_checkout_enabled) setPaidCheckoutEnabled(true);
      })
      .catch(() => undefined);
    function onScroll() {
      setScrolled(window.scrollY > 40);
    }
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);

  function openSignup(plan: PlanId) {
    setActivePlan(plan);
    setError(null);
    /* A paid signup that has not reached Stripe yet keeps its key on
       screen: closing the sheet must not silently lose it. Re-opening
       signup for the SAME plan shows the key again instead of a fresh
       form. Any other result (free signup, or a different plan) is
       cleared, and so is the acknowledgement state. */
    if (result?.checkout_url && result.plan_code === plan) {
      setSheet("signup");
      setMenuOpen(false);
      return;
    }
    setResult(null);
    setKeySaved(false);
    setSheet("signup");
    setMenuOpen(false);
  }

  /* O-3 (a): the ONLY place the paid flow leaves for Stripe. The button
     that calls this is disabled until the acknowledgement box is ticked,
     and nothing else in the signup flow navigates. */
  function continueToPayment() {
    if (!result?.checkout_url || !keySaved) return;
    window.location.href = result.checkout_url;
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
      /* Read the body as text first: a proxy 502 answers HTML, and
         response.json() on it threw "Unexpected token '<'" straight
         into the form. A non-JSON body now yields a readable error
         naming the status; JSON responses keep the exact contract
         below (detail extraction, then the result). */
      const bodyText = await response.text();
      let data: { detail?: unknown } | null = null;
      try {
        data = JSON.parse(bodyText) as { detail?: unknown } | null;
      } catch {
        throw new Error(
          `The server returned an unexpected response (${response.status}). Please try again.`,
        );
      }
      if (!response.ok) {
        const detail = data?.detail;
        const message =
          typeof detail === "string"
            ? detail
            : (detail as { message?: string } | null | undefined)?.message ||
              "Signup failed. Check details and try again.";
        throw new Error(message);
      }
      setResult(data as SignupResult);
      setKeySaved(false);
      /* O-3 (a) confirm-then-redirect: NO redirect here. The key is shown
         first in the result view below; the redirect to Stripe happens
         only when the customer ticks "I have saved my API key" and clicks
         "Continue to payment". The key is shown once, so the customer must
         see it before leaving the page — losing it later means recovery
         (a new key is re-issued; the old one never comes back). */
    } catch (err) {
      setError(err instanceof Error ? err.message : "Signup failed");
    } finally {
      setBusy(false);
    }
  }

  const plan = PLANS.find((p) => p.id === activePlan)!;

  return (
    <div className="site">
      <div className="bg-grid" aria-hidden="true" />
      <div className="bg-glow glow-a" aria-hidden="true" />
      <div className="bg-glow glow-b" aria-hidden="true" />

      <div className="sticky-header-wrapper">
      <header className={`nav${scrolled ? " is-scrolled" : ""}`}>
        <a className="brand" href="#top">
          <BrandMark />
          MemoryBridge
        </a>
        <nav className={`nav-links${menuOpen ? " is-open" : ""}`} aria-label="Main">
          <a href="#features" className={navActive === "features" ? "is-active" : ""} onClick={() => { setNavActive("features"); setMenuOpen(false); }}>Features</a>
          <a href="#architecture" className={navActive === "architecture" ? "is-active" : ""} onClick={() => { setNavActive("architecture"); setMenuOpen(false); }}>Architecture</a>
          <a href="#security" className={navActive === "security" ? "is-active" : ""} onClick={() => { setNavActive("security"); setMenuOpen(false); }}>Security</a>
          <a href="#pricing" className={navActive === "pricing" ? "is-active" : ""} onClick={() => { setNavActive("pricing"); setMenuOpen(false); }}>Pricing</a>
          <a href="#docs" className={navActive === "docs" ? "is-active" : ""} onClick={() => { setNavActive("docs"); setMenuOpen(false); }}>Docs</a>
        </nav>
        <div className="nav-actions">
          <button type="button" className="btn btn-glass btn-sm" onClick={() => { setSheet("signin"); setMenuOpen(false); }}>
            Sign in
          </button>
          <button type="button" className="btn btn-glow btn-sm" onClick={() => openSignup("free")}>
            Sign up free
          </button>
          <button type="button" className="nav-menu-btn" aria-label="Menu" aria-expanded={menuOpen} onClick={() => setMenuOpen((v) => !v)}>
            ☰
          </button>
        </div>
      </header>
      </div>

      <main>
        {/* ---------------- hero (mockup p1) ---------------- */}
        <section className="hero" id="top">
          <div className="wrap hero-grid">
            <div className="hero-copy">
              <p className="hero-badge">
                <span className="mono">v0.4</span> · The Permanent Memory Infrastructure
              </p>
              <h1 className="hero-title">The Permanent Memory Infrastructure for AI Agents</h1>
              <p className="hero-sub">
                Your agents never forget. Encrypted, exact-recall memory with AES-256 — every
                operation logged to an audit trail. Built for scale, deployable self-hosted or cloud-managed.
              </p>
              <div className="cta-row">
                <button type="button" className="btn btn-glow btn-lg" onClick={() => openSignup("free")}>
                  Sign up free
                </button>
                <a className="btn btn-glass btn-lg" href="#docs">
                  Explore Docs
                </a>
              </div>
              <p className="hero-note">
                <span className="tick">✓</span> Free tier · no card · isolated tenant from the first call
              </p>
              <div className="hero-proof">
                <div><strong>AES-256-GCM</strong><span>on every record</span></div>
                <div><strong>1 Postgres</strong><span>no vector DB, no cache stack</span></div>
                <div><strong>120 / 60s</strong><span>requests per tenant, then 429</span></div>
                <div><strong>0 secrets</strong><span>ever stored in the audit log</span></div>
              </div>
            </div>
            <div className="hero-visual">
              <Suspense fallback={<div className="hero-canvas" aria-hidden="true" />}>
                <HeroScene />
              </Suspense>
              <div className="hero-visual-labels" aria-hidden="true">
                <span>AI Agent nodes</span>
                <span>MemoryBank vault</span>
              </div>
            </div>
          </div>
        </section>

        {/* ---------------- features grid (mockup p1) ---------------- */}
        <section className="section" id="features">
          <div className="wrap">
            <p className="kicker reveal">Features Grid</p>
            <h2 className="reveal">Securing Agent Intelligence</h2>
            <p className="section-lead reveal">
              Four guarantees, on every plan. The encryption is the same on Free as it is on Growth.
            </p>
            <div className="feature-grid">
              <article className="feature-card reveal">
                <span className="feature-icon"><IconLock /></span>
                <h3>AES-256 Encryption</h3>
                <p>AES-256-GCM encryption at rest for every stored memory object — sealed before it touches Postgres.</p>
              </article>
              <article className="feature-card reveal">
                <span className="feature-icon"><IconCube /></span>
                <h3>Tenant Isolation</h3>
                <p>Strict per-tenant logical and cryptographic isolation preventing cross-agent data leakage. A wrong tenant gets a 404, never a neighbour&apos;s memory.</p>
              </article>
              <article className="feature-card reveal">
                <span className="feature-icon"><IconRecall /></span>
                <h3>Exact Recall &amp; Provenance</h3>
                <p>Recall a session by token and get the exact summary back — with its stage and created/updated timestamps. No guessing, no approximations.</p>
              </article>
              <article className="feature-card reveal">
                <span className="feature-icon"><IconAudit /></span>
                <h3>Append-only Audit Trail</h3>
                <p>Every read, write and retrieval recorded — append-only by code convention, not a database constraint. A vanished memory is still accounted for in the trail.</p>
              </article>
            </div>
          </div>
        </section>

        {/* ---------------- architecture (mockup p2) ---------------- */}
        <section className="section" id="architecture">
          <div className="wrap">
            <p className="kicker reveal">Architecture</p>
            <h2 className="reveal">How It Works</h2>
            <p className="section-lead reveal">
              A secure pipeline connecting AI agents to permanent memory. Packets flow left to
              right; every record is encrypted, keyed and audited.
            </p>
            <div className="glass-panel reveal">
              <ArchPipeline />
              <PayloadInspector />
            </div>
            <p className="flow-caption reveal">
              <b>What Postgres actually holds:</b> a row is a hash, a stage, a ciphertext and a
              key version. The plaintext summary never reaches the disk — it is sealed with
              AES-256-GCM before it is stored, and decrypted server-side when you recall it.
              The service holds the keys, so this is encryption at rest, not zero-knowledge.
            </p>
          </div>
        </section>

        {/* ---------------- deployment & pricing (mockup p2) ---------------- */}
        <section className="section" id="pricing">
          <div className="wrap">
            <p className="kicker reveal">Deployment &amp; Pricing</p>
            <h2 className="reveal">Deploy your way. Pay for what you use.</h2>
            <div className="deploy-chips reveal" role="list" aria-label="Deployment options">
              <span className="deploy-chip is-on" role="listitem">☁ Cloud-Managed</span>
              <span className="deploy-chip" role="listitem">⬢ Self-Hosted (Docker / Railway)</span>
            </div>
            <p className="section-lead reveal">
              {paidCheckoutEnabled
                ? "Card checkout is live. Create a tenant and pay with Stripe."
                : stripeEnabled
                  ? "Paid checkout is temporarily closed while billing safeguards are completed. Free signup is open."
                  : "Instant provisioning on Cloud, or deploy on your own infrastructure in minutes."}
            </p>
            <div className="plan-grid" role="listbox" aria-label="Pricing plans">
              {PLANS.map((p) => {
                const selected = p.id === activePlan;
                return (
                  <div
                    key={p.id}
                    role="option"
                    aria-selected={selected}
                    className={`plan${selected ? " is-active" : ""}${p.id === "starter" ? " plan-featured" : ""}`}
                    onClick={() => setActivePlan(p.id)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") setActivePlan(p.id);
                    }}
                    tabIndex={0}
                  >
                    {p.id === "starter" && <span className="plan-tag">Most popular</span>}
                    <p className="plan-name">{p.name}</p>
                    <p className="plan-price">
                      {p.price}
                      <span> / mo</span>
                    </p>
                    <p className="plan-blurb">{p.blurb}</p>
                    <ul>
                      {p.features.map((feature) => (
                        <li key={feature}>
                          {paidCheckoutEnabled && feature === CHECKOUT_FEATURE_SOON
                            ? CHECKOUT_FEATURE_LIVE
                            : feature}
                        </li>
                      ))}
                    </ul>
                    <button
                      type="button"
                      className={`btn ${p.id === "starter" ? "btn-glow" : "btn-glass"} plan-cta`}
                      onClick={(event) => {
                        event.stopPropagation();
                        openSignup(p.id);
                      }}
                    >
                      {p.cta}
                    </button>
                  </div>
                );
              })}
            </div>
            <div className="cta-row" style={{ marginTop: "1.2rem" }}>
              <button type="button" className="btn btn-glass" onClick={() => setSheet("compare")}>
                Compare all features
              </button>
            </div>
          </div>
        </section>

        {/* ---------------- docs / security (mockup p3) ---------------- */}
        <section className="section" id="docs">
          <div className="wrap">
            <p className="kicker reveal">Docs</p>
            <h2 className="reveal">API Quickstart</h2>
            <p className="section-lead reveal">
              Store a memory, recall it exactly. Base <code>/v1</code>, one header:{" "}
              <code>X-MemoryBridge-Key: &lt;service_api_key&gt;</code>. Full reference at{" "}
              <a href="/docs">/docs</a>.
            </p>
            <div className="docs-grid">
              <div className="reveal">
                <QuickstartTabs />
              </div>
              <div className="docs-side reveal">
                <h3>Endpoints</h3>
                <ul className="endpoint-list">
                  <li><code>POST /v1/memory/store</code><span>→ 201 · creates a session</span></li>
                  <li><code>POST /v1/memory/recall</code><span>→ 200 · exact summary back</span></li>
                  <li><code>PUT /v1/memory/update</code><span>→ 200 · change summary / stage</span></li>
                  <li><code>POST /v1/memory/delete</code><span>→ 200 · {"{deleted: true}"}</span></li>
                  <li><code>POST /v1/memory/list</code><span>→ 200 · metadata only, never summaries</span></li>
                  <li><code>POST /v1/auth/token</code><span>→ 201 · mint a user_token</span></li>
                </ul>
                <h3>Encryption, in one line</h3>
                <p>
                  AES-256-GCM, 12-byte random nonce, AAD = tenant_id + user_id. Stored value =
                  base64(nonce ‖ ciphertext ‖ 16-byte GCM tag).
                </p>
                <PackedBar plainBytes={19} />
              </div>
            </div>

            <h3 className="subhead reveal">Audit Trail Logs</h3>
            <p className="section-lead reveal">
              Every store, recall, update, delete and list writes an audit_events row — actor,
              action, outcome, resource, request-id. Sample data — product preview.
            </p>
            <ScrollHint className="audit-table-wrap reveal">
              <div className="scroll-hint-scroll">
                <table className="audit-table">
                  <thead>
                    <tr>
                      <th>Timestamp</th>
                      <th>Action</th>
                      <th>Status</th>
                      <th>AES-256 key</th>
                    </tr>
                  </thead>
                  <tbody>
                    {AUDIT_ROWS.map((r) => (
                      <tr key={r.ts + r.action}>
                        <td className="mono">{r.ts}</td>
                        <td><code>{r.action}</code></td>
                        <td>
                          <span className={`audit-status ${r.outcome === "success" ? "ok" : "err"}`}>{r.outcome}</span>
                        </td>
                        <td className="mono">{r.key}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="panel-label">Sample data — product preview · real action names and outcomes</p>
            </ScrollHint>
          </div>
        </section>

        <section className="section" id="security">
          <div className="wrap">
            <p className="kicker reveal">Security</p>
            <h2 className="reveal">Enterprise-Grade Security</h2>
            <p className="section-lead reveal">
              The real security architecture — what the code does, not what a badge says.
              MemoryBridge is not SOC 2 certified and holds no GDPR certification.
            </p>
            <div className="security-grid">
              <article className="security-card reveal">
                <h3>Encryption at Rest</h3>
                <p>
                  AES-256-GCM + AAD (<code>mb:v1:{"{tenant_id}"}:{"{user_id}"}</code>) on every
                  record. Keys are versioned; new service keys use peppered HMAC-SHA256.
                  Decryption happens server-side on recall — the service holds the
                  keyring, so this is encryption at rest, not zero-knowledge.
                </p>
              </article>
              <article className="security-card reveal">
                <h3>Tenant Isolation &amp; Multi-Tenancy</h3>
                <p>
                  Logical and cryptographic isolation per tenant. Same packed bytes, different
                  AAD → the GCM tag check fails. On the API the lookup itself answers 404.
                </p>
              </article>
              <article className="security-card reveal">
                <h3>Compliance &amp; Auditing</h3>
                <p>
                  Audit-ready logs: every operation records actor, action, outcome and request-id.
                  The tenant foreign key is RESTRICT — deleting a tenant never wipes the trail.
                  Append-only is a code convention, not a database constraint.
                </p>
              </article>
              <article className="security-card reveal">
                <h3>Network Security</h3>
                <p>
                  Cloud-managed on Railway or self-hosted with Docker. Rate
                  limit 120 requests per 60 seconds per tenant (429 + Retry-After); over your
                  plan&apos;s quota the answer is 402, not a surprise bill.
                </p>
              </article>
            </div>

            <h3 className="subhead reveal" id="dashboard">Agent Management Dashboard</h3>
            <p className="section-lead reveal">
              Product preview — sample data. Agent nodes connect through the API to isolated
              memory banks; the inspector shows what a recalled session carries.
            </p>
            <div className="dash-panel reveal">
              <div className="dash-side">
                {DASH_NAV.map((item) => (
                  <button
                    key={item.label}
                    type="button"
                    className={`dash-nav${dashNav === item.label ? " is-active" : ""}`}
                    aria-pressed={dashNav === item.label}
                    onClick={() => setDashNav(item.label)}
                  >
                    {item.icon} {item.label}
                  </button>
                ))}
                <p className="dash-side-note">
                  {DASH_NAV.find((item) => item.label === dashNav)?.blurb}
                </p>
              </div>
              <div className="dash-main">
                <div className="sample-badge sample-badge-row" role="note">
                  <span>
                    ⚠ Sample data — illustrative only. The numbers below (438 agents, 293 ms,
                    3.25k rows, 10 sessions) are invented for this preview. They are not
                    measurements of the live service.
                  </span>
                  <button type="button" className="btn btn-glow btn-sm" onClick={() => openSignup("free")}>
                    Exit Preview / Create Live Workspace
                  </button>
                </div>
                <div className="dash-metrics" aria-label="Dashboard metrics (sample data)">
                  {DASH_METRICS.map((m) => (
                    <div className="dash-metric" key={m.label}>
                      <span>{m.label}</span>
                      <strong>{m.value}{m.unit ? <em> {m.unit}</em> : null}</strong>
                    </div>
                  ))}
                </div>
                <DashboardDiagram />
                <div className="dash-bottom">
                  <div className="dash-inspector">
                    <h4>Agent Memory Inspector</h4>
                    <p className="sample-badge sample-badge-sm" role="note">
                      ⚠ Sample data — illustrative only. These inspector rows are invented
                      examples, not real sessions.
                    </p>
                    <ScrollHint className="audit-table-wrap">
                      <div className="scroll-hint-scroll">
                        <table className="audit-table">
                          <thead>
                            <tr><th>Session / Identity</th><th>Type</th><th>Status</th><th>Timestamp</th></tr>
                          </thead>
                          <tbody>
                            {INSPECTOR_ROWS.map((row, i) => (
                              <tr key={i}>
                                <td><code>{row.session}</code></td>
                                <td>{row.type}</td>
                                <td><span className="audit-status ok">{row.status}</span></td>
                                <td className="mono-dim">{row.time}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </ScrollHint>
                    <div className="inspector-row">
                      <span>Active session</span>
                      <code>sess_9f2c…e71a</code>
                      <span className="audit-status ok">Retrieved</span>
                    </div>
                    <div className="inspector-row">
                      <span>Stage</span>
                      <code>onboarding</code>
                      <span className="mono-dim">updated 2026-11-30 10:02:11Z</span>
                    </div>
                    <div className="inspector-row">
                      <span>Summary</span>
                      <span>“Prefers Farsi docs.”</span>
                      <span className="mono-dim">exact recall · provenance attached</span>
                    </div>
                  </div>
                  <aside className="dash-encryption" aria-label="Encryption status">
                    <h4>Encryption status</h4>
                    <p className="enc-active"><span className="health-dot live" aria-hidden="true" /> Protection active</p>
                    <dl>
                      <div><dt>In transit</dt><dd>TLS 1.3 (HTTPS)</dd></div>
                      <div><dt>At rest</dt><dd>AES-256-GCM + AAD</dd></div>
                      <div><dt>Tenant Isolation</dt><dd>Per-Tenant Keys</dd></div>
                      <div><dt>Audit Logging</dt><dd>Metadata Only</dd></div>
                    </dl>
                    <p className="panel-label">Every record is sealed before it touches Postgres. Audit logs record access metadata only—never memory payloads.</p>
                  </aside>
                </div>
              </div>
            </div>
          </div>
        </section>

        {/* ---------------- zero-config quick start (mockup p4) ---------------- */}
        <section className="section" id="quickstart">
          <div className="wrap">
            <p className="kicker reveal">Quick Start</p>
            <h2 className="reveal">Quick Start</h2>
            <p className="section-lead reveal">Get started in minutes.</p>
            <div className="quick-grid">
              <div className="glass-panel reveal">
                <h3>Instant Setup Checklist</h3>
                <ol className="checklist">
                  <li>
                    <span className="check">✓</span>
                    <div>
                      <b>Create an isolated tenant</b>
                      <p>Sign up — your tenant is isolated from the first call, with its own API key.</p>
                    </div>
                  </li>
                  <li>
                    <span className="check">✓</span>
                    <div>
                      <b>Secure your API key</b>
                      <p>Shown once at signup. Store it in your environment — never in code, never in the audit log.</p>
                    </div>
                  </li>
                  <li>
                    <span className="check">✓</span>
                    <div>
                      <b>Store your first memory</b>
                      <p>One <code>POST /v1/memory/store</code> call, or the Python client from the repo.</p>
                    </div>
                  </li>
                </ol>
              </div>
              <TerminalPanel />
              <div className="sunrise-card reveal">
                <span className="sunrise" aria-hidden="true">
                  <svg viewBox="0 0 120 72" fill="none">
                    <defs>
                      <linearGradient id="sun" x1="0" y1="0" x2="1" y2="1">
                        <stop stopColor="#FDE68A" />
                        <stop offset="0.5" stopColor="#F472B6" />
                        <stop offset="1" stopColor="#6366F1" />
                      </linearGradient>
                    </defs>
                    <circle cx="60" cy="44" r="20" fill="url(#sun)" />
                    <path d="M14 52h92M24 60h72M34 44H10M110 44H86M60 10v10" stroke="#FDE68A" strokeWidth="3" strokeLinecap="round" />
                    <path d="M8 66h104" stroke="#38BDF8" strokeWidth="3" strokeLinecap="round" />
                  </svg>
                </span>
                <h3>Start Fresh / No Friction</h3>
                <p>A clean tenant, a fresh key, no inherited state. Automated, early morning or midnight — the same three steps.</p>
                <span className="pill">Launch in minutes</span>
              </div>
              <div className="deploy-panel reveal">
                <h3>Create Your Tenant</h3>
                <p>Create your tenant and get your API key — no server to configure first.</p>
                <button type="button" className="btn btn-glow btn-lg" onClick={() => openSignup("free")}>
                  Create a free tenant
                </button>
                <p className="panel-label">Opens signup — creates your tenant and API key</p>
              </div>
            </div>
          </div>
        </section>

        {/* ---------------- zero-maintenance connect & release (mockup p5) ---------------- */}
        <section className="section" id="connect">
          <div className="wrap">
            <p className="kicker reveal">Connect &amp; Release</p>
            <h2 className="reveal">Zero-Maintenance Connect &amp; Release</h2>
            <p className="section-lead reveal">Bind your agent to MemoryBridge once, then let it manage itself.</p>
            <h3 className="subhead reveal">Plug, Bind, &amp; Release</h3>
            <div className="pbr-grid">
              <article className="pbr-card reveal">
                <span className="pbr-no">1</span>
                <h3>Connect</h3>
                <p>Copy the client from the repo and add your API key — or call the REST API directly from any language.</p>
                <code className="pbr-code">from memorybridge_client import MemoryBridgeClient</code>
              </article>
              <article className="pbr-card reveal">
                <span className="pbr-no">2</span>
                <h3>Lock</h3>
                <p>Tenant encryption auto-applied — per-tenant AAD, automatic on every store. Nothing to configure, nothing to rotate by hand.</p>
                <span className="pbr-lock" aria-hidden="true">🔒 AES-256-GCM</span>
              </article>
              <article className="pbr-card pbr-release reveal">
                <span className="pbr-no">3</span>
                <h3>Release</h3>
                <p>Your agent runs. Every operation is metered and audited automatically — store, recall, update, delete, list.</p>
                <span className="pbr-release-tag">🚀 Release · Auto-Metered &amp; Audited</span>
              </article>
            </div>

            <h3 className="subhead reveal">Autonomous Sync Dashboard Monitor</h3>
            <div className="glass-panel monitor-panel reveal">
              <div className="monitor-chips">
                <span className="monitor-chip">No servers to run <em>cloud-managed</em></span>
                <span className="monitor-chip">Scheduled backups <em>scripts/backup.py — see BACKUP.md</em></span>
                <span className="monitor-chip">Recall with provenance <em>stage + timestamps on every recall</em></span>
              </div>
              <svg className="monitor-spark" viewBox="0 0 600 80" fill="none" aria-hidden="true">
                <path d="M0 60 C 60 40, 90 70, 150 50 S 240 20, 300 45 S 420 65, 480 35 S 560 30, 600 45" stroke="#38BDF8" strokeWidth="2" />
                <path d="M0 60 C 60 40, 90 70, 150 50 S 240 20, 300 45 S 420 65, 480 35 S 560 30, 600 45 V80 H0 Z" fill="#38BDF8" fillOpacity="0.08" />
              </svg>
              <p className="panel-label">Sync activity — sample illustration · real sync state lives in the audit trail</p>
            </div>

            <h3 className="subhead reveal">Infrastructure Auto-Scale</h3>
            <p className="section-lead reveal">Isolated vaults per tenant — grows with your tenants.</p>
            <div className="vaults-row reveal" aria-label="Isolated storage vaults per tenant">
              {[0, 1, 2].map((i) => (
                <div className="vault-mini" key={i}>
                  <span className="vault-mini-cube" aria-hidden="true">
                    <svg viewBox="0 0 64 64" fill="none">
                      <path d="M32 8 56 20 32 32 8 20Z" fill="#7DD3FC" opacity="0.9" />
                      <path d="M8 20 32 32 32 56 8 44Z" fill="#6366F1" />
                      <path d="M56 20 32 32 32 56 56 44Z" fill="#4F46E5" />
                      <rect x="27" y="36" width="10" height="9" rx="1.5" fill="#E0F2FE" />
                    </svg>
                  </span>
                  <span>Railway / AWS</span>
                  <em>Isolated vault</em>
                </div>
              ))}
            </div>
            <p className="flow-caption reveal">Cybernetic encryption — one vault per tenant, sealed with that tenant&apos;s key.</p>
          </div>
        </section>

        {/* ---------------- final CTA ---------------- */}
        <section className="close-band">
          <div className="wrap">
            <h2>Give your agents a memory.</h2>
            <p className="section-lead">Create a tenant, copy your API key once, and start metering.</p>
            <div className="cta-row">
              <button type="button" className="btn btn-glow btn-lg" onClick={() => openSignup("growth")}>
                Create tenant
              </button>
              <a className="link-quiet" href={REPO_URL}>
                View repository →
              </a>
            </div>
          </div>
        </section>
      </main>

      <footer className="footer">
        <div className="wrap">
          <div className="footer-strip">
            <span>STABILIZING COMMERCIAL v0.4</span>
            <span className="footer-strip-sep">|</span>
            <span>SECURELY CONNECTED</span>
          </div>
          <div className="footer-grid">
            <div className="footer-brand">
              <a className="brand" href="#top">
                <BrandMark />
                MemoryBridge
              </a>
              <p>Encrypted memory persistence for AI companies — tenant-isolated, audit-logged, metered.</p>
            </div>
            <div className="footer-col">
              <h4>Product</h4>
              <ul>
                <li><a href="#architecture">How it works</a></li>
                <li><a href="#security">Security</a></li>
                <li><a href="#pricing">Pricing</a></li>
                <li><a href="#quickstart">Quick start</a></li>
              </ul>
            </div>
            <div className="footer-col">
              <h4>Developers</h4>
              <ul>
                <li><a href="/docs">API reference</a></li>
                <li><a href={CLIENT_URL}>Python client</a></li>
                <li>
                  <button type="button" className="link-quiet" onClick={() => setSheet("api")}>
                    API status
                  </button>
                </li>
                <li><a href={REPO_URL}>GitHub repository</a></li>
              </ul>
            </div>
            <div className="footer-col">
              <h4>Legal</h4>
              <ul>
                <li><a href="#/terms">Terms of Service</a></li>
                <li><a href="#/privacy">Privacy Policy</a></li>
                <li><a href="#/security">Security Disclosure</a></li>
                <li><a href="#/status">System Status</a></li>
                <li><a href={`${REPO_URL}/blob/main/LICENSE`}>Licence — BSL 1.1</a></li>
                <li><a href={`${REPO_URL}/blob/main/SECURITY.md`}>Security policy</a></li>
                <li><a href="/health">/health</a></li>
              </ul>
            </div>
          </div>
          <div className="footer-bottom">
            <span>© {new Date().getFullYear()} MemoryBridge</span>
            <span>BSL 1.1 — own production use free; hosted service for third parties needs a separate agreement.</span>
          </div>
        </div>
      </footer>

      {sheet === "signup" && (
        <Sheet title="Create your MemoryBridge tenant" onClose={() => !busy && setSheet(null)}>
          <p>
            Plan: <strong>{plan.name} — {plan.price} / mo</strong>
            {!stripeEnabled && activePlan !== "free" ? " (card checkout needs Stripe keys on server)" : ""}
            {stripeEnabled && !paidCheckoutEnabled && activePlan !== "free" ? " (paid checkout is temporarily closed; Free signup is open)" : ""}
          </p>
          {result ? (
            <div className="signup-result">
              <p>{result.message}</p>
              <IssuedKeyDisplay apiKey={result.api_key} keyId={result.key_id} recoveryCodes={result.recovery_codes} />
              <p className="key-note">Your API key is shown once. If you lose it, you can get a new one with your Key ID + one recovery code — the old key itself can never come back, and your memories stay untouched.</p>
              {result.checkout_url ? (
                <>
                  <p className="key-note">
                    Your tenant is created, but the {plan.name} plan is not active until payment completes at Stripe.
                  </p>
                  <label className="ack-row">
                    <input
                      type="checkbox"
                      checked={keySaved}
                      onChange={(e) => setKeySaved(e.target.checked)}
                    />
                    <span>I have saved my API key</span>
                  </label>
                  <div className="cta-row">
                    <button type="button" className="btn btn-glow" disabled={!keySaved} onClick={continueToPayment}>
                      Continue to payment
                    </button>
                    <button type="button" className="btn btn-glass" onClick={() => setSheet(null)}>
                      I&apos;ll pay later
                    </button>
                  </div>
                  <p className="key-subnote">
                    Closing this window does not cancel anything and does not lose your key — open signup for the {plan.name} plan again and your key will still be here, waiting for payment.
                  </p>
                </>
              ) : (
                <button type="button" className="btn btn-glow" onClick={() => setSheet(null)}>
                  Done
                </button>
              )}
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
                <button className="btn btn-glow" type="submit" disabled={busy}>
                  {busy ? "Working…" : activePlan === "free" ? "Create free tenant" : "Continue"}
                </button>
                <button className="btn btn-glass" type="button" disabled={busy} onClick={() => setSheet(null)}>
                  Cancel
                </button>
              </div>
            </form>
          )}
        </Sheet>
      )}

      {sheet === "compare" && (
        <Sheet title="Compare all features" onClose={() => setSheet(null)}>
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
                <tr className="group-row"><td colSpan={4}>Memory &amp; usage</td></tr>
                <tr><td>Monthly operations</td><td>1,000</td><td>50,000</td><td>500,000</td></tr>
                <tr><td>Max memories</td><td>100</td><td>10,000</td><td>100,000</td></tr>
                <tr><td>Tenants</td><td>1</td><td>1 per signup</td><td>1 per signup</td></tr>
                <tr className="group-row"><td colSpan={4}>Security — on every plan</td></tr>
                <tr><td>AES-256-GCM encryption</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Tenant isolation</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Append-only audit (code convention)</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Revocable + rotatable API keys</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr className="group-row"><td colSpan={4}>API &amp; operations</td></tr>
                <tr><td>Versioned REST API + Python client</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Usage metering + HTTP 402 limits</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Prometheus metrics + rate limits</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Self-hosting (Docker + Postgres)</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr>
                  <td>{paidCheckoutEnabled ? CHECKOUT_FEATURE_LIVE : CHECKOUT_FEATURE_SOON}</td>
                  <td>—</td>
                  <td>{paidCheckoutEnabled ? "Included" : "Soon"}</td>
                  <td>{paidCheckoutEnabled ? "Included" : "Soon"}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </Sheet>
      )}

      {sheet === "api" && (
        <Sheet title="API status" onClose={() => setSheet(null)}>
          <HealthCheck />
          <p style={{ marginTop: "1rem" }}>
            The hosted API lives at <code>{API_URL}</code>. <code>/health</code> answers
            200 when it is up; <code>/docs</code> is the full API reference.
          </p>
        </Sheet>
      )}

      {sheet === "signin" && (
        <Sheet title="Sign in — with your API key" onClose={() => setSheet(null)}>
          <p>
            MemoryBridge v0.4 has no username-and-password login, and no account
            dashboard to log into. Your tenant is identified by its API key.
          </p>
          <ol className="signin-steps">
            <li>
              <strong>Sign up once</strong> — your API key is shown once, at signup.
              Copy it then; it is never stored in plain text.
            </li>
            <li>
              <strong>Send the key as a header</strong> on every request:{" "}
              <code>X-MemoryBridge-Key: mbs_…</code>
            </li>
            <li>
              <strong>Lost your key?</strong> There is no “forgot password”,
              but a lost key can be replaced: with your Key ID + one recovery
              code you get a new key — the old key itself can never come
              back, and your memories stay untouched.{" "}
              <button type="button" className="link-quiet" onClick={() => setSheet("recovery")}>
                Lost your API key? Recover it →
              </button>
            </li>
          </ol>
          <div className="cta-row">
            <button type="button" className="btn btn-glow" onClick={() => openSignup("free")}>
              Create a tenant (free)
            </button>
            <a className="btn btn-glass" href="/docs" onClick={() => setSheet(null)}>
              Read the API docs
            </a>
          </div>
        </Sheet>
      )}

      {sheet === "recovery" && <KeyRecovery onClose={() => setSheet(null)} />}
    </div>
  );
}
