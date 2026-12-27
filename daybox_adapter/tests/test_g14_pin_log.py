# SPDX-License-Identifier: GPL-3.0-only
"""G14 / OI-89: under ``developer_mode = 1`` no PIN, token, password or payment reference reaches the site's logs.

Each call goes through Frappe's own request path in-process: ``frappe.handler.execute_cmd`` (the whitelist and HTTP verb
checks, ``frappe.call`` with the form dict) and, on an error, ``frappe.app.handle_exception``, which is where Frappe logs a
failed request (every status under developer_mode) with its form dict and the local variables of every frame. The deferred
rows are read raw from the Redis queue first, then flushed (``save_to_db``) and read from Error Log.

    cd ~/frappe/benches/cmp && PYTHONPATH=<adapter copy> env/bin/python -m unittest daybox_adapter.tests.test_g14_pin_log
"""

import json
import os
import unittest
from unittest import mock

import frappe
from frappe.utils import now_datetime

from daybox_adapter.api import identity, logscrub, security
from daybox_adapter.api.errors import DayBoxError
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import PROFILE, conf_override, uid

TAG = uid()[:6]
TILL = f"daybox.g14.till.{TAG}@dbxr.test"
SUPV = f"daybox.g14.sup.{TAG}@dbxr.test"
MGR = f"daybox.g14.mgr.{TAG}@dbxr.test"
PWD = "Qv8!rT3-g14-mgr-pass"
# distinctive values: none of them can occur in a log by chance
PIN, SUP_PIN = "61520499", "73910577"
WRONG_PIN, NEW_PIN, WRONG_SUP_PIN, TILL_PIN = "48291366", "39184722", "17293844", "85207133"
WRONG_PWD = "Hx4!wrong-g14-password"
UTR, CARD_REF, RRN, VPA = "UTR9G14Q8812734", "APG14X77", "771234519908", "g14payer@okbank"
ENROL_TOKEN = "g14EnrolTok_Zr8Lq2Wm5Xc1Vb7Nt4Ks"
T1 = f"TG{TAG}A"
IP = f"10.89.{int(TAG[:2], 16)}.{int(TAG[2:4], 16)}"
TERM, AUD, SES = "DayBox Terminal", identity.AUDIT_DT, identity.SESSION_DT
SECRETS = (PIN, SUP_PIN, WRONG_PIN, NEW_PIN, WRONG_SUP_PIN, TILL_PIN, WRONG_PWD, UTR, CARD_REF, RRN, VPA, ENROL_TOKEN)
LOG_TABLES = ("Error Log", "Scheduled Job Log", "Activity Log", "Access Log", "API Request Log", "Version", AUD)


class TestG14PinLog(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		frappe.set_user("Administrator")
		cls._clean()
		for u, roles in ((TILL, ["DayBox Cashier"]), (SUPV, ["DayBox Supervisor"]), (MGR, ["DayBox Enroller"])):
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "roles": [{"role": r} for r in roles], "new_password": PWD})
			d.flags.ignore_password_policy = True
			d.insert(ignore_permissions=True)
		identity.set_pin(TILL, PIN, by="Administrator")
		identity.set_pin(SUPV, SUP_PIN, by="Administrator")
		for u in (TILL, SUPV):
			frappe.get_doc({"doctype": "POS Profile User", "parent": PROFILE, "parenttype": "POS Profile",
				"parentfield": "applicable_for_users", "user": u}).insert(ignore_permissions=True)
		frappe.clear_document_cache("POS Profile", PROFILE)
		frappe.get_doc({"doctype": TERM, "terminal_id": T1, "label": T1, "pos_profile": PROFILE, "till_user": TILL,
			"created_by": "Administrator", "key_id": "test", "status": "Active", "profile_assigned": 1,
			"minted_at": now_datetime()}).insert(ignore_permissions=True)
		frappe.db.commit()

	@classmethod
	def _clean(cls):
		frappe.db.rollback()
		frappe.local.login_manager = None
		frappe.set_user("Administrator")
		for u in (TILL, SUPV, MGR):
			frappe.db.sql(f"delete from `tab{SES}` where user=%s", (u,))
			frappe.db.sql(f"delete from `tab{AUD}` where user=%s or approver=%s", (u, u))
			frappe.db.sql(f"delete from `tab{identity.PIN_DT}` where user=%s", (u,))
			frappe.db.sql("delete from `tabPOS Profile User` where user=%s", (u,))
			frappe.db.sql("delete from `tabDayBox Enrolment` where manager=%s", (u,))
			if frappe.db.exists("User", u):
				frappe.db.sql("delete from `__Auth` where doctype='User' and name=%s", (u,))
				frappe.delete_doc("User", u, force=True, ignore_permissions=True)
		frappe.db.sql(f"delete from `tab{TERM}` where terminal_id=%s", (T1,))
		frappe.db.sql(f"delete from `tab{AUD}` where terminal_id=%s", (T1,))
		frappe.db.sql("delete from `tabDayBox Enrolment` where ip=%s", (IP,))
		frappe.clear_document_cache("POS Profile", PROFILE)
		security.ip_clear(IP)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.local.daybox_session_token = None
		cls._clean()

	def setUp(self):
		frappe.db.rollback()
		frappe.local.daybox_session_token = None
		frappe.set_user("Administrator")
		self.since = now_datetime()
		self.flush()  # rows queued before this test are not this test's
		self.since = now_datetime()

	def tearDown(self):
		frappe.local.daybox_session_token = None
		frappe.db.rollback()
		frappe.set_user("Administrator")
		for r in frappe.get_all("Error Log", filters={"creation": [">=", self.since]}, pluck="name"):
			frappe.delete_doc("Error Log", r, force=True, ignore_permissions=True)
		frappe.db.commit()

	# ---- helpers -------------------------------------------------------------------------------

	def http(self, method, body=None, user="Guest", verb="POST", headers=None, raw=None):
		"""One call the way Frappe serves ``/api/method/<method>``; returns (exception, what the response carried)."""
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		from frappe.app import handle_exception
		from frappe.handler import execute_cmd

		method = f"daybox_adapter.api.{method}"
		kw = {"path": f"/api/method/{method}", "method": verb, "base_url": f"https://{S.SITE}",
			"headers": {"Accept": "application/json", **(headers or {})}, "environ_base": {"REMOTE_ADDR": IP}}
		if raw is not None:
			kw.update(data=raw, content_type="application/json")
		elif verb == "POST":
			kw["json"] = body or {}
		else:
			kw["query_string"] = {k: v if isinstance(v, str) else json.dumps(v) for k, v in (body or {}).items()}
		loc = frappe.local
		saved = (getattr(loc, "request", None), loc.form_dict, getattr(loc, "request_ip", None))
		loc.request = Request(EnvironBuilder(**kw).get_environ())
		loc.request_ip, loc.is_ajax = IP, False
		frappe.set_user(user)  # before the form dict: set_user replaces it
		loc.form_dict = frappe._dict(json.loads(raw) if raw else (body or {}))
		loc.response = frappe._dict({"docs": []})
		loc.message_log = []
		err = None
		try:
			execute_cmd(method)
		except Exception as e:  # noqa: BLE001
			err = e
			handle_exception(e)  # Frappe's own handler: under developer_mode it logs every failed request
		said = json.dumps({"messages": list(loc.message_log), "response": dict(loc.response)}, default=str)
		frappe.db.rollback()
		loc.request, loc.form_dict, loc.request_ip = saved
		frappe.set_user("Administrator")
		return err, said

	def queued(self) -> str:
		"""The deferred rows still in Redis, raw."""
		from frappe.deferred_insert import get_key_name, queue_prefix

		out = []
		for key in frappe.cache.get_keys(queue_prefix):
			out += [v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
				for v in frappe.cache.lrange(get_key_name(key), 0, -1)]
		return "\n".join(out)

	def flush(self):
		from frappe.deferred_insert import save_to_db

		frappe.set_user("Administrator")
		save_to_db()
		frappe.db.commit()

	def rows(self, doctype):
		if not frappe.db.table_exists(doctype):
			return []
		return frappe.get_all(doctype, filters={"creation": [">=", self.since]}, fields=["*"])

	def assert_clean(self, *texts):
		queued = self.queued()
		self.flush()
		logs = {dt: self.rows(dt) for dt in LOG_TABLES}
		hay = json.dumps({"queued": queued, "logs": logs, "said": texts}, default=str)
		for s in SECRETS:
			with self.subTest(secret=s[:3]):
				self.assertNotIn(s, hay)
		return logs

	def session_token(self):
		from daybox_adapter.api import session_start

		frappe.set_user(TILL)
		out = session_start(terminal_id=T1, pos_profile=PROFILE, pin=SUP_PIN, cashier=SUPV)
		frappe.db.commit()
		frappe.set_user("Administrator")
		return out["session"]["token"]

	# ---- the refusals: no row at all, no secret anywhere -------------------------------------------

	def test_every_secret_carrying_refusal_leaves_no_secret_under_developer_mode(self):
		tok = self.session_token()
		hdr = {identity.SESSION_HEADER: tok}
		said = []
		with conf_override(developer_mode=1):
			self.assertTrue(frappe.conf.developer_mode)
			calls = (
				("session.session_start", {"terminal_id": T1, "pos_profile": PROFILE, "pin": WRONG_PIN, "cashier": SUPV}, TILL, None),
				("session.session_start", {"terminal_id": T1, "pos_profile": PROFILE, "pin": WRONG_PIN, "cashier": SUPV,
					"new_pin": NEW_PIN}, TILL, None),
				("session.supervisor_approve", {"action": "cash_movement", "terminal_id": T1, "request_id": uid(),
					"supervisor_user": SUPV, "supervisor_pin": WRONG_SUP_PIN, "scope": {"amount_minor": 100}}, TILL, hdr),
				("session.pin_set", {"user": MGR, "pin": NEW_PIN}, TILL, hdr),
				("enrol.start", {"usr": MGR, "pwd": WRONG_PWD, "terminal_id": T1}, "Guest", None),
				("enrol.mint_till_key", {"enrol_token": ENROL_TOKEN, "terminal_id": T1, "pos_profile": PROFILE,
					"request_id": uid(), "label": "x", "till_pin": TILL_PIN}, "Guest", None),  # an older till: dropped, never logged
				("enrol.admin_unlock", {"terminal_id": T1, "supervisor_user": SUPV, "supervisor_pin": WRONG_SUP_PIN}, TILL, None),
				("payment.payment_attempt_resolve", {"attempt_id": "nope-" + TAG, "resolution": "approved",
					"evidence": {"utr": UTR, "note": f"payer {VPA}"}, "request_id": uid(), "terminal_id": T1, "utr": UTR}, TILL, hdr),
				("sale.submit_sale", {"request_id": uid(), "terminal_id": T1, "opening_entry": "POS-OPE-NONE", "cart": "{bad",
					"tenders": [{"mode_of_payment": "Card", "amount_minor": 100, "reference_no": CARD_REF, "card_rrn": RRN}],
					"expected_total_minor": 100}, TILL, hdr),
			)
			for method, body, user, headers in calls:
				err, out = self.http(method, body, user, headers=headers)
				with self.subTest(method=method):
					self.assertIsInstance(err, DayBoxError, (method, err))
				said.append(out)
			# a provider webhook with a bad signature and UPI references in its body
			raw = json.dumps({"txn_ref": "x", "event_id": uid(), "status": "success", "utr": UTR, "payer_vpa": VPA})
			err, out = self.http("upi.payment_webhook", raw=raw, headers={"X-DayBox-Signature": "sha256=00", "X-DayBox-Timestamp": "1"})
			self.assertIsInstance(err, DayBoxError)
			said.append(out)
		logs = self.assert_clean(*said)
		mine = [r for r in logs["Error Log"] if "daybox" in json.dumps(r, default=str).lower()]
		self.assertEqual(mine, [], "a DayBox refusal writes no Error Log row (skip_error_log)")
		self.assertTrue(any(a.event == "auth.pin_failed" for a in logs[AUD]), "the audit still records the failed PIN")

	# ---- rows that are written are masked --------------------------------------------------------

	def test_frappe_logs_a_refusal_with_frame_locals_and_the_row_is_masked(self):
		"""Layer 2 alone: with ``skip_error_log`` off (an older adapter, or any non-DayBox exception) Frappe writes the row with
		every frame's locals and the form dict; the Error Log class masks it before it is queued."""
		tok = self.session_token()
		with conf_override(developer_mode=1), mock.patch.object(DayBoxError, "skip_error_log", False):
			e1, s1 = self.http("session.session_start", {"terminal_id": T1, "pos_profile": PROFILE, "pin": WRONG_PIN, "cashier": SUPV}, TILL)
			e2, s2 = self.http("session.supervisor_approve", {"action": "cash_movement", "terminal_id": T1, "request_id": uid(),
				"supervisor_user": SUPV, "supervisor_pin": WRONG_SUP_PIN, "scope": {"amount_minor": 100}}, TILL,
				headers={identity.SESSION_HEADER: tok})
			e3, s3 = self.http("sale.submit_sale", {"request_id": uid(), "terminal_id": T1, "opening_entry": "POS-OPE-NONE",
				"cart": [], "tenders": [{"mode_of_payment": "UPI", "amount_minor": 100, "reference_no": UTR, "card_rrn": RRN}],
				"expected_total_minor": 100}, TILL, headers={identity.SESSION_HEADER: tok})
		for e in (e1, e2, e3):
			self.assertIsInstance(e, DayBoxError)
		logs = self.assert_clean(s1, s2, s3)
		rows = [r for r in logs["Error Log"] if "daybox_adapter" in (r.error or "") + (r.metadata or "")]
		self.assertGreaterEqual(len(rows), 3, "Frappe wrote the rows (the masking is what is tested)")
		self.assertTrue(any("pin = '***'" in (r.error or "") or "'pin': '***'" in (r.error or "") for r in rows),
			"the frame locals were there, masked")
		meta = [json.loads(r.metadata or "{}") for r in rows]
		self.assertTrue(any((m.get("form_dict") or {}).get("pin") == logscrub.MASK for m in meta), meta[:1])

	def test_an_error_before_the_adapter_runs_is_masked(self):
		"""A wrong HTTP verb is refused by Frappe before the method (and the adapter's wall) runs: Frappe logs it under
		developer_mode with the query string's PIN in the form dict."""
		with conf_override(developer_mode=1):
			err, said = self.http("session.session_start", {"terminal_id": T1, "pos_profile": PROFILE, "pin": WRONG_PIN,
				"supervisor_pin": WRONG_SUP_PIN}, TILL, verb="GET")
		self.assertIsInstance(err, frappe.PermissionError)
		logs = self.assert_clean(said)
		rows = [r for r in logs["Error Log"] if "session_start" in (r.error or "") + (r.metadata or "")]
		self.assertTrue(rows, "Frappe wrote the row")

	def test_an_unexpected_error_naming_the_pin_without_a_key_is_masked(self):
		"""The wall logs an unexpected exception; its message carries the PIN and a UTR with no key name in front."""
		boom = RuntimeError(f"boom {SUP_PIN} after {UTR}")
		with conf_override(developer_mode=1), mock.patch.object(identity, "issue_session", side_effect=boom):
			err, said = self.http("session.session_start", {"terminal_id": T1, "pos_profile": PROFILE, "pin": SUP_PIN,
				"cashier": SUPV, "device_info": {"upi_ref": UTR}}, TILL)
		self.assertEqual(getattr(err, "details", {}).get("reason"), "internal")
		logs = self.assert_clean(said)
		self.assertTrue(any("daybox_adapter unexpected error" in (r.method or "") for r in logs["Error Log"]))

	def test_a_third_party_log_error_inside_a_daybox_call_is_masked(self):
		"""ERPNext or a hook calling ``frappe.log_error`` (developer_mode: frame locals) while session_start runs."""

		def hook(*a, **k):
			pin_seen = SUP_PIN  # a local holding the PIN under a name the patterns do not know
			try:
				raise ValueError(f"hook saw {pin_seen}")
			except ValueError:
				frappe.log_error("third-party hook failed", defer_insert=True)  # queued: survives the wall's rollback
			raise frappe.ValidationError("refused by a hook")

		with conf_override(developer_mode=1), mock.patch.object(identity, "issue_session", side_effect=hook):
			err, said = self.http("session.session_start", {"terminal_id": T1, "pos_profile": PROFILE, "pin": SUP_PIN,
				"cashier": SUPV}, TILL)
		self.assertIsInstance(err, DayBoxError)
		logs = self.assert_clean(said)
		self.assertTrue(any("third-party hook failed" in (r.method or "") for r in logs["Error Log"]))

	def test_a_failed_job_log_is_masked(self):
		"""``Scheduled Job Log`` details as Frappe writes them for a failed job (``db_set`` of the traceback)."""
		jt = frappe.db.get_value("Scheduled Job Type", {"method": "daybox_adapter.api.extension.deliver_pending_commits"})
		if not jt:
			self.skipTest("the adapter's scheduled job is not registered on this site")
		doc = frappe.get_doc({"doctype": "Scheduled Job Log", "scheduled_job_type": jt, "status": "Scheduled"})
		doc.insert(ignore_permissions=True)
		doc.db_set("details", f"Traceback\n  File daybox_adapter/api/extension.py\n    pin = '{PIN}'\n    ref = {{'utr': '{UTR}'}}")
		self.assertEqual(frappe.db.get_value("Scheduled Job Log", doc.name, "details").count(PIN), 0)
		self.assertNotIn(UTR, frappe.db.get_value("Scheduled Job Log", doc.name, "details"))
		frappe.delete_doc("Scheduled Job Log", doc.name, force=True, ignore_permissions=True)
		frappe.db.commit()

	# ---- unit: the masks -------------------------------------------------------------------------

	def test_the_masks(self):
		v = logscrub.secret_values({"pin": "61520499", "tenders": json.dumps([{"reference_no": "APG14X77", "amount_minor": 100}]),
			"evidence": {"utr": "UTR9G14Q8812734"}, "pin_set": True, "terminal_id": "T1"})
		self.assertEqual(v, {"61520499", "APG14X77", "UTR9G14Q8812734"})
		self.assertEqual(logscrub.mask_values("x 61520499 y", v), "x *** y")
		self.assertNotIn("APG14X77", logscrub.scrub_text("approval_code='APG14X77' and reference_no: APG14X77"))
		self.assertEqual(logscrub.scrub({"form_dict": {"tenders": '[{"card_rrn": "771234519908"}]'}}),
			{"form_dict": {"tenders": [{"card_rrn": "***"}]}})
		self.assertIsNone(logscrub.active(), "the adapter's Error Log class is the site's")

	def test_health_warns_when_developer_mode_is_on(self):
		from daybox_adapter.api.session import log_problems

		with conf_override(developer_mode=1):
			kinds = [w["kind"] for w in log_problems()]
		self.assertIn("developer_mode", kinds)
		with conf_override(developer_mode=0):
			self.assertNotIn("developer_mode", [w["kind"] for w in log_problems()])


if __name__ == "__main__":
	os.environ.setdefault("DAYBOX_SITE", S.SITE)
	unittest.main()
