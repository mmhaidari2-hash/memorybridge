# MemoryBridge — Public Evidence Pack

**Status: free beta. Not for sale yet.**
**Compiled:** 4 December 2026, from the test reports listed in Sources.
**Live site:** https://memorybridge-api-production.up.railway.app/
**Repo:** https://github.com/mmhaidari2-hash/memorybridge

This document states only what MemoryBridge's tests actually proved. Every
number below traces to a source file named in Sources. Where a claim has not
been tested, it is listed under "Not proven" instead of being promised.

## Verdicts in one table

| Question | Verdict | Basis |
|---|---|---|
| Can I try it free? | ✅ **GO — free beta** | Hard test round 3, 2 Dec 2026 |
| Can thousands of users rely on it? | ✅ **GO on the measured evidence** | Postgres load re-run, 2 Dec 2026 (see the caveat on which code it measured) |
| Can I buy a paid plan? | ❌ **NO-GO — paid selling is closed** | Stripe is still blocked (see "Not proven") |
| Does it remember exactly? | ✅ **Proved byte-exact** | Dogfood: 6/6 memories recalled byte-exact |

## How to verify this yourself (2 minutes, no account needed)

```bash
curl -s https://memorybridge-api-production.up.railway.app/health
# {"status":"ok"}

curl -s https://memorybridge-api-production.up.railway.app/v1/billing/config
# {"stripe_enabled":false,"public_plans":["free","starter","growth"],"signup_enabled":true}
# stripe_enabled:false is the honest current state: paid signup is disabled
# until the Stripe key is fixed. Free signup works.

curl -s -o /dev/null -w '%{http_code}\n' https://memorybridge-api-production.up.railway.app/terms
# 200
```

The repo is public under the Business Source License 1.1 (converts to
Apache 2.0 on 2030-11-30). The full test suite runs in CI on every PR;
the latest green run on the merged key-recovery PR (#33) was **419 passed /
3 skipped, 97.52% coverage**.

---

## PROVEN — what the tests actually showed

### 1. Exact recall: memories come back byte-for-byte

- **Dogfood, 2 Dec 2026 (live API): 6/6 memories recalled byte-exact.**
  Six real project memories (Persian + English, two of them 246 and 263
  words long) were stored and recalled with identical bytes:
  891/891, 1400/1400, 816/816, 593/593, 1561/1561, 1224/1224 UTF-8 bytes.
  An update round-tripped exactly too (1024 bytes). List returns metadata
  only — no summary leak. Delete verified (recall → 404, list shrinks).
  Metering reconciled exactly (16/16 ops, 5/5 memories).
  *Source: hard-test-3/REPORT.md § "Customer journey + dogfood"*
- **Customer journey on the live API, 2 Dec 2026: 72/72 steps PASS**
  (54 journey steps across 3 Free tenants + 11 cross-tenant checks +
  7 signup-validation checks). Persian summaries byte-identical. Wrong-tenant
  recall / update / delete / list all return 404 with zero leakage.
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

### 3. Rate limiting and failed-auth protection work on live

- **Failed-auth limit (live, reproduced twice): exactly 20×401, then 429s**
  with `Retry-After` (54→53). One keep-alive connection; naive probes that
  rotate IPs measure the proxy, not the product.
  *Source: hard-test-3/REPORT.md (S3 CLOSED)*
- **Per-tenant burst (live): 140 requests → 118×200, 22×429 with
  `Retry-After`, 0×5xx**, recovery to first 200 at ~45 s.
  *Source: hard-test-3/REPORT.md*
- **Concurrency guard is exact and fast:** at most 60 requests admitted;
  every checked guard 503 carried `Retry-After: 3` (78/78 in round 3;
  440/440 in the Postgres raw probe, guard 503s at p50/p95 227/229 ms).
  *Source: hard-test-3/REPORT.md (Q5) + postgres-load/REPORT.md*

### 4. Audit trail: nothing silently lost

- **Shutdown drain (shallow queue): 74 client 200s vs 74 audit rows, gap 0**,
  audit-failure counter 0.0, clean exit in 6.3 s.
  *Source: hard-test-3/REPORT.md (Q2b CLOSED)*
- Every 402 (quota rejection) writes one audit row. 404 / 401-attributable /
  402 outcomes are all audited. The audit-failure counter stayed **0.0**
  through the entire Postgres load run; **0 ERROR / Traceback lines** in the
  server log; stored memories reconciled exactly (**5,539 = 4,889 load
  stores + 650 warmup stores**).
  *Source: hard-test-3/REPORT.md + postgres-load/REPORT.md*

### 5. Load: the Postgres ceiling (local Postgres, read the caveat)

Run 2 Dec 2026, 04:08–04:21 GMT, main `2640100`, local PostgreSQL 16.14
(**not** production PostgreSQL 18.7 — see caveat below). XFF-aware harness,
valid keys only, mix 50% recall / 30% store / 20% list, 200 seeded Free
tenants, production-default limits.

| Run | Requests | Throughput | 500s | 503s | Notes |
|---|---|---|---|---|---|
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
  `2640100` — before PRs #30–#33 were merged. No load re-run has been
  done at the current head. At c=500 the httpx-measured latencies are
  client-saturated; the raw-socket probe is the server-side number.
  A clean server-side *store* latency at c=500 was not isolated.

### 6. Key recovery: a lost key can be replaced (never recovered)

Merged 2 Dec 2026 (PR #33, merge commit `2def0a7`); migration `0011`
confirmed on the live database 3 Dec 2026; admin access closed afterwards.

- Signup shows the tenant's `key_id` and issues **8 one-time recovery
  codes** (`XXXX-XXXX-XXXX-XXXX`). The server stores **only HMAC-SHA256
  hashes** of the codes — the same key can never come back; recovery is a
  secure **re-issue** and memories are untouched.
- 3 steps: (1) identify with slug + key_id — unknown slug/key, revoked key
  or inactive tenant all return the **identical 404** (no oracle);
  (2) prove with one code — it burns on use, 5 wrong attempts → **15-minute
  lock** (429); (3) confirm + **24-hour delay** — the old key keeps working,
  the owner can cancel with the old key or another code; after 24 h,
  `complete` revokes the old key and issues a new `mbs_…` v2 key + 8 fresh
  codes in one transaction. Everything is written to the audit trail.
- Verified: **12 new tests**; pytest **213 passed / 2 skipped** with the web
  build; **live local probe 35/35 steps** (lock, cancel, early-complete 409,
  time-travel → complete 200, old key 401 / new key 200, burnt-code reuse
  401, **memory recall byte-exact under the new key**, Persian incl. ZWNJ).
  CI on the PR head: **419 passed / 3 skipped, 97.52% coverage, 4/4 jobs
  green**. Live functional probe: `POST /v1/key-recovery/start` with a fake
  slug returns the designed 404, not a 500.
  *Source: phase-b-b6-keyrecovery/REPORT.md + merge-final §67–§73*
- **Honest limit:** there is **no email notification** — no mail sender
  exists in the codebase. If a recovery is requested, the owner is notified
  only via the audit event and the status endpoint. Real email notification
  needs a mail provider (not built).

### 7. Test depth and security hygiene

- **Hard test round 3 (2 Dec 2026): 0 Critical · 2 High · 2 Medium · 6 Low
  · 3 Info = 13 findings.** Both Highs were SQLite-scoped (see §5).
  *Source: hard-test-3/REPORT.md*
- **Dependencies: pip-audit 0 vulnerabilities across 35 dependencies**
  (18 CVEs → 0 after upgrades).
  *Source: hard-test-3/REPORT.md (S2 CLOSED)*
- **Full suite at the merged head: 419 passed / 3 skipped, 97.52%
  coverage** (CI run #257, PR #33 head). The previous merge (PR #32) ran
  **407 passed / 3 skipped on PostgreSQL 18, 97.60% coverage, Vitest 26/26,
  Playwright 13/13**.
  *Source: merge-final §65, §70*
- `/redoc` renders fully on live (checked in a browser, 2 Dec 2026).
  `/terms` returns 200. Live `/health` returns 200 — verified again
  4 Dec 2026 08:25 UTC by the author of this pack.

---

## NOT PROVEN / LIMITS — read before you pay or rely on this

1. **No real paid purchase has ever happened.** Paid selling is NO-GO.
   The Stripe prices exist and are Active (Starter $49/mo, Growth $199/mo),
   but the Railway `STRIPE_SECRET_KEY` still cannot see the live prices:
   the paid-signup probe returns **503 `billing_not_configured`
   "No such price"** (last probe 2 Dec 2026, after a redeploy), and
   `/v1/billing/config` still reports `stripe_enabled:false` (verified live
   4 Dec 2026). Until that probe returns a checkout URL, **do not expect
   to pay — and we will not take your money**.
2. **0 real customers.** No production users, no paying users, no external
   testimonials. 0 stars / 0 forks on the repo (as of 2 Dec 2026).
3. **Load numbers are local, not production.** The Postgres numbers above
   were measured on local PostgreSQL 16.14 on a small shared VM, at main
   `2640100` — not on production PostgreSQL 18.7, not at the current head,
   and not under real-world traffic. The largest sustained run was 13,165
   requests over 300 seconds. There is **no production-scale load proof**.
4. **No semantic search.** MemoryBridge does exact recall with provenance.
   It cannot find "something like" a memory — only the memory you stored,
   exactly as stored. If you need vector/semantic search, this is not that
   product.
5. **Key recovery at scale is untested.** The 35/35 probe was local, plus
   one live functional probe. No real customer has ever used recovery, and
   there is no email notification (see §6).
6. **No audit-read endpoint and no tenant self-delete yet.** Audit rows are
   written, but there is no API for a tenant to read its own audit trail,
   and a tenant cannot delete itself through the API.
7. **No real `TOKEN_HASH_PEPPER` is set in production yet.** Key hashing
   currently falls back to a pepper derived from the encryption key.
8. **Legal pages are drafts pending lawyer review** (BSL 1.1 licence,
   /terms, /privacy, /security). The site explicitly states it is NOT SOC 2
   certified and holds no GDPR certification.
9. **Single worker, no alerting, backups are one unencrypted copy.**
   Operational hardening (alerting, off-site encrypted backups, multi-worker
   deployment) is planned, not done.

## Pricing (for when paid selling opens)

Free $0/month · Starter $49/month · Growth $199/month. Prices are fixed;
the paid plans are not purchasable until the Stripe key is fixed and the
paid-signup probe returns a real checkout URL. The free beta is open now.

---

## Sources

| Claim area | Source file | Date |
|---|---|---|
| Round-3 verdicts, journey, dogfood, findings | `~/workspace/memorybridge-work/hard-test-3/REPORT.md` | 2 Dec 2026 |
| Postgres load re-run | `~/workspace/memorybridge-work/hard-test-3/postgres-load/REPORT.md` | 2 Dec 2026 |
| Key recovery build + verification | `~/workspace/memorybridge-work/phase-b-b6-keyrecovery/REPORT.md` | 2 Dec 2026 |
| PR #32/#33 merges, CI runs, migration 0011, Stripe status | `~/workspace/memorybridge-phase3-merge-final-2026-11-29.md` §64–§73 | 2–3 Dec 2026 |
| Live state right now | `curl` of /health, /v1/billing/config, /terms, /redoc | 4 Dec 2026 08:25 UTC |

*Prepared 4 Dec 2026. If the live site ever disagrees with this document,
the live site wins — please tell us.*
