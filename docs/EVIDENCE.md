# MemoryBridge — Public Evidence Pack

**Status: live. Free tier open. Paid checkout: gated — see the
10 December 2026 auditor-round addendum below (checkout was proven
live 6 Dec 2026, §8; it reopens only after the billing safeguards
there are complete).** **Compiled:** 7 December 2026, from the
test reports listed in Sources. **Live site:**
https://memorybridge-api-production.up.railway.app/ **Repo:**
https://github.com/mmhaidari2-hash/memorybridge

## Addendum — 10 December 2026: external auditor round

An external auditor reviewed the 10 Dec bundle and returned a
serious operational-gap verdict. Every finding was re-verified
against the code and the live service; all six were confirmed.
Fixes and their state:

| Finding | Fix | State |
| --- | --- | --- |
| Webhook recovery sweeper never started in production | Lifespan wiring + regression test that boots the real lifespan (PR #53) | Built, tested; production boot-log proof follows merge |
| `charge.refunded` / `charge.dispute.created` not subscribed on the live webhook | Subscribe before the first real purchase | Owner sign-in step pending; no real purchase until done |
| Paid checkout open without the recovery net ("keeping the gateway open is wrong") | Paid-checkout gate `PAID_CHECKOUT_ENABLED`, default closed (PR #56); site copy follows the gate flag | Built, tested |
| `public-verify` returned HTTP 500 on decrypt failure | Structured `unverifiable` verdict, 200, on public + authed verify (PR #54) | Built, tested (corrupted-ciphertext negative tests) |
| `TOKEN_HASH_PEPPER` unset; setting it late would break stored hashes | Dual pepper lookup + opportunistic rehash (PR #55) | Built, tested; owner sets the env value after merge |
| Migration drift: bundle at 0014, live DB at 0013 | Fresh verified backup, then in-service migration 0014, then a live quota probe (fill to 402, delete frees quota) | In progress 10 Dec |
| `.zip` bundle blocked line-by-line review | Round-2 bundle as plain reviewable text with a finding→fix map | After the proofs above |

HMAC receipts remain symmetric (operator forgery is not excluded) —
disclosed on the /verify page and here; key rotation/revocation
(#47) and the audit hash chain (#49) are rebuilt after this chain.
BSL 1.1 is unreviewed by a lawyer (owner decision, parked until
first income); the repository is public.

This document states only what MemoryBridge's tests actually proved. Every
number below traces to a source file named in Sources. Where a claim has not
been tested, it is listed under "Not proven" instead of being promised.

## Verdicts in one table

| Question | Verdict | Basis |
| --- | --- | --- |
| Can I try it free? | ✅ **GO — free tier open** | Live signup verified 7 Dec 2026 |
| Can thousands of users rely on it? | ✅ **GO on the measured evidence** | Postgres load re-run, 2 Dec 2026 (see the caveat on which code it measured) |
| Can I buy a paid plan? | ⏸ **GATED — checkout proven live 6 Dec, temporarily closed 10 Dec** | Live Stripe checkout URLs for both paid plans, 6 Dec 2026 (§8); no completed card purchase yet; gate reopens after the auditor-round safeguards (addendum above) |
| Does it remember exactly? | ✅ **Proved byte-exact** | Five-company simulation, 7 Dec 2026: 79/79 sampled recalls byte-identical (§7) |
| Can I prove a memory wasn't changed? | ✅ **Signed receipts, publicly verifiable** | Receipts live since 6 Dec 2026; public verify + sample receipt (§6) |

## How to verify this yourself (2 minutes, no account needed)

```
curl -s https://memorybridge-api-production.up.railway.app/health
# {"status":"ok"}

curl -s https://memorybridge-api-production.up.railway.app/v1/billing/config
# {"stripe_enabled":true,"paid_checkout_enabled":false,...}
# (paid_checkout_enabled is true only while card checkout is open)

curl -s -o /dev/null -w '%{http_code}\n' https://memorybridge-api-production.up.railway.app/terms
# 200
```

Then open https://memorybridge-api-production.up.railway.app/verify ,
click "Try the sample receipt" — it returns `valid`. Flip one hex digit
of the signature and verify again — it returns `tampered`.

The repo is public under the Business Source License 1.1 (converts to
Apache 2.0 on 2030-11-30). The full test suite runs in CI on every PR;
the latest merged head ran **478 passed / 3 skipped on PostgreSQL**
(7 Dec 2026), CI 4/4 green.

---

## PROVEN — what the tests actually showed

### 1. Exact recall: memories come back byte-for-byte

- **Five-company simulation, 7 Dec 2026 (live API): 79/79 sampled recalls
  byte-exact** — see §7 for the full run.
- **Dogfood, 2 Dec 2026 (live API): 6/6 memories recalled byte-exact.** Six
  real project memories (Persian + English, two of them 246 and 263 words
  long) were stored and recalled with identical bytes:
  891/891, 1400/1400, 816/816, 593/593, 1561/1561, 1224/1224 UTF-8 bytes.
  An update round-tripped exactly too (1024 bytes). List returns metadata
  only — no summary leak. Delete verified (recall → 404, list shrinks).
  Metering reconciled exactly (16/16 ops, 5/5 memories).
  *Source: hard-test-3/REPORT.md § "Customer journey + dogfood"*
- **Customer journey on the live API, 2 Dec 2026: 72/72 steps PASS**
  (54 journey steps across 3 Free tenants + 11 cross-tenant checks +
  7 signup-validation checks). Persian summaries byte-identical.
  Wrong-tenant recall / update / delete / list all return 404 with zero
  leakage.
  *Source: hard-test-3/REPORT.md*
- MemoryBridge stores **text memories only, with provenance** (tenant,
  timestamp, audit trail). It does **exact recall, not semantic search** —
  there is no embedding or vector search in the product. That is a design
  fact, not a hidden limitation: see "Not proven".

### 2. Idempotency: a retried store never duplicates

- Replaying a store with the same `Idempotency-Key` and payload returns
  the original response (201, same session) — verified local **and** live.
  Same key + different payload → 409. 20 simultaneous identical stores →
  exactly 1 row.
  *Source: hard-test-3/REPORT.md (Q7 CLOSED)*
- Re-verified in the 7 Dec simulation: identical retry returned the same
  session (no duplicate); conflicting retry → 409 with a clear body.

### 3. Rate limiting and failed-auth protection work on live

- **Failed-auth limit (live, reproduced twice): exactly 20×401, then 429s**
  with `Retry-After`. One keep-alive connection; naive probes that rotate
  IPs measure the proxy, not the product.
  *Source: hard-test-3/REPORT.md (S3 CLOSED)*
- **Per-tenant burst (live): 140 requests → 118×200, 22×429 with
  `Retry-After`, 0×5xx**, recovery to first 200 at ~45 s.
  *Source: hard-test-3/REPORT.md*
- **Concurrency guard is exact and fast:** at most 60 requests admitted;
  every checked guard 503 carried `Retry-After: 3` (78/78 in round 3;
  440/440 in the Postgres raw probe, guard 503s at p50/p95 227/229 ms).
  *Source: hard-test-3/REPORT.md (Q5) + postgres-load/REPORT.md*

### 4. Audit trail: nothing silently lost

- **Shutdown drain (shallow queue): 74 client 200s vs 74 audit rows, gap
  0**, audit-failure counter 0.0, clean exit in 6.3 s.
  *Source: hard-test-3/REPORT.md (Q2b CLOSED)*
- Every 402 (quota rejection) writes one audit row. 404 / 401-attributable
  / 402 outcomes are all audited. The audit-failure counter stayed **0.0**
  through the entire Postgres load run; **0 ERROR / Traceback lines** in
  the server log; stored memories reconciled exactly (**5,539 = 4,889
  load stores + 650 warmup stores**).
  *Source: hard-test-3/REPORT.md + postgres-load/REPORT.md*

### 5. Load: the Postgres ceiling (local Postgres, read the caveat)

Run 2 Dec 2026, 04:08–04:21 GMT, main `2640100`, local PostgreSQL 16.14
(**not** production PostgreSQL 18.7 — see caveat below). XFF-aware harness,
valid keys only, mix 50% recall / 30% store / 20% list, 200 seeded Free
tenants, production-default limits.

| Run | Requests | Throughput | 500s | 503s | Notes |
| --- | --- | --- | --- | --- | --- |
| c=50 sustained 300 s | 13,165 | 43.8 req/s | **0** | 0 | p50 ~1.06 s |
| c=100, 60 s | 2,978 | 48.6 req/s | **0** | 1,383 | first errors here, all retryable 503s |
| c=500, 60 s | 2,871 | 41.0 req/s | **0** | 1,282 | + 1×402 (honest quota metering) |
| c=500 raw-socket probe | 500 | — (1.74 s) | **0** | 440 | exactly 60 admitted (= the guard bound) |

- **Zero 500s in 18,014 timed requests + 500 raw-probe requests
  (18,514 total).**
- **`/health` stayed responsive through the c=500 burst: 75/75×200,
  p50 47 ms, max 1.2 s.**
- Round 3's two High findings (H1: SQLite `database is locked` → 500;
  H2: latency collapse to 8.2 req/s, p50 ~5 s) **do not reproduce on
  Postgres — closed as SQLite-scoped.** M2 (`/health` unresponsive >15 s)
  also does not reproduce.
  *Source: hard-test-3/postgres-load/REPORT.md*
- **Caveat — read this before quoting the numbers:** the run used local
  PostgreSQL 16.14 on a shared VM (1.5-CPU cell, harness and server
  sharing it), not production PostgreSQL 18.7, and it measured main
  `2640100` — before PRs #30–#39 were merged. No load re-run has been
  done at the current head. At c=500 the httpx-measured latencies are
  client-saturated; the raw-socket probe is the server-side number.
  A clean server-side *store* latency at c=500 was not isolated.

### 6. Provable memory: signed receipts + public verification

Live since 6 Dec 2026 (PRs #35–#37; `superseded` verdict added 7 Dec,
PR #39).

- Every successful store/update returns a **signed receipt**: SHA-256 of
  the plaintext summary + HMAC-SHA256 over a canonical string binding
  key version, tenant, user, memory id, content hash and issue time.
  Receipts persist with the record and return on recall.
- **Public verification without an account:** `POST /v1/memory/public-verify`
  (and the /verify page) checks a presented receipt against the stored
  content. Verdicts: `valid` (genuine, content unchanged), `superseded`
  (genuine receipt, memory updated since — it still proves the
  issuance-time content), `tampered` (signature invalid, or content
  changed under its own current receipt), `no_receipt`, `key_unknown`.
  Unknown memory ids and receipt-less records return the identical
  `no_receipt` body (no existence oracle); responses never carry content.
- **Honest limits** (also on the /verify page): a receipt attests to
  storage, not authorship or truth; it detects tampering by someone
  *without* the signing key — a fully compromised server (key + DB) can
  rewrite both; HMAC is symmetric, so a receipt cannot prove to a third
  party *which* key-holder signed; memories stored before receipts
  existed have none; a hash of a short predictable summary can be
  dictionary-guessed.
- The sample receipt on /verify is a real receipt issued by the live
  server (re-issued on live 6 Dec 2026; verified `valid` again 7 Dec).

### 7. Five-company simulation (live, 7 Dec 2026)

Five realistic virtual companies ran as isolated tenants on the
production API — a café, a dental clinic, an e-commerce shop, a plumbing
firm, a tutoring center — with realistic small-business data (synthetic,
no real customer data). **558 API calls, 0 transport retries, 0
anomalies.**

| Measurement | Result |
| --- | --- |
| Byte-exact recalls (sampled) | **79 / 79** (incl. Persian, emoji, newlines, a 5,000-char note, leading/trailing spaces) |
| Receipt coverage | **304 / 304 stores (100%)** |
| Authed verify / public verify | **28 / 28** · **26 / 26** (incl. expected-tampered cases) |
| Tamper detection | signature flip → tampered; altered-text hash → tampered |
| Isolation | **0 leaks** in 7 probes (cross-user, cross-user list, cross-tenant ×2, wrong key ×3) |
| Quota | exactly **100 / 115** stores accepted; first 402 at attempt 101; reads + updates unaffected at cap |
| Idempotency | retry → same session; conflicting retry → 409 |
| List paging | 12 memories at page 5 → 5+5+2, 0 duplicates |
| Latency (client-side) | store p50 517–555 ms; recall p50 483–553 ms |

Self-scored **8.5/10** (exactness 10, receipts 10, isolation 10, updates
9, limits honesty 9, error clarity 8, speed 7, real-business readiness
7). The two real bugs the run found (a PUT-only update endpoint; a 422
echoing a 100 KB payload) were fixed, merged and re-verified live the
same day (PR #38). The `superseded` verdict and the clearer 402 message
followed from the same run (PR #39).

*Source: company-sim-2026-12-07/RESULTS.md*

### 8. Paid selling: checkout proven live

- **6 Dec 2026:** live Stripe checkout verified end-to-end at checkout
  creation: `GET /v1/billing/config` → `stripe_enabled:true`; Starter
  ($49/mo) and Growth ($199/mo) signups return real `cs_live_…` checkout
  URLs (HTTP 201). A live webhook destination is registered for
  checkout/subscription/invoice events. No payment was made during
  verification.
- **Not yet proven:** a completed real card purchase activating a plan
  via webhook (proven by test suites, not yet by a paying customer), and
  payouts (the payout bank account is not yet connected; funds would sit
  in the Stripe balance until it is).

### 9. Key recovery: a lost key can be replaced (never recovered)

Merged 2 Dec 2026 (PR #33); migration `0011` confirmed on the live
database 3 Dec 2026.

- Signup shows the tenant's `key_id` and issues **8 one-time recovery
  codes**. The server stores **only HMAC-SHA256 hashes** of the codes —
  the same key can never come back; recovery is a secure **re-issue**
  and memories are untouched.
- 3 steps: (1) identify with slug + key_id — unknown slug/key, revoked
  key or inactive tenant all return the **identical 404** (no oracle);
  (2) prove with one code — it burns on use, 5 wrong attempts →
  **15-minute lock** (429); (3) confirm + **24-hour delay** — the old key
  keeps working, the owner can cancel; after 24 h, `complete` revokes
  the old key and issues a new key + 8 fresh codes in one transaction.
  Everything is written to the audit trail.
- Verified: **live local probe 35/35 steps**; CI on the PR head: **419
  passed / 3 skipped, 97.52% coverage, 4/4 jobs green**. Live functional
  probe returns the designed 404, not a 500.
  *Source: phase-b-b6-keyrecovery/REPORT.md*
- **Honest limit:** there is **no email notification** — no mail sender
  exists in the codebase. A recovery request is visible only via the
  audit event and the status endpoint.

### 10. Test depth and security hygiene

- **Hard test round 3 (2 Dec 2026): 0 Critical · 2 High · 2 Medium · 6
  Low · 3 Info = 13 findings.** Both Highs were SQLite-scoped (see §5).
  *Source: hard-test-3/REPORT.md*
- **Dependencies: pip-audit 0 vulnerabilities across 35 dependencies**
  (18 CVEs → 0 after upgrades).
  *Source: hard-test-3/REPORT.md (S2 CLOSED)*
- **Full suite at the current head: 478 passed / 3 skipped on
  PostgreSQL** (7 Dec 2026, PR #39 head; SQLite 475/6, web Vitest 47,
  hard checks 5/5, CI 4/4 green).
- `/redoc` renders fully on live. `/terms` returns 200. Live `/health`
  200, free signup 201, sample receipt `valid` — re-verified 7 Dec 2026.

---

## NOT PROVEN / LIMITS — read before you pay or rely on this

1. **No completed real card purchase yet.** Checkout creation is proven
   live (§8); plan activation by a real payment is proven by test
   suites only. Payouts await a connected bank account.
2. **0 real customers.** No production users, no paying users, no
   external testimonials. 0 stars / 0 forks on the repo (as of 2 Dec
   2026).
3. **Load numbers are local, not production.** The Postgres numbers were
   measured on local PostgreSQL 16.14 on a small shared VM, at main
   `2640100` — not on production PostgreSQL 18.7, not at the current
   head, and not under real-world traffic. There is **no
   production-scale load proof**. Per-request latency on live measured
   ~0.5 s p50 in the 7 Dec simulation — usable, not snappy.
4. **No semantic search, no discovery.** MemoryBridge does exact recall
   with provenance. Recall needs the exact session/memory id; it cannot
   find "something like" a memory. If you need vector/semantic search,
   this is not that product.
5. **Key recovery at scale is untested.** The 35/35 probe was local,
   plus one live functional probe. No real customer has used recovery,
   and there is no email notification (see §9).
6. **No audit-read endpoint and no tenant self-delete yet.** Audit rows
   are written, but there is no API for a tenant to read its own audit
   trail, and a tenant cannot delete itself through the API.
7. **No real `TOKEN_HASH_PEPPER` is set in production yet.** Key hashing
   currently falls back to a pepper derived from the encryption key.
   Dual lookup (PR #55) means setting the real pepper breaks no
   stored hash: legacy-pepper rows keep verifying and rehash on use.
8. **Legal pages are drafts pending lawyer review** (BSL 1.1 licence,
   /terms, /privacy, /security). The site explicitly states it is NOT
   SOC 2 certified and holds no GDPR certification.
9. **Operations are young.** Weekly verified backups run (enabled 6 Dec
   2026) but are a single unencrypted copy; no alerting yet; single
   worker deployment. Operational hardening is planned, not done.

## Pricing

Free $0/month (100 memories, 1,000 ops) · Starter $49/month (10,000
memories, 50,000 ops) · Growth $199/month (100,000 memories, 500,000
ops). Paid checkout was proven live 6 Dec 2026 and is temporarily
gated closed (10 Dec addendum above); the free tier needs no card.

---

## Sources

| Claim area | Source file | Date |
| --- | --- | --- |
| Round-3 verdicts, journey, dogfood, findings | `~/workspace/memorybridge-work/hard-test-3/REPORT.md` | 2 Dec 2026 |
| Postgres load re-run | `~/workspace/memorybridge-work/hard-test-3/postgres-load/REPORT.md` | 2 Dec 2026 |
| Key recovery build + verification | `~/workspace/memorybridge-work/phase-b-b6-keyrecovery/REPORT.md` | 2 Dec 2026 |
| Receipts + public verify builds | `~/workspace/memorybridge-work/provable-memory/REPORT.md`, `~/workspace/memorybridge-work/public-verify/REPORT.md` | 4–5 Dec 2026 |
| Paid checkout live proof (C-03) | `~/workspace/memorybridge-work/c03-probe/STATUS.md` | 6 Dec 2026 |
| Five-company simulation | `~/workspace/memorybridge-work/company-sim-2026-12-07/RESULTS.md` | 7 Dec 2026 |
| Merges, migrations, live probes | `~/workspace/memorybridge-phase3-merge-final-2026-11-29.md` §64–§83 | 2–7 Dec 2026 |
| Live state right now | `curl` of /health, /v1/billing/config, /terms, /redoc + sample public-verify | 7 Dec 2026 |

*Prepared 7 Dec 2026 (v2). If the live site ever disagrees with this
document, the live site wins — please tell us.*
