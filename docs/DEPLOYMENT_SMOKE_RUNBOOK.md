# MemoryBridge Deployment Smoke Runbook (corrected for main @ 11b9873)

> **Merged into main 2026-11-30 (PR #16).** Adapted 2026-11-29 from the
> `stripe-webhook-order-fix` branch version (written for the old workspace
> architecture) to current main: plans free/starter/growth, self-service
> signup, no `deployment_smoke.py`, no `BILLING_MODE`/`APP_ENV`.
> Live host: `https://memorybridge-api-production.up.railway.app`
> (Railway project `memorybridge-staging`, deploys from `main`, auto-deploy on).

Use immediately after every staging or production deployment and before
customer traffic. Replace `YOUR-HOST` with the deployed host
(`memorybridge-api-production.up.railway.app` for the live service).
Never record secrets in evidence logs.

## 0. What is true in current main (read first)

- Plans are **free / starter / growth** ($0 / $49 / $199). Stripe env vars are
  `STRIPE_PRICE_STARTER` and `STRIPE_PRICE_GROWTH`. There is no Pro/Team plan.
- There is **no `BILLING_MODE` and no `APP_ENV`** in `app/config.py`.
  Stripe test-vs-live is decided by which `STRIPE_SECRET_KEY` / price IDs are
  configured (test keys vs live keys). There is no `mode` field anywhere.
- **Self-service signup exists:** `POST /v1/billing/signup`
  (`company_name`, `slug`, `email`, `plan_code`) returns `201` with an
  `api_key` (and a `checkout_url` for paid plans). There is no
  `scripts/bootstrap_workspace.py` and no "workspace" concept — only
  Tenant + Service API Key. Operator bootstrap = signup, or the admin API
  (`POST /v1/tenants` + API-key creation).
- **There is no `scripts/deployment_smoke.py`.** The checks below are
  `curl` commands until that script is built.
- Entitlement is read from **`GET /v1/billing/status`** (service API key).
  It returns `plan_code`, `status`, `ops_used`/`ops_limit`,
  `memories_used`/`memories_limit`, `upgrade_required`. There is no
  `GET /v1/account/status` and no `paid_entitlement_active` field.
  Paid means `plan_code` in `{starter, growth}` and `status` in
  `{active, trialing}`.
- The web is a single-page marketing site + signup modal. There are no
  `/app` pages and no `dashboard.html`. Success/cancel routes are
  `/billing/success` and `/billing/cancel` (they serve the SPA index).
- The webhook handles `checkout.session.completed`,
  `customer.subscription.updated`, `customer.subscription.deleted`,
  `invoice.payment_succeeded`, `invoice.payment_failed`.
  `customer.subscription.created` is **handled** by main — routed to the subscription handler, it activates entitlement when the subscription is `active`.

> ⚠️ **Open decision — checkout.session.completed grants entitlement in
> current main.** `handle_checkout_session_completed` sets the subscription
> to `active` directly (and defaults to `starter` if Stripe metadata has no
> `plan_code`). The original runbook required checkout alone never to grant
> entitlement. Until the owner decides (tighten the code, or accept the
> behaviour), do not treat the webhook lifecycle as "proven strict".

## 1. Runtime and migration gate

Application startup does **not** run Alembic. It does run a background
schema repair (`scripts/ensure_schema.py`) that creates missing tables but
— since Phase 2 — never stamps `alembic_version` on a database that already
had tables. Before any customer traffic, run migrations explicitly:

```bash
alembic upgrade head
```

On Railway there is no release command in `railway.json`; run it with the
Railway CLI against the live service (e.g. `railway run alembic upgrade head`)
or an equivalent one-off execution, and record the output. Do not skip this
step after any deploy.

> **Live-schema status — verified 2026-11-30** (read-only check of the live
> Railway Postgres): `alembic_version` is `0008_stripe_webhook_inbox` —
> head, **no pending migrations**; `audit_events.tenant_id` FK is NO ACTION
> (not CASCADE); 15 tables present. The 2026-11-29 deploy-log warning
> (`alembic_version left untouched; run alembic upgrade head`) is therefore
> resolved for the current live database — but the explicit
> `alembic upgrade head` gate above still applies after every future deploy.

Rules:

- Migration failure must stop the deployment. Do not mark the release ready,
  do not invite traffic, and do not continue to Stripe testing.
- Do not edit the production schema by hand.
- Do not continue to signup, First Successful Memory, or Stripe Test
  Checkout if `alembic upgrade head` failed.
- Rollback of a bad deployment: restore the previous known-good application
  revision via Railway and, if needed, a verified database backup / Alembic
  downgrade plan. Do not invent ad-hoc SQL.

### Exact Stripe staging environment variables

MemoryBridge uses the same variable names for Test and Live Mode; **there
are no `STRIPE_TEST_*` aliases**. For staging set these exact names:

```text
STRIPE_SECRET_KEY=sk_test_...
STRIPE_WEBHOOK_SECRET=<redacted>
STRIPE_PRICE_STARTER=price_...   # Stripe Test Mode Starter recurring price
STRIPE_PRICE_GROWTH=price_...    # Stripe Test Mode Growth recurring price
BILLING_SUCCESS_URL=https://YOUR-HOST/billing/success
BILLING_CANCEL_URL=https://YOUR-HOST/billing/cancel
CORS_ORIGINS=https://YOUR-HOST
```

The deployment also still requires `DATABASE_URL` and a valid 32-byte-base64
`ENCRYPTION_KEY`. `STRIPE_PRICE_STARTER` and `STRIPE_PRICE_GROWTH` must be
different Test Mode `price_` IDs. Never place Stripe secrets in Git, URLs,
screenshots, CI output, or this evidence record.

### First tenant bootstrap

Use self-service signup (or the admin API for an operator-created tenant):

```bash
curl -sS -X POST https://YOUR-HOST/v1/billing/signup \
  -H 'Content-Type: application/json' \
  -d '{"company_name":"Staging Tenant","slug":"staging-tenant","email":"ops@example.com","plan_code":"free"}'
```

Capture the returned `api_key` once into a protected secret store. Do not
paste it into GitHub, logs, tickets, or this evidence record. Duplicate
slugs are rejected.

## 2. Public deployment smoke (curl)

```bash
curl -sS https://YOUR-HOST/health            # -> {"status":"ok"}
curl -sS https://YOUR-HOST/ready             # -> {"status":"ready"}
curl -sS https://YOUR-HOST/v1/billing/config # -> stripe_enabled, public_plans, signup_enabled
curl -sS https://YOUR-HOST/                   # -> HTML marketing page (not the JSON fallback)
```

Expected: health and readiness 200, billing config reports
`stripe_enabled=true` and `public_plans=["free","starter","growth"]`, and
`/` returns the HTML site. Then, with the service API key:

```bash
curl -sS https://YOUR-HOST/v1/billing/status \
  -H 'X-MemoryBridge-Key: mbs_...'
# -> plan_code=free, status=..., ops_used, memories_used, upgrade_required
```

## 3. Browser activation

In a clean/private browser: open the site, use the signup form, copy the
returned API key, then exercise the API (First Successful Memory):
`POST /v1/memory/store` followed by `POST /v1/memory/recall` with the same
key, and confirm the round trip, usage increment in
`GET /v1/billing/status`, no CORS error, and no credential/token/plaintext
memory leakage in URLs or logs. There is no separate onboarding or dashboard
page — the site is a single-page app.

## 4. API-key lifecycle

Via the admin API: create a service API key, list it, use it, revoke it, and
confirm the revoked key stops authenticating (HTTP 401/403). Free tenants
see the upgrade path (`upgrade_required` / pricing on the site); a paid
tenant must not be offered a duplicate upgrade path.

## 5. Stripe Test Mode checkout smoke

Only with the exact staging variables above and a disposable tenant.
First confirm the service is Stripe-configured:

```bash
curl -sS https://YOUR-HOST/v1/billing/config
# -> stripe_enabled=true
```

Then create a checkout session (plan codes are `starter` / `growth` only):

```bash
curl -sS -X POST https://YOUR-HOST/v1/billing/checkout \
  -H 'X-MemoryBridge-Key: mbs_...' \
  -H 'Content-Type: application/json' \
  -d '{"plan_code":"starter"}'
# -> HTTP 200, checkout_url (Stripe-hosted), session_id, plan_code
```

The API caller must not be able to supply an arbitrary Stripe Price ID —
the price comes from the server-side `STRIPE_PRICE_*` variables only.
Do the same for `growth`. The smoke check does not complete payment or
grant entitlement by itself. Then manually test the customer path in the
browser: signup → Stripe Test Checkout → configured success redirect
(`/billing/success`). The redirect itself must not change entitlement.

## 6. Genuine signed staging webhook gate

The canonical staging endpoint is:

```text
POST https://YOUR-HOST/v1/billing/webhook
```

### Preferred: Stripe Dashboard Test Mode endpoint

In Stripe **Test Mode**, create a webhook destination pointing to the
staging endpoint above. Subscribe at minimum to:

```text
checkout.session.completed
customer.subscription.updated
customer.subscription.deleted
invoice.payment_succeeded
invoice.payment_failed
```

(`customer.subscription.created` is handled by MemoryBridge — subscribe to it so new subscriptions activate entitlement.)
Copy that endpoint's signing secret (`whsec_...`) into staging as
`STRIPE_WEBHOOK_SECRET`, redeploy/restart, then complete a real Test Mode
subscription through MemoryBridge Checkout. Do not manually manufacture
entitlement in the database. The normal Stripe event chain should deliver
signed events to staging.

After payment, verify with the same service key:

```bash
curl -sS https://YOUR-HOST/v1/billing/status \
  -H 'X-MemoryBridge-Key: mbs_...'
```

Required result: after the authoritative subscription event,
`plan_code` is `starter` or `growth` and `status` is `active`/`trialing`.
(Note the open decision in §0: in current main,
`checkout.session.completed` alone already sets the plan active — verify
the `customer.subscription.updated` event is also delivered and recorded,
and treat the "checkout alone must not grant" invariant as **unproven**
until the code is tightened.)

### Optional temporary Stripe CLI path

```bash
stripe listen \
  --events checkout.session.completed,customer.subscription.updated,customer.subscription.deleted,invoice.payment_succeeded,invoice.payment_failed \
  --forward-to https://YOUR-HOST/v1/billing/webhook
```

`stripe listen` prints a temporary `whsec_...`. The staging application
must use **that exact temporary signing secret** while this listener is the
sender; a Dashboard endpoint signing secret will not validate CLI-forwarded
signatures. Restore the persistent Dashboard webhook secret afterward.

Use a real MemoryBridge Test Checkout whenever possible. Generic
`stripe trigger` fixtures may not contain MemoryBridge tenant/plan metadata
and are therefore expected to fail closed instead of granting entitlement.

## 7. Webhook synchronization invariants (verified against main @ 11b9873)

- `checkout.session.completed`: in current main this **does** set the plan
  active (see §0). Intended design: persist trusted Stripe
  customer/subscription identifiers; never grant paid entitlement.
- `customer.subscription.updated`: authoritative plan/status
  synchronization; only `starter`/`growth` and active/trialing grant paid
  entitlement.
- `invoice.payment_succeeded`: synchronize billing health; in main it sets
  status `active` with the plan from event metadata.
- `invoice.payment_failed`: mark billing health `past_due` without granting
  access. Subscription lifecycle remains authoritative for entitlement
  removal.
- `customer.subscription.deleted`: downgrade to `free`, status `canceled`.
- Duplicate event IDs: idempotent — one `StripeWebhookInbox` row only, plus
  the `last_stripe_event_ts` watermark discards out-of-order/stale events.
- Missing/invalid signature: HTTP 400 and zero billing/entitlement
  database writes.
- Malformed/invalid-plan event: no tenant mutation (unknown plan codes are
  rejected by the plan lookup).

Unit tests (`tests/test_stripe_webhooks.py`, `tests/test_billing.py`) mock
signature construction to exercise state transitions; they do not replace a
genuine signed staging delivery.

## 8. Failure-path gate

Before external paid traffic, prove in staging:

1. cancel/abandon a Checkout Session: account remains unchanged;
2. allow a Test Checkout Session to expire or use an invalid/old session
   URL: no entitlement is granted;
3. POST a webhook without a valid Stripe signature: HTTP 400, no DB
   mutation;
4. simulate failed payment: no paid entitlement is created;
5. deliver the same signed event twice: second delivery is harmless /
   idempotent;
6. cancel the subscription: account returns to Free after the signed
   subscription deletion event.

## 9. Final evidence run

After staging variables and the genuine signed webhook endpoint are
configured, re-run §2 (curl smoke), §5 (Starter and Growth checkout
sessions), and §6 (genuine signed webhook + account sync). There is no
`deployment_smoke.py` yet — record each curl result manually until the
script is built.

Record: commit SHA, environment, API/web origin, migration result, smoke
result, First Successful Memory result, API-key lifecycle result,
`plan_code`/`status` from `/v1/billing/status`, Starter checkout PASS,
Growth checkout PASS, genuine signed webhook PASS, duplicate PASS,
invalid-signature PASS, payment-failure PASS, cancellation PASS, CI run,
operator/date. Never record API keys, Stripe secrets, webhook secrets,
checkout URLs/session IDs, user/session tokens, or memory content.

## Stop conditions

Do not invite external paid customers when readiness/HTTPS/activation/API-key
lifecycle fails; account state disagrees with backend; checkout works but
signed webhook lifecycle is unproven; invalid webhook can mutate DB; payment
failure can grant access; cancellation fails to downgrade; deployed commit
CI is not green; or Stripe Test Mode end-to-end evidence is incomplete.
