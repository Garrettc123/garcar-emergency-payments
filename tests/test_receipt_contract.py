"""Offline tests for the deployed fulfillment API acknowledgment contract."""
import json
import unittest
from main import valid_fulfillment_receipt


class ReceiptContractTests(unittest.TestCase):
    def setUp(self):
        self.reference = "pi_fixture_only"
        self.receipt = {
            "accepted": True, "duplicate": False,
            "payment_reference": self.reference,
            "processing_status": "RECEIVED_UNFULFILLED",
            "revenue_verification": "upstream_stripe_reconciliation_required",
        }

    def check(self, status=202, **changes):
        return valid_fulfillment_receipt(
            status, json.dumps(dict(self.receipt, **changes)).encode(), self.reference)

    def test_new_and_duplicate_receipts(self):
        self.assertTrue(self.check())
        self.assertTrue(self.check(200, duplicate=True))

    def test_false_success_and_wrong_reference(self):
        for changes in (
            {"accepted": False}, {"accepted": 1}, {"duplicate": True},
            {"payment_reference": "other"}, {"processing_status": "DELIVERED"},
            {"revenue_verification": "settled"},
        ):
            self.assertFalse(self.check(**changes))
        self.assertFalse(self.check(200))
        self.assertFalse(self.check(204))
        self.assertFalse(self.check(502))

    def test_malformed_or_oversized_receipt(self):
        for body in (b"", b"not-json", b"[]", b" " * 4097, b'{"accepted":true,"accepted":false}'):
            self.assertFalse(valid_fulfillment_receipt(202, body, self.reference))
