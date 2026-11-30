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
    features: ["1,000 ops / month", "100 encrypted memories", "Single tenant", "AES-256-GCM on every plan", "Append-only audit"],
    cta: "Start free",
  },
  {
    id: "starter",
    name: "Starter",
    price: "$49",
    blurb: "For products with real users.",
    features: ["50,000 ops / month", "10,000 memories", "Revocable + rotatable API keys", "Stripe checkout", "Everything in Free"],
    cta: "Choose Starter",
  },
  {
    id: "growth",
    name: "Growth",
    price: "$199",
    blurb: "For teams shipping AI to many customers.",
    features: ["500,000 ops / month", "100,000 memories", "Everything in Starter", "Stripe checkout", "Highest quotas in the range"],
    cta: "Choose Growth",
  },
];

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

function utcNow(): string {
  return `${new Date().toISOString().replace("T", " ").slice(0, 19)} UTC`;
}

function estimateTokens(text: string): number {
  return Math.max(1, Math.ceil(text.length / 4));
}

function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <rect width="64" height="64" rx="16" fill="#c24e1b" />
      <path d="M14 34c8-14 28-14 36 0" stroke="#241a10" strokeWidth="4" strokeLinecap="round" />
      <path d="M18 40c6-10 22-10 28 0" stroke="#faf4e8" strokeWidth="3" strokeLinecap="round" opacity=".85" />
      <circle cx="32" cy="24" r="4" fill="#241a10" />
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
      <circle cx="50" cy="50" r="48" fill="none" stroke="#c24e1b" strokeWidth="1.5" />
      <circle cx="50" cy="50" r="26" fill="none" stroke="#241a10" strokeWidth="1" opacity="0.5" />
      <text fill="#241a10" fontSize="10.5" fontFamily="IBM Plex Mono, monospace" letterSpacing="2.5">
        <textPath href="#seal-circle">MEMORYBRIDGE · APPEND-ONLY ·</textPath>
      </text>
      <path d="M38 56c6-10 18-10 24 0" stroke="#c24e1b" strokeWidth="3" fill="none" strokeLinecap="round" />
      <circle cx="50" cy="42" r="3.5" fill="#c24e1b" />
    </svg>
  );
}

/* The vault as a living object: a drawn vault door (SVG). One object,
   carried through the page. phase: idle | sealing | sealed | denied.
   The dial spins while sealing; the door glints when sealed; the whole
   vault shakes and reddens when a wrong tenant is refused. Drawn, not
   WebGL: the idea is three.js / React Three Fiber (MIT), the execution
   is a small SVG so the build stays light and the object never fails
   to load. */
function VaultDoor({ phase }: { phase: "idle" | "sealing" | "sealed" | "denied" }) {
  return (
    <svg className={`vault-door vault-${phase}`} viewBox="0 0 220 220" role="img" aria-label={`Vault door — ${phase}`}>
      <rect x="10" y="10" width="200" height="200" rx="28" fill="#fffdf8" stroke="#d8c9a8" strokeWidth="1.5" />
      <circle cx="110" cy="110" r="78" fill="#f4ead7" stroke="#d8c9a8" strokeWidth="1.5" />
      <circle cx="110" cy="110" r="62" fill="none" stroke="#c9b78f" strokeWidth="1" strokeDasharray="3 5" />
      {[45, 135, 225, 315].map((a) => {
        const rad = (a * Math.PI) / 180;
        const x = 110 + 78 * Math.cos(rad);
        const y = 110 + 78 * Math.sin(rad);
        return <circle key={a} cx={x} cy={y} r="6" fill="#efe3c8" stroke="#c9b78f" strokeWidth="1" />;
      })}
      <g className="vault-dial">
        <circle cx="110" cy="110" r="34" fill="#fffdf8" stroke="#c24e1b" strokeWidth="2" />
        {[0, 60, 120, 180, 240, 300].map((a) => {
          const rad = (a * Math.PI) / 180;
          return <line key={a} x1="110" y1="110" x2={110 + 26 * Math.cos(rad)} y2={110 + 26 * Math.sin(rad)} stroke="#241a10" strokeWidth="2.5" strokeLinecap="round" opacity=".8" />;
        })}
        <circle cx="110" cy="110" r="7" fill="#c24e1b" />
      </g>
      <rect className="vault-glint" x="30" y="18" width="160" height="26" rx="13" fill="#ffe3b3" opacity="0" />
      <text x="110" y="202" textAnchor="middle" fill="#6b5b47" fontSize="9.5" fontFamily="IBM Plex Mono, monospace" letterSpacing="2">
        {phase === "sealed" ? "SEALED · AES-256-GCM" : phase === "denied" ? "ACCESS DENIED · 404" : phase === "sealing" ? "SEALING…" : "VAULT · IDLE"}
      </text>
    </svg>
  );
}

/* Packed value, drawn to scale — from app/security.py: nonce is 12 fresh
   random bytes, AES-GCM appends a 16-byte tag, and the stored value is
   base64(nonce ‖ ciphertext ‖ tag). For a summary of N bytes the packed
   value is 12 + N + 16 bytes, i.e. 4·ceil((28 + N) / 3) base64 chars.
   Segments animate in one by one when `animate` is set (the seal ritual). */
function PackedBar({ plainBytes, animate }: { plainBytes: number; animate?: boolean }) {
  const total = 12 + plainBytes + 16;
  const b64 = 4 * Math.ceil(total / 3);
  const pct = (n: number) => `${((n / total) * 100).toFixed(1)}%`;
  return (
    <div className="packed-bar" aria-label={`Packed value: ${total} bytes, ${b64} base64 characters`}>
      <div className={`packed-segments${animate ? " anim" : ""}`} aria-hidden="true">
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

function GlyphAgent() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <rect x="3" y="4" width="18" height="16" rx="2" /><path d="M6 9l3 2.5L6 14" /><path d="M12 14h5" />
    </svg>
  );
}
function GlyphApi() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <path d="M4 20V10a8 8 0 0 1 16 0v10" /><path d="M9 20v-6h6v6" /><path d="M4 20h16" />
    </svg>
  );
}
function GlyphSeal() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <circle cx="12" cy="12" r="8.5" /><path d="M8.5 12.5c2-3.5 5-3.5 7 0" /><circle cx="12" cy="8.5" r="1" fill="currentColor" stroke="none" />
    </svg>
  );
}
function GlyphDb() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
      <ellipse cx="12" cy="5.5" rx="8" ry="2.8" /><path d="M4 5.5v13c0 1.6 3.6 2.8 8 2.8s8-1.2 8-2.8v-13" /><path d="M4 12c0 1.6 3.6 2.8 8 2.8s8-1.2 8-2.8" />
    </svg>
  );
}
function GlyphAudit() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <path d="M6 3h9l4 4v14H6z" /><path d="M14.5 3v5H19" /><path d="M9 12h6M9 15.5h4" />
    </svg>
  );
}

/* ---------------- bottom sheet (replaces the centred modal) ----------------
   A sheet is a gesture state machine with a spring painted on top.
   Grab handle drags it down to dismiss (past ~25% of height or a fast
   flick); backdrop tap and the close button are the other ways out.
   The page stays visible behind it — that is the whole point. */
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
      <div
        className="sheet"
        ref={sheetRef}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        onClick={(e) => e.stopPropagation()}
      >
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
  { label: "Prefers Farsi docs.", stage: "onboarding", tint: "#e85c2b" },
  { label: "Renewal on 14 March — do not auto-renew.", stage: "billing", tint: "#d9a441" },
  { label: "The user's dog is called Biscuit.", stage: "personal", tint: "#4fae7d" },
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

type VaultPhase = "idle" | "sealing" | "sealed" | "denied";

function DemoVault({ onWhatIsSimulated, onDemoEvent }: { onWhatIsSimulated: () => void; onDemoEvent: (text: string) => void }) {
  const [summary, setSummary] = useState(PRESETS[0].label);
  const [stage, setStage] = useState(PRESETS[0].stage);
  const [entries, setEntries] = useState<DemoEntry[]>([]);
  const [audit, setAudit] = useState<AuditEntry[]>([]);
  const [stored, setStored] = useState<StoredMemory | null>(null);
  const [recalled, setRecalled] = useState<StoredMemory | null>(null);
  const [triedWrong, setTriedWrong] = useState(false);
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [phase, setPhase] = useState<VaultPhase>("idle");
  const [toast, setToast] = useState<string | null>(null);
  const [tilt, setTilt] = useState({ rx: 0, ry: 0 });
  const cancelledRef = useRef(false);
  const touchXRef = useRef<number | null>(null);
  const toastTimerRef = useRef<number | undefined>(undefined);
  const undoRef = useRef<StoredMemory | null>(null);

  useEffect(() => {
    return () => {
      cancelledRef.current = true;
      window.clearTimeout(toastTimerRef.current);
    };
  }, []);

  function nextNo(list: DemoEntry[]): string {
    return `MB-${String(list.length + 1).padStart(3, "0")}`;
  }

  function pushEntry(list: DemoEntry[], entry: Omit<DemoEntry, "no">): DemoEntry[] {
    return [...list, { ...entry, no: nextNo(list) }];
  }

  function showToast(text: string) {
    setToast(text);
    window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => setToast(null), 5000);
  }

  async function storeNow(text: string, stg: string): Promise<StoredMemory | null> {
    const clean = text.trim();
    if (!clean || busy) return null;
    setBusy(true);
    setPhase("sealing"); // optimistic: the card appears sealing immediately
    const preview = await cipherPreview(clean);
    const token = randomSessionToken();
    const created = utcNow();
    const tokens = estimateTokens(clean);
    const plainBytes = new TextEncoder().encode(clean).length;
    const mem: StoredMemory = { sessionToken: token, summary: clean, stage: stg, cipherPreview: preview, tokens, createdAt: created };
    setStored(mem);
    setRecalled(null);
    setPhase("sealed");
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
              shape is the same, the key is not real.
              <PackedBar plainBytes={plainBytes} animate />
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
    onDemoEvent("agent stored a memory");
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
            session_token <b>{current.sessionToken}</b> · stage <b>{current.stage}</b> · {utcNow()}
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
    onDemoEvent("agent recalled a session");
  }

  function wrongTenant() {
    if (!stored || busy) return;
    setTriedWrong(true);
    setPhase("denied");
    window.setTimeout(() => setPhase(stored ? "sealed" : "idle"), 1100);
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
    onDemoEvent("wrong tenant got a 404");
  }

  function deleteNow() {
    if (!stored || busy) return;
    const mem = stored;
    const token = mem.sessionToken;
    setStored(null);
    setRecalled(null);
    setPhase("idle");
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
    // Undo instead of confirm: the delete already happened; one tap brings it back.
    showToast("Memory deleted");
    undoRef.current = mem;
    onDemoEvent("agent deleted a memory");
  }

  function undoDelete() {
    const mem = undoRef.current;
    if (!mem) return;
    undoRef.current = null;
    setStored(mem);
    setPhase("sealed");
    setToast(null);
    onDemoEvent("agent restored a memory");
    setEntries((prev) =>
      pushEntry(prev, {
        dot: "stored",
        title: <>Restored — undo delete</>,
        body: <>The memory card is back in the vault, same session token.</>,
        meta: (
          <>
            session_token <b>{mem.sessionToken}</b> · {utcNow()}
          </>
        ),
      }),
    );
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
    setPhase("idle");
    setToast(null);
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
  const stepSealed = entries.some((e) => e.dot === "sealed");
  const stepRecalled = entries.some((e) => e.dot === "recalled");
  const rail = [
    { key: "store", label: "Store", done: stepStored, active: phase === "sealing" },
    { key: "seal", label: "Seal", done: stepSealed, active: phase === "sealing" },
    { key: "recall", label: "Recall", done: stepRecalled, active: false },
    { key: "audit", label: "Audit", done: audit.length > 0, active: false },
  ];

  function onVaultPointerMove(e: React.PointerEvent<HTMLDivElement>) {
    if (e.pointerType === "touch") return;
    const rect = e.currentTarget.getBoundingClientRect();
    const px = (e.clientX - rect.left) / rect.width - 0.5;
    const py = (e.clientY - rect.top) / rect.height - 0.5;
    setTilt({ rx: -py * 4, ry: px * 4 });
  }

  return (
    <div className="vault" aria-label="Interactive MemoryBridge demo">
      <div className="vault-top">
        <div
          className="vault-object"
          onPointerMove={onVaultPointerMove}
          onPointerLeave={() => setTilt({ rx: 0, ry: 0 })}
          style={{ transform: `perspective(700px) rotateX(${tilt.rx}deg) rotateY(${tilt.ry}deg)` }}
        >
          <VaultDoor phase={phase} />
        </div>
        <div className="vault-intro">
          <p className="vault-kicker">
            <span className="live-dot" aria-hidden="true" /> The vault, live in your browser
          </p>
          <p className="vault-sub">
            Type a memory. Watch it seal. Recall it — and try to steal it from another tenant.
          </p>
          {/* The thread rail: one memory's life as beads on the
              memory thread. The bead travels store → seal → recall
              → audit as the demo runs. */}
          <div className="thread-rail">
            <span className="thread-line" aria-hidden="true" />
            <span
              className="thread-bead"
              aria-hidden="true"
              style={{ left: `${10 + (stepRecalled ? 3 : stepSealed ? 1 : stepStored ? 0 : 0) * 20}%` }}
            />
            <ol className="time-rail" aria-label="One memory's life">
              {rail.map((s, i) => (
                <li key={s.key} className={`rail-block${s.done ? " is-done" : ""}${s.active ? " is-active" : ""}`}>
                  <span className="rail-no">{i + 1}</span> {s.label}
                </li>
              ))}
              <li className={`rail-block rail-wrong${triedWrong ? " is-done" : ""}`}>Wrong tenant</li>
            </ol>
          </div>
          <button type="button" className="link-quiet" onClick={onWhatIsSimulated}>
            What runs here, and what is simulated?
          </button>
        </div>
        <SealStamp />
      </div>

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
            <select id="demo-stage" className="demo-select" value={stage} onChange={(e) => setStage(e.target.value)}>
              <option value="onboarding">onboarding</option>
              <option value="billing">billing</option>
              <option value="personal">personal</option>
              <option value="support">support</option>
            </select>
          </div>
          <div>
            <span className="vault-label">≈ tokens in the prompt</span>
            <div className="token-count">
              ≈ <span className="token-num">{estimateTokens(summary)}</span> tokens{" "}
              <span className="token-note">(chars ÷ 4, estimate)</span>
            </div>
          </div>
        </div>

        {/* Collectible memory cards (CapWords lesson): tap one, it flies into the vault. */}
        <div className="preset-cards" aria-label="Example memories — tap one to collect it">
          {PRESETS.map((p, i) => (
            <button
              key={p.label}
              type="button"
              className={`preset-card${summary === p.label ? " is-picked" : ""}`}
              style={{ "--card-tint": p.tint, transform: `rotate(${(i - 1) * 1.6}deg)` } as React.CSSProperties}
              onClick={() => {
                setSummary(p.label);
                setStage(p.stage);
              }}
            >
              <span className="preset-glyph" aria-hidden="true">
                {p.stage === "onboarding" ? "◐" : p.stage === "billing" ? "▣" : "♥"}
              </span>
              {p.label}
            </button>
          ))}
        </div>

        {/* One heroic button (Detail lesson). Everything else is a secondary chip. */}
        <button
          type="button"
          className="btn btn-hero-run"
          disabled={running || busy}
          onClick={runExample}
        >
          {running ? "Running the example…" : "▶ Run the example"}
        </button>
        <div className="demo-actions">
          <button type="button" className="btn btn-bone" disabled={running || busy || summary.trim().length === 0} onClick={() => storeNow(summary, stage)}>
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
        </div>

        {/* The sealed memory card: the seal ritual. It flips in, locks, glints.
            Swipe right to recall, left to delete (touch); buttons do the same. */}
        {stored && (
          <div
            className={`memory-card is-${phase === "sealing" ? "sealing" : "sealed"}`}
            onTouchStart={(e) => {
              touchXRef.current = e.touches[0].clientX;
            }}
            onTouchEnd={(e) => {
              if (touchXRef.current === null) return;
              const dx = e.changedTouches[0].clientX - touchXRef.current;
              touchXRef.current = null;
              if (dx > 60) recallNow(null);
              else if (dx < -60) deleteNow();
            }}
          >
            <span className="memory-card-lock" aria-hidden="true">
              {phase === "sealing" ? (
                "◌"
              ) : (
                <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
                  <rect x="5" y="11" width="14" height="9" rx="2" />
                  <path d="M8 11V8a4 4 0 0 1 8 0v3" />
                </svg>
              )}
            </span>
            <div>
              <p className="memory-card-text">“{stored.summary}”</p>
              <p className="memory-card-meta">
                {stored.stage} · <code>{stored.sessionToken}</code> · {phase === "sealing" ? "sealing…" : "sealed"}
              </p>
            </div>
            <span className="memory-card-hint">swipe → recall · ← delete</span>
          </div>
        )}

        <div className="ledger" aria-live="polite">
          <div className="ledger-head">
            <span>Ledger — one card per step</span>
            {entries.length > 0 && (
              <button type="button" onClick={reset}>
                Clear ledger
              </button>
            )}
          </div>
          {entries.length === 0 ? (
            <div className="ledger-skeleton" aria-label="Ledger ready">
              <span className="sk" />
              <span className="sk sk-short" />
              <span className="sk" />
              <p>Run the example — the ledger fills itself, one card per step.</p>
            </div>
          ) : (
            entries.map((entry) => (
              <div className={`ledger-card dot-${entry.dot}`} key={entry.no}>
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

      {toast && (
        <div className="undo-toast" role="status">
          {toast}
          <button type="button" onClick={undoDelete}>
            Undo
          </button>
        </div>
      )}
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
        <button type="button" role="tab" aria-selected={tab === "python"} className={`code-tab${tab === "python" ? " is-active" : ""}`} onClick={() => setTab("python")}>
          Python
        </button>
        <button type="button" role="tab" aria-selected={tab === "curl"} className={`code-tab${tab === "curl" ? " is-active" : ""}`} onClick={() => setTab("curl")}>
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

/* Live health check, kept honest but no longer on screen one: it lives
   in the API sheet (footer link) and reports exactly what the fetch says. */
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

/* The architecture story: one pinned, scrubbed walk (GSAP ScrollTrigger
   is the idea; the execution is a sticky panel + IntersectionObserver,
   no new dependency). The beam fills as you travel agent → audit. */
const ARCH_STEPS = [
  { no: "01", glyph: "agent", title: "Your agent", body: "POST /v1/memory/store, recall, update, delete. One header: X-MemoryBridge-Key.", tag: "one header" },
  { no: "02", glyph: "api", title: "MemoryBridge API", body: "Versioned REST at /v1. Rate limit 120 requests per 60 seconds per tenant — over it, 429 + Retry-After. Over your plan's quota, 402 with an upgrade hint.", tag: "429 for speed, 402 for quota" },
  { no: "03", glyph: "seal", title: "AES-256-GCM", body: "The summary is encrypted before it touches Postgres. The AAD — mb:v1:tenant:user — binds each ciphertext to its tenant and user. Keys are versioned.", tag: "sealed, then stored" },
  { no: "04", glyph: "db", title: "PostgreSQL", body: "One table of records: encrypted_content, key_version, session_token_hash. Only hashes of tokens are stored.", tag: "1 database" },
  { no: "05", glyph: "audit", title: "Audit trail", body: "Every store, recall, update and delete writes an event in its own transaction — action, outcome, resource. No bodies, no secrets.", tag: "append-only" },
];

function ArchStory() {
  const [active, setActive] = useState(0);
  const stepRefs = useRef<(HTMLLIElement | null)[]>([]);

  useEffect(() => {
    const obs = new IntersectionObserver(
      (entries) => {
        for (const e of entries) {
          if (e.isIntersecting) {
            const idx = Number((e.target as HTMLElement).dataset.idx);
            setActive(idx);
          }
        }
      },
      { rootMargin: "-45% 0px -45% 0px" },
    );
    stepRefs.current.forEach((el) => el && obs.observe(el));
    return () => obs.disconnect();
  }, []);

  const step = ARCH_STEPS[active];
  const Glyph = step.glyph === "agent" ? GlyphAgent : step.glyph === "api" ? GlyphApi : step.glyph === "seal" ? GlyphSeal : step.glyph === "db" ? GlyphDb : GlyphAudit;

  return (
    <div className="story">
      <div className="story-sticky">
        <div className="story-beam" aria-hidden="true">
          <span style={{ height: `${((active + 1) / ARCH_STEPS.length) * 100}%` }} />
          <span className="story-bead" style={{ top: `${((active + 1) / ARCH_STEPS.length) * 100}%` }} />
        </div>
        <div className="story-now">
          <span className="story-glyph"><Glyph /></span>
          <p className="story-no">{step.no} / 05</p>
          <h3>{step.title}</h3>
          <p>{step.body}</p>
          <span className="node-tag">{step.tag}</span>
        </div>
      </div>
      <ol className="story-steps">
        {ARCH_STEPS.map((s, i) => (
          <li
            key={s.no}
            data-idx={i}
            ref={(el) => {
              stepRefs.current[i] = el;
            }}
            className={`story-step${i === active ? " is-active" : ""}${i < active ? " is-past" : ""}`}
          >
            <span className="story-step-no">{s.no}</span>
            <h4>{s.title}</h4>
            <p>{s.body}</p>
          </li>
        ))}
      </ol>
    </div>
  );
}

/* ---------------- live-activity strip (GitHub lesson) ----------------
   Anonymised ticking feed. Two kinds of lines, both honest: lines the
   visitor's own demo run writes (real, from this browser), and
   clearly-labelled samples generated in the browser every few seconds
   so the strip is alive before the first run. No real tenants, no
   invented metrics — the strip says so on its face. */
type FeedItem = { id: number; text: string; at: number; sample: boolean };

const SAMPLE_FEED = [
  "agent stored 12 memories",
  "agent recalled a session",
  "tenant sealed 4 memories",
  "audit wrote 9 events",
  "agent stored 3 memories",
  "tenant rotated a service key",
];

function ago(at: number, now: number): string {
  const s = Math.max(0, Math.round((now - at) / 1000));
  if (s < 5) return "just now";
  if (s < 60) return `${s}s ago`;
  return `${Math.floor(s / 60)}m ago`;
}

function ActivityFeed({ items, now }: { items: FeedItem[]; now: number }) {
  return (
    <div className="activity-strip" aria-label="Live activity">
      <div className="wrap activity-inner">
        <span className="activity-label">
          <span className="live-dot" aria-hidden="true" />
          <span>Live activity</span>
        </span>
        <div className="activity-items" aria-live="polite">
          {items.map((it) => (
            <span className="activity-item" key={it.id}>
              <span className="act-dot" aria-hidden="true">●</span> {it.text} <time>{ago(it.at, now)}</time>
            </span>
          ))}
        </div>
        <span className="activity-note">Simulated feed — run the demo to add real events</span>
      </div>
    </div>
  );
}

/* ---------------- workflow: Store → Recall → Audit ----------------
   Apple's formula: one visual, one benefit line, two actions each.
   Visuals are REAL product shapes: a real store call, a real recall
   response, a real audit-log excerpt. Every benefit line carries its
   spec one click away. */
function WorkflowSteps() {
  return (
    <div className="workflow-steps">
      <article className="workflow-step reveal">
        <span className="wf-bead" aria-hidden="true">01</span>
        <div>
          <h3>Store it in one call.</h3>
          <p className="wf-benefit">
            Your agent sends a summary. <b>MemoryBridge seals it with AES-256-GCM before it
            touches Postgres</b> — the plaintext never reaches the disk.
          </p>
          <p className="wf-spec">
            <a className="spec-link" href="/docs">Spec: POST /v1/memory/store →</a>
          </p>
          <div className="wf-actions">
            <a className="btn btn-line" href="#vault">Try it in the demo</a>
            <a className="link-quiet" href="/docs">API reference</a>
          </div>
        </div>
        <div className="wf-visual">
          <header>
            <span>POST /v1/memory/store</span>
            <span className="status-pill dark-ok">201</span>
          </header>
          <pre>
            {`curl -X POST $MB_URL/v1/memory/store \\
  -H "X-MemoryBridge-Key: $MB_KEY" \\
  -d '{"user_token": "usr_…", "summary": "Prefers Farsi docs.",
       "stage": "onboarding"}'

→ 201 {"session_token": "ses_…", "stage": "onboarding",
       "summary": "Prefers Farsi docs."}`}
          </pre>
        </div>
      </article>

      <article className="workflow-step reveal">
        <span className="wf-bead" aria-hidden="true">02</span>
        <div>
          <h3>Recall it exactly.</h3>
          <p className="wf-benefit">
            One call brings the same summary back, decrypted — <b>≈ 5 tokens in the prompt,
            not the whole history</b>. Only the tenant that stored it can ask.
          </p>
          <p className="wf-spec">
            <a className="spec-link" href="/docs">Spec: POST /v1/memory/recall →</a>
          </p>
          <div className="wf-actions">
            <a className="btn btn-line" href="#vault">Recall in the demo</a>
            <a className="link-quiet" href="#code">See the code</a>
          </div>
        </div>
        <div className="wf-visual">
          <header>
            <span>POST /v1/memory/recall — response · shape real, values illustrative</span>
            <span className="status-pill dark-ok">200</span>
          </header>
          <pre>
            {"{\n"}
            {"  "}
            <span className="json-key">"session_token"</span>
            {": "}
            <span className="json-str">"ses_9f2c…e71a"</span>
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
        </div>
      </article>

      <article className="workflow-step reveal">
        <span className="wf-bead" aria-hidden="true">03</span>
        <div>
          <h3>Audit every move.</h3>
          <p className="wf-benefit">
            Every store, recall and delete writes one line — <b>action, outcome, resource.
            Never a body, never a secret</b>. A vanished memory is still accounted for.
          </p>
          <p className="wf-spec">
            <a className="spec-link" href={`${REPO_URL}/blob/main/SECURITY.md`}>Spec: audit trail →</a>
          </p>
          <div className="wf-actions">
            <a className="btn btn-line" href="#vault">See the trail in the demo</a>
            <a className="link-quiet" href={`${REPO_URL}/blob/main/SECURITY.md`}>Security policy</a>
          </div>
        </div>
        <div className="wf-visual">
          <header>
            <span>Audit trail — append-only · real actions</span>
            <span>4 events</span>
          </header>
          <div className="audit-lines">
            <div className="audit-line"><b>memory.store</b> · <span className="ok">success</span> · tenant=acme</div>
            <div className="audit-line"><b>memory.recall</b> · <span className="ok">success</span> · tenant=acme</div>
            <div className="audit-line"><b>memory.recall</b> · <span className="no">404 — tenant=other</span></div>
            <div className="audit-line"><b>memory.delete</b> · <span className="ok">success</span> · tenant=acme</div>
          </div>
        </div>
      </article>
    </div>
  );
}

/* ---------------- security: the encryption flow, step by step ----------------
   Round 4's figure, drawn as a journey on the thread: plaintext →
   sealed → packed → row. */
const SEC_FLOW = [
  { no: "1", title: "Plaintext summary", body: "Your agent sends a summary and a stage. Nothing is stored yet." },
  { no: "2", title: "AES-256-GCM + AAD", body: "Sealed with a versioned tenant key. AAD mb:v1:tenant:user binds it to its owner." },
  { no: "3", title: "Packed to base64", body: "base64(nonce ‖ ciphertext ‖ tag) — 12 fresh nonce bytes, a 16-byte tag, every record." },
  { no: "4", title: "Postgres row", body: "Only the packed string, a stage and a key version reach the disk." },
];

function SecurityFlow() {
  return (
    <div className="sec-flow reveal" aria-label="How a memory is encrypted, step by step">
      {SEC_FLOW.map((s) => (
        <div className="sec-step" key={s.no}>
          <span className="sec-bead" aria-hidden="true">{s.no}</span>
          <h4>{s.title}</h4>
          <p>{s.body}</p>
        </div>
      ))}
    </div>
  );
}

/* ---------------- integrations: each one a use case, not a logo wall ---------------- */
const INTEGRATIONS = [
  { name: "Python client", use: "Eleven lines to the first store — a thin wrapper over the versioned REST API." },
  { name: "REST + cURL", use: "Any language that speaks HTTP. Same calls, same shapes, no SDK required." },
  { name: "Docker", use: "Self-host with one script — ./scripts/dev_up.sh — on your own infrastructure." },
  { name: "PostgreSQL", use: "One table of records. Your database, your backups, your network." },
  { name: "Stripe", use: "Card checkout on Starter and Growth; webhooks upgrade the tenant automatically." },
  { name: "Railway", use: "The hosted API runs on Railway — /health answers 200 when it is up." },
  { name: "Prometheus", use: "/metrics out of the box, with rate limits and quotas beside it." },
  { name: "GitHub", use: "Read the client and the docs in the open before you trust a claim." },
];

function IntegrationsBand() {
  return (
    <div className="integ-grid">
      {INTEGRATIONS.map((it) => (
        <div className="integ-chip reveal" key={it.name}>
          <h3>{it.name}</h3>
          <p>{it.use}</p>
        </div>
      ))}
    </div>
  );
}

type SheetKind = "signup" | "compare" | "simulated" | "api" | null;

function Landing() {
  const [activePlan, setActivePlan] = useState<PlanId>("starter");
  const [stripeEnabled, setStripeEnabled] = useState(false);
  const [sheet, setSheet] = useState<SheetKind>(null);
  const [company, setCompany] = useState("");
  const [slug, setSlug] = useState("");
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SignupResult | null>(null);
  const [scrolled, setScrolled] = useState(false);
  const [feed, setFeed] = useState<FeedItem[]>(() => {
    const t = Date.now();
    return [
      { id: 0, text: "agent stored 12 memories", at: t - 2000, sample: true },
      { id: 1, text: "agent recalled a session", at: t - 11000, sample: true },
      { id: 2, text: "audit wrote 9 events", at: t - 26000, sample: true },
    ];
  });
  const [now, setNow] = useState(() => Date.now());
  const feedIdRef = useRef(3);

  /* Scroll reveals (only hide when JS runs) + the activity feed's
     clock and its clearly-labelled sample lines. */
  useEffect(() => {
    document.documentElement.classList.add("js");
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
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    const samples = window.setInterval(() => {
      setFeed((prev) => {
        const text = SAMPLE_FEED[feedIdRef.current % SAMPLE_FEED.length];
        const item: FeedItem = { id: feedIdRef.current, text, at: Date.now(), sample: true };
        feedIdRef.current += 1;
        return [item, ...prev].slice(0, 5);
      });
    }, 9000);
    return () => {
      obs.disconnect();
      window.clearInterval(tick);
      window.clearInterval(samples);
    };
  }, []);

  function pushFeed(text: string) {
    setFeed((prev) => {
      const item: FeedItem = { id: feedIdRef.current, text, at: Date.now(), sample: false };
      feedIdRef.current += 1;
      return [item, ...prev].slice(0, 5);
    });
  }

  useEffect(() => {
    fetch(apiUrl("/v1/billing/config"))
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.stripe_enabled) setStripeEnabled(true);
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
    setResult(null);
    setSheet("signup");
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
        const message = typeof detail === "string" ? detail : detail?.message || "Signup failed. Check details and try again.";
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

  const plan = PLANS.find((p) => p.id === activePlan)!;

  return (
    <div className="site">
      <div className="grain" aria-hidden="true" />
      <header className={`nav-pill${scrolled ? " is-scrolled" : ""}`}>
        <a className="brand" href="#top">
          <BrandMark />
          MemoryBridge
        </a>
        <nav className="nav-links" aria-label="Main">
          <a href="#vault">Demo</a>
          <a href="#workflow">Workflow</a>
          <a href="#architecture">How it works</a>
          <a href="#security">Security</a>
          <a href="#pricing">Pricing</a>
          <a href="/docs">API reference</a>
        </nav>
        <button type="button" className="btn btn-seal btn-sm" onClick={() => openSignup("free")}>
          Start free
        </button>
      </header>

      <main>
        {/* ---------------- hero: buyer + outcome in the first 8 words ---------------- */}
        <section className="hero" id="top">
          <div className="wrap">
            <div className="hero-grid">
              <div>
                <h1 className="hero-title">Encrypted memory for AI agents, recalled exactly.</h1>
                <p className="hero-sub">
                  Your agent stores a summary. The vault seals it with{" "}
                  <span className="nowrap">AES-256-GCM</span>. One call brings
                  it back — for the tenant that stored it, and no one else.
                </p>
                <div className="cta-row">
                  <button type="button" className="btn btn-seal btn-lg" onClick={() => openSignup("free")}>
                    Start free
                  </button>
                </div>
                <p className="hero-note">
                  <span className="tick">✓</span> Free tier · no card · 2-minute setup
                  <a className="link-quiet" href="#vault">Try the live demo ↓</a>
                  <a className="link-quiet" href="#code">See the code →</a>
                </p>
                <div className="hero-thread" aria-hidden="true">
                  <span className="thread-bead" />
                </div>
              </div>
              <div className="hero-visual" aria-label="The vault door, sealed">
                <VaultDoor phase="sealed" />
                <div className="hero-slip">
                  <p className="hero-slip-quote">“Prefers Farsi docs.”</p>
                  <p className="hero-slip-meta">
                    session_token <b>ses_9f2c…e71a</b> · stage <b>onboarding</b>
                    <br />tenant <b>acme</b> · ≈ <b>5 tokens</b> in the prompt · <b>201 · stored</b>
                  </p>
                  <PackedBar plainBytes={19} />
                </div>
              </div>
            </div>

            <div className="proof">
              <div className="proof-hero">
                <strong>
                  ≈5<span className="unit"> tokens</span>
                </strong>
                <span>in the prompt for a recalled summary — not the whole history. (Demo summary, characters ÷ 4.)</span>
              </div>
              <div className="proof-item">
                <strong>256<span className="unit">-bit</span></strong>
                <span>AES-GCM on every record, keys versioned per tenant.</span>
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

        <ActivityFeed items={feed} now={now} />

        {/* ---------------- demo: the vault, live ---------------- */}
        <section className="section demo-section" id="vault">
          <div className="wrap">
            <h2 className="reveal">The vault, live in your browser.</h2>
            <p className="section-lead reveal">
              Type a memory. Watch it seal. Recall it — and try to steal it from another tenant.
              Nothing leaves this page.
            </p>
            <DemoVault onWhatIsSimulated={() => setSheet("simulated")} onDemoEvent={pushFeed} />
          </div>
        </section>

        {/* ---------------- workflow: Store → Recall → Audit ---------------- */}
        <section className="section" id="workflow">
          <div className="wrap">
            <h2 className="reveal">Store. Recall. Audit. In that order.</h2>
            <p className="section-lead reveal">
              The whole product is three moves. Each one is one call, one row, one line in the trail.
            </p>
            <WorkflowSteps />
          </div>
        </section>

        {/* ---------------- architecture: the pinned story ---------------- */}
        <section className="section" id="architecture">
          <div className="wrap">
            <h2 className="reveal">Between your agent and Postgres, five things happen.</h2>
            <p className="section-lead reveal">
              Nothing else sits in the path. No vector database, no graph database, no cache to
              keep in sync — one API, one database, one trail.
            </p>
            <ArchStory />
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

        {/* ---------------- security: encryption flow + editorial ledger ---------------- */}
        <section className="section" id="security">
          <div className="wrap">
            <h2 className="reveal">Don&apos;t take our word for it. Read the trail.</h2>
            <p className="section-lead reveal">
              Every claim below is a figure you can check — in the demo, in the code, in the audit log.
            </p>
            <SecurityFlow />
            <div className="sec-list">
              <div className="sec-row">
                <span className="sec-row-no">01</span>
                <h3>AES-256-GCM seals it</h3>
                <div>
                  <p>Key versioned per tenant, active version v2. Nonce — 12 fresh random bytes, every record. AAD — <code>mb:v1:tenant:user</code>, binding the ciphertext to its owner.</p>
                  <PackedBar plainBytes={19} />
                </div>
              </div>
              <div className="sec-row">
                <span className="sec-row-no">02</span>
                <h3>Wrong tenant gets nothing</h3>
                <div>
                  <p>Same packed bytes, different AAD → the GCM tag check fails. On the API the lookup itself answers 404.</p>
                  <p className="tile-figure"><code>mb:v1:other:user</code> → <span className="fail-mark">decrypt fails, nothing returned</span></p>
                </div>
              </div>
              <div className="sec-row">
                <span className="sec-row-no">03</span>
                <h3>Audit trail, append-only</h3>
                <div>
                  <p>Every store, recall, update and delete writes an event in its own transaction.</p>
                  <div className="audit-lines tile-audit">
                    <div className="audit-line"><b>memory.store</b> · <span className="ok">success</span> · tenant=acme</div>
                    <div className="audit-line"><b>memory.recall</b> · <span className="ok">success</span> · tenant=acme</div>
                    <div className="audit-line"><b>memory.recall</b> · <span className="no">404 — tenant=other</span></div>
                    <div className="audit-line"><b>memory.delete</b> · <span className="ok">success</span> · tenant=acme</div>
                  </div>
                </div>
              </div>
              <div className="sec-row">
                <span className="sec-row-no">04</span>
                <h3>One audit row holds</h3>
                <div>
                  <div className="field-chips">
                    <span>tenant_id</span><span>actor_type</span><span>actor_id</span><span>action</span><span>outcome</span><span>resource_type</span><span>resource_id</span><span>request_id</span><span>created_at</span>
                  </div>
                  <p>Never in a row: <s>a summary</s> · <s>a token</s> · <s>a key</s>.</p>
                </div>
              </div>
              <div className="sec-row">
                <span className="sec-row-no">05</span>
                <h3>Rate limits and size limits</h3>
                <div>
                  <p>120 requests per 60 seconds per tenant, with 429 + <code>Retry-After</code>. Over your plan&apos;s monthly quota the answer is 402, not a surprise bill. Bodies capped at 256 KiB by default.</p>
                </div>
              </div>
              <div className="sec-row">
                <span className="sec-row-no">06</span>
                <h3>Peppered HMAC for every credential</h3>
                <div>
                  <p>User and session tokens, and every newly issued service key, are stored as peppered HMAC-SHA256 hashes (v2). Legacy v1 service keys — plain SHA-256 — still verify, so existing keys keep working.</p>
                  <p className="tile-figure"><code>HMAC-SHA256(pepper, key)</code> → 64 hex chars, stored</p>
                </div>
              </div>
            </div>
            <p className="honest-note">
              <strong>Honest security:</strong> MemoryBridge does not claim SOC 2 or HIPAA
              certification, zero-knowledge encryption, or enterprise SSO — those need a formal
              audit and follow-on design. “Append-only” is a code convention, not a database
              constraint: the API has no path that deletes or rewrites an audit row.
            </p>
          </div>
        </section>

        {/* ---------------- code ---------------- */}
        <section className="section" id="code">
          <div className="wrap">
            <h2 className="reveal">Eleven lines, then it works.</h2>
            <p className="section-lead reveal">The Python client is a thin wrapper over the versioned REST API. Same calls from any language that can do HTTP.</p>
            <div className="code-grid">
              <div>
                <CodeBlock />
                <ul className="code-points">
                  <li>Service keys are durable, revocable and rotatable — one header, one tenant.</li>
                  <li>Only hashes of user and session tokens are stored. Lose a session token and it cannot be recovered from the database.</li>
                  <li><code>update</code>, <code>delete</code> and <code>list_sessions</code> round out the same client.</li>
                </ul>
              </div>
              <div className="deploy-col">
                <div className="deploy-card">
                  <h3>Self-hosted</h3>
                  <p>Docker + PostgreSQL on your own infrastructure. Your keys, your database, your network. Own production use is free under the licence.</p>
                  <div className="term-snippet"><span className="prompt">$ </span>./scripts/dev_up.sh</div>
                </div>
                <div className="deploy-card">
                  <h3>Hosted cloud</h3>
                  <p>The managed API on Railway with Stripe billing. Create a tenant, copy the key once, and start metering.</p>
                  <div className="term-snippet"><span className="prompt">$ </span>curl {API_URL}/health</div>
                </div>
                <button type="button" className="btn btn-line" onClick={() => setSheet("api")}>
                  API status — live check
                </button>
              </div>
            </div>
          </div>
        </section>

        {/* ---------------- pricing ---------------- */}
        <section className="section" id="pricing">
          <div className="wrap">
            <h2 className="reveal">Three plans. The encryption is the same on all of them.</h2>
            <p className="section-lead reveal">
              {stripeEnabled
                ? "Card checkout is live. Create a tenant and pay with Stripe."
                : "Self-serve Free works now. Paid card checkout activates after Stripe keys are set on the server."}
            </p>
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
                      className={`btn ${plan.id === "starter" ? "btn-seal" : "btn-line"} plan-cta`}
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
            <div className="cta-row" style={{ marginTop: "1.2rem" }}>
              <button type="button" className="btn btn-line" onClick={() => setSheet("compare")}>
                Compare all features
              </button>
            </div>

            <div className="integrations" style={{ marginTop: "72px" }}>
              <h3 className="faq-title reveal">Works with your stack.</h3>
              <p className="section-lead reveal" style={{ marginTop: "8px" }}>
                No new platform to adopt — MemoryBridge slots into the tools you already run.
              </p>
              <IntegrationsBand />
            </div>

            <div className="faq" id="faq">
              <h3 className="faq-title">Asked, answered — in the open.</h3>
              <details className="faq-item">
                <summary>What happens when I hit my quota?</summary>
                <p>The API returns HTTP 402 with an upgrade hint. No silent failures, no surprise bills — upgrade the tenant plan and calls resume.</p>
              </details>
              <details className="faq-item">
                <summary>How is my users&apos; memory encrypted?</summary>
                <p>AES-256-GCM, with keys versioned per tenant and additional authenticated data bound to the tenant and user. Only hashes of user and session tokens are stored.</p>
              </details>
              <details className="faq-item">
                <summary>Can I self-host MemoryBridge?</summary>
                <p>Yes — Docker + PostgreSQL, same API, same encryption. Run it on your laptop free, or use the hosted cloud and pay with Stripe.</p>
              </details>
              <details className="faq-item">
                <summary>Do you train models on my data?</summary>
                <p>No. MemoryBridge stores encrypted records and serves them back to your agents. It does not train models on your data.</p>
              </details>
              <details className="faq-item">
                <summary>What does the Free tier actually include?</summary>
                <p>1,000 operations a month, 100 encrypted memories, one tenant — with the same AES-256-GCM encryption, tenant isolation and append-only audit as the paid plans. No card required.</p>
              </details>
              <details className="faq-item">
                <summary>Why is Starter $49 a month?</summary>
                <p>It covers 50,000 operations and 10,000 memories a month, with Stripe checkout. Over your quota the API answers 402 with an upgrade hint — never a surprise bill. If Free covers you, stay on Free.</p>
              </details>
            </div>
          </div>
        </section>

        {/* ---------------- final CTA ---------------- */}
        <section className="close-band">
          <div className="wrap">
            <h2>Give your agents a memory.</h2>
            <p className="section-lead">Create a tenant, copy your API key once, and start metering.</p>
            <div className="cta-row">
              <button type="button" className="btn btn-seal btn-lg" onClick={() => openSignup("growth")}>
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
                <li><a href="#architecture">How it works</a></li>
                <li><a href="#security">Security</a></li>
                <li><a href="#pricing">Pricing</a></li>
                <li><a href="#code">Code</a></li>
              </ul>
            </div>
            <div className="footer-col">
              <h4>Developers</h4>
              <ul>
                <li><a href="/docs">API reference</a></li>
                <li><a href={`${REPO_URL}/blob/main/memorybridge_client.py`}>Python client</a></li>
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
                <li><a href={`${REPO_URL}/blob/main/LICENSE`}>Licence — BSL 1.1</a></li>
                <li><a href={`${REPO_URL}/blob/main/SECURITY.md`}>Security policy</a></li>
                <li><a href={`${REPO_URL}/blob/main/README.md`}>Documentation</a></li>
              </ul>
            </div>
          </div>
          <div className="footer-bottom">
            <span>© {new Date().getFullYear()} MemoryBridge</span>
            <span>BSL 1.1 — own production use free; hosted service for third parties needs a separate agreement.</span>
          </div>
          <p className="footer-credits">
            Type: Fraunces (display serif) and IBM Plex Sans + IBM Plex Mono, SIL Open Font
            License 1.1. Art direction: “Warm Editorial Vault” — warm cream paper, serif
            display, one ember gesture (the vault seal, the one CTA, one key number).
            Buttons are flat pills (Stripe / Raycast pattern, built by hand in CSS — no
            gloss, no raised edge). Motion: two spring tokens (Material 3 Expressive idea,
            MIT sources: Motion, Lenis) + the vault dial spin and seal glint (React Bits /
            Magic UI ideas, MIT, hand-rolled). The memory thread runs through the page —
            hero, demo, workflow, architecture, security. Vault drawn in SVG; the 3D-vault
            idea is three.js / React Three Fiber (MIT).
          </p>
        </div>
      </footer>

      {sheet === "signup" && (
        <Sheet title="Create your MemoryBridge tenant" onClose={() => !busy && setSheet(null)}>
          <p>
            Plan: <strong>{plan.name} — {plan.price} / mo</strong>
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
              <button type="button" className="btn btn-seal" onClick={() => setSheet(null)}>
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
                <button className="btn btn-ghost" type="button" disabled={busy} onClick={() => setSheet(null)}>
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
                <tr><td>Append-only audit</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Revocable + rotatable API keys</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr className="group-row"><td colSpan={4}>API &amp; operations</td></tr>
                <tr><td>Versioned REST API + Python client</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Usage metering + HTTP 402 limits</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Prometheus metrics + rate limits</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Self-hosting (Docker + Postgres)</td><td className="yes">✓</td><td className="yes">✓</td><td className="yes">✓</td></tr>
                <tr><td>Stripe checkout</td><td>—</td><td className="yes">✓</td><td className="yes">✓</td></tr>
              </tbody>
            </table>
          </div>
        </Sheet>
      )}

      {sheet === "simulated" && (
        <Sheet title="What runs here, and what is simulated?" onClose={() => setSheet(null)}>
          <p>
            The demo runs entirely in your browser — nothing leaves this page. Field names,
            endpoints, status codes and audit actions match the real API.
          </p>
          <p>
            The one simulation: the browser has no server key, so the ciphertext shown is a
            local SHA-256 preview of the summary, not a server round-trip. The shape is the
            same; the key is not real. On the real API the summary is encrypted with
            AES-256-GCM before it touches Postgres.
          </p>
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
    </div>
  );
}
