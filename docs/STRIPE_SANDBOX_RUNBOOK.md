# Stripe Sandbox Runbook (corrected for main @ 11b9873)

> **Merged into main 2026-11-30 (PR #16).** Adapted 2026-11-29 from the
> `stripe-webhook-order-fix` branch version to current main: plans
> free/starter/growth, `STRIPE_PRICE_STARTER`/`STRIPE_PRICE_GROWTH`,
> `GET /v1/billing/status` (no `/v1/account/status`), no `BILLING_MODE`.
> Live host: `https://memorybridge-api-production.up.railway.app`.

This runbook is the release gate for MemoryBridge subscription billing in
Stripe Test Mode.

## Safety rules

- Use Stripe **Test Mode** only until every gate below passes.
- Never commit Stripe secret keys or webhook signing secrets.
- A browser redirect to the success URL is not proof of payment and must
  never grant a paid plan.
- Only a verified Stripe webhook may change subscription entitlement.
- Run database migrations before sending billing webhooks.

> ⚠️ **Open decision — checkout.session.completed grants entitlement in
> current main.** `handle_checkout_session_completed` sets the subscription
> to `active` directly (defaulting to `starter` if Stripe metadata has no
> `plan_code`). The original invariant ("checkout alone never grants") does
> not hold in the code as written. Treat the lifecycle as unproven-strict
> until the owner decides (tighten the code, or accept the behaviour).

## 1. Create Stripe test products and recurring prices

Create two recurring subscription prices in Stripe Test Mode:

- MemoryBridge Starter — $49/month
- MemoryBridge Growth — $199/month

Record their `price_...` IDs. Do not accept a Price ID from an API caller;
MemoryBridge maps trusted server-side environment variables to plans.

## 2. Configure deployment secrets

Set these protected environment variables on the deployed API:

```text
STRIPE_SECRET_KEY=sk_test_...
STRIPE_PRICE_STARTER=price_...
STRIPE_PRICE_GROWTH=price_...
BILLING_SUCCESS_URL=https://YOUR-HOST/billing/success
BILLING_CANCEL_URL=https://YOUR-HOST/billing/cancel
```

Do not set `STRIPE_WEBHOOK_SECRET` until the webhook endpoint is created in
step 4. (`CORS_ORIGINS` — not `CORS_ALLOWED_ORIGINS` — must list the
frontend origin. There is no `BILLING_MODE` or `APP_ENV` in main.)

## 3. Apply migrations and verify readiness

Run (on Railway there is no release command in `railway.json` — use the
Railway CLI one-off, e.g. `railway run alembic upgrade head`, and record
the output):

```bash
alembic upgrade head
```

Then verify:

```text
GET /health -> 200 {"status":"ok"}
GET /ready  -> 200 {"status":"ready"}
GET /v1/billing/config -> stripe_enabled=true, public_plans=["free","starter","growth"]
```

The billing migration must exist before webhook traffic begins. Note: the
API's background schema repair creates missing tables at startup but does
not mark `alembic_version` — `alembic upgrade head` is still required.

## 4. Create Stripe webhook endpoint

In Stripe Test Mode create a webhook destination pointing to:

```text
https://YOUR-HOST/v1/billing/webhook
```

Subscribe to the subscription lifecycle events handled by MemoryBridge:

```text
checkout.session.completed
customer.subscription.updated
customer.subscription.deleted
invoice.payment_succeeded
invoice.payment_failed
```

`customer.subscription.created` is handled by main — subscribe to it so new subscriptions activate entitlement.

Copy the endpoint signing secret (`whsec_...`) into the deployment as:

```text
STRIPE_WEBHOOK_SECRET=<redacted>
```

Restart/redeploy the service if the platform requires it for environment
changes.

## 5. Baseline the tenant

Before checkout, confirm the test tenant is on the free plan and has no
active paid entitlement. Use its service API key:

```bash
curl -sS https://YOUR-HOST/v1/billing/status \
  -H 'X-MemoryBridge-Key: mbs_...'
```

Expected state:

```text
plan_code=free
status=free (or inactive)
```

## 6. Create checkout from MemoryBridge

Using a service API key, call:

```text
POST /v1/billing/checkout
X-MemoryBridge-Key: <service-key>
Content-Type: application/json

{"plan_code":"starter"}
```

Expected result:

- HTTP 200
- a Stripe Checkout `session_id`
- a Stripe-hosted `checkout_url`
- `plan_code` echoed back

The API caller must not be able to supply an arbitrary Stripe Price ID
(`plan_code` is validated against `^(starter|growth)$`; the price comes
from the server-side `STRIPE_PRICE_*` variables). Repeat for `growth`.

## 7. Complete a Stripe test subscription

Open the returned Checkout URL and complete payment using Stripe's
documented Test Mode payment method/card data.

Passing the browser success redirect is **not** the entitlement gate. Wait
for Stripe webhook delivery.

## 8. Verify free -> starter

After verified subscription webhook delivery, confirm via
`GET /v1/billing/status`:

```text
plan_code=starter
status=active (or trialing when intentionally configured)
```

`stripe_customer_id` / `stripe_subscription_id` are stored on the
subscription row but are not exposed by any API endpoint — verify them
only via a direct database read if needed. Also verify the paid quota is
effective by exercising usage above the Free limit in a controlled test
(`ops_remaining` / `memories_remaining` in the status response).

## 9. Verify webhook security and idempotency

From Stripe's webhook tooling/dashboard:

1. Redeliver the same event. The event must not create a second entitlement
   transition or duplicate billing-event record (one `StripeWebhookInbox`
   row per event ID; out-of-order events are discarded by the
   `last_stripe_event_ts` watermark).
2. A request without a valid Stripe signature must be rejected (HTTP 400,
   no DB writes).
3. A checkout success redirect without a valid subscription webhook must
   not change `plan_code`.
4. Unknown/untrusted plan metadata must not grant a paid entitlement.

## 10. Verify cancellation: starter -> free

Cancel the test subscription in Stripe Test Mode and deliver the resulting
subscription lifecycle webhook.

Expected final state after the cancellation becomes effective according to
the event received:

```text
plan_code=free
status=canceled
```

Verify Free quota enforcement applies again.

## 11. Release gate

Sandbox billing passes only when all of these are true:

- [ ] Checkout session is created by the authenticated MemoryBridge endpoint.
- [ ] Trusted server-side Price ID is used.
- [ ] Stripe webhook signature verification succeeds for genuine events.
- [ ] Invalid/unsigned webhook is rejected.
- [ ] Checkout redirect alone cannot grant Starter/Growth.
- [ ] Active/trialing subscription changes Free -> Starter/Growth correctly.
- [ ] Duplicate webhook is idempotent.
- [ ] Cancellation/non-active subscription removes paid entitlement.
- [ ] Quota changes follow the resulting plan.
- [ ] No Stripe secret or full API key appears in logs or repository history.
- [ ] CI remains green.

Do not switch to Stripe Live Mode until every checkbox is evidenced in the
deployed sandbox environment.

## Production cutover (after sandbox passes)

Production is a separate gate. Create Live Mode products/prices and a Live
webhook endpoint, use only `sk_live_...`/Live `price_...`/Live `whsec_...`
values in protected deployment secrets, run a low-risk real transaction,
verify webhook-driven entitlement, then verify cancellation/refund
operational procedures. Never reuse Test Mode identifiers in Live Mode.
See `LIVE_CUTOVER_RUNBOOK.md` (corrected version in this folder).
