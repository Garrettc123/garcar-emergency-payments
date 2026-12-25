# First-customer acceptance — MLS-497

Status: review-only. No customer payment, delivery or payout is established by this document.

## Source qualification (2026-12-18 Central time)

- Sender draft: 33cbb2dac480ef95b3262380c209c1d1da1f068b (PR #11).
- Deployed staging intake source: Garrettc123/garcar-enterprise-production commit 3dff49c70c19a465628a183717f9d8f8ce2a9c3a.
- Deployed intake parser blob: c5ebe3c9328259482f0e30de9f0fada8a61fd1bb.
- Exact regression test blob: 0fd3e38b3421d238064144bdb369899ae2b565d4.
- Local isolated test execution: 3 receipt-validator test methods passed, plus 4 cross-contract test methods passed using the deployed parser (local copy verified by Git blob hash).
- Scope: extracted sender receipt-validation function and receiver parser only. No complete repository test run, live HTTP request, PostgreSQL integration, provider-authenticated event or deployment certification.
- Cases: fresh and duplicate receipts, wrong references, false success, malformed/oversized acknowledgments, invalid amounts/currencies and deterministic normalized payload digest.
- All test data local-only; no customer data, credentials or external transmissions.

## Release prerequisites

1. Run the full payment repository test suite against the exact proposed tree. Review any other consumers of the handoff contract; the new confirmation rule deliberately rejects a bare HTTP 204 or generic 2xx.
2. Obtain owner approval for production routing and promotion. Verify the deployed source SHA, SQLite volume persistence, secure target URL, matching bearer authentication and receiver database readiness without exposing secret values. Do not redirect real buyers into staging.
3. Designate one authoritative fulfillment consumer for this SKU. Other Stripe destinations may remain for legitimate unrelated business functions; do not disable them wholesale. Prove no cross-receiver duplicate fulfillment.
4. In an authorized Stripe sandbox, use an isolated database and test-mode receiver. Validate provider-signed completed/async paid events, unpaid events, replay, wrong signature, downstream failure and restart. Never insert sandbox events into production revenue records. The production receiver deliberately ignores non-live events; sandbox handling must be qualified separately.
5. Review live-account balance and bank-transfer failures in Stripe. Enabled payout capability does not establish settlement.

## First delivery (one buyer, one authorized export)

- Confirm prior quote, buyer identity and scope. Product: MLS-497, one-time USD 497, not the recurring product or USD 29 report. Initial diagnostic remains free; this charge is for a separate detailed review/deliverable. Do not assume historical offers/credits apply.
- Obtain buyer authorization and keep the original CSV outside Git and public storage. Agree deliverables and turnaround before accepting payment.
- Reconcile Stripe checkout, amount, currency, SKU, payment status, refund/dispute state and payment reference. A checkout redirect or receiver acknowledgment is not sufficient.
- Use Callback Clock's reviewed local workflow in a private directory:

```sh
umask 077
python3 -m callback_clock validate /private/path/leads.csv
python3 -m callback_clock audit /private/path/leads.csv --offer review497 --redact --out-dir /private/path/review --business "Authorized buyer" --ledger /private/path/runs.jsonl
python3 -m callback_clock ledger /private/path/runs.jsonl
```

- Check classification assumptions with buyer; a missing timestamp is not proof of missed contact. Inspect redaction, callback priorities, audit report and output hashes. No automated outreach.
- Record buyer acceptance of the agreed deliverable and secure transmission receipt; reconcile refunds, fees and payout against provider records. An accepted handoff remains RECEIVED_UNFULFILLED until separate delivery evidence exists.
- If any gate is missing, record BLOCKED or MANUAL_REVIEW. Never label revenue settled or claim a customer result on the basis of a fixture.

## Evidence to retain privately

Source commit, authorization reference, offer and price identity, provider payment reference, verified event ID, intake reference and digest, deliverable digest, customer acceptance reference, refund/dispute check, payout reference and reconciliation date. Keep identifying customer information outside Git. No production changes or payment actions authorized by this runbook.
