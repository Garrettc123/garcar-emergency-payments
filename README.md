# Garcar Payment Intake

Verified, idempotent Stripe webhook intake for Garcar's live storefront.

## Why this iteration exists

The earlier emergency receiver could accept unsigned webhooks when the signing secret was missing, stored events under `/tmp`, treated repeated Stripe events as separate payments, and mapped every `$497` payment to one offer even though the storefront has more than one `$497` SKU. This version closes those gaps.

## Production behavior

- Rejects webhooks unless `STRIPE_WEBHOOK_SECRET` is configured.
- Allows unsigned events only when `ALLOW_UNVERIFIED_WEBHOOKS=true` is explicitly set for local testing.
- Verifies Stripe `v1` signatures and rejects stale timestamps.
- Stores Stripe event IDs and payment references in SQLite with uniqueness constraints.
- Ignores duplicate deliveries and unpaid Checkout sessions.
- Requires a matching **signed Stripe Checkout Session payment_link ID**, SKU, amount and USD currency from an explicit allowlist for downstream notification. Untagged, unfamiliar, direct-session, and invoice receipts enter manual review rather than automatic fulfillment.
- Supports an optional HTTPS fulfillment webhook.
- Reports collected amounts without mislabeling them as authoritative MRR.

## Required environment

```env
STRIPE_WEBHOOK_SECRET=whsec_...
DATA_DIR=/data
```

Use a persistent volume mounted at `/data`. Ephemeral filesystems are not suitable for payment records.

Optional fulfillment notification:

```env
FULFILLMENT_WEBHOOK_URL=https://your-secure-automation.example/webhook
FULFILLMENT_WEBHOOK_TOKEN=replace-with-a-long-secret
```

Local unsigned testing only:

```env
ALLOW_UNVERIFIED_WEBHOOKS=true
```

Never enable that flag in production.

## Run

```bash
python main.py
```

## Test

```bash
python -m unittest discover -s tests -v
```

Then test the full Stripe path:

```bash
stripe listen --forward-to localhost:8080/stripe-webhook
# Copy the whsec value printed by Stripe CLI into STRIPE_WEBHOOK_SECRET.
stripe trigger checkout.session.completed
```

## Stripe configuration

Create one webhook endpoint at:

```text
https://YOUR-HOST/stripe-webhook
```

Subscribe to:

- `checkout.session.completed`
- `checkout.session.async_payment_succeeded`
- `invoice.paid`

The verified live Payment Links authorized for **automatic downstream intake notifications** as of 2026-11-30 are:

| Payment Link ID | Session SKU metadata | Exact total |
|---|---|---:|
| `plink_1UEcv4FKGbk21LK57hRic0dR` | `MLS-497` | $497 USD |
| `plink_1UHN4YFKGbk21LK5Hyg4W2Cf` | `AI-AUDIT-299` | $299 USD |
| `plink_1UExqpFKGbk21LK5PHxGbDRd` | `LB-2500` | $2,500 USD |
| `plink_1UGpMIFKGbk21LK5RHl8asRI` | `LB-2500` | $2,500 USD |

Stripe Payment Link metadata is copied to its Checkout Sessions. The receiver verifies the Session's **top-level `payment_link` property**, not a payment-link identifier claimed inside custom metadata. Only an exact link/SKU/amount/currency match is eligible for automatic *handoff*, and that is not evidence of completed customer fulfillment or settled funds.

All other signed paid receipts enter `PAID_MANUAL_REVIEW` with deduplication preserved. Never re-enable older generic price fallbacks or add new SKUs without validating their actual Stripe Payment Link and a reviewed deployment.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness and configuration posture |
| GET | `/revenue` | Recorded payment totals; not accounting-grade MRR |
| GET | `/mrr` | Backward-compatible alias for `/revenue` |
| POST | `/stripe-webhook` | Verified Stripe event intake |

## Webhook and fulfillment failure boundaries

The receiver distinguishes liveness from signature readiness:
- GET /health reports process liveness, signing posture and fulfillment
  configuration without exposing the SQLite internal path.
- GET /ready returns HTTP 503 if the Stripe signing secret is missing.
- GET /fulfillment-status returns aggregate counts of pending, attempting,
  unknown-outcome and notified payments, without customer identifiers.

Production webhook events always require verified Stripe signatures.
The flag ALLOW_UNVERIFIED_WEBHOOKS=true has no effect on a production listener.
For deliberate unsigned testing, ALL of these must be set:

    GARCAR_ENVIRONMENT=local HOST=127.0.0.1 ALLOW_UNVERIFIED_WEBHOOKS=true python main.py

Never deploy that local-only invocation to a public endpoint.

**Ambiguous fulfillment outcomes:** a downstream receiver may execute an
action but lose its response. Blind replay can cause duplicate delivery.
The receiver reserves an attempt in SQLite; it marks FULFILLMENT_NOTIFIED
only after confirmed 2xx. A timeout/non-2xx becomes
FULFILLMENT_OUTCOME_UNKNOWN; a crash during dispatch remains
FULFILLMENT_ATTEMPTING. Both require human reconciliation with the
downstream idempotency key before a retry. Duplicate Stripe events do not
auto-dispatch these uncertain states.

This favors fail-closed delivery over unverified duplicate fulfillment,
but does not imply every valid payment was fulfilled. Maintain a monitored
reconciliation queue and an idempotent fulfillment target.

**Release boundary:** this PR changes source code and local tests only.
No live Stripe endpoints, deployment, secrets, or fulfillment target were
altered. Verify signature configuration, delivery logs and the
persisted /data volume before routing paid traffic.

## Deployment gate

Do not send paid traffic until all of these pass:

1. Persistent storage is mounted and survives a restart.
2. `STRIPE_WEBHOOK_SECRET` is configured.
3. A Stripe CLI test event returns HTTP 200.
4. Replaying the same event returns `duplicate: true` and does not increase totals.
5. Each live Payment Link contains a distinct `sku` metadata value.
6. The fulfillment notification reaches a monitored system.

## Founder

Garrett Carrol · Grandview / Kopperl, Texas

### Payment provenance upgrade

New signed Checkout Sessions store the top-level Stripe Payment Link in a dedicated database column. Historical pending rows lacking that column's provenance are held for review, including rows with apparently valid custom metadata. Existing in-flight, notified and unknown-outcome rows are preserved. Exact event-ID redelivery requires a matching raw payload digest; conflicts are refused rather than dispatched. Fulfillment redirects are denied, and the durable provenance gate is rechecked when reserving an attempt. Review the migration against a restored backup before production rollout. This does not verify any live settlement or customer delivery.
