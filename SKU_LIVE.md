# Live SKUs — 2026-09-27

Primary cash path:

| sku | amount | checkout |
|---|---|---|
| LLA-47 | 4700 | https://buy.stripe.com/3cI00j7YV0hQgDp8BR43S2v |
| MLS-497 | 49700 | https://buy.stripe.com/8x2eVddjf0hQ86Tf0f43S2h |
| LB-2500 | 250000 | https://buy.stripe.com/14AdR95QN3u2af14lB43S2j |

On `checkout.session.completed`:
- persist event id
- POST fulfillment webhook if configured
- never treat 4242 live-mode declines as revenue

Legacy link still on some pages: `dRm8wPbb72pY2Mz8BR43S1D` — same $47 offer family. Prefer LLA-47.

## Current verification addendum — 2026-11-22

The table above is a **historical 2026-09-27 snapshot**, not the current primary sales offer list.

Current contractor entry offer: **MLS-497 / $497 one-time lead-list review**. The connected Garcar enterprise live Stripe account was read-only verified to have active Payment Link `plink_1UEcv4FKGbk21LK57hRic0dR` with one `$497.00` USD line item (`price_1UEcuyFKGbk21LK5mqhbKQWZ`). The link is https://buy.stripe.com/8x2eVddjf0hQ86Tf0f43S2h.

The optional **LB-2500 / $2,500 one-time installation** link https://buy.stripe.com/6oUaEX4MJ0hQevhf0f43S2i is active (`plink_1UExqpFKGbk21LK5PHxGbDRd`), with one $2,500.00 USD line item. The older LB-2500 link above was **not** independently verified in this audit.

**Credit control:** A previously paid $497 review may be credited against the $2,500 installation **only after verifying the original settled payment, buyer identity, and credit eligibility**. This $2,500 Stripe link charges the full amount; it does not implement the $497 credit automatically. A verified eligible full credit would leave **$2,003**, but no adjusted checkout/invoice workflow was verified. Do not tell buyers that a full-price link applies the credit.

The $47 audit is retired from the current primary contractor offer. Retain its older SKU and receipts for historical reconciliation; do not route new buyers to it.

**Evidence boundary:** active links and prices do not prove paid revenue, working signed webhooks, fulfillment delivery, or automatic credit application. Keep production changes and payments approval-gated.
