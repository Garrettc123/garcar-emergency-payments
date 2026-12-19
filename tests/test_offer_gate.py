"""Offline regression tests; no real Stripe receipts or external calls."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class OfferGateTests(unittest.TestCase):
    def test_known_price_and_currency(self):
        for sku, amount in (("MLS-497", 49700), ("LB-2500", 250000),
                            ("crm-safeguard-2500", 250000), ("contractor-audit-47", 4700)):
            with self.subTest(sku=sku):
                self.assertFalse(main.offer_needs_review(sku, amount, "usd"))
                self.assertTrue(main.offer_needs_review(sku, amount - 1, "usd"))
                self.assertTrue(main.offer_needs_review(sku, amount, "eur"))
                self.assertTrue(main.offer_needs_review(sku, amount, None))
                self.assertTrue(main.offer_needs_review(sku, float(amount), "usd"))

    def test_unknown_metadata_cannot_authorize_handoff(self):
        for sku in ("arbitrary-sku", "", "metadata-offer", "manual-review-497"):
            self.assertTrue(main.offer_needs_review(sku, 49700, "usd"))

    def test_pending_unknown_receipt_is_quarantined_on_restart(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
                main, "DB_PATH", Path(folder) / "test.sqlite3"):
            main.init_db()
            event = {"id": "evt_local_fixture", "type": "checkout.session.completed",
                     "data": {"object": {"id": "cs_local_fixture", "payment_intent": "pi_local_fixture",
                                         "payment_status": "paid", "currency": "usd",
                                         "amount_total": 49700, "metadata": {"sku": "unrecognized"}}}}
            _, payment = main.record_event(event, json.dumps(event).encode())
            self.assertEqual(payment["status"], "PAID_MANUAL_REVIEW")
            with main._connect() as db:
                db.execute("UPDATE payments SET status='PAID_PENDING_FULFILLMENT'")
            main.init_db()
            self.assertEqual(main.fulfillment_summary()["paid_manual_review"], 1)
            self.assertFalse(main.reserve_fulfillment_attempt("pi_local_fixture"))
