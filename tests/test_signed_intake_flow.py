"""Loopback-only signed webhook → payment record → fulfillment-ack regression.

All payments, emails, keys, and events in this file are fixtures. A stubbed
202 acknowledgement stands in for a real downstream service. No Stripe API,
customer account, or public receiver is contacted.
"""
import hashlib
import hmac
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from unittest.mock import patch

import main


class Ack202:
    status = 202

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class SignedIntakeFlowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.secret = "whsec_fixture_nonproduction_123"
        self.token = "fixture-only-receiver-token-at-least-32-bytes"
        self.patchers = [
            patch.object(main, "DB_PATH", Path(self.directory.name) / "fixtures.sqlite3"),
            patch.object(main, "STRIPE_WEBHOOK_SECRET", self.secret),
            patch.object(main, "UNSIGNED_LOCAL_TEST", False),
            patch.object(main, "FULFILLMENT_WEBHOOK_URL", "https://intake.example.invalid/v1/fulfillment"),
            patch.object(main, "FULFILLMENT_WEBHOOK_TOKEN", self.token),
        ]
        for item in self.patchers:
            item.start()
        main.init_db()
        self.server = main.ThreadingHTTPServer(("127.0.0.1", 0), main.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1]) + "/stripe-webhook"

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()
        for item in reversed(self.patchers):
            item.stop()
        self.directory.cleanup()

    def event(self, *, event_id="evt_fixture_001", sku="MLS-497", link=None, paid=True):
        return {
            "id": event_id, "livemode": True,  # local fixture exercises signed live-only branch
            "type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_fixture_001",
                "payment_intent": "pi_fixture_001",
                "payment_status": "paid" if paid else "unpaid",
                "amount_total": 49700, "currency": "usd",
                "payment_link": link or "plink_1UEcv4FKGbk21LK57hRic0dR",
                "metadata": {"sku": sku},
                "customer_details": {"email": "fixture@example.invalid"},
            }},
        }

    def post(self, event, *, valid_signature=True):
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        timestamp = str(int(time.time()))
        digest = hmac.new(self.secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        if not valid_signature:
            digest = "0" * 64
        req = Request(self.url, data=body, headers={
            "Stripe-Signature": "t=" + timestamp + ",v1=" + digest,
            "Content-Type": "application/json",
        }, method="POST")
        try:
            with urlopen(req, timeout=3) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)

    def status(self, reference="pi_fixture_001"):
        with main._connect() as connection:
            row = connection.execute(
                "SELECT status FROM payments WHERE payment_reference=?",
                (reference,),
            ).fetchone()
            return row["status"] if row else None

    def test_signed_payment_handoff_is_acknowledged_once_even_after_replay(self):
        outbound = []

        def capture(request, timeout):
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.full_url, "https://intake.example.invalid/v1/fulfillment")
            self.assertEqual(request.get_header("Authorization"), "Bearer " + self.token)
            self.assertEqual(request.get_header("Idempotency-key"), "pi_fixture_001")
            self.assertEqual(request.get_header("Content-type"), "application/json")
            msg = json.loads(request.data)
            self.assertEqual(msg["event"], "garcar.payment.received")
            self.assertEqual(msg["amount_minor"], 49700)
            self.assertEqual(msg["sku"], "MLS-497")
            self.assertEqual(msg["idempotency_key"], msg["payment_reference"])
            self.assertEqual(msg["currency"], "usd")
            outbound.append(msg)
            return Ack202()

        with patch.object(main, "urlopen", side_effect=capture):
            status, response = self.post(self.event())
            self.assertEqual(status, 200)
            self.assertTrue(response["fulfillment_notified"])
            self.assertEqual(self.status(), "FULFILLMENT_NOTIFIED")
            status2, replay = self.post(self.event())
            self.assertEqual(status2, 200)
            self.assertTrue(replay["duplicate"])
            self.assertTrue(replay["fulfillment_notified"])

        self.assertEqual(len(outbound), 1)
        self.assertEqual(main.aggregate_revenue()["paid_events"], 1)
        self.assertEqual(main.fulfillment_summary()["fulfillment_notified"], 1)

    def test_bad_signature_or_unpaid_session_never_dispatches(self):
        with patch.object(main, "urlopen", side_effect=AssertionError("outbound attempted")):
            bad_status, _ = self.post(self.event(), valid_signature=False)
            self.assertEqual(bad_status, 400)
            unpaid_status, response = self.post(self.event(paid=False))
            self.assertEqual(unpaid_status, 200)
            self.assertFalse(response["payment_queued"])
            self.assertIsNone(self.status())

    def test_unknown_sku_held_without_outbound(self):
        with patch.object(main, "urlopen", side_effect=AssertionError("outbound attempted")):
            result, response = self.post(self.event(sku="unverified-offer"))
            self.assertEqual(result, 200)
            self.assertTrue(response["manual_review_required"])
            self.assertEqual(self.status(), "PAID_MANUAL_REVIEW")

    def test_missing_receiver_token_fails_closed_and_retains_pending(self):
        with patch.object(main, "FULFILLMENT_WEBHOOK_TOKEN", ""):
            with patch.object(main, "urlopen", side_effect=AssertionError("outbound attempted")):
                result, response = self.post(self.event())
        self.assertEqual(result, 502)
        self.assertFalse(response["fulfillment_notified"])
        self.assertEqual(self.status(), "PAID_PENDING_FULFILLMENT")

    def test_short_downstream_token_is_rejected_before_attempt(self):
        with patch.object(main, "FULFILLMENT_WEBHOOK_TOKEN", "short-fixture"):
            with patch.object(main, "urlopen", side_effect=AssertionError("outbound attempted")):
                code, response = self.post(self.event())
        self.assertEqual(code, 502)
        self.assertFalse(response["fulfillment_notified"])
        self.assertEqual(self.status(), "PAID_PENDING_FULFILLMENT")
        self.assertEqual(main.fulfillment_summary()["fulfillment_attempting"], 0)

    def test_downstream_timeout_requires_reconciliation_not_blind_replay(self):
        outbound = []
        def timeout(_request, _timeout=None, **_kw):
            outbound.append(1)
            raise URLError("fixture-timeout")
        with patch.object(main, "urlopen", side_effect=timeout):
            first, response = self.post(self.event())
            self.assertEqual(first, 502)
            self.assertFalse(response["fulfillment_notified"])
            self.assertEqual(self.status(), "FULFILLMENT_OUTCOME_UNKNOWN")
            second, replay = self.post(self.event())
            self.assertEqual(second, 200)
            self.assertTrue(replay["manual_reconciliation_required"])
            self.assertEqual(replay["fulfillment_status"], "FULFILLMENT_OUTCOME_UNKNOWN")
        self.assertEqual(len(outbound), 1)


if __name__ == "__main__":
    unittest.main()
