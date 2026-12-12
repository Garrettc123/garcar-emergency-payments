import hashlib
import hmac
import json
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

import main


class PaymentReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        main.DB_PATH = Path(self.temp_dir.name) / "payments.sqlite3"
        main.init_db()

    def tearDown(self):
        self.temp_dir.cleanup()

    def checkout_event(self, event_id="evt_1"):
        return {
            "id": event_id,
            "type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_1",
                "payment_intent": "pi_1",
                "payment_status": "paid",
                "amount_total": 4700,
                "currency": "usd",
                "customer_details": {"email": "buyer@example.com"},
            }},
        }

    def test_signature_verification(self):
        payload = b'{"id":"evt_1"}'
        timestamp = int(time.time())
        signature = hmac.new(b"whsec_test", f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
        header = f"t={timestamp},v1={signature}"
        self.assertTrue(main.verify_stripe_signature(payload, header, "whsec_test", now=timestamp))
        self.assertFalse(main.verify_stripe_signature(payload, header, "wrong", now=timestamp))

    def test_idempotent_event_and_payment(self):
        event = self.checkout_event()
        event["data"]["object"]["metadata"] = {"sku": "contractor-audit-47", "offer_name": "Contractor Audit"}
        payload = json.dumps(event).encode()
        inserted, payment = main.record_event(event, payload)
        duplicate, second_payment = main.record_event(event, payload)
        self.assertTrue(inserted)
        self.assertEqual(payment["sku"], "contractor-audit-47")
        self.assertFalse(duplicate)
        self.assertIsNone(second_payment)
        totals = main.aggregate_revenue()
        self.assertEqual(totals["paid_events"], 1)
        self.assertEqual(totals["gross_collected_minor"], 4700)

    def test_untagged_2500_never_guesses_offer(self):
        event = self.checkout_event("evt_2500")
        event["data"]["object"]["amount_total"] = 250000
        payment = main.extract_payment(event)
        self.assertEqual(payment["sku"], "manual-review-unattributed")

    def test_ambiguous_497_requires_manual_review(self):
        event = self.checkout_event("evt_497")
        event["data"]["object"]["payment_intent"] = "pi_497"
        event["data"]["object"]["amount_total"] = 49700
        payment = main.extract_payment(event)
        self.assertEqual(payment["sku"], "manual-review-497")

    def test_metadata_disambiguates_offer(self):
        event = self.checkout_event("evt_meta")
        obj = event["data"]["object"]
        obj["payment_intent"] = "pi_meta"
        obj["amount_total"] = 49700
        obj["metadata"] = {"sku": "workflow-sprint-497", "offer_name": "$497/wk Sprint", "fulfill_hours": "24"}
        payment = main.extract_payment(event)
        self.assertEqual(payment["sku"], "workflow-sprint-497")
        self.assertEqual(payment["fulfill_hours"], 24)
        self.assertEqual(payment["status"], "PAID_MANUAL_REVIEW")

    def test_unpaid_checkout_is_not_queued(self):
        event = self.checkout_event("evt_unpaid")
        event["data"]["object"]["payment_status"] = "unpaid"
        self.assertIsNone(main.extract_payment(event))

    def test_unattributed_payment_is_held_without_handoff(self):
        event = self.checkout_event("evt_held_497")
        event["data"]["object"]["amount_total"] = 49700
        event["data"]["object"]["payment_intent"] = "pi_held_497"
        payment = main.extract_payment(event)
        self.assertEqual(payment["status"], "PAID_MANUAL_REVIEW")
        with patch.object(main, "FULFILLMENT_WEBHOOK_URL", "https://internal.example/fulfill"):
            with patch.object(main, "urlopen", side_effect=AssertionError("must not call")):
                self.assertFalse(main.notify_fulfillment(payment))
        inserted, _ = main.record_event(event, json.dumps(event).encode())
        self.assertTrue(inserted)
        self.assertEqual(main.fulfillment_summary()["paid_manual_review"], 1)

    def test_name_only_offer_is_held(self):
        event = self.checkout_event("evt_name_only")
        event["data"]["object"]["metadata"] = {"offer_name": "ambiguous"}
        self.assertEqual(main.extract_payment(event)["status"], "PAID_MANUAL_REVIEW")

    def test_review_price_and_currency_must_match_offer(self):
        for amount, currency, expected in (
            (49700, "usd", "PAID_PENDING_FULFILLMENT"),
            (4700, "usd", "PAID_MANUAL_REVIEW"),
            (49700, "eur", "PAID_MANUAL_REVIEW"),
            (49700, None, "PAID_MANUAL_REVIEW"),
        ):
            with self.subTest(amount=amount, currency=currency):
                event = self.checkout_event()
                event["data"]["object"].update(metadata={"sku": "MLS-497"},
                                                payment_link="plink_1UEcv4FKGbk21LK57hRic0dR",
                                                amount_total=amount, currency=currency)
                self.assertEqual(main.extract_payment(event)["status"], expected)

    def test_upgrade_reclassifies_only_unattempted_unattributed_receipts(self):
        cases = [
            ("unattributed", {}, "manual-review-497", "PAID_PENDING_FULFILLMENT", "PAID_MANUAL_REVIEW"),
            ("old-guess", {}, "guessed-sku", "PAID_PENDING_FULFILLMENT", "PAID_MANUAL_REVIEW"),
            ("approved", {"offer_id": "MLS-497"}, "MLS-497", "PAID_PENDING_FULFILLMENT", "PAID_PENDING_FULFILLMENT"),
            ("in-flight", {}, "manual-review-497", "FULFILLMENT_ATTEMPTING", "FULFILLMENT_ATTEMPTING"),
            ("unknown", {}, "manual-review-497", "FULFILLMENT_OUTCOME_UNKNOWN", "FULFILLMENT_OUTCOME_UNKNOWN"),
            ("notified", {}, "manual-review-497", "FULFILLMENT_NOTIFIED", "FULFILLMENT_NOTIFIED"),
        ]
        for ref, metadata, old_sku, old_status, _ in cases:
            event = self.checkout_event("event-" + ref)
            event["data"]["object"].update(
                payment_intent=ref, amount_total=49700, metadata=metadata,
                payment_link="plink_1UEcv4FKGbk21LK57hRic0dR" if ref == "approved" else None,
            )
            main.record_event(event, json.dumps(event).encode())
            with main._connect() as db:
                db.execute("UPDATE payments SET status=?, sku=? WHERE payment_reference=?",
                           (old_status, old_sku, ref))
        main.init_db()
        main.init_db()
        with main._connect() as db:
            statuses = dict(db.execute("SELECT payment_reference, status FROM payments"))
        self.assertEqual(statuses, {ref: expected for ref, _, _, _, expected in cases})
        self.assertFalse(main.reserve_fulfillment_attempt("old-guess"))

    def test_verified_stripe_payment_link_requires_exact_offer_and_amount(self):
        verified = (
            ("plink_1UEcv4FKGbk21LK57hRic0dR", "MLS-497", 49700),
            ("plink_1UHN4YFKGbk21LK5Hyg4W2Cf", "AI-AUDIT-299", 29900),
            ("plink_1UExqpFKGbk21LK5PHxGbDRd", "LB-2500", 250000),
            ("plink_1UGpMIFKGbk21LK5RHl8asRI", "LB-2500", 250000),
        )
        for link, sku, amount in verified:
            with self.subTest(link=link):
                event = self.checkout_event()
                event["data"]["object"].update(
                    payment_link=link, metadata={"sku": sku},
                    amount_total=amount, currency="usd",
                )
                payment = main.extract_payment(event)
                self.assertEqual(payment["status"], "PAID_PENDING_FULFILLMENT")
                self.assertEqual(json.loads(payment["metadata_json"])["_verified_payment_link"], link)

    def test_mismatched_or_unverified_link_never_autofulfills(self):
        cases = (
            ("plink_1UEcv4FKGbk21LK57hRic0dR", "other-497", 49700, "usd"),
            ("plink_1UEcv4FKGbk21LK57hRic0dR", "MLS-497", 4700, "usd"),
            ("plink_1UEcv4FKGbk21LK57hRic0dR", "MLS-497", 49700, "eur"),
            ("plink_1UHN4YFKGbk21LK5Hyg4W2Cf", "AI-AUDIT-299", 49700, "usd"),
            ("plink_1UEcv4FKGbk21LK57hRic0dR", "LB-2500", 250000, "usd"),
            ("unknown-link", "MLS-497", 49700, "usd"),
            (None, "MLS-497", 49700, "usd"),
        )
        for link, sku, amount, currency in cases:
            with self.subTest(link=link, sku=sku, amount=amount):
                event = self.checkout_event()
                event["data"]["object"].update(
                    payment_link=link, metadata={"sku": sku},
                    amount_total=amount, currency=currency,
                )
                self.assertEqual(main.extract_payment(event)["status"], "PAID_MANUAL_REVIEW")

    def test_invoice_cannot_claim_verified_payment_link_via_metadata(self):
        event = {
            "id": "evt_invoice", "type": "invoice.paid",
            "data": {"object": {
                "id": "in_fixture", "amount_paid": 49700, "currency": "usd",
                "payment_intent": "pi_fixture", "metadata": {
                    "sku": "MLS-497",
                    "_verified_payment_link": "plink_1UEcv4FKGbk21LK57hRic0dR",
                },
            }},
        }
        payment = main.extract_payment(event)
        self.assertEqual(payment["status"], "PAID_MANUAL_REVIEW")
        self.assertIsNone(json.loads(payment["metadata_json"])["_verified_payment_link"])

    def test_legacy_pending_without_verified_link_is_reclassified(self):
        event = self.checkout_event("evt_prior_no_link")
        event["data"]["object"].update(
            payment_intent="pi_prior_no_link", amount_total=49700,
            metadata={"sku": "MLS-497"},
        )
        main.record_event(event, json.dumps(event).encode())
        with main._connect() as db:
            db.execute(
                "UPDATE payments SET status='PAID_PENDING_FULFILLMENT', "
                "metadata_json=? WHERE payment_reference=?",
                (json.dumps({"sku": "MLS-497"}), "pi_prior_no_link"),
            )
        main.init_db()
        with main._connect() as db:
            row = db.execute(
                "SELECT status FROM payments WHERE payment_reference=?",
                ("pi_prior_no_link",),
            ).fetchone()
        self.assertEqual(row["status"], "PAID_MANUAL_REVIEW")

    def test_malformed_historical_payment_link_never_crashes_migration(self):
        for malformed in ([], {"spoof": True}, 123, False):
            receipt = json.dumps({
                "sku": "MLS-497",
                "_verified_payment_link": malformed,
            })
            self.assertTrue(
                main.stored_receipt_needs_review(receipt, "MLS-497", 49700, "usd")
            )

    def test_event_id_conflicting_payload_is_rejected(self):
        event = self.checkout_event("evt_conflict")
        raw = json.dumps(event).encode()
        main.record_event(event, raw)
        event["data"]["object"]["amount_total"] = 49700
        with self.assertRaisesRegex(ValueError, "conflicts with stored payload digest"):
            main.record_event(event, json.dumps(event).encode())
        self.assertEqual(main.aggregate_revenue()["gross_collected_minor"], 4700)

    def test_legacy_reserved_metadata_cannot_authorize_dispatch(self):
        event = self.checkout_event("evt_legacy_spoof")
        event["data"]["object"].update(amount_total=49700, metadata={"sku": "MLS-497"})
        main.record_event(event, json.dumps(event).encode())
        forged = json.dumps({"sku": "MLS-497", "_verified_payment_link": "plink_1UEcv4FKGbk21LK57hRic0dR"})
        with main._connect() as db:
            db.execute("UPDATE payments SET status='PAID_PENDING_FULFILLMENT', metadata_json=?", (forged,))
            db.execute("ALTER TABLE payments DROP COLUMN verified_payment_link")
        main.init_db()
        self.assertFalse(main.reserve_fulfillment_attempt("pi_1"))
        self.assertEqual(main.fulfillment_summary()["paid_manual_review"], 1)

    def test_reservation_rechecks_persisted_provenance(self):
        event = self.checkout_event("evt_bad_reservation")
        event["data"]["object"].update(amount_total=49700, metadata={"sku": "MLS-497"})
        main.record_event(event, json.dumps(event).encode())
        with main._connect() as db:
            db.execute("UPDATE payments SET status='PAID_PENDING_FULFILLMENT'")
        self.assertFalse(main.reserve_fulfillment_attempt("pi_1"))
        self.assertEqual(main.fulfillment_summary()["paid_manual_review"], 1)

    def test_fulfillment_redirect_denied(self):
        self.assertIsNone(main.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))

    def test_private_metrics_bearer_check(self):
        with patch.object(main, "METRICS_READ_TOKEN", "long-read-only-metrics-token"):
            self.assertFalse(main.metrics_authorized(""))
            self.assertFalse(main.metrics_authorized("Bearer incorrect"))
            self.assertFalse(main.metrics_authorized("Basic long-read-only-metrics-token"))
            self.assertFalse(main.metrics_authorized("Bearer café"))
            self.assertTrue(main.metrics_authorized("Bearer long-read-only-metrics-token"))
        with patch.object(main, "METRICS_READ_TOKEN", ""):
            self.assertFalse(main.metrics_authorized("Bearer long-read-only-metrics-token"))

    def test_downstream_handoff_requires_bearer_token(self):
        event = self.checkout_event("evt_withheld_no_token")
        event["data"]["object"].update(
            payment_link="plink_1UEcv4FKGbk21LK57hRic0dR", amount_total=49700,
            metadata={"sku": "MLS-497", "offer_name": "Lead Follow-Up Review"},
        )
        _, payment = main.record_event(event, json.dumps(event).encode())
        self.assertEqual(payment["status"], "PAID_PENDING_FULFILLMENT")
        with patch.object(main, "FULFILLMENT_WEBHOOK_URL", "https://internal.example/fulfill"):
            with patch.object(main, "FULFILLMENT_WEBHOOK_TOKEN", ""):
                with patch.object(main, "urlopen", side_effect=AssertionError("must not send")):
                    self.assertFalse(main.notify_fulfillment(payment))
        self.assertEqual(main.fulfillment_summary()["fulfillment_attempting"], 0)
        self.assertEqual(main.fulfillment_summary()["paid_pending_fulfillment"], 1)

    def test_private_metrics_http_routes_fail_closed(self):
        class Capture:
            def __init__(self, path, auth):
                self.path = path
                self.headers = {"Authorization": auth}
                self.responses = []

            def _json(self, status, body):
                self.responses.append((status, body))

        for path in ("/revenue", "/mrr", "/fulfillment-status"):
            with self.subTest(path=path):
                with patch.object(main, "METRICS_READ_TOKEN", ""):
                    handler = Capture(path, "")
                    main.Handler.do_GET(handler)
                    self.assertEqual(handler.responses[0][0], 503)
                with patch.object(main, "METRICS_READ_TOKEN", "protected-token"):
                    handler = Capture(path, "Bearer wrong")
                    main.Handler.do_GET(handler)
                    self.assertEqual(handler.responses[0][0], 403)
                    handler = Capture(path, "Bearer protected-token")
                    main.Handler.do_GET(handler)
                    self.assertEqual(handler.responses[0][0], 200)

    def test_signed_unattributed_webhook_acknowledges_manual_hold(self):
        from io import BytesIO
        event = self.checkout_event("evt_signed_manual_hold")
        event["livemode"] = True
        event["data"]["object"]["amount_total"] = 49700
        event["data"]["object"]["payment_intent"] = "pi_signed_manual_hold"
        payload = json.dumps(event).encode()
        timestamp = int(time.time())
        signature = hmac.new(
            b"whsec_local_fixture",
            f"{timestamp}.".encode() + payload,
            hashlib.sha256,
        ).hexdigest()

        class Capture:
            path = "/stripe-webhook"
            headers = {
                "Content-Length": str(len(payload)),
                "Stripe-Signature": f"t={timestamp},v1={signature}",
            }
            rfile = BytesIO(payload)

            def __init__(self):
                self.responses = []

            def _json(self, status, body):
                self.responses.append((status, body))

        with patch.object(main, "STRIPE_WEBHOOK_SECRET", "whsec_local_fixture"):
            with patch.object(main, "FULFILLMENT_WEBHOOK_URL", "https://internal.example/fulfill"):
                with patch.object(main, "urlopen", side_effect=AssertionError("must not call")):
                    handler = Capture()
                    main.Handler.do_POST(handler)
        status, body = handler.responses[0]
        self.assertEqual(status, 200)
        self.assertTrue(body["manual_review_required"])
        self.assertFalse(body["fulfillment_notified"])
        self.assertEqual(main.fulfillment_summary()["paid_manual_review"], 1)


if __name__ == "__main__":
    unittest.main()
