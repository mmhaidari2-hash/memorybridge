# MemoryBridge Stripe Live Cutover Runbook (corrected for main @ 11b9873)

> **Staged draft — NOT merged, NOT pushed.** Adapted 2026-11-29 from the
> `stripe-webhook-order-fix` branch version to current main: plans
> free/starter/growth, success/cancel routes `/billing/success` and
> `/billing/cancel`, no `BILLING_MODE`/`APP_ENV`, no `deployment_smoke.py`.
> Live host: `https://memorybridge-api-production.up.railway.app`
> (Railway project `memorybridge-staging`, deploys from `main`).

Status: **Pre-launch operational checklist**

Use this only after the full Stripe Test Mode staging gate passes with a
real Checkout Session, a genuine signed webhook delivery, entitlement
synchronization, payment-failure behavior, duplicate delivery, and
cancellation downgrade.

## Before cutover

- [ ] Deployed commit CI is green.
- [ ] `DEPLOYMENT_SMOKE_RUNBOOK.md` (corrected version) passes on staging.
- [ ] Stripe Test Mode Starter checkout passes.
- [ ] Stripe Test Mode Growth checkout passes.
- [ ] Genuine signed staging webhook passes.
- [ ] `checkout.session.completed` alone does not grant entitlement —
      **currently UNPROVEN in main** (see the ⚠️ note in the smoke runbook:
      the code grants entitlement on checkout alone; owner decision pending).
- [ ] Subscription created/updated grants only trusted Starter/Growth
      entitlement.
- [ ] `invoice.payment_failed` cannot create paid access.
- [ ] `customer.subscription.deleted` returns account to Free.
- [ ] Duplicate webhook delivery is idempotent.
- [ ] Invalid signature produces HTTP 400 and zero DB mutation.
- [ ] First Successful Memory works (store + recall round trip via the API).

## Create Live Stripe resources

Create separate Live Mode Stripe resources; never reuse Test IDs:

- Live Starter product/price -> `STRIPE_PRICE_STARTER=price_...`
- Live Growth product/price -> `STRIPE_PRICE_GROWTH=price_...`
- Live restricted/secret API key -> `STRIPE_SECRET_KEY=sk_live_...`
- Live webhook destination -> `https://YOUR-PRODUCTION-HOST/v1/billing/webhook`
- Copy the signing secret for that exact Live endpoint -> `STRIPE_WEBHOOK_SECRET=<redacted>

Subscribe the Live webhook destination to:

- `checkout.session.completed`
- `customer.subscription.updated`
- `customer.subscription.deleted`
- `invoice.payment_succeeded`
- `invoice.payment_failed`

## Production environment switch

Set protected deployment configuration to:

```text
STRIPE_SECRET_KEY=sk_live_...
STRIPE_WEBHOOK_SECRET=<redacted>
STRIPE_PRICE_STARTER=price_LIVE_STARTER
STRIPE_PRICE_GROWTH=price_LIVE_GROWTH
BILLING_SUCCESS_URL=https://YOUR-PRODUCTION-HOST/billing/success
BILLING_CANCEL_URL=https://YOUR-PRODUCTION-HOST/billing/cancel
CORS_ORIGINS=https://YOUR-PRODUCTION-HOST
```

Keep `DATABASE_URL` and `ENCRYPTION_KEY` in protected production secret
storage. Never paste any secret into repository files, support tickets,
screenshots, shell history intended for sharing, or evidence records.
There is no `BILLING_MODE` or `APP_ENV` in main — Live Mode is determined
by the live keys and prices configured above.

Deploy and require startup validation to pass. Run `alembic upgrade head`
explicitly (Railway has no release command — use the Railway CLI one-off)
and record the output before inviting traffic.

## Immediate post-deploy verification

Run the curl smoke checks (there is no `deployment_smoke.py` yet):

```bash
curl -sS https://YOUR-PRODUCTION-HOST/health
curl -sS https://YOUR-PRODUCTION-HOST/ready
curl -sS https://YOUR-PRODUCTION-HOST/v1/billing/config
# -> stripe_enabled=true, public_plans=["free","starter","growth"]
```

Do not run any Stripe checkout probe against Live Mode as a "smoke test".
Verify with a service API key that `GET /v1/billing/status` returns the
tenant's plan and usage, without exposing secrets.

## Controlled Live transaction

Use one controlled low-risk internal subscription only after all previous
checks pass:

1. Start from the site signup using a disposable controlled tenant.
2. Choose one paid plan (Starter or Growth).
3. Complete the real Stripe-hosted payment.
4. Return to `/billing/success`.
5. Require `GET /v1/billing/status` to show the paid `plan_code` and
   `status` active/trialing; redirect alone is not success.
6. Confirm Stripe Live webhook delivery succeeded.
7. Confirm the billing status contains the expected plan and active paid
   entitlement.
8. Record only non-secret evidence: commit, timestamp, plan, webhook event
   type/status, and entitlement result.
9. Cancel the controlled subscription and require
   `customer.subscription.deleted` to return the account to Free
   (`plan_code=free`, `status=canceled`).

Only after this controlled lifecycle passes may external paid traffic be
invited.

## Fast rollback

Rollback is **fail closed**. If billing behavior is uncertain, stop creating
new paid sessions before investigating.

Preferred rollback order:

1. Disable/withdraw the public upgrade CTA or route paid traffic away from
   checkout.
2. Restore the previous known-good application commit if the regression is
   application-side (Railway: redeploy the previous deployment).
3. If Stripe configuration is suspect, restore the last known-good
   protected environment values and redeploy.
4. Keep webhook verification enabled; never bypass signatures to recover
   service.
5. Do not manually set customer plans in the database as a substitute for
   webhook recovery.
6. Re-run readiness, billing status, and the curl smoke checks after
   rollback.
7. Reconcile any affected Stripe subscriptions against
   `StripeWebhookInbox`/`StripeWebhookEvent` and account state before
   reopening checkout.

If an already-paid customer is affected, preserve their Stripe subscription
evidence and repair synchronization through trusted subscription state
rather than inventing entitlement manually.

## Stop conditions

Keep paid acquisition closed if any of these occur:

- production startup validation fails;
- billing status is not `live`-configured (live keys/prices missing) or
  configuration is incomplete;
- checkout uses a Test Mode key or price;
- webhook endpoint/signing secret mismatch;
- success redirect grants or visually claims paid access before webhook
  confirmation;
- invalid webhook can mutate database state;
- payment failure creates paid entitlement;
- cancellation does not downgrade correctly;
- monitoring/logging exposes credentials, Stripe signatures, checkout
  URLs/session IDs, or memory content;
- controlled Live transaction lifecycle is incomplete.
