"""Offline tests for app.py.

Gmail SMTP is replaced by a mock, so NO email is sent. The database is a temporary
SQLite file. All addresses use reserved example.com names and all credentials are fake.

Run from the folder that contains app.py:
    python -m unittest -v test_app
"""
import os
import ssl
import smtplib
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

# Environment must be set BEFORE app is imported (app reads DB path and admin setup at import time).
_TMP = tempfile.mkdtemp(prefix="salon-test-")
os.environ["SALON_DB_PATH"] = os.path.join(_TMP, "test_salon.db")
os.environ["SECRET_KEY"] = "test-only-secret"
os.environ["SALON_ADMIN_USERNAME"] = "test-admin"
os.environ["SALON_ADMIN_PASSWORD"] = "test-password-123"
os.environ["MAIL_USERNAME"] = "salon-sender@example.com"
os.environ["MAIL_PASSWORD"] = "fake-app-password-0000"
os.environ["MAIL_RECEIVER"] = "owner@example.com"

import app as salon  # noqa: E402

FUTURE = (date.today() + timedelta(days=7)).isoformat()
OWNER = "owner@example.com"
CUSTOMER = "customer@example.com"
ADMIN_USER = "test-admin"
ADMIN_PASS = "test-password-123"
FAKE_PASSWORD = "fake-app-password-0000"


def payload(**extra):
    body = {
        "customer_name": "Test Customer", "email": CUSTOMER, "phone": "555-0100",
        "service_id": 1, "appointment_date": FUTURE, "appointment_time": "10:00", "notes": "",
    }
    body.update(extra)
    return body


class SalonEmailTests(unittest.TestCase):

    def setUp(self):
        self.client = salon.app.test_client()
        with salon.db() as c:
            c.execute("DELETE FROM bookings")
        patcher = mock.patch.object(salon.smtplib, "SMTP")
        self.smtp_class = patcher.start()
        self.addCleanup(patcher.stop)
        self.server = self.smtp_class.return_value.__enter__.return_value
        self.server.send_message.return_value = {}  # {} means SMTP accepted every recipient

    # ---- helpers ----
    def sent(self):
        return [call.args[0] for call in self.server.send_message.call_args_list]

    def sent_to(self, address):
        return [m for m in self.sent() if m["To"] == address]

    def admin_login(self):
        r = self.client.post("/api/admin/login", json={"username": ADMIN_USER, "password": ADMIN_PASS})
        self.assertEqual(r.status_code, 200)
        return r.get_json()["csrf"]

    def make_booking(self, **extra):
        r = self.client.post("/api/bookings", json=payload(**extra))
        self.assertEqual(r.status_code, 201, r.get_json())
        return r.get_json()["reference"]

    def row(self, ref):
        with salon.db() as c:
            return c.execute("SELECT id, status FROM bookings WHERE reference=?", (ref,)).fetchone()

    def set_status(self, booking_id, csrf, **body):
        return self.client.patch(f"/api/admin/bookings/{booking_id}", json=body,
                                 headers={"X-CSRF-Token": csrf})

    # ---- new booking emails ----
    def test_new_booking_saves_and_emails_owner_and_customer(self):
        ref = self.make_booking()
        self.assertEqual(self.row(ref)["status"], "Pending")
        self.assertEqual(len(self.sent()), 2)
        owner_msg = self.sent_to(OWNER)
        customer_msg = self.sent_to(CUSTOMER)
        self.assertEqual(len(owner_msg), 1)
        self.assertEqual(len(customer_msg), 1)
        self.assertIn("New Salon Booking", owner_msg[0]["Subject"])
        self.assertIn("Booking Request Received", customer_msg[0]["Subject"])
        self.assertNotIn("Confirmed", customer_msg[0]["Subject"])

    def test_pending_customer_email_has_real_line_breaks_not_literal_backslash_n(self):
        self.make_booking()
        body = self.sent_to(CUSTOMER)[0].get_content()
        self.assertNotIn("\\n", body)
        self.assertIn("booking request, not a confirmed appointment", " ".join(body.split()))

    def test_smtp_uses_verified_tls_then_login_then_send(self):
        self.make_booking()
        self.smtp_class.assert_called_with("smtp.gmail.com", 587, timeout=15)
        ctx = self.server.starttls.call_args.kwargs["context"]
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        names = [c[0] for c in self.server.method_calls]
        self.assertLess(names.index("login"), names.index("send_message"))
        self.assertEqual(self.server.login.call_args.args,
                         ("salon-sender@example.com", FAKE_PASSWORD))

    def test_password_never_appears_in_api_response(self):
        r = self.client.post("/api/bookings", json=payload())
        self.assertNotIn(FAKE_PASSWORD, r.get_data(as_text=True))

    def test_owner_email_failure_does_not_block_customer_email_or_booking(self):
        def fail_for_owner(message):
            if message["To"] == OWNER:
                raise smtplib.SMTPException("simulated owner failure")
            return {}
        self.server.send_message.side_effect = fail_for_owner
        ref = self.make_booking()
        self.assertEqual(self.row(ref)["status"], "Pending")
        self.assertEqual(len(self.sent_to(CUSTOMER)), 1)

    def test_customer_email_failure_keeps_booking_saved(self):
        self.server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"Bad credentials")
        ref = self.make_booking()  # must still return 201
        self.assertEqual(self.row(ref)["status"], "Pending")

    def test_refused_recipient_is_not_reported_as_sent(self):
        self.server.send_message.return_value = {CUSTOMER: (550, b"5.1.1 no such user")}
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        r = self.set_status(bid, csrf, status="Confirmed")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["email_sent"])
        self.assertEqual(self.row(ref)["status"], "Confirmed")

    def test_no_email_attempted_when_mail_not_configured(self):
        with mock.patch.dict(os.environ, {"MAIL_USERNAME": ""}):
            r = self.client.post("/api/bookings", json=payload())
        self.assertEqual(r.status_code, 201)
        self.smtp_class.assert_not_called()

    # ---- admin status transitions ----
    def test_pending_to_confirmed_emails_customer_only(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        before = len(self.sent())
        r = self.set_status(bid, csrf, status="Confirmed")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"ok": True, "status": "Confirmed", "email_sent": True})
        self.assertEqual(self.row(ref)["status"], "Confirmed")
        new = self.sent()[before:]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["To"], CUSTOMER)
        self.assertEqual(new[0]["Subject"], f"Appointment Confirmed - {ref}")

    def test_pending_to_cancelled_emails_customer_cancellation(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        before = len(self.sent())
        r = self.set_status(bid, csrf, status="Cancelled")
        self.assertEqual(r.get_json(), {"ok": True, "status": "Cancelled", "email_sent": True})
        new = self.sent()[before:]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["To"], CUSTOMER)
        self.assertEqual(new[0]["Subject"], f"Appointment Cancelled - {ref}")

    def test_completed_and_no_show_send_no_status_email(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        before = len(self.sent())
        for status in ("Completed", "No-show"):
            r = self.set_status(bid, csrf, status=status)
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.get_json()["email_sent"])
        self.assertEqual(len(self.sent()), before)

    def test_repeating_same_status_sends_no_duplicate_email(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        self.set_status(bid, csrf, status="Confirmed")
        before = len(self.sent())
        r = self.set_status(bid, csrf, status="Confirmed")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["email_sent"])
        self.assertEqual(len(self.sent()), before)

    def test_failed_confirmation_keeps_status_and_resend_retries_without_changing_it(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        self.server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"Bad credentials")
        r = self.set_status(bid, csrf, status="Confirmed")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        self.assertFalse(r.get_json()["email_sent"])
        self.assertIn("resend", r.get_json()["message"])
        self.assertEqual(self.row(ref)["status"], "Confirmed")

        # Email works again: the admin re-sends the notification. Status must stay Confirmed.
        self.server.login.side_effect = None
        before = len(self.sent())
        r2 = self.set_status(bid, csrf, status="Confirmed", resend=True)
        self.assertTrue(r2.get_json()["email_sent"])
        self.assertEqual(self.row(ref)["status"], "Confirmed")
        self.assertEqual(len(self.sent()) - before, 1)

    def test_resend_on_already_confirmed_booking_emails_again_only_when_asked(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        self.set_status(bid, csrf, status="Confirmed")
        before = len(self.sent())
        r = self.set_status(bid, csrf, status="Confirmed", resend=True)
        self.assertEqual(r.get_json()["message"], "Notification re-sent.")
        self.assertEqual(len(self.sent()) - before, 1)
        self.assertEqual(self.row(ref)["status"], "Confirmed")

    def test_resend_on_pending_booking_sends_nothing_and_changes_nothing(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        before = len(self.sent())
        r = self.set_status(bid, csrf, status="Pending", resend=True)
        self.assertFalse(r.get_json()["email_sent"])
        self.assertEqual(len(self.sent()), before)
        self.assertEqual(self.row(ref)["status"], "Pending")

    def test_reopening_cancelled_into_taken_slot_is_rejected(self):
        ref_a = self.make_booking()
        bid_a = self.row(ref_a)["id"]
        csrf = self.admin_login()
        self.assertEqual(self.set_status(bid_a, csrf, status="Cancelled").status_code, 200)
        ref_b = self.make_booking()  # the freed slot is now taken by B
        r = self.set_status(bid_a, csrf, status="Confirmed")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.row(ref_a)["status"], "Cancelled")
        self.assertEqual(self.row(ref_b)["status"], "Pending")
        self.assertFalse(any(m["Subject"] == f"Appointment Confirmed - {ref_a}" for m in self.sent()))

    def test_reopening_cancelled_into_free_slot_is_allowed(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        self.set_status(bid, csrf, status="Cancelled")
        r = self.set_status(bid, csrf, status="Confirmed")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["email_sent"])

    def test_same_slot_double_booking_still_blocked_for_new_requests(self):
        self.make_booking()
        r = self.client.post("/api/bookings", json=payload())
        self.assertEqual(r.status_code, 409)

    # ---- security and input checks ----
    def test_status_patch_without_csrf_token_is_rejected(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        self.admin_login()
        r = self.client.patch(f"/api/admin/bookings/{bid}", json={"status": "Confirmed"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.row(ref)["status"], "Pending")

    def test_status_patch_requires_admin_login(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        r = self.client.patch(f"/api/admin/bookings/{bid}", json={"status": "Confirmed"},
                              headers={"X-CSRF-Token": "anything"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.row(ref)["status"], "Pending")

    def test_invalid_status_is_rejected(self):
        ref = self.make_booking()
        bid = self.row(ref)["id"]
        csrf = self.admin_login()
        r = self.set_status(bid, csrf, status="confirmed")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.row(ref)["status"], "Pending")

    def test_email_with_spaces_or_line_breaks_is_rejected_before_saving(self):
        for bad in ["customer@example.com\r\nBcc: someone@example.com", "cust omer@example.com"]:
            r = self.client.post("/api/bookings", json=payload(email=bad))
            self.assertEqual(r.status_code, 400)
        with salon.db() as c:
            count = c.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
        self.assertEqual(count, 0)
        self.assertEqual(len(self.sent()), 0)

    # ---- dashboard and existing features ----
    def test_dashboard_reads_send_no_email(self):
        self.make_booking()
        self.admin_login()
        before = len(self.sent())
        for _ in range(3):
            self.assertEqual(self.client.get("/api/admin/bookings").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/summary").status_code, 200)
        self.assertEqual(len(self.sent()), before)

    def test_existing_admin_and_public_endpoints_still_work(self):
        ref = self.make_booking()
        csrf = self.admin_login()

        r = self.client.get("/api/services")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()), 6)

        r = self.client.get("/api/admin/bookings")
        self.assertTrue(any(b["reference"] == ref for b in r.get_json()))

        r = self.client.get("/api/admin/summary")
        self.assertGreaterEqual(r.get_json()["bookings"], 1)

        r = self.client.get("/api/admin/export.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn(ref, r.get_data(as_text=True))

        r = self.client.post("/api/admin/leads", json={"name": "Test Lead"},
                             headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 201)


if __name__ == "__main__":
    unittest.main(verbosity=2)