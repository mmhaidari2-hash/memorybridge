# MemoryBridge — First Revenue Gate (corrected for main @ 11b9873)

> **Staged draft — NOT merged, NOT pushed.** Adapted 2026-11-29 from the
> `stripe-webhook-order-fix` branch version to current main: plans
> free/starter/growth, self-service signup exists, no onboarding/dashboard
> pages (single-page site + signup modal), no `deployment_smoke.py`.
> Live host: `https://memorybridge-api-production.up.railway.app`.

Status: **Pre-revenue release checklist**

Purpose: define the shortest evidence-based path from the current commercial
foundation to the first legitimate paid customer. This is intentionally
narrower than a general production-readiness checklist.

## Revenue definition

The first revenue milestone is reached only when all of the following are
evidenced:

1. a real external customer/developer has a tenant;
2. they successfully complete at least one MemoryBridge memory round-trip
   (`POST /v1/memory/store` + `POST /v1/memory/recall`);
3. they intentionally choose a paid plan;
4. Stripe processes a real Live Mode payment;
5. a verified Stripe webhook grants the corresponding paid entitlement;
6. `GET /v1/billing/status` reports `plan_code` starter/growth with
   `status` active/trialing;
7. no manual database edit is required to make the customer paid.

A checkout redirect, test transaction, manually changed plan, verbal
commitment, or internal founder account does **not** count as first revenue.

## Current product path

```text
Landing (single-page site)
  -> Self-service signup (POST /v1/billing/signup -> service API key)
  -> Real store + recall activation (API, with the service key)
  -> Stripe checkout (Starter or Growth, via POST /v1/billing/checkout)
  -> Stripe
  -> Verified subscription webhook
  -> Paid entitlement (GET /v1/billing/status)
```

Public self-service signup **does** exist in main (added in v0.4). There is
no separate onboarding page, workspace verification page, or dashboard page
— the web is one marketing page with a signup modal. Account state is read
through the API, not a dashboard UI.

## Gate A — repository and CI

- [x] Commercial landing exists (single-page site, served at `/`).
- [x] Self-service signup exists (`POST /v1/billing/signup`, web modal).
- [x] Activation performs a real store/recall round-trip
      (`/v1/memory/store` + `/v1/memory/recall`).
- [x] Billing status is API-derived (`GET /v1/billing/status`).
- [x] Signup exposes server-created Stripe checkout for paid plans.
- [x] API-key create/list/revoke lifecycle exists (admin API).
- [x] Commercial web flow has regression coverage
      (`tests/test_billing.py`, `tests/test_stripe_webhooks.py`).
- [x] CI is green after commercial-flow regression coverage (runs #196,
      #197, #198 — test + web jobs Success).
- [ ] Branch receives final pre-release review before production cutover.

## Gate B — deployed customer path

These checks require the deployed environment and cannot be truthfully
closed from repository code alone.

- [ ] Landing is publicly reachable over HTTPS (live: 200, HTML page).
- [ ] Signup can reach the production API without browser/CORS failures
      (`CORS_ORIGINS` must list the site origin).
- [ ] A newly provisioned tenant key verifies successfully
      (`GET /v1/billing/status` with `X-MemoryBridge-Key`).
- [ ] First Successful Memory completes (store + recall) from a clean
      browser/API session.
- [ ] Billing status loads plan and usage state for the tenant.
- [ ] No secret/API key appears in browser URL, public logs, analytics
      payloads, or repository files.
- [ ] Mobile and desktop smoke tests pass on the deployed customer path.

## Gate C — Stripe Test Mode

Complete and evidence every item in `STRIPE_SANDBOX_RUNBOOK.md`
(corrected version in the same folder).

Minimum evidence before Live Mode:

- [ ] authenticated checkout creates a Stripe-hosted session;
- [ ] arbitrary client Price IDs cannot be supplied;
- [ ] genuine signed webhook grants paid entitlement;
- [ ] unsigned/invalid webhook is rejected;
- [ ] redirect alone cannot grant entitlement;
- [ ] duplicate webhook is idempotent;
- [ ] cancellation removes paid entitlement;
- [ ] quota follows entitlement changes;
- [ ] CI remains green.

## Gate D — Live Mode cutover

Only after Gate C passes (see `LIVE_CUTOVER_RUNBOOK.md`, corrected
version):

- [ ] create separate Stripe Live products/prices for Starter and Growth;
- [ ] configure Live secret key, trusted Price IDs, and Live webhook
      signing secret in protected deployment configuration;
- [ ] use production HTTPS success/cancel URLs (`/billing/success`,
      `/billing/cancel`);
- [ ] perform one controlled low-risk Live subscription transaction;
- [ ] verify the Live webhook, subscription IDs, plan, and billing-status
      entitlement;
- [ ] cancel the controlled subscription and verify lifecycle behavior;
- [ ] confirm no Test Mode identifier is used in Live configuration.

## Gate E — first external paid customer

- [ ] invite a real external developer/customer rather than an internal
      test account;
- [ ] observe signup without manually editing their database state;
- [ ] confirm they reach First Successful Memory;
- [ ] customer intentionally selects Starter or Growth;
- [ ] payment succeeds in Stripe Live Mode;
- [ ] verified webhook grants paid entitlement automatically;
- [ ] billing status reports the paid plan as active;
- [ ] record the date, selected plan, activation-to-payment time, and any
      signup friction without storing customer secrets;

When every Gate E item passes, MemoryBridge has crossed the **first real
revenue** milestone.

## Stop conditions

Do not accept public paid traffic if any of these are true:

- Stripe sandbox lifecycle is not fully evidenced;
- entitlement can be granted without a verified webhook;
- production secrets are present in source control;
- a clean external user cannot complete signup/activation;
- checkout requires manual database edits;
- cancellation does not remove entitlement correctly;
- production API is not served over HTTPS.

## After first revenue

Do not immediately broaden the roadmap. First capture evidence from the
initial customers:

- signup completion rate;
- time to First Successful Memory;
- checkout-start to paid conversion;
- repeated memory usage after activation;
- quota pressure;
- cancellation/refund reasons;
- support friction.

Use those observations to decide whether the next unit of work should
improve acquisition, activation, retention, pricing, reliability, or
expansion. Revenue is evidence; the first payment is the start of product
validation, not the end of it.
