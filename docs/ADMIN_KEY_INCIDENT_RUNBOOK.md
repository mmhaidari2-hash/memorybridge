# MemoryBridge Admin-Key Incident Runbook

> **Status: new in the security PR (piece S4), written against main @ `0f8f32f`
> (PR #27 merged).** Companion to `DEPLOYMENT_SMOKE_RUNBOOK.md`,
> `LIVE_CUTOVER_RUNBOOK.md`, and `STRIPE_SANDBOX_RUNBOOK.md` — same
> structure and tone. Live host:
> `https://memorybridge-api-production.up.railway.app` (Railway project
> `memorybridge-staging`, service `memorybridge-api`, deploys from `main`,
> auto-deploy on).

This runbook covers the one credential that guards every destructive
operator action: `ADMIN_API_KEY`. It covers three situations — a leaked
(or suspected-leaked) admin key, routine rotation, and a lost service
key / tenant recovery — and it is honest about what does **not** exist
yet. Read §0 first: several "obvious" recovery paths do not exist, and
pretending they do is how a tenant gets lost for good.

## 0. What is true in current main (read first)

- **The admin API is a single shared key, not per-operator accounts.**
  One value in `ADMIN_API_KEY`; there is no key list, no per-operator
  keys, no expiry, and no way to revoke the admin key except by
  replacing the variable (see §1). Anyone holding it can create tenants
  and keys, revoke/rotate any service key, suspend or soft-delete any
  tenant, and assign any plan.
- **The admin API is OFF until the key is set.** With `ADMIN_API_KEY`
  unset, every admin route returns `503 {"detail":"Admin API is not
  configured"}` before any database lookup
  (`app/service_auth.py:221-226`). That is the live state at the time of
  writing (hard test round 2: 7 routes × 3 auth modes = 21/21 × 503).
  Setting the key and redeploying turns it on with **no code change**
  — verified by code check in the S4 piece report (see §5, "Why no
  code change was needed for this").
- **There are only 7 admin routes, all `POST`, all mutations. There is
  no read-only admin route and no admin list route.**

  | Route | What it does |
  |---|---|
  | `POST /v1/admin/tenants` | Create tenant (+ Free subscription) |
  | `POST /v1/admin/tenants/{tenant_id}/keys` | Mint a new service key (plaintext shown once) |
  | `POST /v1/admin/keys/{key_id}/revoke` | Revoke a service key |
  | `POST /v1/admin/keys/{key_id}/rotate` | Revoke a key and mint its replacement in one call |
  | `POST /v1/admin/tenants/{tenant_id}/suspend` | Suspend tenant; its active keys become `suspended` |
  | `POST /v1/admin/tenants/{tenant_id}/delete` | Soft-delete tenant; its keys become `revoked`, slug rewritten |
  | `POST /v1/admin/tenants/{tenant_id}/plan` | Assign a plan (offline/manual payment) |

  There is **no** `GET /v1/admin/...` route, no list-tenants, no
  list-keys, no audit-read endpoint, and no tenant self-delete. Any
  lookup of "which tenants/keys exist" or "what did the admin do"
  requires a direct read of the Railway Postgres database (§4).
- **The admin header is `X-MemoryBridge-Admin-Key`.** A service key
  (`X-MemoryBridge-Key`) is never accepted as an admin key — a valid
  service key presented as the admin key gets 503 (key unset) or 401
  (key set), never access.
- **Signup never returns a `key_id`.** `POST /v1/billing/signup`
  returns `tenant_id`, `slug`, `plan_code`, `api_key`, `checkout_url`,
  `session_id`, `message` only (`app/schemas.py:154-161`,
  `routers/billing.py:195-203`). The `key_id` that revoke/rotate need
  exists only in the `service_api_keys` table (and in the response of
  the admin key-creation route). A customer who lost their service key
  cannot tell you their `key_id` — you must look it up (§4).
- **There is no self-service key recovery.** No `recover` / `reissue` /
  `forgot` / `reset` / `resend` / `list` route exists in the OpenAPI
  schema (probed live in hard test round 2: all such paths 404).
  A lost service key means the tenant is unreachable from the outside;
  their data stays on the server. Only direct database access can
  recover it (§3). Do not tell a customer to "use the rotate endpoint"
  — without the admin API on and a known `key_id`, that endpoint is
  unreachable to them.
- **Rotate has no overlap window.** `POST /v1/admin/keys/{key_id}/rotate`
  revokes the old key and mints the replacement in the same transaction
  (`routers/admin.py:153-212`); the old plaintext stops working
  immediately. Rotate only when you can switch the caller to the new
  plaintext in the same change.
- **Suspend has no API undo.** There is no `unsuspend` endpoint
  (AGENTS.md, Known gaps). A suspended tenant can only be reactivated
  by direct database edit — treat suspend as a deliberate, hard-to-
  reverse action, not a pause button.
- **The key must be at least 32 characters.** A shorter value does not
  just disable the admin API — it crashes the whole app at boot
  (`app/config.py:161-167` raises `RuntimeError`), so a bad value takes
  the public API down too. Generate it exactly as in §5 and never
  hand-type a short one.

## Safety rules

- Never paste the admin key — or any full service key — into Git, a
  ticket, a screenshot, shell history you will share, CI output, or
  this evidence record. The key lives in exactly two places: the
  Railway variable and the owner's password manager.
- Never run an admin mutation against a tenant/key id you have not
  positively identified (slug + `tenant_id` + `key_prefix` together).
  Revoke/rotate/delete are immediate and, for delete, slug-destroying.
- Never "test" the admin API with a real tenant's live key. Use a
  disposable tenant you create for the purpose, then soft-delete it.
- Every admin action is audit-logged (`admin.*` actions in
  `audit_events`), but there is no API to read that trail — verify
  post-incident effects by direct database read (§4), not by guessing.
- Do not rotate `TOKEN_HASH_PEPPER` as part of an admin-key incident.
  The admin hash is recomputed at each boot from the current pepper,
  so a pepper change does not lock you out of the admin API. Stored
  v2 service keys, user/session token hashes and recovery-code
  hashes survive a pepper change: lookups try the current pepper,
  then the legacy fallback pepper, and rehash on use
  (`token_hash_peppers()` in `app/config.py`, dual lookup since
  10 Dec 2026). Pepper rotation is still a separate operation;
  never bundle it into a leak response.

## 1. Admin key LEAKED or suspected leaked

Do this in order. The goal is: old key dead, new key working, and a
complete picture of what the holder may have done while the old key
was live. Assume the worst until the audit check in step 5 says
otherwise.

### Step 1 — Generate the replacement key

On a trusted machine (not in a shared terminal, not in chat):

```bash
python3 -c "import secrets; print('mba_' + secrets.token_urlsafe(32))"
```

That is the same generator `.env.example` documents. The value is
`mba_` + 43 characters — comfortably over the 32-character minimum.
Copy it **once**, straight into the password manager under a new entry
(e.g. `MemoryBridge ADMIN_API_KEY — <today's date>`). Do not also keep
it in a file, a note, or shell history.

### Step 2 — Replace the Railway variable

Railway project `memorybridge-staging` → service `memorybridge-api` →
**Variables** → find `ADMIN_API_KEY` → replace its value with the new
key → save. (If the variable does not exist yet, add it with exactly
that name — see §5.)

Railway redeploys the service when a variable changes (auto-deploy is
on for `main`). Wait for the deployment to reach **ACTIVE** before
testing anything: a probe sent mid-redeploy may still hit the old
process, where the old key still works, and give a false result.
Confirm the deploy the same way as any other deploy: `/health` returns
200 and the deployment timestamp is after the variable change.

> If the redeploy fails or the app does not come back up, stop: a
> value shorter than 32 characters crashes boot (§0). Check the deploy
> logs for `ADMIN_API_KEY must be at least 32 characters`, fix the
> value, and redeploy. Do not proceed to verification while the app is
> down — a down app "rejects" every key, which proves nothing.

### Step 3 — Prove the OLD key is dead

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
  https://memorybridge-api-production.up.railway.app/v1/admin/keys/00000000-0000-0000-0000-000000000000/revoke \
  -H 'X-MemoryBridge-Admin-Key: <OLD-KEY>'
# -> 401
```

Expected: **401 `{"detail":"Invalid admin API key"}`**. The id in the
URL is deliberately nonexistent — what matters is the status: 401
means the old key no longer authenticates. (A 503 here would mean the
new deploy has no admin key at all — go back to step 2. A 404 would
mean the old key still works — the redeploy has not taken effect yet;
wait and retry. Do not continue until you see 401.)

Do the same probe with **no header at all** — expected 401 `Missing
admin API key` — and, if you have one handy, with a **service key**
in the admin header — expected 401, never access.

### Step 4 — Prove the NEW key works (without mutating anything)

There is no read-only admin call, so use the 404-probe: an admin call
against an id that does not exist. Authentication runs before the
handler's database lookup, so a 404 proves the new key passed auth
while changing nothing:

```bash
curl -sS -X POST \
  https://memorybridge-api-production.up.railway.app/v1/admin/keys/00000000-0000-0000-0000-000000000000/revoke \
  -H 'X-MemoryBridge-Admin-Key: <NEW-KEY>'
# -> 404 {"detail":"API key not found"}
```

Expected: **404 `API key not found`**. That is the success signal:
the dependency accepted the key and the handler found no such key.
(401 here means the new key is wrong or the deploy did not pick it
up; 503 means the admin API is still unconfigured — both send you
back to step 2.)

Then confirm normal service traffic is unaffected:

```bash
curl -sS https://memorybridge-api-production.up.railway.app/v1/billing/status \
  -H 'X-MemoryBridge-Key: <A-KNOWN-GOOD-SERVICE-KEY>'
# -> 200, the tenant's plan and usage
```

### Step 5 — Find out what the leaked key may have touched

The admin key alone does not tell you what was done with it. The
audit trail does — but only via direct database access, because there
is no audit-read endpoint. In `psql` (or the Railway Postgres query
tool) against the production database, read-only:

```sql
-- Every admin action, newest first. Bound the window to the suspected
-- leak period (from when the key may have been exposed until step 2).
SELECT created_at, tenant_id, action, outcome, resource_type, resource_id
FROM audit_events
WHERE actor_type = 'admin'
  AND created_at >= '<LEAK-START-UTC>'
ORDER BY created_at DESC;
```

Compare each row against actions you authorised. Anything you did not
authorise is attacker activity. Pay particular attention to:

- `admin.api_key_create` / `admin.api_key_rotate` — a key the attacker
  minted for themselves, or a victim key they rotated (the victim's
  old plaintext stops working; the new plaintext is known only to
  the attacker unless it was returned to you).
- `admin.api_key_revoke` — keys the attacker killed (denial of service
  against those tenants).
- `admin.tenant_create` — throwaway tenants the attacker made.
- `admin.tenant_suspend` / `admin.tenant_soft_delete` — tenants the
  attacker disabled. Note the slug rewrite on soft-delete
  (`routers/admin.py:255-313`): the original slug is gone from the
  tenant row, so identify the tenant by `tenant_id`.
- `admin.plan_assign` — plans the attacker granted or removed.

Also check for tenants created in the window that have no matching
authorised action:

```sql
SELECT id, slug, status, created_at FROM tenants
WHERE created_at >= '<LEAK-START-UTC>' ORDER BY created_at DESC;
```

### Step 6 — Repair what the attacker touched, tenant by tenant

For each affected tenant (identify by `tenant_id` from step 5):

1. **Attacker-minted key:** revoke it by its `key_id` (the
   `resource_id` of the `admin.api_key_create` audit row):
   `POST /v1/admin/keys/{key_id}/revoke` with the new admin key →
   expect 200 with `status: "revoked"`.
2. **Victim key the attacker rotated:** the victim's old key is already
   dead and the replacement plaintext is lost to you. Mint them a fresh
   key with `POST /v1/admin/tenants/{tenant_id}/keys`
   (`{"name": "<descriptive name>"}`) → 201 returns the new plaintext
   **once**. Deliver it to the tenant through a channel you already
   trust for that tenant, and tell them the old key is dead. Then
   revoke the attacker-known replacement by its `key_id` if you can
   identify it (step 5) — otherwise note that it remains valid until
   you do; a key you cannot identify is a loose end, not a closed one.
3. **Victim key the attacker revoked:** mint a fresh key the same way
   and deliver it. A revoked key cannot be un-revoked — rotation of a
   revoked key returns 409 (`routers/admin.py:153-212`), so do not try;
   create a new one.
4. **Attacker-created tenant:** soft-delete it
   (`POST /v1/admin/tenants/{tenant_id}/delete` → 200). Its keys are
   revoked by the delete.
5. **Suspended tenant:** there is no `unsuspend` endpoint. If the
   suspension was the attacker's doing and the tenant should be live,
   reactivate by direct database edit only (set the tenant `status`
   back to `active`; note its keys were set to `suspended` with
   `revoked_at` stamped — check whether they need fresh keys minted
   instead of reactivation, and record exactly what you changed and
   why). Do not improvise SQL beyond this; if in doubt, mint the
   tenant a fresh key and leave the status question to the owner.
6. **Plan changed:** re-assign the correct plan with
   `POST /v1/admin/tenants/{tenant_id}/plan`
   (`{"plan_code": "<free|starter|growth>"}`) and confirm via
   `GET /v1/billing/status` with the tenant's (fresh) service key.

### Step 7 — Close the leak itself and record it

- Remove the old key from everywhere it lived: the password manager
  entry it was copied from (replace, do not just rename), any file,
  screenshot, ticket, or chat message that contained it. If the leak
  was a committed file or a screenshot, that copy is still live until
  removed — replacing the Railway variable does not un-leak it.
- Notify affected tenants: what happened, which of their keys were
  replaced or revoked, and the new key delivered securely. Do not send
  a new key in the same message/thread where the old one leaked.
- Record (no secrets): date/time of suspected exposure, how it was
  discovered, when the variable was replaced, deploy id/timestamp,
  old-key probe result (401), new-key probe result (404), the audit
  window checked, and every repair action with `tenant_id` + `key_id`
  (never a key value).

### Stop conditions for §1

Do not call the incident closed while any of these hold: the old key
does not 401; the new key does not 404-probe; the audit window has not
been read; an attacker-minted key is unaccounted for; a tenant whose
key was rotated by the attacker has not received a fresh key. An
unidentified live key is an open incident.

## 2. Routine rotation of the admin key

Rotate on a schedule (quarterly is a reasonable default; immediately
after any operator handover or password-manager scare). The procedure
is §1 steps 1–4, without the incident steps 5–7 — but with two extra
rules that only apply to a planned rotation:

1. **Do it at a quiet time.** There is no overlap window: the moment
   the redeploy goes live, the old key stops working and the new key
   starts working. Any operator, script, or CI job holding the old key
   fails from that moment. Tell every holder beforehand, and have the
   new key already in the password manager before you change the
   variable.
2. **Verify before announcing.** Run the §1 step 3 (old key → 401) and
   step 4 (new key → 404-probe) checks yourself, then tell holders the
   new key is live. Never announce first and verify after.
3. **Keep exactly one live admin key.** Do not "keep the old one just
   in case" — there is nowhere to keep a second admin key; the variable
   holds one value, and the old value must be deleted from the password
   manager entry (replaced by the new entry) once verification passes.
   If verification fails, the rollback is to put the old value back in
   the variable and redeploy — which is why you do not delete the old
   password-manager entry until verification has passed.

Checklist for a routine rotation:

- [ ] New key generated (`mba_` + `secrets.token_urlsafe(32)`, ≥32 chars)
- [ ] New key stored in the password manager (new dated entry)
- [ ] Holders notified in advance (rotation time + no-overlap warning)
- [ ] Railway variable replaced; deploy ACTIVE
- [ ] Old key probes 401 (revoke endpoint, nonexistent id)
- [ ] New key probes 404 (same endpoint, nonexistent id — proves auth)
- [ ] `GET /v1/billing/status` with a known service key still 200
- [ ] Old password-manager entry removed/replaced
- [ ] Date + deploy id recorded (no key values)

## 3. KEY LOSS / tenant recovery — as it stands today

This section describes what is actually possible. It deliberately does
not describe a recovery flow that does not exist.

### 3.1 The admin API must be on first

If `ADMIN_API_KEY` is not set, **nothing in this section works**:
every admin route 503s, and there is no other operator path into
tenant/key management. Set the key per §5 first, verify per §5, then
come back here. (That is the F8 finding: with the admin API off, even
the operator cannot rotate a key.)

### 3.2 A customer who lost their service key

**What the customer can do themselves: nothing.** There is no
self-service recovery route, no "forgot key" flow, and the sign-in
modal's suggestion to rotate via
`POST /v1/admin/keys/{key_id}/rotate` does not help them: the endpoint
needs the admin key (which they do not have) and their `key_id` (which
signup never gave them — §0). Do not send them to that endpoint.

**What the operator can do (admin API on):**

1. Identify the tenant. The customer should be able to give you at
   least one of: their `tenant_id` (returned at signup), their company
   slug, or the signup email. If they have none of those, find the
   tenant by slug or email with a direct database read (§4) — there is
   no admin search endpoint.
2. Find their key's `key_id` — direct database read (§4). There is no
   admin list-keys endpoint, so this lookup cannot be done through the
   API at all.
3. Decide: **rotate or mint fresh.**
   - If the customer still has the old key and only wants a new one
     (precautionary rotation), `POST /v1/admin/keys/{key_id}/rotate`
     with the admin key → 201 returns the replacement plaintext
     **once**. The old key dies immediately — make sure the customer
     has switched before they need it again.
   - If the customer has **lost** the old key, rotate works exactly the
     same way (it needs only the `key_id`, not the old plaintext) — so
     rotate is the right call when you have the `key_id` from step 2.
     If for any reason rotate fails (key already revoked → 409, tenant
     not active → 403), mint a fresh key instead:
     `POST /v1/admin/tenants/{tenant_id}/keys` → 201, plaintext once.
4. Deliver the new plaintext to the customer through a channel you
   already trust for that tenant. It is shown once by the API and
   never again. Tell them explicitly: **store it now; if it is lost,
   the same operator recovery is needed again** — there is still no
   self-service way back.

### 3.3 A customer who lost everything (no key, no tenant_id, no slug)

Recovery is still possible, but only from the operator side and only
with direct database access: identify the tenant by signup email —
it is stored as the `actor_id` on the `billing.signup` audit row
(§4), not on the tenant row — then follow §3.2 steps 2–4.
If even the email is unknown or disputed, **do not guess**: a wrong
tenant match hands one tenant's key to a stranger. Ask the owner to
decide; the data stays on the server in the meantime and is not lost,
just unreachable.

### 3.4 What is still impossible (do not promise these)

- **Self-service key recovery by the customer.** Does not exist.
- **Recovery without the admin API on.** Does not exist — §3.1.
- **Recovery without direct database access to find the `key_id`.**
  Does not exist — there is no list-keys endpoint.
- **Un-revoking a revoked key, or un-suspending a tenant via the API.**
  Does not exist — revoked stays revoked (rotate returns 409);
  suspended stays suspended (no `unsuspend` endpoint).
- **Recovering a key's plaintext.** Impossible by design: only hashes
  are stored. Recovery always means minting a *new* key, never
  retrieving the old one.
- **Listing what a tenant did (audit-read) via the API.** Does not
  exist — audit rows are only readable from the database (§4).

These are product decisions for the owner (audit-read endpoint,
tenant self-delete, a real key-recovery flow), not runbook steps.
Until they are built, §3.2 is the whole recovery story — and it needs
a human operator with the admin key and database access every time.

## 4. Direct database reads (the lookups the API cannot do)

Railway Postgres for the production service. All queries below are
read-only (`SELECT`) unless a step explicitly says otherwise. Never run
a write you have not identified by `tenant_id` + `key_id` first.

```sql
-- Find a tenant by slug or signup email (email lives on the signup
-- audit row, not on the tenant row — join audit_events if needed).
SELECT id, slug, status, created_at FROM tenants WHERE slug = '<slug>';

-- Find a tenant's keys: the key_id you need for revoke/rotate.
-- key_prefix is the non-secret first 12 chars of the plaintext key;
-- it lets the customer confirm "yes, that is my key" without anyone
-- revealing a full key.
SELECT id AS key_id, tenant_id, name, key_prefix, status,
       key_hash_version, created_at, last_used_at, revoked_at
FROM service_api_keys WHERE tenant_id = '<tenant-id>' ORDER BY created_at DESC;

-- Admin actions in a time window (incident review, §1 step 5).
SELECT created_at, tenant_id, action, outcome, resource_type, resource_id
FROM audit_events
WHERE actor_type = 'admin' AND created_at >= '<START-UTC>'
ORDER BY created_at DESC;

-- Orphan / test tenants awaiting admin cleanup (hard-test tenants are
-- only removable by the admin API — soft-delete, §1 step 6.4).
SELECT id, slug, status, created_at FROM tenants
WHERE slug LIKE 'p4r2-%' OR slug LIKE 'sec3%' ORDER BY created_at DESC;
```

Never `SELECT` a `key_hash` into a ticket or a chat log, and never
paste a full key anywhere. `key_prefix` is the identifier to quote.

## 5. Setting ADMIN_API_KEY for the first time (parent/owner step)

This runbook does not set the variable — the parent/owner does, after
this PR merges. Exact steps:

1. Generate the key on a trusted machine:
   ```bash
   python3 -c "import secrets; print('mba_' + secrets.token_urlsafe(32))"
   ```
   Store it in the password manager **first**, under a dated entry
   (e.g. `MemoryBridge ADMIN_API_KEY — 2026-12-01`). Never commit it,
   never paste it into a ticket.
2. Railway → project **`memorybridge-staging`** → service
   **`memorybridge-api`** → **Variables** → add
   `ADMIN_API_KEY` = the generated value → save.
3. Wait for the redeploy triggered by the variable change to reach
   **ACTIVE**. Do not test against a mid-redeploy process.
4. Verify (all three, in order):
   - `GET /health` → 200 `{"status":"ok"}`.
   - No-header admin probe → 401:
     ```bash
     curl -sS -X POST https://memorybridge-api-production.up.railway.app/v1/admin/keys/00000000-0000-0000-0000-000000000000/revoke
     # -> 401 {"detail":"Missing admin API key"}
     ```
   - New-key 404-probe → 404 (proves the key authenticates; changes
     nothing — see §1 step 4 for the command and why 404 is the
     success signal here).
   - Wrong-key probe → 401 `Invalid admin API key`.
   - `GET /v1/billing/status` with a known service key → 200
     (service traffic unaffected).
5. Record: date, deploy id, and the three probe results (status codes
   only — never the key). The 21/21 × 503 finding from hard test round
   2 is closed only when the 404-probe passes.

### Why no code change was needed for this

Code check (S4 piece report, main @ `0f8f32f`; symbol references
refreshed 10 Dec 2026): the key is read from the environment at
startup into a cached settings object (`get_settings()` in
`app/config.py`, `@lru_cache`; `main.py` calls it at import), hashed
with HMAC-SHA256 under the token pepper (`hash_service_api_key` in
`app/config.py`), and compared with `hmac.compare_digest` in
`app/service_auth.py`. A Railway variable change redeploys the
process, the fresh process reads the fresh value, and the admin
dependency in `app/service_auth.py` then passes instead of 503ing. All
seven routes only need the database plus (per route) an existing,
active tenant/key — no other variable, no Stripe, no extra service.
The rotate endpoint works for any key whose `key_id` the operator
knows (looked up per §4). No code was changed for S4.

## 6. Verification checklist (after setting the key, or after any rotation)

- [ ] `GET /health` → 200; deploy ACTIVE and newer than the variable change
- [ ] No-header admin probe → 401 `Missing admin API key`
- [ ] Wrong admin key → 401 `Invalid admin API key`
- [ ] Service key as admin key → 401 (never access)
- [ ] New admin key + nonexistent `key_id` → **404** `API key not found` (auth passed, nothing mutated)
- [ ] `GET /v1/billing/status` with a known service key → 200
- [ ] New key stored in the password manager (dated entry); old key removed after verification
- [ ] Results recorded (status codes + deploy id only, no key values)
- [ ] CI green on the merged commit

## Stop conditions

Do not invite reliance on the admin API — and do not call a leak
incident closed — when any of these hold:

- the admin probe returns 503 (key unset — the API is off);
- the new key does not 404-probe, or the old key does not 401, after a
  rotation;
- the app fails to boot after a variable change (check the deploy log
  for the 32-character error, §0);
- an incident audit window has not been read from the database;
- an attacker-minted key is unaccounted for, or a tenant whose key was
  rotated by an attacker has not received a fresh key;
- a customer is told a recovery path exists that §3 says does not.
