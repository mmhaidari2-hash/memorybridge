import { useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { motion, useReducedMotion } from "motion/react";
import Lenis from "lenis";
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

/* ---------------- code snippets (real API usage, from the README) ---------------- */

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

function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 64 64" fill="none" aria-hidden="true">
      <rect width="64" height="64" rx="14" fill="#1b1a17" />
      <path d="M14 34c8-14 28-14 36 0" stroke="#5b83f0" strokeWidth="4" strokeLinecap="round" />
      <path d="M18 40c6-10 22-10 28 0" stroke="#faf9f6" strokeWidth="3" strokeLinecap="round" opacity=".7" />
      <circle cx="32" cy="24" r="4" fill="#5b83f0" />
    </svg>
  );
}

/* ---------------- motion: one cascade, Linear-style ----------------
   Staggered scroll reveals only — opacity + translateY, ~100ms stagger,
   expo easing. Lenis smooth-scroll base. Both MIT. Reduced motion
   switches everything off (see index.css + the guards below). */

const EASE: [number, number, number, number] = [0.22, 1, 0.36, 1];

function Reveal({
  children,
  delay = 0,
  className,
}: {
  children: ReactNode;
  delay?: number;
  className?: string;
}) {
  const reduceMotion = useReducedMotion();
  if (reduceMotion) {
    return <div className={className}>{children}</div>;
  }
  return (
    <motion.div
      className={className}
      initial={{ opacity: 0, y: 24 }}
      whileInView={{ opacity: 1, y: 0 }}
      viewport={{ once: true, margin: "-80px" }}
      transition={{ duration: 0.7, delay, ease: EASE }}
    >
      {children}
    </motion.div>
  );
}

function useLenis() {
  const lenisRef = useRef<Lenis | null>(null);
  useEffect(() => {
    if (typeof window === "undefined") return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const lenis = new Lenis({ lerp: 0.1 });
    lenisRef.current = lenis;
    let raf = 0;
    const loop = (time: number) => {
      lenis.raf(time);
      raf = requestAnimationFrame(loop);
    };
    raf = requestAnimationFrame(loop);
    const onClick = (event: MouseEvent) => {
      const anchor = (event.target as HTMLElement).closest('a[href^="#"]');
      if (!anchor) return;
      const id = anchor.getAttribute("href");
      if (!id || id === "#") return;
      const target = document.querySelector(id);
      if (target) {
        event.preventDefault();
        lenis.scrollTo(target as HTMLElement, { offset: -72 });
      }
    };
    document.addEventListener("click", onClick);
    return () => {
      cancelAnimationFrame(raf);
      document.removeEventListener("click", onClick);
      lenis.destroy();
      lenisRef.current = null;
    };
  }, []);
}

/* ---------------- hero trace panel: one real job, end to end ----------------
   Field shapes match the real API; values are illustrative and labelled so.
   The code section below shows the real calls. */

function TracePanel() {
  return (
    <div className="trace-stack" aria-label="Example memory trace">
      <div className="trace-panel">
        <div className="trace-head">
          <h3>One memory, end to end</h3>
          <span>Example trace</span>
        </div>
        <div className="trace-step">
          <span className="state-dot stored" aria-hidden="true" />
          <div>
            <h4>
              Stored — <code>POST /v1/memory/store</code>
            </h4>
            <p>
              Summary <b>“Prefers Farsi docs.”</b>, stage <b>onboarding</b>. Encrypted with{" "}
              <b>AES-256-GCM</b> before it touches Postgres.
            </p>
            <p className="trace-meta">
              <span>
                tenant <b>acme</b>
              </span>
              <span>
                key <b>v2</b>
              </span>
              <span>2026-11-30 14:02:11 UTC</span>
            </p>
          </div>
        </div>
        <div className="trace-step">
          <span className="state-dot recalled" aria-hidden="true" />
          <div>
            <h4>
              Recalled — <code>POST /v1/memory/recall</code>
            </h4>
            <p>
              The same summary comes back, decrypted — only for the tenant that stored it. The
              prompt carries <b>≈ 5 tokens</b> of recalled summary, not the whole history.
            </p>
            <p className="trace-meta">
              <span>
                AAD <b>tenant + user</b>
              </span>
              <span>
                session <b>ses_…</b>
              </span>
            </p>
          </div>
        </div>
        <div className="trace-step">
          <span className="state-dot audited" aria-hidden="true" />
          <div>
            <h4>Audited — append-only trail</h4>
            <p>
              <b>memory.store</b> and <b>memory.recall</b> are both logged — action, outcome,
              resource. No secrets, no memory bodies in the log.
            </p>
            <p className="trace-meta">
              <span>
                audit <b>memory.recall · success</b>
              </span>
            </p>
          </div>
        </div>
        <div className="trace-foot">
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
          <p className="trace-note">
            Example trace — the field shapes match the real API; the values are illustrative.
            The real calls are in the code section below.
          </p>
        </div>
      </div>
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
          <p className="eyebrow">{ok ? "Payment" : "Checkout"}</p>
          <h2>{ok ? "Payment received." : "Checkout canceled."}</h2>
          <p className="section-lead">
            {ok
              ? "Stripe confirmed the subscription. Your tenant plan upgrades automatically via webhook. Keep your API key safe."
              : "No charge was made. You can return to pricing and try again anytime."}
          </p>
          <div className="cta-row" style={{ marginTop: "1.4rem" }}>
            <a className="btn btn-accent" href="/#pricing">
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
  useLenis();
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
            <a href="#how">How it works</a>
            <a href="#security">Security</a>
            <a href="#pricing">Pricing</a>
            <a href="/docs">API reference</a>
            <button type="button" className="btn btn-accent btn-sm" onClick={() => openSignup("free")}>
              Start free
            </button>
          </nav>
        </div>
      </header>

      <main>
        {/* ---------------- hero: one real job + one plain pain sentence ---------------- */}
        <section className="hero" id="top">
          <div className="wrap">
            <div className="hero-grid">
              <Reveal>
                <p className="eyebrow">Memory infrastructure for AI agents</p>
                <h1>
                  Your agent answered from last month&apos;s context. <em>Now it won&apos;t.</em>
                </h1>
                <p className="hero-sub">
                  MemoryBridge is the encrypted memory layer for AI agents: store, recall, update
                  and delete user context with tenant isolation, <code>AES-256-GCM</code>{" "}
                  encryption and an append-only audit trail — through one versioned API.
                </p>
                <div className="cta-row">
                  <button type="button" className="btn btn-accent" onClick={() => openSignup("free")}>
                    Start building — free
                  </button>
                  <a className="btn btn-ghost" href="#code">
                    See the code
                  </a>
                </div>
                <p className="hero-note">
                  <span className="dot">●</span> No card required for Free · Self-host or use the cloud
                </p>
                <div className="quickstart">
                  <header>
                    <span>Check the API is up</span>
                    <span className="ok">200 OK</span>
                  </header>
                  <pre>
                    <span className="prompt">$ </span>curl {API_URL}/health{"\n"}
                    {`{"status":"ok"}`}
                  </pre>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <TracePanel />
              </Reveal>
            </div>

            <Reveal className="proof">
              <div className="proof-item">
                <strong>256-bit</strong>
                <span>AES-GCM encryption on every record, keys versioned per tenant.</span>
              </div>
              <div className="proof-item">
                <strong>1</strong>
                <span>Postgres. No graph database, no vector database, no cache stack.</span>
              </div>
              <div className="proof-item">
                <strong>120</strong>
                <span>Requests per 60 seconds, per authenticated key — then a 429, not a bill.</span>
              </div>
              <div className="proof-item">
                <strong>0</strong>
                <span>Secrets stored in the audit log. Actions and outcomes only, never bodies.</span>
              </div>
            </Reveal>
          </div>
        </section>

        {/* ---------------- without / with ---------------- */}
        <section className="section" id="problem">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow">
                <span className="fig">Fig 01</span> — The problem
              </p>
              <h2>Agents that forget are expensive. Agents that remember badly are dangerous.</h2>
              <p className="section-lead">
                Every session starts from zero, so every call re-pays for old history — and a
                shared store lets one customer&apos;s facts leak into another&apos;s answers.
              </p>
            </Reveal>
            <Reveal delay={0.1}>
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
                  <h3>With MemoryBridge</h3>
                  <ul>
                    <li>One call recalls the memory — encrypted, per tenant, per user.</li>
                    <li>Store once, recall on demand — prompts carry what matters, not history.</li>
                    <li>Tenant isolation is structural — users and memories never cross tenants.</li>
                    <li>Every store, recall, update and delete lands in an append-only audit trail.</li>
                  </ul>
                </div>
              </div>
            </Reveal>
          </div>
        </section>

        {/* ---------------- how it works ---------------- */}
        <section className="section" id="how">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow">
                <span className="fig">Fig 02</span> — How it works
              </p>
              <h2>Store. Encrypt. Recall. Audit.</h2>
              <p className="section-lead">
                Four steps, one API. Your agent calls the same endpoints whether it runs on your
                laptop or in production.
              </p>
            </Reveal>
            <div className="steps">
              <Reveal delay={0}>
                <div className="step">
                  <p className="step-num">01</p>
                  <h3>Store</h3>
                  <p>
                    <code>POST /v1/memory/store</code> saves a session summary for a user, under
                    their tenant.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <div className="step">
                  <p className="step-num">02</p>
                  <h3>Encrypt</h3>
                  <p>
                    The summary is encrypted with <code>AES-256-GCM</code> before it touches
                    Postgres — AAD bound to tenant + user.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.2}>
                <div className="step">
                  <p className="step-num">03</p>
                  <h3>Recall</h3>
                  <p>
                    <code>POST /v1/memory/recall</code> returns the decrypted summary — only for
                    the tenant that stored it.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.3}>
                <div className="step">
                  <p className="step-num">04</p>
                  <h3>Audit</h3>
                  <p>
                    Every operation writes an audit event — action, outcome, resource — with no
                    secrets or memory bodies in the log.
                  </p>
                </div>
              </Reveal>
            </div>
          </div>
        </section>

        {/* ---------------- code ---------------- */}
        <section className="section code-section" id="code">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow">
                <span className="fig">Fig 03</span> — Quickstart
              </p>
              <h2>From zero to a recalled memory in eleven lines.</h2>
              <p className="section-lead">
                The Python client is a thin wrapper over the versioned REST API. Same calls from
                any language that can do HTTP.
              </p>
            </Reveal>
            <Reveal delay={0.1}>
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
                    <span className="status-200">200 OK</span>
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
            </Reveal>
          </div>
        </section>

        {/* ---------------- the layer ---------------- */}
        <section className="section" id="product">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow">
                <span className="fig">Fig 04</span> — The layer
              </p>
              <h2>A persistence layer your agents can trust.</h2>
              <p className="section-lead">
                MemoryBridge sits behind your AI app: encrypted memory, tenant isolation, metered
                billing and an audit trail — built in, not bolted on.
              </p>
            </Reveal>
            <div className="layer">
              <Reveal delay={0}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Encryption</span>
                    Bound to who it&apos;s for
                  </h3>
                  <div>
                    <p>
                      Every record is encrypted with AES-256-GCM. Additional authenticated data
                      ties each ciphertext to its tenant and user, and encryption keys are
                      versioned — so a record decrypted under the wrong tenant simply fails.
                    </p>
                    <div className="mini-log">
                      <div>
                        <span className="dim">audit · </span>memory.store <span className="ok">success</span>
                        <span className="dim"> · tenant=acme · key=v2</span>
                      </div>
                      <div>
                        <span className="dim">audit · </span>memory.recall <span className="ok">success</span>
                        <span className="dim"> · tenant=acme · key=v2</span>
                      </div>
                      <div>
                        <span className="dim">audit · </span>memory.recall <span className="deny">403</span>
                        <span className="dim"> · tenant=other · denied</span>
                      </div>
                    </div>
                  </div>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Isolation</span>
                    One tenant per customer
                  </h3>
                  <p>
                    Tenants, users and memories are scoped at the data layer. A service key can
                    only ever see its own tenant — there is no cross-tenant query to get wrong.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.2}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Keys</span>
                    Revoke and rotate
                  </h3>
                  <p>
                    Durable service keys with HMAC-peppered hashes (v2), one-click revoke, and a
                    rotate endpoint that issues a fresh key and kills the old one immediately. A
                    suspended tenant&apos;s keys stop working at once — one call, no data deleted.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.3}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Billing</span>
                    Metered, with honest limits
                  </h3>
                  <p>
                    Every operation is counted against the tenant&apos;s plan. Over quota the API
                    returns HTTP 402 with an upgrade hint — never a silent failure, never a
                    surprise bill. Versioned REST at <code>/v1</code>, Prometheus metrics at{" "}
                    <code>/metrics</code>, rate limits at 120 requests per 60 seconds.
                  </p>
                </div>
              </Reveal>
            </div>
          </div>
        </section>

        {/* ---------------- security: the one dark band ---------------- */}
        <section className="section dark-band" id="security">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow">
                <span className="fig">Fig 05</span> — Security
              </p>
              <h2>Security that survives a sales call.</h2>
              <p className="section-lead">
                Designed so you can answer the hard questions from AI buyers without hand-waving —
                because the answers are in the code, not in a slide.
              </p>
            </Reveal>
            <div className="layer">
              <Reveal delay={0}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Encryption</span>
                    AES-256-GCM, tenant + user AAD
                  </h3>
                  <p>
                    Plaintext summaries never reach the database. Encryption keys are versioned,
                    and each record&apos;s authenticated data binds it to its tenant and user.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Credentials</span>
                    Peppered HMAC for every credential
                  </h3>
                  <p>
                    User and session tokens and service keys are stored as peppered HMAC-SHA256
                    hashes (v2). Tokens are never stored in a recoverable form.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.2}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Audit</span>
                    Audit without the secrets
                  </h3>
                  <p>
                    Audit events record what happened and to what — never a secret, never a memory
                    body. The trail is append-only and independent of the business transaction.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.3}>
                <div className="layer-row">
                  <h3>
                    <span className="card-label">Limits</span>
                    Rate limits and size limits
                  </h3>
                  <p>
                    120 requests per 60 seconds per authenticated key, with 429 + Retry-After.
                    Request bodies are size-limited; security headers are set on every response.
                  </p>
                </div>
              </Reveal>
            </div>
            <Reveal delay={0.1}>
              <p className="honest-note">
                <strong>Honest security:</strong> MemoryBridge does not claim SOC 2 or HIPAA
                certification, zero-knowledge encryption, or enterprise SSO — those need a formal
                audit and follow-on design. What it does claim is in the code above, and the audit
                log is yours to inspect.
              </p>
            </Reveal>
          </div>
        </section>

        {/* ---------------- deployment ---------------- */}
        <section className="section" id="deploy">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow">
                <span className="fig">Fig 06</span> — Deployment
              </p>
              <h2>Self-host it, or use the cloud. Same API.</h2>
              <p className="section-lead">
                Your data stays yours either way. Full database backups travel with you — the same
                API, the same encryption, wherever it runs.
              </p>
            </Reveal>
            <div className="deploy-grid">
              <Reveal delay={0}>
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
              </Reveal>
              <Reveal delay={0.1}>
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
              </Reveal>
            </div>
          </div>
        </section>

        <hr className="accent-strip" aria-hidden="true" />

        {/* ---------------- pricing ---------------- */}
        <section className="section" id="pricing">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow">
                <span className="fig">Fig 07</span> — Pricing
              </p>
              <h2>Pick a plan. Start charging.</h2>
              <p className="section-lead">
                {stripeEnabled
                  ? "Card checkout is live. Create a tenant and pay with Stripe."
                  : "Self-serve Free works now. Paid card checkout activates after Stripe keys are set on the server."}
              </p>
            </Reveal>
            <Reveal delay={0.1}>
              <div className="plan-grid" role="listbox" aria-label="Pricing plans">
                {PLANS.map((plan) => {
                  const selected = plan.id === activePlan;
                  return (
                    <div
                      key={plan.id}
                      role="option"
                      aria-selected={selected}
                      className={`plan${selected ? " is-active" : ""}`}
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
            </Reveal>

            <Reveal delay={0.1}>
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
            </Reveal>

            <div className="faq" id="faq">
              <Reveal delay={0}>
                <div className="faq-item">
                  <h3>What happens when I hit my quota?</h3>
                  <p>
                    The API returns HTTP 402 with an upgrade hint. No silent failures, no surprise
                    bills — upgrade the tenant plan and calls resume.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <div className="faq-item">
                  <h3>How is my users&apos; memory encrypted?</h3>
                  <p>
                    AES-256-GCM, with keys versioned per tenant and additional authenticated data
                    bound to the tenant and user. Only hashes of user and session tokens are stored —
                    lose a session token and it cannot be recovered from the database.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <div className="faq-item">
                  <h3>Can I self-host MemoryBridge?</h3>
                  <p>
                    Yes — Docker + PostgreSQL, same API, same encryption. Run it on your laptop free,
                    or use the hosted cloud and pay with Stripe.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <div className="faq-item">
                  <h3>Do you train models on my data?</h3>
                  <p>
                    No. MemoryBridge stores encrypted records and serves them back to your agents. It
                    does not train models on your data.
                  </p>
                </div>
              </Reveal>
              <Reveal delay={0.1}>
                <div className="faq-item">
                  <h3>What does the Free plan include?</h3>
                  <p>
                    1,000 API operations a month, 100 encrypted memories, one tenant — no card
                    required.
                  </p>
                </div>
              </Reveal>
            </div>
          </div>
        </section>

        {/* ---------------- final CTA ---------------- */}
        <section className="close-band">
          <div className="wrap">
            <Reveal>
              <p className="eyebrow" style={{ textAlign: "center" }}>
                Next step
              </p>
              <h2>Give your agents a memory.</h2>
              <p className="section-lead">
                Create a tenant, copy your API key once, and start metering. When Stripe is
                configured, paid upgrades go through Checkout automatically.
              </p>
              <div className="cta-row">
                <button type="button" className="btn btn-accent" onClick={() => openSignup("growth")}>
                  Create tenant
                </button>
                <a className="btn btn-ghost" href={REPO_URL}>
                  View repository
                </a>
              </div>
            </Reveal>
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
                  <a href="#how">How it works</a>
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
            Motion: Lenis 1.3.29 + Motion 14.14.0, both MIT. Type: Fraunces, Source Sans 3 and
            JetBrains Mono, all SIL Open Font License 1.1.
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
                <button type="button" className="btn btn-accent" onClick={() => setSignupOpen(false)}>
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
                  <button className="btn btn-accent" type="submit" disabled={busy}>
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
