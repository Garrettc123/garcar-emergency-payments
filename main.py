"""Garcar Stripe webhook receiver with verified, idempotent payment intake."""

import hashlib
import hmac
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen(request, timeout=10):
    # A downstream redirect or process proxy must never forward the bearer
    # token or buyer data. ProxyHandler({}) ignores HTTP(S)_PROXY.
    return build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout)

PORT = int(os.environ.get("PORT", "8080"))
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
METRICS_READ_TOKEN = os.environ.get("METRICS_READ_TOKEN", "")
ALLOW_UNVERIFIED_WEBHOOKS = os.environ.get("ALLOW_UNVERIFIED_WEBHOOKS", "false").lower() == "true"
GARCAR_ENVIRONMENT = os.environ.get("GARCAR_ENVIRONMENT", "production").strip().lower()
SERVER_HOST = os.environ.get("HOST", "0.0.0.0").strip()
# Unsigned events are permissible ONLY on a loopback listener in local/test.
# A production host setting always requires Stripe signature verification.
UNSIGNED_LOCAL_TEST = (
    ALLOW_UNVERIFIED_WEBHOOKS
    and GARCAR_ENVIRONMENT in {"local", "test"}
    and SERVER_HOST == "127.0.0.1"
)
FULFILLMENT_WEBHOOK_URL = os.environ.get("FULFILLMENT_WEBHOOK_URL", "")
FULFILLMENT_WEBHOOK_TOKEN = os.environ.get("FULFILLMENT_WEBHOOK_TOKEN", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
DB_PATH = Path(os.environ.get("DB_PATH", str(DATA_DIR / "garcar_payments.sqlite3")))
SIGNATURE_TOLERANCE_SECONDS = int(os.environ.get("STRIPE_SIGNATURE_TOLERANCE_SECONDS", "300"))

# Verified against the operator's Stripe live Payment Links on 2026-11-30.
# A signed session must match its Stripe payment_link, SKU, amount, and USD
# currency. Anything else remains recorded for manual review (never discarded).
VERIFIED_PAYMENT_LINK_OFFERS = {
    "plink_1UEcv4FKGbk21LK57hRic0dR": ("MLS-497", 49700, "usd"),
    "plink_1UHN4YFKGbk21LK5Hyg4W2Cf": ("AI-AUDIT-299", 29900, "usd"),
    "plink_1UExqpFKGbk21LK5PHxGbDRd": ("LB-2500", 250000, "usd"),
    "plink_1UGpMIFKGbk21LK5RHl8asRI": ("LB-2500", 250000, "usd"),
}
FULFILLABLE_EVENTS = {
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "invoice.paid",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(message: str) -> None:
    print(f"[{utc_now()}] {message}", flush=True)


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def init_db() -> None:
    with _connect() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS stripe_events (
                event_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                received_at TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payments (
                payment_reference TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                customer_email TEXT,
                amount_minor INTEGER NOT NULL,
                currency TEXT NOT NULL,
                offer_name TEXT NOT NULL,
                sku TEXT NOT NULL,
                fulfill_hours INTEGER NOT NULL,
                session_id TEXT,
                recurring INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                verified_payment_link TEXT,
                FOREIGN KEY(event_id) REFERENCES stripe_events(event_id)
            );
            CREATE INDEX IF NOT EXISTS idx_payments_created_at ON payments(created_at);
            """
        )
        # Legacy metadata is not proof of Stripe top-level Payment Link provenance.
        connection.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(payments)")}
        if "verified_payment_link" not in columns:
            connection.execute("ALTER TABLE payments ADD COLUMN verified_payment_link TEXT")
        connection.create_function("receipt_needs_review", 5, stored_receipt_needs_review)
        connection.execute("""
            UPDATE payments SET status = 'PAID_MANUAL_REVIEW'
            WHERE status = 'PAID_PENDING_FULFILLMENT'
              AND receipt_needs_review(metadata_json, sku, amount_minor, currency, verified_payment_link)
        """)


def verify_stripe_signature(payload: bytes, signature_header: str, secret: str, now: int | None = None) -> bool:
    if not secret or not signature_header:
        return False
    timestamp = None
    signatures = []
    for part in signature_header.split(","):
        key, separator, value = part.partition("=")
        if not separator:
            continue
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if not timestamp or not signatures:
        return False
    try:
        signed_at = int(timestamp)
    except ValueError:
        return False
    current_time = int(time.time()) if now is None else now
    if abs(current_time - signed_at) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    signed_payload = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, candidate) for candidate in signatures)


def metrics_authorized(authorization: str) -> bool:
    """Compare the complete metrics bearer token without exposing its value."""
    if (not METRICS_READ_TOKEN.isascii() or not METRICS_READ_TOKEN
            or not authorization.isascii() or not authorization.startswith("Bearer ")):
        return False
    return hmac.compare_digest(authorization[7:], METRICS_READ_TOKEN)


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _metadata(obj: dict) -> dict:
    raw = obj.get("metadata") or {}
    return raw if isinstance(raw, dict) else {}


def explicit_sku(metadata: dict) -> str:
    raw_sku = metadata.get("sku") or metadata.get("offer_id")
    return raw_sku.strip() if isinstance(raw_sku, str) else ""


def offer_needs_review(sku: str, amount_minor: int, currency: str,
                       payment_link: str | None = None) -> bool:
    """Unknown orders are retained for review, never auto-handed-off.

    Link identity comes from Stripe's signed Checkout Session top-level field,
    not from metadata that merely asserts a link or names an offer.
    A SKU/amount allow-list without that link is not authorization to fulfill.
    """
    if type(amount_minor) is not int or currency != "usd":
        return True
    expected = VERIFIED_PAYMENT_LINK_OFFERS.get(payment_link) if isinstance(payment_link, str) else None
    return expected is None or expected != (sku, amount_minor, currency)


def stored_receipt_needs_review(metadata_json: str, sku: str, amount_minor: int, currency: str,
                                verified_payment_link: str | None = None) -> bool:
    try:
        metadata = json.loads(metadata_json)
    except (ValueError, TypeError):
        return True
    return (not isinstance(metadata, dict) or explicit_sku(metadata) != sku
            or offer_needs_review(sku, amount_minor, currency,
                                  verified_payment_link))


def resolve_offer(obj: dict, amount_minor: int) -> dict:
    metadata = _metadata(obj)
    sku = explicit_sku(metadata)
    name = str(metadata.get("offer_name") or metadata.get("product_name") or "").strip()
    hours = _safe_int(metadata.get("fulfill_hours"), 0)
    if sku or name:
        return {
            "sku": sku or "metadata-offer",
            "name": name or sku,
            "fulfill_hours": hours if 1 <= hours <= 720 else 48,
        }
    if amount_minor == 49700:
        return {
            "sku": "manual-review-497",
            "name": "$497 offer (manual review — add sku metadata)",
            "fulfill_hours": 48,
        }
    return {
        "sku": "manual-review-unattributed",
        "name": f"Unattributed payment ({amount_minor} minor units) — manual review",
        "fulfill_hours": 48,
    }


def extract_payment(event: dict) -> dict | None:
    event_type = str(event.get("type") or "")
    if event_type not in FULFILLABLE_EVENTS:
        return None
    obj = (event.get("data") or {}).get("object") or {}
    if not isinstance(obj, dict):
        return None
    if event_type.startswith("checkout.session"):
        if str(obj.get("payment_status") or "").lower() != "paid":
            return None
        amount_minor = _safe_int(obj.get("amount_total"))
        currency = str(obj.get("currency") or "").lower()
        customer_email = ((obj.get("customer_details") or {}).get("email") or obj.get("customer_email") or "")
        payment_intent = str(obj.get("payment_intent") or obj.get("id") or "")
        recurring = False
    else:  # invoice.paid
        amount_minor = _safe_int(obj.get("amount_paid"))
        currency = str(obj.get("currency") or "").lower()
        customer_email = str(obj.get("customer_email") or "")
        payment_intent = str(obj.get("payment_intent") or obj.get("id") or "")
        recurring = True
    if amount_minor <= 0:
        return None
    offer = resolve_offer(obj, amount_minor)
    sku = offer["sku"]
    payment_link = obj.get("payment_link") if event_type.startswith("checkout.session") else None
    if not isinstance(payment_link, str):
        payment_link = None
    hold = offer_needs_review(sku, amount_minor, currency, payment_link)
    receipt_metadata = dict(_metadata(obj))
    # Overwrite any user-supplied reserved metadata key with Stripe's session field.
    receipt_metadata["_verified_payment_link"] = payment_link
    payment_reference = payment_intent or f"{event.get('id')}-{amount_minor}"
    return {
        "payment_reference": payment_reference,
        "event_id": str(event.get("id") or ""),
        "event_type": event_type,
        "customer_email": str(customer_email or ""),
        "amount_minor": amount_minor,
        "currency": currency,
        "offer_name": offer["name"],
        "sku": offer["sku"],
        "fulfill_hours": offer["fulfill_hours"],
        "session_id": str(obj.get("id") or ""),
        "recurring": 1 if recurring else 0,
        "status": "PAID_MANUAL_REVIEW" if hold else "PAID_PENDING_FULFILLMENT",
        "created_at": utc_now(),
        "metadata_json": json.dumps(receipt_metadata, sort_keys=True),
        "verified_payment_link": payment_link,
    }


def record_event(event: dict, payload: bytes) -> tuple[bool, dict | None]:
    event_id = str(event.get("id") or "").strip()
    event_type = str(event.get("type") or "").strip()
    if not event_id or not event_type:
        raise ValueError("Stripe event must include id and type")
    payment = extract_payment(event)
    with _connect() as connection:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO stripe_events(event_id, event_type, received_at, payload_sha256) VALUES (?, ?, ?, ?)",
            (event_id, event_type, utc_now(), hashlib.sha256(payload).hexdigest()),
        )
        if cursor.rowcount == 0:
            prior = connection.execute("SELECT payload_sha256 FROM stripe_events WHERE event_id = ?", (event_id,)).fetchone()
            if not prior or not hmac.compare_digest(prior["payload_sha256"], hashlib.sha256(payload).hexdigest()):
                raise ValueError("Stripe event ID conflicts with stored payload digest")
            return False, None
        if payment:
            payment_cursor = connection.execute(
                """
                INSERT OR IGNORE INTO payments(
                    payment_reference, event_id, event_type, customer_email, amount_minor,
                    currency, offer_name, sku, fulfill_hours, session_id, recurring,
                    status, created_at, metadata_json, verified_payment_link
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuple(payment[key] for key in (
                    "payment_reference", "event_id", "event_type", "customer_email", "amount_minor",
                    "currency", "offer_name", "sku", "fulfill_hours", "session_id", "recurring",
                    "status", "created_at", "metadata_json", "verified_payment_link"
                )),
            )
            if payment_cursor.rowcount == 0:
                payment = None
    return True, payment


def reserve_fulfillment_attempt(payment_reference: str) -> bool:
    """Claim one handoff attempt; crash never falsely marks it delivered."""
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM payments WHERE payment_reference = ?", (payment_reference,)).fetchone()
        if not row or stored_receipt_needs_review(row["metadata_json"], row["sku"], row["amount_minor"], row["currency"], row["verified_payment_link"]):
            connection.execute("UPDATE payments SET status = 'PAID_MANUAL_REVIEW' WHERE payment_reference = ? AND status = 'PAID_PENDING_FULFILLMENT'", (payment_reference,))
            return False
        cursor = connection.execute(
            """
            UPDATE payments SET status = 'FULFILLMENT_ATTEMPTING'
            WHERE payment_reference = ? AND status = 'PAID_PENDING_FULFILLMENT'
            """,
            (payment_reference,),
        )
        return cursor.rowcount == 1


def finish_fulfillment_attempt(payment_reference: str, *, confirmed: bool) -> None:
    """Unknown outcomes require reconciliation; never retry blindly."""
    status = "FULFILLMENT_NOTIFIED" if confirmed else "FULFILLMENT_OUTCOME_UNKNOWN"
    with _connect() as connection:
        cursor = connection.execute(
            """
            UPDATE payments SET status = ?
            WHERE payment_reference = ? AND status = 'FULFILLMENT_ATTEMPTING'
            """,
            (status, payment_reference),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("fulfillment state transition lost or already consumed")


def fulfillment_summary() -> dict:
    """No PII; status counts for manual reconciliation and monitoring."""
    with _connect() as connection:
        rows = connection.execute(
            "SELECT status, COUNT(*) AS count FROM payments GROUP BY status"
        ).fetchall()
    counts = {row["status"]: row["count"] for row in rows}
    return {
        "paid_pending_fulfillment": counts.get("PAID_PENDING_FULFILLMENT", 0),
        "paid_manual_review": counts.get("PAID_MANUAL_REVIEW", 0),
        "fulfillment_attempting": counts.get("FULFILLMENT_ATTEMPTING", 0),
        "fulfillment_outcome_unknown": counts.get("FULFILLMENT_OUTCOME_UNKNOWN", 0),
        "fulfillment_notified": counts.get("FULFILLMENT_NOTIFIED", 0),
        "no_customer_identifiers": True,
        "note": "Notification does not mean service was delivered; reconcile unknown outcomes before retry.",
    }


def valid_fulfillment_receipt(status: int, body: bytes, reference: str) -> bool:
    """Only a reference-bound durable intake acknowledgment counts as notified."""
    if status not in (200, 202) or not isinstance(body, bytes) or not 0 < len(body) <= 4096:
        return False
    try:
        def unique(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("duplicate receipt key")
                obj[key] = value
            return obj
        receipt = json.loads(body, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        return False
    return (isinstance(receipt, dict)
            and receipt.get("accepted") is True
            and receipt.get("duplicate") is (status == 200)
            and receipt.get("payment_reference") == reference
            and receipt.get("processing_status") == "RECEIVED_UNFULFILLED"
            and receipt.get("revenue_verification") == "upstream_stripe_reconciliation_required")


def notify_fulfillment(payment: dict) -> bool:
    # An untagged or name-only payment must never trigger an external handoff.
    if payment.get("status") != "PAID_PENDING_FULFILLMENT":
        return False
    if not FULFILLMENT_WEBHOOK_URL:
        return False
    # Never send buyer identity, payment references or order details without
    # authenticating the downstream receiver. If credentials are missing,
    # preserve the pending row for an explicitly authorized later retry.
    # enterprise/api.py requires a receiver token of at least 32 characters.
    # Reject a misconfigured short token before reserving a fulfillment attempt:
    # otherwise a predictable 401 from staging becomes an ambiguous outcome.
    if len(FULFILLMENT_WEBHOOK_TOKEN) < 32:
        log("Fulfillment withheld: downstream bearer token missing or too short")
        return False
    try:
        target = urlparse(FULFILLMENT_WEBHOOK_URL)
        if (target.scheme != "https" or not target.hostname
                or target.username is not None or target.password is not None
                or target.hostname.lower() in {"localhost", "127.0.0.1", "::1"}
                or target.fragment or target.query or target.port not in (None, 443)):
            log("Fulfillment target rejected: must be a nonlocal HTTPS endpoint")
            return False
    except ValueError:
        log("Fulfillment target rejected: invalid URL")
        return False
    if not reserve_fulfillment_attempt(payment["payment_reference"]):
        log("Fulfillment already attempted; requires state reconciliation before resending")
        return False
    payload = {
        "event": "garcar.payment.received",
        "payment_reference": payment["payment_reference"],
        "customer_email": payment["customer_email"],
        "amount_minor": payment["amount_minor"],
        "currency": payment["currency"],
        "offer_name": payment["offer_name"],
        "sku": payment["sku"],
        "fulfill_hours": payment["fulfill_hours"],
        "created_at": payment["created_at"],
        "idempotency_key": payment["payment_reference"],
    }
    body = json.dumps(payload).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "garcar-payments/2.1",
        "Idempotency-Key": payment["payment_reference"],
    }
    if FULFILLMENT_WEBHOOK_TOKEN:
        headers["Authorization"] = f"Bearer {FULFILLMENT_WEBHOOK_TOKEN}"
    confirmed = False
    try:
        with urlopen(
            Request(FULFILLMENT_WEBHOOK_URL, data=body, headers=headers, method="POST"),
            timeout=10,
        ) as response:
            confirmed = valid_fulfillment_receipt(
                response.status, response.read(4097), payment["payment_reference"]
            )
    except Exception as exc:
        # Network timeout, reset, non-2xx HTTP: the remote side might still
        # have applied the action. Failing open and auto-retrying could
        # duplicate client fulfillment.
        log(f"Fulfillment notification outcome unknown: {type(exc).__name__}")
    finally:
        finish_fulfillment_attempt(payment["payment_reference"], confirmed=confirmed)
    return confirmed


def aggregate_revenue() -> dict:
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT COUNT(*) AS paid_events,
                   COALESCE(SUM(amount_minor), 0) AS gross_minor,
                   COALESCE(SUM(CASE WHEN recurring = 1 THEN amount_minor ELSE 0 END), 0) AS recurring_collections_minor
            FROM payments
            """
        ).fetchone()
    return {
        "paid_events": row["paid_events"],
        "gross_collected_minor": row["gross_minor"],
        "recurring_collections_minor": row["recurring_collections_minor"],
        "currency_note": "Amounts are stored in each payment's currency; do not combine mixed currencies for accounting.",
        "mrr_note": "Recurring collections are not normalized MRR. Use Stripe Billing for authoritative MRR.",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "GarcarPayments/2.0"

    def log_message(self, format_string, *args):
        log(f"HTTP {self.address_string()} {format_string % args}")

    def _json(self, status: int, body: dict):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/revenue", "/mrr", "/fulfillment-status"):
            if not METRICS_READ_TOKEN:
                self._json(503, {"error": "private metrics not configured"})
                return
            if not metrics_authorized(self.headers.get("Authorization", "")):
                self._json(403, {"error": "forbidden"})
                return
        if path == "/health":
            self._json(200, {
                "alive": True,
                "webhook_signature_configured": bool(STRIPE_WEBHOOK_SECRET),
                "unsigned_local_test_enabled": bool(UNSIGNED_LOCAL_TEST),
                "fulfillment_configured": bool(FULFILLMENT_WEBHOOK_URL and FULFILLMENT_WEBHOOK_TOKEN),
                "ready_for_live_webhooks": bool(STRIPE_WEBHOOK_SECRET),
            })
        elif path == "/ready":
            configured = bool(STRIPE_WEBHOOK_SECRET)
            self._json(200 if configured else 503, {
                "ready": configured,
                "reason": "signature_configured" if configured
                          else "stripe_webhook_signing_secret_missing",
            })
        elif path in ("/revenue", "/mrr"):
            self._json(200, aggregate_revenue())
        elif path == "/fulfillment-status":
            self._json(200, fulfillment_summary())
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if urlparse(self.path).path != "/stripe-webhook":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json(400, {"error": "invalid content length"})
            return
        if length <= 0 or length > 2_000_000:
            self._json(413, {"error": "invalid payload size"})
            return
        payload = self.rfile.read(length)
        signature = self.headers.get("Stripe-Signature", "")
        if STRIPE_WEBHOOK_SECRET:
            if not verify_stripe_signature(payload, signature, STRIPE_WEBHOOK_SECRET):
                self._json(400, {"error": "invalid signature"})
                return
        elif not UNSIGNED_LOCAL_TEST:
            log("Webhook rejected: signature required; unsigned mode is loopback local/test only")
            self._json(503, {"error": "webhook signature required"})
            return
        else:
            log("WARNING: unsigned local-only test request accepted")
        try:
            event = json.loads(payload)
            if not isinstance(event, dict):
                raise ValueError("Stripe event must be an object")
            # A production endpoint must never treat synthetic / test-mode events as revenue.
            if event.get("livemode") is not True:
                self._json(200, {"received": True, "ignored": True, "reason": "non_live_event"})
                return
            inserted, payment = record_event(event, payload)
        except (json.JSONDecodeError, ValueError) as exc:
            self._json(400, {"error": str(exc)})
            return
        except sqlite3.Error:
            log("Database write failed")
            self._json(500, {"error": "database unavailable"})
            return
        if not inserted:
            # Stripe may redeliver an event after the receiver timed out.
            # Only never-attempted pending rows may be dispatched again.
            prior = None
            try:
                event_id = str(event.get("id") or "").strip()
                with _connect() as connection:
                    row = connection.execute(
                        "SELECT * FROM payments WHERE event_id = ? LIMIT 1",
                        (event_id,),
                    ).fetchone()
                    if row:
                        prior = dict(row)
            except sqlite3.Error as exc:
                log(f"Duplicate-event payment state lookup failed: {type(exc).__name__}")
                self._json(500, {"error": "database unavailable", "duplicate": True})
                return
            if prior and prior["status"] == "PAID_MANUAL_REVIEW":
                self._json(200, {"received": True, "duplicate": True, "manual_review_required": True})
                return
            if prior and prior["status"] in (
                    "FULFILLMENT_ATTEMPTING", "FULFILLMENT_OUTCOME_UNKNOWN"):
                self._json(200, {
                    "received": True, "duplicate": True,
                    "manual_reconciliation_required": True,
                    "fulfillment_status": prior["status"],
                })
                return
            if prior and prior["status"] == "FULFILLMENT_NOTIFIED":
                self._json(200, {
                    "received": True, "duplicate": True,
                    "fulfillment_notified": True,
                })
                return
            if (prior and prior["status"] == "PAID_PENDING_FULFILLMENT"
                    and FULFILLMENT_WEBHOOK_URL):
                if notify_fulfillment(prior):
                    self._json(200, {
                        "received": True, "duplicate": True,
                        "fulfillment_notified": True,
                    })
                    return
                self._json(200, {
                    "received": True, "duplicate": True,
                    "manual_reconciliation_required": True,
                    "note": "Fulfillment delivery not confirmed; inspect outcome status.",
                })
                return
            self._json(200, {"received": True, "duplicate": True,
                             "payment_pending_manual_fulfillment": bool(prior)})
            return
        notified = notify_fulfillment(payment) if payment else False
        if payment:
            log(f"PAYMENT QUEUED reference={payment['payment_reference']} sku={payment['sku']} amount_minor={payment['amount_minor']}")
            if (FULFILLMENT_WEBHOOK_URL and payment["status"] == "PAID_PENDING_FULFILLMENT"
                    and not notified):
                # Return non-2xx so Stripe retries; payment row already persisted.
                self._json(502, {
                    "received": True,
                    "payment_queued": True,
                    "fulfillment_notified": False,
                    "error": "fulfillment delivery unconfirmed — reconcile before any retry",
                })
                return
        self._json(200, {
            "received": True,
            "payment_queued": bool(payment),
            "manual_review_required": bool(payment and payment["status"] == "PAID_MANUAL_REVIEW"),
            "fulfillment_notified": notified,
        })


def main():
    init_db()
    if not STRIPE_WEBHOOK_SECRET and not UNSIGNED_LOCAL_TEST:
        log("STRIPE_WEBHOOK_SECRET missing: /ready returns 503 and webhooks are rejected")
    if ALLOW_UNVERIFIED_WEBHOOKS and not UNSIGNED_LOCAL_TEST:
        log("Unsigned test flag ignored outside loopback local/test environment")
    log(f"Garcar Payments listening on {SERVER_HOST}:{PORT}")
    ThreadingHTTPServer((SERVER_HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
