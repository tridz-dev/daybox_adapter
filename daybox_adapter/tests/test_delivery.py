# SPDX-License-Identifier: GPL-3.0-only
"""Verified delivery of the bill: DayBox hands every send to ERPNext's own channels and reports status.

A real SMTP sink (aiosmtpd, localhost) and a mock SMS gateway (http.server, localhost) stand in for the
outside world; ERPNext's own Email Account, Email Queue flush, Notification and SMS Settings do the sending.
Own profiles (never "DBX Adapter Counter" or "DBX E2E Counter"): run with

    cd <bench> && DAYBOX_PROFILE="DBX Delivery Counter" DAYBOX_PROFILE2="DBX Delivery Counter 2" \
        PYTHONPATH=$HOME/dbx-delivery/lib env/bin/python -m unittest daybox_adapter.tests.test_delivery -v

(aiosmtpd is not in the bench env: ``pip install --target $HOME/dbx-delivery/lib aiosmtpd``, or point
DBX_DELIVERY_LIB at another directory.) Settings the suite changes (an Email Account, SMS Settings, a
Notification, the Email Queue rows it creates) are restored in tearDownClass. With DBX_HTTP_BASE and
DBX_EXAMPLES set, ``TestDeliveryHttpExamples`` also records request/response pairs over HTTP.
"""

import email
import http.server
import json
import os
import sys
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import frappe

sys.path.insert(0, os.environ.get("DBX_DELIVERY_LIB", os.path.expanduser("~/dbx-delivery/lib")))
try:
	from aiosmtpd.controller import Controller
except ImportError:  # pragma: no cover
	Controller = None

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, PROFILE, line, quote, sale, uid
from daybox_adapter.tests.test_review_fixes import Base

SMTP_PORT = int(os.environ.get("DBX_SMTP_PORT", "2526"))
EA = "DBX Delivery Outgoing"
NOTIFICATION = "DBX Delivery Auto Bill"
CHANGES = []  # every setting this suite touches, printed at the end


# ---- the outside world ---------------------------------------------------------------------------


class Sink:
	"""An SMTP server on localhost that keeps every message; a recipient at reject.test is refused (550)."""

	def __init__(self):
		self.messages, self.ctl = [], None
		sink = self

		class Handler:
			async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
				if address.endswith("@reject.test"):
					return "550 5.1.1 mailbox unavailable"
				envelope.rcpt_tos.append(address)
				return "250 OK"

			async def handle_DATA(self, server, session, envelope):
				sink.messages.append({"from": envelope.mail_from, "to": list(envelope.rcpt_tos), "raw": envelope.content})
				return "250 Message accepted"

		self.handler = Handler()

	def start(self):
		self.ctl = Controller(self.handler, hostname="127.0.0.1", port=SMTP_PORT)
		self.ctl.start()

	def stop(self):
		if self.ctl:
			self.ctl.stop()
			self.ctl = None

	def parsed(self, i=-1):
		return email.message_from_bytes(self.messages[i]["raw"])


class Gateway:
	"""A generic HTTP SMS gateway: records method, path, query, form and JSON body; ``status`` is what it answers."""

	def __init__(self):
		self.requests, self.status = [], 200
		gw = self

		class H(http.server.BaseHTTPRequestHandler):
			def _do(self):
				n = int(self.headers.get("Content-Length") or 0)
				body = self.rfile.read(n).decode() if n else ""
				u = urllib.parse.urlparse(self.path)
				gw.requests.append({"method": self.command, "path": u.path, "query": dict(urllib.parse.parse_qsl(u.query)),
					"form": dict(urllib.parse.parse_qsl(body)) if body and "json" not in (self.headers.get("Content-Type") or "") else {}})
				self.send_response(gw.status)
				self.send_header("Content-Type", "text/plain")
				self.end_headers()
				self.wfile.write(b"OK" if gw.status < 300 else b"gateway error")

			do_GET = do_POST = _do

			def log_message(self, *a):
				pass

		self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
		self.port = self.srv.server_address[1]
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()

	def stop(self):
		self.srv.shutdown()
		self.srv.server_close()


def recording_provider(channel, to, invoice, text):
	"""A stand-in for an installed WhatsApp app or Happiol, reached through the ``daybox_bill_providers`` hook."""
	CALLS.append({"channel": channel, "to": to, "invoice": invoice, "text": text})
	if to.endswith("9999"):
		raise RuntimeError("template not approved")
	return {"status": "queued", "provider_ref": f"wa-{len(CALLS)}"}


def other_provider(channel, to, invoice, text):
	return {"status": "queued", "provider_ref": "other-1"}


CALLS = []


def hooks_with(**extra):
	"""``frappe.get_hooks`` as it would answer if an installed app declared these hooks."""
	real = frappe.get_hooks

	def get_hooks(hook=None, *a, **kw):
		if hook in extra:
			return extra[hook]
		return real(hook, *a, **kw)

	return mock.patch("frappe.get_hooks", get_hooks)


# ---- base ----------------------------------------------------------------------------------------


class Delivery(Base):
	@classmethod
	def setUpClass(cls):
		if Controller is None:
			raise unittest.SkipTest("aiosmtpd not importable (pip install --target ~/dbx-delivery/lib aiosmtpd)")
		super().setUpClass()
		import frappe.utils

		frappe.utils.get_assets_json = lambda: {}
		frappe.set_user("Administrator")
		frappe.db.rollback()
		cls.base_eq = set(frappe.get_all("Email Queue", pluck="name"))
		cls.base_sms_log = set(frappe.get_all("SMS Log", pluck="name"))
		cls.base_accounts = frappe.get_all("Email Account", pluck="name")
		ss = frappe.get_doc("SMS Settings")
		cls.base_sms = {k: ss.get(k) for k in ("sms_gateway_url", "message_parameter", "receiver_parameter", "use_post")}
		cls.base_sms_params = [(p.parameter, p.value, p.header) for p in ss.parameters]
		cls.base_notifications = frappe.get_all("Notification", pluck="name")
		if not frappe.db.exists("Customer", "DBX D Mobile Only"):
			c = frappe.new_doc("Customer")
			c.update({"customer_name": "DBX D Mobile Only", "customer_group": "Individual", "customer_type": "Individual",
				"territory": "All Territories", "mobile_no": "+91 90000 33333"})
			c.flags.ignore_permissions = True
			c.insert()
			frappe.db.commit()
		cls.sink, cls.gw = Sink(), Gateway()
		cls.sink.start()
		cls.set_email_account()

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		cls.sink.stop()
		cls.gw.stop()
		if frappe.db.exists("Notification", NOTIFICATION):
			frappe.delete_doc("Notification", NOTIFICATION, force=True, ignore_permissions=True)
		if frappe.db.exists("Email Account", EA):
			frappe.db.sql("delete from `tabEmail Account` where name=%s", EA)
		frappe.db.set_default("suspend_email_queue", 0)
		cls.sms_settings(**cls.base_sms, params=cls.base_sms_params)
		for n in set(frappe.get_all("Email Queue", pluck="name")) - cls.base_eq:
			frappe.db.sql("delete from `tabEmail Queue Recipient` where parent=%s", n)
			frappe.db.sql("delete from `tabEmail Queue` where name=%s", n)
		for n in set(frappe.get_all("SMS Log", pluck="name")) - cls.base_sms_log:
			frappe.db.sql("delete from `tabSMS Log` where name=%s", n)
		frappe.db.commit()
		frappe.clear_cache()
		super().tearDownClass()

	@classmethod
	def set_email_account(cls):
		frappe.set_user("Administrator")
		if frappe.db.exists("Email Account", EA):
			return
		ea = frappe.new_doc("Email Account")
		ea.update({"email_account_name": EA, "email_id": "pos@dbxr.test", "enable_outgoing": 1, "default_outgoing": 1,
			"smtp_server": "127.0.0.1", "smtp_port": SMTP_PORT, "use_tls": 0, "use_ssl_for_outgoing": 0, "no_smtp_authentication": 1,
			"enable_incoming": 0, "service": ""})
		ea.flags.ignore_validate = ea.flags.ignore_mandatory = ea.flags.ignore_permissions = True
		ea.insert()
		frappe.db.commit()
		CHANGES.append(f"Email Account {EA} created (127.0.0.1:{SMTP_PORT}), deleted again at the end")

	@classmethod
	def sms_settings(cls, sms_gateway_url=None, message_parameter=None, receiver_parameter=None, use_post=0, params=()):
		frappe.set_user("Administrator")
		ss = frappe.get_doc("SMS Settings")
		ss.update({"sms_gateway_url": sms_gateway_url, "message_parameter": message_parameter, "receiver_parameter": receiver_parameter,
			"use_post": use_post})
		ss.set("parameters", [])
		for p, v, h in params:
			ss.append("parameters", {"parameter": p, "value": v, "header": h})
		ss.flags.ignore_permissions = True
		ss.flags.ignore_validate = ss.flags.ignore_mandatory = True
		ss.save()
		frappe.db.commit()

	def a_sale(self, customer="DBX T Credit"):
		self.as_(C2)
		p, _ = quote([line("DBX-0009", 2)], customer=customer)
		return self.submit(sale(uid(), self.oe, [line("DBX-0009", 2)], self.card(p), p, customer=customer))["invoice"]

	def flush(self):
		"""What the scheduler's ``frappe.email.queue.flush`` does for each waiting row (``EmailQueue.send``, errors caught and logged),
		limited to the rows this suite created: older rows of earlier suites stay as they are."""
		from frappe.email.doctype.email_queue.email_queue import EmailQueue

		frappe.set_user("Administrator")
		frappe.db.rollback()
		for name in frappe.get_all("Email Queue", filters={"status": ["in", ["Not Sent", "Partially Sent"]], "name": ["not in", list(self.base_eq) or [""]]},
			pluck="name", order_by="creation"):
			try:
				frappe.get_doc("Email Queue", name).send()
			except Exception:  # noqa: BLE001 - flush() logs it and carries on
				frappe.db.rollback()
		frappe.db.commit()

	def queue(self, name):
		frappe.db.rollback()
		return frappe.db.get_value("Email Queue", name, ["status", "retry", "error"], as_dict=True)

	def status(self, invoice, user=C2):
		from daybox_adapter.api import bill_send_status

		self.as_(user)
		return bill_send_status(invoice=invoice)


# ---- (1) email -------------------------------------------------------------------------------------


class TestEmail(Delivery):
	def test_manual_send_arrives_at_the_sink_with_the_bill_attached_and_status_follows_the_queue(self):
		from daybox_adapter.api import bill_options, send_bill

		inv = self.a_sale()
		self.as_(C2)
		opts = bill_options(invoice=inv)
		self.assertTrue(opts["channels"]["email"]["available"])
		self.assertTrue(opts["channels"]["email"]["manual_send_offered"])
		self.assertFalse(opts["channels"]["email"]["auto_configured"])
		n = len(self.sink.messages)
		r = send_bill(request_id=uid(), invoice=inv, channel="email")  # customer's own email
		self.assertEqual((r["status"], r["to"], r["code"]), ("queued", "tcredit@example.test", None))
		self.assertEqual(len(self.sink.messages), n)  # DayBox did not deliver: it only queued
		self.assertEqual(self.status(inv)["sends"][0]["status"], "queued")
		self.assertTrue(opts["pdf_available"])  # chrome in Print Settings and the bench's headless Chromium
		self.flush()
		self.assertEqual(len(self.sink.messages), n + 1)
		m = self.sink.parsed()
		self.assertEqual(self.sink.messages[-1]["to"], ["tcredit@example.test"])
		self.assertIn(inv, m["Subject"])
		attachments = [(p.get_filename(), p.get_content_type()) for p in m.walk() if p.get_filename()]
		self.assertTrue(attachments, "no attachment arrived")
		self.assertTrue(any(f.startswith(inv.replace("/", "-")) or inv in f for f, _ in attachments), attachments)
		print("ATTACHMENTS", attachments)
		st = self.status(inv)["sends"][0]
		self.assertEqual((st["status"], st["source"], st["error"]), ("sent", "manual", None))
		self.assertEqual(self.queue(r["provider_ref"]).status, "Sent")
		# the replay returns the current queue status, not the one stored at send time
		again = send_bill(request_id=r["request_id"], invoice=inv, channel="email")
		self.assertEqual((again["replayed"], again["status"]), (True, "sent"))

	def test_notification_on_submit_is_auto_send_not_offered_twice(self):
		from daybox_adapter.api import bill_options

		frappe.set_user("Administrator")
		n = frappe.new_doc("Notification")
		n.update({"name": NOTIFICATION, "subject": "Your bill {{ doc.name }}", "document_type": "Sales Invoice", "event": "Submit",
			"channel": "Email", "enabled": 1, "attach_print": 1, "message": "Thanks. Bill {{ doc.name }}", "message_type": "Markdown"})
		n.append("recipients", {"receiver_by_document_field": "contact_email"})
		n.flags.ignore_permissions = True
		n.insert()
		frappe.db.commit()
		CHANGES.append(f"Notification {NOTIFICATION} (Sales Invoice, Submit, email) created, deleted again at the end")
		self.as_(C2)
		o = bill_options()
		self.assertTrue(o["auto_send_active"])
		self.assertTrue(o["channels"]["email"]["auto_configured"])
		self.assertFalse(o["channels"]["email"]["manual_send_offered"])
		self.assertEqual(o["channels"]["email"]["auto_notifications"], [NOTIFICATION])
		self.assertTrue(o["channels"]["email"]["available"])  # still possible by an explicit request, just not offered
		self.assertFalse(o["channels"]["sms"]["auto_configured"])
		n_msgs = len(self.sink.messages)
		inv = self.a_sale()
		self.flush()
		st = self.status(inv)
		autos = [x for x in st["sends"] if x["source"] == "auto"]
		self.assertEqual(len(autos), 1, st)
		self.assertEqual((autos[0]["channel"], autos[0]["status"]), ("email", "sent"))
		self.assertEqual(len(self.sink.messages), n_msgs + 1)
		m = self.sink.parsed()
		self.assertIn(inv, m["Subject"])
		self.assertTrue([p for p in m.walk() if p.get_filename()], "Notification attach_print produced no attachment")
		self.assertEqual(self.status(inv)["sends"][0]["source"], "auto")
		self.assertEqual(frappe.db.count("DayBox Bill Send", {"invoice": inv}), 0)  # DayBox sent nothing itself
		# a Notification with a condition may not fire for this bill: the manual send stays on offer
		frappe.set_user("Administrator")
		frappe.db.set_value("Notification", NOTIFICATION, "condition", "doc.grand_total > 100000")
		frappe.db.commit()
		frappe.clear_cache()
		self.as_(C2)
		o = bill_options()
		self.assertTrue(o["channels"]["email"]["auto_configured"])
		self.assertTrue(o["channels"]["email"]["manual_send_offered"])
		frappe.set_user("Administrator")
		frappe.delete_doc("Notification", NOTIFICATION, force=True, ignore_permissions=True)
		frappe.db.commit()
		frappe.clear_cache()
		self.as_(C2)
		self.assertFalse(bill_options()["auto_send_active"])


# ---- (4) failure modes ---------------------------------------------------------------------------------


class TestFailures(Delivery):
	def test_smtp_down_is_retried_by_erpnext_then_error_then_retried_by_erpnext_when_the_server_is_back(self):
		from daybox_adapter.api import send_bill

		inv = self.a_sale()
		self.as_(C2)
		rid = uid()
		r = send_bill(request_id=rid, invoice=inv, channel="email")
		self.assertEqual(r["status"], "queued")
		eq = r["provider_ref"]
		self.sink.stop()
		try:
			self.flush()
			q = self.queue(eq)
			self.assertEqual((q.status, q.retry), ("Not Sent", 1))  # ERPNext's own retry: re-queued
			s = self.status(inv)["sends"][0]
			self.assertEqual((s["status"], s["retry"], s["will_retry"]), ("queued", 1, True))
			self.assertTrue(s["error_summary"], s)
			self.assertNotIn("Traceback", s["error"])  # no server paths to the till
			self.assertNotIn("/home/", s["error"])
			print("SMTP DOWN summary:", s["error_summary"])
			for _ in range(5):
				self.flush()
			q = self.queue(eq)
			self.assertEqual((q.status, q.retry), ("Error", 3))  # the first try plus email_retry_limit (3) retries, then final
			s = self.status(inv)["sends"][0]
			self.assertEqual((s["status"], s["will_retry"]), ("failed", False))
			self.assertTrue(s["error_summary"])
			self.assertEqual(send_bill(request_id=rid, invoice=inv, channel="email")["status"], "failed")  # replay shows it
		finally:
			self.sink.start()
		# retry is ERPNext's: its own whitelisted action flips Error back to Not Sent and the flush sends
		from frappe.email.doctype.email_queue.email_queue import retry_sending

		frappe.set_user("Administrator")
		retry_sending([eq])
		frappe.db.commit()
		n = len(self.sink.messages)
		self.flush()
		self.assertEqual(self.queue(eq).status, "Sent")
		self.assertEqual(len(self.sink.messages), n + 1)
		self.assertEqual(self.status(inv)["sends"][0]["status"], "sent")
		self.assertEqual(frappe.db.count("DayBox Bill Send", {"invoice": inv}), 1)  # still the one row: DayBox never resent it

	def test_refused_recipient_surfaces_as_a_queue_error(self):
		from daybox_adapter.api import send_bill

		inv = self.a_sale()
		self.as_(C2)
		r = send_bill(request_id=uid(), invoice=inv, channel="email", to="nobody@reject.test")
		self.assertEqual(r["status"], "queued")  # DayBox cannot know the mailbox: accepted into the queue
		for _ in range(5):
			self.flush()
		q = self.queue(r["provider_ref"])
		self.assertEqual(q.status, "Error")
		s = self.status(inv)["sends"][0]
		self.assertEqual(s["status"], "failed")
		self.assertIn("550", s["error"])
		print("REFUSED summary:", s["error_summary"])

	def test_missing_customer_email_or_phone_is_a_clear_validation_error_and_no_queue_row(self):
		from daybox_adapter.api import send_bill
		from daybox_adapter.api.errors import ValidationFailed

		before = frappe.db.count("Email Queue")
		inv = self.a_sale(customer="DBX D Mobile Only")  # mobile, no email
		self.as_(C2)
		with self.assertRaises(ValidationFailed) as cm:
			send_bill(request_id=uid(), invoice=inv, channel="email")
		self.assertEqual(cm.exception.details["reason"], "to")
		self.assertEqual(send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000033333")["code"], "ChannelNotConfigured")
		walk = self.a_sale(customer=None)  # the profile's walk-in customer: neither
		for ch in ("email", "sms", "whatsapp"):
			with self.assertRaises(ValidationFailed) as cm:
				send_bill(request_id=uid(), invoice=walk, channel=ch)
			self.assertEqual(cm.exception.details["reason"], "to")
		for bad in ("not-an-address", "a@b", ""):
			with self.assertRaises(ValidationFailed):
				send_bill(request_id=uid(), invoice=walk, channel="email", to=bad)
		self.assertEqual(frappe.db.count("DayBox Bill Send", {"invoice": walk}), 0)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Email Queue"), before)

	def test_no_outgoing_account_is_channel_not_configured_not_success(self):
		from daybox_adapter.api import bill_options, send_bill

		inv = self.a_sale()
		frappe.set_user("Administrator")
		frappe.db.set_value("Email Account", EA, {"enable_outgoing": 0, "default_outgoing": 0})
		frappe.db.commit()
		frappe.clear_cache()
		try:
			self.as_(C2)
			self.assertEqual(bill_options()["channels"]["email"]["reason"], "no_outgoing_account")
			r = send_bill(request_id=uid(), invoice=inv, channel="email")
			self.assertEqual((r["status"], r["error"], r["code"]), ("failed", "no_outgoing_account", "ChannelNotConfigured"))
		finally:
			frappe.set_user("Administrator")
			frappe.db.set_value("Email Account", EA, {"enable_outgoing": 1, "default_outgoing": 1})
			frappe.db.commit()
			frappe.clear_cache()


# ---- (5) permission ---------------------------------------------------------------------------------------


class TestPermission(Delivery):
	def test_cashier_cannot_read_the_queue_so_the_adapter_answers(self):
		from daybox_adapter.api import send_bill

		inv = self.a_sale()
		self.as_(C2)
		r = send_bill(request_id=uid(), invoice=inv, channel="email")
		self.flush()
		self.as_(C2)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_list("Email Queue", limit=1)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Email Queue", r["provider_ref"]).check_permission("read")
		with self.assertRaises(frappe.PermissionError):
			frappe.get_list("Email Account", limit=1)
		self.assertEqual(self.status(inv)["sends"][0]["status"], "sent")  # the adapter reads it on the cashier's behalf
		self.as_(C1)  # another cashier may not read this bill's status
		from daybox_adapter.api.errors import ProfileAccessDenied

		with self.assertRaises(ProfileAccessDenied):
			self.status(inv, user=C1)


# ---- (2) SMS ----------------------------------------------------------------------------------------------------


class TestSms(Delivery):
	def setUp(self):
		self.gw.requests.clear()
		self.gw.status = 200

	def configure(self, use_post=0):
		self.sms_settings(f"http://127.0.0.1:{self.gw.port}/send", "message", "to", use_post, [("api_key", "k-123", 0)])
		CHANGES.append("SMS Settings pointed at the local mock gateway (restored to the original, empty, at the end)")

	def test_generic_gateway_receives_the_number_and_message(self):
		from daybox_adapter.api import bill_options, send_bill

		inv = self.a_sale()
		self.configure()
		self.as_(C2)
		self.assertTrue(bill_options(invoice=inv)["channels"]["sms"]["available"])
		r = send_bill(request_id=uid(), invoice=inv, channel="sms", to="+91 90000-22222")
		self.assertEqual((r["status"], r["error"], r["to"]), ("sent", None, "+919000022222"))
		self.assertTrue(r["provider_ref"])  # the SMS Log row ERPNext wrote on a 2xx
		self.assertEqual(len(self.gw.requests), 1)
		g = self.gw.requests[0]
		self.assertEqual((g["method"], g["path"]), ("GET", "/send"))
		self.assertEqual(g["query"]["to"], "+919000022222")
		self.assertEqual(g["query"]["api_key"], "k-123")
		self.assertIn(inv, g["query"]["message"])
		# default destination is the customer's mobile
		r2 = send_bill(request_id=uid(), invoice=inv, channel="sms")
		self.assertEqual((r2["to"], r2["status"]), ("+919000022222", "sent"))
		# POST gateway
		self.configure(use_post=1)
		self.as_(C2)
		r3 = send_bill(request_id=uid(), invoice=inv, channel="sms", to="+919000033333")
		self.assertEqual(r3["status"], "sent")
		g = self.gw.requests[-1]
		self.assertEqual((g["method"], g["form"]["to"], g["form"]["api_key"]), ("POST", "+919000033333", "k-123"))
		self.assertIn(inv, g["form"]["message"])
		# the replay does not call the gateway again
		n = len(self.gw.requests)
		self.assertTrue(send_bill(request_id=r3["request_id"], invoice=inv, channel="sms", to="+919000033333")["replayed"])
		self.assertEqual(len(self.gw.requests), n)

	def test_gateway_error_is_a_recorded_failure(self):
		from daybox_adapter.api import send_bill

		inv = self.a_sale()
		self.configure()
		self.gw.status = 500
		self.as_(C2)
		r = send_bill(request_id=uid(), invoice=inv, channel="sms", to="+919000044444")
		self.assertEqual(r["status"], "failed")
		self.assertTrue(r["error"].startswith("sms_error"), r)
		self.assertEqual(len(self.gw.requests), 1)  # DayBox does not retry; the cashier resends with a new request_id
		self.gw.status = 200
		self.assertEqual(send_bill(request_id=uid(), invoice=inv, channel="sms", to="+919000044444")["status"], "sent")

	def test_no_gateway_native_send_sms_returns_none_silently_but_the_adapter_says_not_configured(self):
		from frappe.core.doctype.sms_settings.sms_settings import send_sms

		from daybox_adapter.api import bill_options, send_bill

		self.sms_settings()  # nothing configured
		inv = self.a_sale()
		frappe.set_user("Administrator")
		self.assertIsNone(send_sms(["+919000022222"], "hello"))  # ERPNext: no exception, just a message
		self.as_(C2)
		with self.assertRaises(frappe.PermissionError):
			send_sms(["+919000022222"], "hello")  # and a cashier may not call it at all: the adapter elevates
		o = bill_options(invoice=inv)["channels"]["sms"]
		self.assertEqual((o["available"], o["reason"]), (False, "sms_not_configured"))
		r = send_bill(request_id=uid(), invoice=inv, channel="sms", to="+919000022222")
		self.assertEqual((r["status"], r["error"], r["code"]), ("failed", "sms_not_configured", "ChannelNotConfigured"))
		self.assertEqual(len(self.gw.requests), 0)

	def test_an_app_that_replaces_send_sms_through_the_hook_is_used(self):
		from daybox_adapter.api import bill_options, send_bill

		self.sms_settings()
		inv = self.a_sale()
		got = []
		with hooks_with(send_sms=["daybox_adapter.tests.test_delivery.hooked_send_sms"]):
			hooked_send_sms.got = got
			self.as_(C2)
			self.assertTrue(bill_options(invoice=inv)["channels"]["sms"]["available"])
			r = send_bill(request_id=uid(), invoice=inv, channel="sms", to="+919000055555")
		self.assertEqual(r["status"], "sent", r)
		self.assertEqual(got[0][0], ["+919000055555"])
		self.assertIn(inv, got[0][1])


def hooked_send_sms(receiver_list, msg, sender_name="", success_msg=True):
	hooked_send_sms.got.append((receiver_list, msg))


# ---- (3) WhatsApp ---------------------------------------------------------------------------------------------------


class TestWhatsApp(Delivery):
	def test_no_provider_is_channel_not_configured(self):
		from daybox_adapter.api import bill_options, send_bill

		inv = self.a_sale()
		self.as_(C2)
		self.assertEqual(bill_options(invoice=inv)["channels"]["whatsapp"]["reason"], "no_provider")
		r = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000022222")
		self.assertEqual((r["status"], r["error"], r["code"]), ("failed", "no_provider", "ChannelNotConfigured"))

	def test_a_provider_registered_through_the_app_hook_is_called_with_channel_to_invoice_text(self):
		from daybox_adapter.api import bill_options, send_bill

		inv = self.a_sale()
		CALLS.clear()
		with hooks_with(daybox_bill_providers={"whatsapp": ["daybox_adapter.tests.test_delivery.recording_provider"]}):
			self.as_(C2)
			self.assertTrue(bill_options(invoice=inv)["channels"]["whatsapp"]["available"])
			r = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+91 90000 22222")
			self.assertEqual((r["status"], r["provider_ref"], r["code"]), ("queued", "wa-1", None))
			self.assertEqual(CALLS[0]["to"], "+919000022222")
			self.assertEqual((CALLS[0]["channel"], CALLS[0]["invoice"]), ("whatsapp", inv))
			self.assertIn(inv, CALLS[0]["text"])
			bad = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000029999")
			self.assertEqual(bad["status"], "failed")
			self.assertIn("template not approved", bad["error"])
			self.assertIsNone(bad["code"])  # a provider failure is not "not configured"
		# site config still wins over the hook
		with hooks_with(daybox_bill_providers={"whatsapp": ["daybox_adapter.tests.test_delivery.recording_provider"]}), \
			S.conf_override(daybox_bill_providers={"whatsapp": "daybox_adapter.tests.test_delivery.other_provider"}):
			self.as_(C2)
			r = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000022222")
			self.assertEqual(r["provider_ref"], "other-1")


# ---- HTTP examples ------------------------------------------------------------------------------------------------------


@unittest.skipUnless(os.environ.get("DBX_HTTP_BASE") and os.environ.get("DBX_EXAMPLES"), "set DBX_HTTP_BASE and DBX_EXAMPLES")
class TestDeliveryHttpExamples(Delivery):
	"""Records the request and response of each delivery call over HTTP (cashier 2's token), examples 78 onwards."""

	n = 77

	@classmethod
	def tokens(cls):
		t = {}
		for ln in open(os.path.expanduser("~/daybox-adapter-test.env")):
			if "=" in ln:
				k, v = ln.strip().split("=", 1)
				t[k] = v
		return t

	def call(self, method, body, record, who="DAYBOX_CASHIER2_TOKEN"):
		import requests

		type(self).n += 1
		r = requests.post(os.environ["DBX_HTTP_BASE"] + "/api/method/daybox_adapter.api." + method, json=body, timeout=60,
			headers={"Host": S.SITE, "Authorization": f"token {self.tokens()[who]}"})
		os.makedirs(os.environ["DBX_EXAMPLES"], exist_ok=True)
		stem = f"{self.n:02d}-{record}"
		json.dump({"method": "POST", "path": "/api/method/daybox_adapter.api." + method, "as": "daybox.cashier2", "body": body},
			open(f"{os.environ['DBX_EXAMPLES']}/{stem}.request.json", "w"), indent=2)
		json.dump({"http_status": r.status_code, "body": r.json()}, open(f"{os.environ['DBX_EXAMPLES']}/{stem}.response.json", "w"), indent=2)
		return r.status_code, r.json()

	def test_record(self):
		inv = self.a_sale()
		walk = self.a_sale(customer=None)
		st, b = self.call("bill_options", {"invoice": inv}, "delivery-bill_options-email-and-no-sms")
		self.assertTrue(b["message"]["channels"]["email"]["manual_send_offered"])
		st, b = self.call("send_bill", {"request_id": uid(), "invoice": inv, "channel": "email"}, "delivery-send_bill-email-queued")
		eq, rid = b["message"]["provider_ref"], b["message"]["request_id"]
		st, b = self.call("bill_send_status", {"invoice": inv}, "delivery-bill_send_status-queued")
		self.flush()
		st, b = self.call("bill_send_status", {"invoice": inv}, "delivery-bill_send_status-sent")
		self.assertEqual(b["message"]["sends"][0]["status"], "sent")
		st, b = self.call("send_bill", {"request_id": rid, "invoice": inv, "channel": "email"}, "delivery-send_bill-replay-shows-current-status")
		st, b = self.call("send_bill", {"request_id": uid(), "invoice": walk, "channel": "email"}, "delivery-send_bill-walk-in-no-email")
		self.assertEqual(st, 417)
		st, b = self.call("send_bill", {"request_id": uid(), "invoice": inv, "channel": "sms", "to": "+919000022222"}, "delivery-send_bill-sms-not-configured")
		self.assertEqual(b["message"]["code"], "ChannelNotConfigured")
		st, b = self.call("send_bill", {"request_id": uid(), "invoice": inv, "channel": "whatsapp", "to": "+919000022222"}, "delivery-send_bill-whatsapp-no-provider")
		self.configure_sms()
		st, b = self.call("send_bill", {"request_id": uid(), "invoice": inv, "channel": "sms", "to": "+91 90000 22222"}, "delivery-send_bill-sms-sent")
		self.assertEqual(b["message"]["status"], "sent")
		self.sms_settings()
		# SMTP down, then error
		inv2 = self.a_sale()
		st, b = self.call("send_bill", {"request_id": uid(), "invoice": inv2, "channel": "email"}, "delivery-send_bill-email-smtp-down")
		self.sink.stop()
		try:
			self.flush()
			st, b = self.call("bill_send_status", {"invoice": inv2}, "delivery-bill_send_status-smtp-down-will-retry")
			self.assertTrue(b["message"]["sends"][0]["will_retry"])
			for _ in range(4):
				self.flush()
			st, b = self.call("bill_send_status", {"invoice": inv2}, "delivery-bill_send_status-smtp-down-error")
			self.assertEqual(b["message"]["sends"][0]["status"], "failed")
		finally:
			self.sink.start()
		# auto send
		frappe.set_user("Administrator")
		n = frappe.new_doc("Notification")
		n.update({"name": NOTIFICATION, "subject": "Your bill {{ doc.name }}", "document_type": "Sales Invoice", "event": "Submit",
			"channel": "Email", "enabled": 1, "attach_print": 1, "message": "Thanks. Bill {{ doc.name }}", "message_type": "Markdown"})
		n.append("recipients", {"receiver_by_document_field": "contact_email"})
		n.flags.ignore_permissions = True
		n.insert()
		frappe.db.commit()
		st, b = self.call("bill_options", {}, "delivery-bill_options-auto-configured")
		self.assertFalse(b["message"]["channels"]["email"]["manual_send_offered"])
		inv3 = self.a_sale()
		self.flush()
		st, b = self.call("bill_send_status", {"invoice": inv3}, "delivery-bill_send_status-auto")
		self.assertEqual(b["message"]["sends"][0]["source"], "auto")

	def configure_sms(self):
		self.sms_settings(f"http://127.0.0.1:{self.gw.port}/send", "message", "to", 0, [("api_key", "k-123", 0)])


if __name__ == "__main__":
	unittest.main()
