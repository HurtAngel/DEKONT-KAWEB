import importlib
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import patch

REPO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)


class _FakeCursor:
    def __init__(self, store, fail_on_write=False):
        self.store = store
        self.fail_on_write = fail_on_write
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, sql, params=None):
        sql_norm = " ".join(sql.strip().split()).upper()
        if sql_norm.startswith("CREATE TABLE IF NOT EXISTS DEKONTIKA_COLLECTIONS"):
            self.store["schema_created"] = True
            return
        if sql_norm.startswith("SELECT COLLECTION, DATA FROM DEKONTIKA_COLLECTIONS"):
            self._rows = [(k, v) for k, v in self.store["rows"].items()]
            return
        if sql_norm.startswith("INSERT INTO DEKONTIKA_COLLECTIONS"):
            if self.fail_on_write:
                raise RuntimeError("Simulated PG write error")
            col, data_str = params
            self.store["rows"][col] = data_str
            return

    def fetchall(self):
        return list(self._rows)


class _FakePGConn:
    def __init__(self, store, fail_on_write=False):
        self.store = store
        self.fail_on_write = fail_on_write
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return _FakeCursor(self.store, fail_on_write=self.fail_on_write)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class _FakePsycopg2:
    def __init__(self, store, require_stripped_cb=False):
        self.store = store
        self.require_stripped_cb = require_stripped_cb
        self.connect_calls = []

    def connect(self, dsn, connect_timeout=10):
        self.connect_calls.append(dsn)
        if self.require_stripped_cb and "channel_binding=" in dsn:
            raise RuntimeError("channel_binding=require not supported by driver")
        return _FakePGConn(self.store)


class NeonAndLoansAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_loans_db.json")
        os.environ["DB_FILE"] = cls.db_path
        os.environ["COOKIE_SECURE"] = "0"
        os.environ["ADMIN_PASSWORD"] = "adm_secret_123"
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("NEON_DATABASE_URL", None)
        os.environ.pop("MONGO_URI", None)

        if "app" in sys.modules:
            cls.bank_app = importlib.reload(sys.modules["app"])
        else:
            import app as bank_app
            cls.bank_app = bank_app

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("NEON_DATABASE_URL", None)
        cls.tmpdir.cleanup()

    def setUp(self):
        os.environ.pop("DATABASE_URL", None)
        self.bank_app._pg_initialized = False
        self.bank_app._pg_effective_dsn = None
        with self.bank_app.db_lock():
            db = self.bank_app.default_db()
            self.bank_app.normalize_db(db, create_admin=True)
            u = self.bank_app.new_user(db, "Borçlu Test", "user123", bakiye=1000.0)
            u["dogrulandi"] = True
            u["kredi_notu"] = 1000
            db["users"]["user@dekontika.test"] = u
            self.bank_app.save_db(db)

    def _login_client(self, email, password):
        c = self.bank_app.app.test_client()
        csrf = c.get("/api/session").get_json()["csrf"]
        r = c.post(
            "/api/login",
            json={"email": email, "password": password},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 200, r.get_json())
        return c, r.get_json()["csrf"]

    def test_neon_pg_persistence_channel_binding_fallback_and_init_safety(self):
        pg_store = {"schema_created": False, "rows": {}}
        fake_pg = _FakePsycopg2(pg_store, require_stripped_cb=True)
        dsn = "postgresql://user:pass@ep-example.aws.neon.tech/neondb?sslmode=require&channel_binding=require"

        with patch.dict(os.environ, {"DATABASE_URL": dsn}, clear=False), \
             patch.object(self.bank_app, "psycopg2", fake_pg):
            self.bank_app._pg_initialized = False
            self.bank_app._pg_effective_dsn = None

            self.assertEqual(self.bank_app.active_db_backend(), "neon_postgres")

            # Seed Neon from existing DB via init_db when table is empty
            self.bank_app.init_db()
            self.assertTrue(pg_store["schema_created"])
            self.assertIn("users", pg_store["rows"])
            self.assertIn("ayarlar", pg_store["rows"])
            self.assertIn("kredi_gecmisi", pg_store["rows"])
            self.assertNotIn("channel_binding=", self.bank_app._pg_effective_dsn)

            # Mutate & save via transaction
            with self.bank_app.transaction() as db:
                db["kasa"] = 4321.5
                db["users"]["user@dekontika.test"]["bakiye"] = 2500.0

            # Remove local JSON file to prove reads come solely from Neon PG
            if os.path.exists(self.db_path):
                os.remove(self.db_path)

            loaded = self.bank_app.load_db()
            self.assertEqual(loaded["kasa"], 4321.5)
            self.assertEqual(loaded["users"]["user@dekontika.test"]["bakiye"], 2500.0)

            # Backup endpoint returns live Neon PG JSON even without local file
            adm, _ = self._login_client("admin", "adm_secret_123")
            bak_r = adm.get("/api/admin/backup")
            self.assertEqual(bak_r.status_code, 200)
            bak_json = json.loads(bak_r.data.decode("utf-8"))
            self.assertEqual(bak_json["kasa"], 4321.5)

            # Simulate transient Neon outage during init_db -> existing Neon data must NOT be overwritten
            with patch.object(self.bank_app, "pg_load", return_value=("error", None)):
                self.bank_app.init_db()
            loaded_after = self.bank_app.load_db()
            self.assertEqual(loaded_after["kasa"], 4321.5)

    def test_no_automatic_credit_score_drop_or_auto_penalty(self):
        with self.bank_app.transaction() as db:
            u = db["users"]["user@dekontika.test"]
            u["kredi_notu"] = 950
            k = self.bank_app.create_loan_record(500.0, 525.0, 3, 175.0, 5.0)
            # Mark due date far in the past
            k["sonraki_taksit_ts"] = time.time() - (30 * 86400)
            u["krediler"].append(k)

        # Repeated load_db, user-data, and admin overview calls must NOT lower score or add penalties
        for _ in range(3):
            self.bank_app.load_db()

        uc, _ = self._login_client("user@dekontika.test", "user123")
        ud = uc.get("/api/user-data").get_json()
        self.assertEqual(ud["user"]["kredi_notu"], 950)
        self.assertEqual(ud["krediler"][0]["kalan_borc"], 525.0)
        self.assertEqual(ud["krediler"][0]["gecikme_sayisi"], 0)
        self.assertTrue(ud["krediler"][0]["vadesi_gecti"])

        adm, adm_csrf = self._login_client("admin", "adm_secret_123")
        ov = adm.get("/api/admin/overview").get_json()
        self.assertEqual(ov["users"]["user@dekontika.test"]["kredi_notu"], 950)
        self.assertEqual(len(ov["tum_krediler"]), 1)

        # Old bulk overdue trigger endpoint is disabled
        trig = adm.post("/api/admin/trigger-overdue-loans", json={}, headers={"X-CSRF-Token": adm_csrf})
        self.assertEqual(trig.status_code, 400)

        db_after = self.bank_app.load_db()
        self.assertEqual(db_after["users"]["user@dekontika.test"]["kredi_notu"], 950)
        self.assertEqual(db_after["users"]["user@dekontika.test"]["krediler"][0]["kalan_borc"], 525.0)

    def test_manual_credit_score_editing_and_manual_penalties_and_loan_history(self):
        with self.bank_app.transaction() as db:
            u = db["users"]["user@dekontika.test"]
            k = self.bank_app.create_loan_record(1000.0, 1050.0, 5, 210.0, 5.0)
            u["krediler"].append(k)
            kredi_id = k["kredi_id"]

        adm, adm_csrf = self._login_client("admin", "adm_secret_123")

        # 1) Manual credit score edit
        r_score = adm.post(
            "/api/admin/edit-user",
            json={"email": "user@dekontika.test", "action": "kredi_notu_ayarla", "kredi_notu": 1450},
            headers={"X-CSRF-Token": adm_csrf},
        )
        self.assertEqual(r_score.status_code, 200, r_score.get_json())
        ov1 = adm.get("/api/admin/overview").get_json()
        self.assertEqual(ov1["users"]["user@dekontika.test"]["kredi_notu"], 1450)
        self.assertEqual(ov1["kredi_ozet"]["aktif_adet"], 1)
        self.assertEqual(ov1["kredi_ozet"]["toplam_ana_para"], 1000.0)
        self.assertEqual(ov1["kredi_ozet"]["toplam_kalan_borc"], 1050.0)

        # 2) Manual penalty on a specific loan
        r_loan_pen = adm.post(
            "/api/admin/manage-loan",
            json={
                "email": "user@dekontika.test",
                "kredi_id": kredi_id,
                "action": "manuel_ceza",
                "ceza_tutari": 75.0,
                "not_cezasi": 120,
                "aciklama": "Geç ödeme cezası",
            },
            headers={"X-CSRF-Token": adm_csrf},
        )
        self.assertEqual(r_loan_pen.status_code, 200, r_loan_pen.get_json())
        ov2 = adm.get("/api/admin/overview").get_json()
        self.assertEqual(ov2["users"]["user@dekontika.test"]["kredi_notu"], 1330)
        loan2 = ov2["tum_krediler"][0]
        self.assertEqual(loan2["kalan_borc"], 1125.0)
        self.assertEqual(loan2["toplam_ceza"], 75.0)
        self.assertEqual(loan2["gecikme_sayisi"], 1)

        # 3) Manual penalty directly on user balance + score
        r_user_pen = adm.post(
            "/api/admin/edit-user",
            json={
                "email": "user@dekontika.test",
                "action": "manuel_ceza",
                "ceza_tutari": 100.0,
                "not_cezasi": 30,
                "aciklama": "Müfettiş cezası",
            },
            headers={"X-CSRF-Token": adm_csrf},
        )
        self.assertEqual(r_user_pen.status_code, 200, r_user_pen.get_json())
        ov3 = adm.get("/api/admin/overview").get_json()
        self.assertEqual(ov3["users"]["user@dekontika.test"]["bakiye"], 900.0)
        self.assertEqual(ov3["users"]["user@dekontika.test"]["kredi_notu"], 1300)
        self.assertEqual(ov3["kasa"], 100.0)

        # 4) Close loan -> appears in kredi_gecmisi
        r_close = adm.post(
            "/api/admin/manage-loan",
            json={"email": "user@dekontika.test", "kredi_id": kredi_id, "action": "sil"},
            headers={"X-CSRF-Token": adm_csrf},
        )
        self.assertEqual(r_close.status_code, 200)
        ov4 = adm.get("/api/admin/overview").get_json()
        self.assertEqual(len(ov4["tum_krediler"]), 0)
        self.assertEqual(len(ov4["kredi_gecmisi"]), 1)
        self.assertEqual(ov4["kredi_gecmisi"][0]["kredi_id"], kredi_id)
        self.assertEqual(ov4["kredi_gecmisi"][0]["toplam_ceza"], 75.0)

    def test_monthly_auto_approved_loan_limit(self):
        adm, adm_csrf = self._login_client("admin", "adm_secret_123")
        uc, u_csrf = self._login_client("user@dekontika.test", "user123")

        # Limit = 0 -> goes to pending requests
        r0 = uc.post("/api/action/kredi-cek", json={"tutar": 50, "hafta": 3}, headers={"X-CSRF-Token": u_csrf})
        self.assertEqual(r0.status_code, 200)
        self.assertFalse(r0.get_json()["auto_approved"])
        db0 = self.bank_app.load_db()
        self.assertEqual(len(db0["bekleyen_talepler"]), 1)
        self.assertEqual(len(db0["users"]["user@dekontika.test"]["krediler"]), 0)

        # Clear pending and enable monthly auto-approval limit of 500 TL
        with self.bank_app.transaction() as db:
            db["bekleyen_talepler"] = {}

        set_r = adm.post(
            "/api/admin/update-settings",
            json={"kredi_oto_onay_aylik_limit": 500},
            headers={"X-CSRF-Token": adm_csrf},
        )
        self.assertEqual(set_r.status_code, 200)

        # Request 300 TL -> cumulative 300 <= 500 -> auto-approved immediately
        r1 = uc.post("/api/action/kredi-cek", json={"tutar": 300, "hafta": 3}, headers={"X-CSRF-Token": u_csrf})
        self.assertEqual(r1.status_code, 200, r1.get_json())
        self.assertTrue(r1.get_json()["auto_approved"])

        ud1 = uc.get("/api/user-data").get_json()
        self.assertEqual(ud1["user"]["bakiye"], 1300.0)
        self.assertEqual(ud1["aylik_oto_kredi_limit"], 500.0)
        self.assertEqual(ud1["aylik_oto_kredi_kalan"], 200.0)
        self.assertEqual(len(ud1["krediler"]), 1)
        self.assertTrue(ud1["krediler"][0]["oto_onay"])

        # Request 200 TL -> cumulative 500 <= 500 -> also auto-approved immediately
        r2 = uc.post("/api/action/kredi-cek", json={"tutar": 200, "hafta": 3}, headers={"X-CSRF-Token": u_csrf})
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.get_json()["auto_approved"])

        # Request 100 TL -> cumulative 600 > 500 -> sent to pending requests for admin approval
        r3 = uc.post("/api/action/kredi-cek", json={"tutar": 100, "hafta": 3}, headers={"X-CSRF-Token": u_csrf})
        self.assertEqual(r3.status_code, 200)
        self.assertFalse(r3.get_json()["auto_approved"])

        db_final = self.bank_app.load_db()
        ym = datetime.now().strftime("%Y-%m")
        self.assertEqual(db_final["users"]["user@dekontika.test"]["aylik_kredi_toplam"][ym], 500.0)
        self.assertEqual(len(db_final["users"]["user@dekontika.test"]["krediler"]), 2)
        self.assertEqual(len(db_final["bekleyen_talepler"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
