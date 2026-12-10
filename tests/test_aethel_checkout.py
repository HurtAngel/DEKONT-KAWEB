import hashlib
import hmac
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)


class _MockAethelState:
    def __init__(self, secret, api_key):
        self.secret = secret
        self.api_key = api_key
        self.intents = {}
        self.received_webhooks = []


def _make_mock_aethel_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/api/billing/bank/verify-intent/"):
                key = (self.headers.get("X-Bank-Api-Key") or "").strip()
                if not hmac.compare_digest(key, state.api_key):
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":"Unauthorized"}')
                    return
                sid = self.path.rsplit("/", 1)[-1].split("?")[0]
                intent = state.intents.get(sid)
                if not intent:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b'{"error":"Not found"}')
                    return
                body = json.dumps({"success": True, "intent": intent, "expired": False}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path == "/api/billing/bank/webhook":
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length)
                sig_hdr = self.headers.get("X-Aethel-Signature") or self.headers.get("X-Bank-Signature") or ""
                ts_hdr = self.headers.get("X-Aethel-Timestamp") or self.headers.get("X-Bank-Timestamp") or ""
                sig_hex = sig_hdr[7:] if sig_hdr.lower().startswith("sha256=") else sig_hdr
                signed_msg = f"{ts_hdr}.".encode("utf-8") + raw_body if ts_hdr else raw_body
                expected = hmac.new(state.secret.encode("utf-8"), signed_msg, hashlib.sha256).hexdigest()
                if not sig_hex or not hmac.compare_digest(expected, sig_hex):
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":"Invalid signature"}')
                    return
                payload = json.loads(raw_body.decode("utf-8"))
                state.received_webhooks.append({
                    "payload": payload,
                    "headers": dict(self.headers),
                    "raw_body": raw_body,
                })
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"success":true}')
                return
            self.send_response(404)
            self.end_headers()

    return Handler


class DekontikaAethelCheckoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_bank_db.json")
        cls.secret = "whsec_test_shared_secret_123456"
        cls.api_key = "bk_live_test_shared_key_123456"

        cls.mock_state = _MockAethelState(cls.secret, cls.api_key)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_mock_aethel_handler(cls.mock_state))
        cls.mock_port = cls.httpd.server_address[1]
        cls.mock_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.mock_thread.start()

        cls.aethel_url = f"http://127.0.0.1:{cls.mock_port}"
        os.environ["DB_FILE"] = cls.db_path
        os.environ["COOKIE_SECURE"] = "0"
        os.environ["AETHEL_SITE_URL"] = cls.aethel_url
        os.environ["AETHEL_WEBHOOK_URL"] = f"{cls.aethel_url}/api/billing/bank/webhook"
        os.environ["AETHEL_VERIFY_INTENT_URL"] = f"{cls.aethel_url}/api/billing/bank/verify-intent"
        os.environ["AETHEL_WEBHOOK_SECRET"] = cls.secret
        os.environ["AETHEL_BANK_API_KEY"] = cls.api_key

        if "app" in sys.modules:
            cls.bank_app = importlib.reload(sys.modules["app"])
        else:
            import app as bank_app
            cls.bank_app = bank_app

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmpdir.cleanup()

    def setUp(self):
        self.mock_state.intents.clear()
        self.mock_state.received_webhooks.clear()
        with self.bank_app.transaction() as db:
            db["users"] = {}
            db["aethel_checkouts"] = {}
            db["bekleyen_kart_onaylari"] = {}
            db["dekontlar"] = []
            db["kasa"] = 0.0
            u1 = self.bank_app.new_user(db, "Test Payer", "secret123", bakiye=1500.0)
            u1["dogrulandi"] = True
            u1["ucd_aktif"] = False
            db["users"]["payer@dekontika.test"] = u1

            u2 = self.bank_app.new_user(db, "3D Payer", "secret123", bakiye=1500.0)
            u2["dogrulandi"] = True
            u2["ucd_aktif"] = True
            db["users"]["payer3d@dekontika.test"] = u2

    def _create_intent(self, session_id, username="aethel_user", plan_id="pro", plan_name="Aethel Pro", amount=499.0):
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        payload = f"{session_id}|{username}|{plan_id}|{amount:.2f}|TRY|{expires_at}"
        sig = hmac.new(self.secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        intent = {
            "session_id": session_id,
            "username": username,
            "plan_id": plan_id,
            "plan_name": plan_name,
            "amount": amount,
            "currency": "TRY",
            "status": "pending",
            "signature": sig,
            "return_url": f"{self.aethel_url}/",
            "expires_at": expires_at,
        }
        self.mock_state.intents[session_id] = intent
        return intent

    def _get_csrf(self, client):
        r = client.get("/api/session")
        self.assertEqual(r.status_code, 200)
        return r.get_json()["csrf"]

    def test_balance_payment_and_signed_webhook(self):
        intent = self._create_intent("chk_balance_001", amount=499.0)
        client = self.bank_app.app.test_client()
        csrf = self._get_csrf(client)

        login_r = client.post(
            "/api/login",
            json={"email": "payer@dekontika.test", "password": "secret123"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(login_r.status_code, 200)
        csrf = login_r.get_json()["csrf"]

        page_r = client.get(
            f"/checkout?session_id={intent['session_id']}&plan_id={intent['plan_id']}&amount=499.00&currency=TRY&username={intent['username']}&sig={intent['signature']}&expires_at={intent['expires_at']}"
        )
        self.assertEqual(page_r.status_code, 200)

        init_r = client.post(
            "/api/aethel/checkout/init",
            json={
                "session_id": intent["session_id"],
                "plan_id": intent["plan_id"],
                "amount": "499.00",
                "currency": "TRY",
                "username": intent["username"],
                "sig": intent["signature"],
                "expires_at": intent["expires_at"],
                "return_url": intent["return_url"],
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(init_r.status_code, 200)
        self.assertEqual(init_r.get_json()["checkout"]["verified_via"], "verify_intent_api")

        pay_r = client.post(
            "/api/aethel/checkout/pay",
            json={"session_id": intent["session_id"], "method": "balance"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(pay_r.status_code, 200)
        pay_data = pay_r.get_json()
        self.assertTrue(pay_data["webhook_delivered"])
        self.assertEqual(pay_data["checkout"]["status"], "completed")
        self.assertIn("checkout_status=success", pay_data["checkout"]["redirect_url"])

        db = self.bank_app.load_db()
        self.assertAlmostEqual(db["users"]["payer@dekontika.test"]["bakiye"], 1001.0, places=2)

        self.assertEqual(len(self.mock_state.received_webhooks), 1)
        wh = self.mock_state.received_webhooks[0]["payload"]
        self.assertEqual(wh["event"], "payment.succeeded")
        self.assertEqual(wh["session_id"], "chk_balance_001")
        self.assertEqual(wh["plan_id"], "pro")

        # Idempotent retry should not double-charge
        pay_r2 = client.post(
            "/api/aethel/checkout/pay",
            json={"session_id": intent["session_id"], "method": "balance"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(pay_r2.status_code, 200)
        db_after = self.bank_app.load_db()
        self.assertAlmostEqual(db_after["users"]["payer@dekontika.test"]["bakiye"], 1001.0, places=2)

    def test_card_3d_secure_approval_and_rejection_webhooks(self):
        # 1) Approval flow
        intent_ok = self._create_intent("chk_3d_ok", plan_id="ultra", plan_name="Aethel Ultra", amount=1199.0)
        client = self.bank_app.app.test_client()
        csrf = self._get_csrf(client)
        login_r = client.post(
            "/api/login",
            json={"email": "payer3d@dekontika.test", "password": "secret123"},
            headers={"X-CSRF-Token": csrf},
        )
        csrf = login_r.get_json()["csrf"]

        db = self.bank_app.load_db()
        card = db["users"]["payer3d@dekontika.test"]

        init_r = client.post(
            "/api/aethel/checkout/init",
            json={"session_id": intent_ok["session_id"], "sig": intent_ok["signature"], "expires_at": intent_ok["expires_at"]},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(init_r.status_code, 200)

        pay_r = client.post(
            "/api/aethel/checkout/pay",
            json={
                "session_id": intent_ok["session_id"],
                "method": "card",
                "kart_no": card["kart_no"],
                "skt": card["skt"],
                "cvv": card["cvv"],
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(pay_r.status_code, 200)
        self.assertEqual(pay_r.get_json()["status"], "3d_pending")
        onay_id = pay_r.get_json()["checkout"]["onay_id"]
        self.assertEqual(len(self.mock_state.received_webhooks), 0)

        dec_r = client.post(
            "/api/card/decision-3d",
            json={"onay_id": onay_id, "karar": "onay"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(dec_r.status_code, 200)
        self.assertEqual(len(self.mock_state.received_webhooks), 1)
        self.assertEqual(self.mock_state.received_webhooks[0]["payload"]["event"], "payment.succeeded")
        self.assertEqual(self.mock_state.received_webhooks[0]["payload"]["plan_id"], "ultra")

        # 2) Rejection flow
        intent_fail = self._create_intent("chk_3d_reject", plan_id="plus", plan_name="Aethel Plus", amount=199.0)
        client.post(
            "/api/aethel/checkout/init",
            json={"session_id": intent_fail["session_id"], "sig": intent_fail["signature"], "expires_at": intent_fail["expires_at"]},
            headers={"X-CSRF-Token": csrf},
        )
        pay_r2 = client.post(
            "/api/aethel/checkout/pay",
            json={
                "session_id": intent_fail["session_id"],
                "method": "card",
                "kart_no": card["kart_no"],
                "skt": card["skt"],
                "cvv": card["cvv"],
            },
            headers={"X-CSRF-Token": csrf},
        )
        onay_id2 = pay_r2.get_json()["checkout"]["onay_id"]
        dec_r2 = client.post(
            "/api/card/decision-3d",
            json={"onay_id": onay_id2, "karar": "red"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(dec_r2.status_code, 200)
        self.assertEqual(len(self.mock_state.received_webhooks), 2)
        self.assertEqual(self.mock_state.received_webhooks[1]["payload"]["event"], "payment.failed")

    def test_cancel_and_invalid_intent_rejected(self):
        intent = self._create_intent("chk_cancel_001", plan_id="plus", amount=199.0)
        client = self.bank_app.app.test_client()
        csrf = self._get_csrf(client)

        bad_r = client.post(
            "/api/aethel/checkout/init",
            json={"session_id": "chk_does_not_exist", "sig": "deadbeef"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(bad_r.status_code, 404)

        client.post(
            "/api/aethel/checkout/init",
            json={"session_id": intent["session_id"], "sig": intent["signature"], "expires_at": intent["expires_at"]},
            headers={"X-CSRF-Token": csrf},
        )
        cancel_r = client.post(
            "/api/aethel/checkout/cancel",
            json={"session_id": intent["session_id"], "reason": "Vazgeçildi"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(cancel_r.status_code, 200)
        self.assertTrue(cancel_r.get_json()["webhook_delivered"])
        self.assertEqual(self.mock_state.received_webhooks[0]["payload"]["event"], "checkout.canceled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
