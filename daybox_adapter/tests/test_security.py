# SPDX-License-Identifier: GPL-3.0-only
"""Release-blocker security items OI-01 to OI-06 and OI-08 (THREAT_MODEL section 6, P0-1, P0-7, P0-10 to P0-13, P0-15),
in-process on the test site.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_security

The suite makes its own till users, supervisor, manager, terminals ``TS<hex>`` and one shift of C2 on PROFILE, and removes or
closes everything in ``tearDownClass`` (users, terminals, sessions, PINs, enrolment and audit rows of its users and
terminals, profile rows, Redis counters). The legacy suites pin the dev values of the closed defaults (support.PINNED_CONF);
this suite takes them away again where it tests them.
"""

import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import frappe
from frappe.utils import now_datetime

from daybox_adapter.api import cardbatch, common, identity, limits, security
from daybox_adapter.api import enrol as E
from daybox_adapter.api.errors import DayBoxError
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, PROFILE, PROFILE2, SUP, conf_override, line, sale, uid

TAG = uid()[:6]
TILL = f"daybox.sec.till.{TAG}@dbxr.test"
TILL_B = f"daybox.sec.tillb.{TAG}@dbxr.test"
SYSM = f"daybox.sec.sysm.{TAG}@dbxr.test"
SUPV = f"daybox.sec.sup.{TAG}@dbxr.test"
MGR = f"daybox.sec.mgr.{TAG}@dbxr.test"
PWD = "Zq7!mK2-sec-test"
PIN, PIN_B, SUP_PIN = "615204", "482913", "739105"
T1, T2, T_UNREG, T_E2E = f"TS{TAG}A", f"TS{TAG}B", f"TS{TAG}U", f"TS{TAG}E"
SECRET_TOKEN = "dbxs_Zk3pQm9vXr2LwT8yB4nC6dF1gH5jK7aS0e"
PAN = "4111111111111111"
IP = f"10.88.{int(TAG[:2], 16)}.{int(TAG[2:4], 16)}"
AUD, TERM, SES = identity.AUDIT_DT, "DayBox Terminal", identity.SESSION_DT

# the closed defaults under test: drop the dev values the legacy suites pin
CLOSED = {"daybox_terminal_enrolment": None, "daybox_cash_movement_supervisor_over_minor": None, "daybox_return_supervisor_over_minor": None}


def code(cm):
	return getattr(cm.exception, "code", type(cm.exception).__name__)


class TestSecurity(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		frappe.set_user("Administrator")
		cls.t0 = now_datetime()
		cls.terminals = [T1, T2, T_UNREG, T_E2E]
		cls.users = [TILL, TILL_B, SYSM, SUPV, MGR]
		cls._clean()
		for u, roles in ((TILL, ["DayBox Cashier"]), (TILL_B, ["DayBox Cashier"]), (SYSM, ["DayBox Cashier", "System Manager"]),
				(SUPV, ["DayBox Supervisor"]), (MGR, ["DayBox Enroller"])):
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "roles": [{"role": r} for r in roles], "new_password": PWD})
			d.flags.ignore_password_policy = True
			d.insert(ignore_permissions=True)
		for u, p in ((TILL, PIN), (TILL_B, PIN_B), (SUPV, SUP_PIN), (SYSM, "731592")):
			identity.set_pin(u, p, by="Administrator")
		for u in (TILL, TILL_B, SUPV, SYSM, MGR):
			cls._assign(PROFILE, u)
		cls._assign(PROFILE2, TILL_B)
		for tid, user, prof in ((T1, TILL, PROFILE), (T2, TILL_B, PROFILE2)):
			t = frappe.get_doc({"doctype": TERM, "terminal_id": tid, "label": tid, "pos_profile": prof, "till_user": user, "created_by": "Administrator",
				"key_id": "test", "status": "Active", "profile_assigned": 1, "minted_at": now_datetime()})
			t.insert(ignore_permissions=True)
		frappe.db.commit()
		S.close_stale(PROFILE)
		cls.oe = S.open_shift(C2)
		frappe.db.commit()

	@classmethod
	def _assign(cls, profile, user):
		d = frappe.get_doc({"doctype": "POS Profile User", "parent": profile, "parenttype": "POS Profile", "parentfield": "applicable_for_users",
			"user": user})
		d.insert(ignore_permissions=True)
		frappe.clear_document_cache("POS Profile", profile)

	@classmethod
	def _clean(cls):
		frappe.db.rollback()
		frappe.local.login_manager = None  # User.on_trash logs out through it (test_enrol.key_auth leaves a stub)
		frappe.set_user("Administrator")
		users = list(cls.users) + [E._till_email(T_E2E)]
		for u in users:
			frappe.db.sql(f"delete from `tab{SES}` where user=%s", (u,))
			frappe.db.sql(f"delete from `tab{AUD}` where user=%s or approver=%s", (u, u))
			frappe.db.sql(f"delete from `tab{identity.PIN_DT}` where user=%s", (u,))
			frappe.db.sql("delete from `tabPOS Profile User` where user=%s", (u,))
			frappe.db.sql("delete from `tabDayBox Enrolment` where manager=%s", (u,))
			if frappe.db.exists("User", u):
				frappe.db.sql("delete from `__Auth` where doctype='User' and name=%s", (u,))
				frappe.delete_doc("User", u, force=True, ignore_permissions=True)
		for t in cls.terminals:
			frappe.db.sql(f"delete from `tab{TERM}` where terminal_id=%s", (t,))
			frappe.db.sql(f"delete from `tab{AUD}` where terminal_id=%s", (t,))
			frappe.db.sql("delete from `tabDayBox Enrolment` where terminal_id=%s", (t,))
		frappe.db.sql("delete from `tabDayBox Enrolment` where ip=%s", (IP,))
		for p in (PROFILE, PROFILE2):
			frappe.clear_document_cache("POS Profile", p)
		security.ip_clear(IP)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		frappe.local.daybox_session_token = None
		frappe.local.daybox_test_ip = None
		S.close_shift(cls.oe)
		frappe.db.commit()
		cls._clean()

	def setUp(self):
		frappe.db.rollback()
		frappe.local.daybox_session_token = None
		frappe.local.daybox_test_ip = None
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.local.daybox_session_token = None
		frappe.local.daybox_test_ip = None
		frappe.db.rollback()
		frappe.set_user("Administrator")

	# ---- helpers -------------------------------------------------------------------------------

	def start(self, user, terminal, profile, pin):
		from daybox_adapter.api import session_start

		frappe.set_user(user)
		frappe.local.daybox_session_token = None
		extra = {}
		if pin == PIN and frappe.db.exists(TERM, {"till_user": user}):  # a till signs a person in: the supervisor of the suite
			extra, pin = {"cashier": SUPV}, SUP_PIN
		out = session_start(terminal_id=terminal, pos_profile=profile, pin=pin, **extra)
		frappe.local.daybox_session_token = out["session"]["token"]
		return out

	def status(self, profile=PROFILE):
		from daybox_adapter.api import shift_status

		return shift_status(pos_profile=profile)

	def set_terminal(self, tid, status):
		frappe.db.rollback()
		frappe.db.set_value(TERM, {"terminal_id": tid}, "status", status, update_modified=False)
		frappe.db.commit()

	# ---- OI-01: terminal credential ------------------------------------------------------------

	def test_oi01_till_works_only_as_its_own_terminal_and_profile(self):
		out = self.start(TILL, T1, PROFILE, PIN)
		self.assertTrue(out["session"]["token"].startswith(identity.TOKEN_PREFIX))
		self.status()  # a session call passes the gate
		self.assertIsNotNone(frappe.db.get_value(TERM, {"terminal_id": T1}, "last_seen_at"))
		for terminal, profile, reason in ((T2, PROFILE, "terminal"), (T_UNREG, PROFILE, "terminal"), (T1, PROFILE2, "profile")):
			with self.subTest(terminal=terminal, profile=profile), self.assertRaises(DayBoxError) as cm:
				self.start(TILL, terminal, profile, PIN)
			self.assertEqual((code(cm), cm.exception.details["reason"]), ("TerminalMismatch", reason))
		# another till's key on this terminal id: that till may only be itself
		with self.assertRaises(DayBoxError) as cm:
			self.start(TILL_B, T1, PROFILE, PIN_B)
		self.assertEqual((code(cm), cm.exception.details["reason"]), ("TerminalMismatch", "terminal"))
		# a cashier's own key on an enrolled terminal id (even where enrolment is optional)
		with conf_override(daybox_terminal_enrolment="optional"), self.assertRaises(DayBoxError) as cm:
			self.start(C2, T1, PROFILE, "000000")
		self.assertEqual((code(cm), cm.exception.details["reason"]), ("TerminalMismatch", "other_till"))
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(AUD, {"event": "auth.pin_failed", "user": TILL_B}), 0, "the gate runs before the PIN")

	def test_oi01_unenrolled_terminal_is_refused_when_enrolment_is_required(self):
		with conf_override(**CLOSED):
			self.assertTrue(security.enrolment_required())
			with self.assertRaises(DayBoxError) as cm:
				self.start(C2, T_UNREG, PROFILE, "000000")
			self.assertEqual(code(cm), "TerminalNotRegistered")
		with conf_override(daybox_terminal_enrolment="maybe"):
			self.assertTrue(security.enrolment_required(), "an unknown value fails closed")
		with conf_override(daybox_terminal_enrolment="optional"):
			self.assertFalse(security.enrolment_required())
			self.assertIsNone(security.check_terminal(C2, T_UNREG, PROFILE))

	def test_oi01_revoked_terminal_kills_its_live_session_and_is_denied_for_everyone(self):
		self.start(TILL, T1, PROFILE, PIN)
		token = frappe.local.daybox_session_token
		self.status()
		self.set_terminal(T1, "Revoked")  # a manager disables the row in the desk
		try:
			frappe.set_user(TILL)
			frappe.local.daybox_session_token = token
			with self.assertRaises(DayBoxError) as cm:
				self.status()
			self.assertEqual(code(cm), "TerminalDisabled")
			self.assertFalse(cm.exception.retryable if hasattr(cm.exception, "retryable") else True)
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value(SES, {"token_hash": identity._hash_token(token)}, "revoked_reason"), "terminal_revoked")
			with self.assertRaises(DayBoxError) as cm:  # the dead token stays dead
				self.status()
			self.assertEqual(code(cm), "SessionInvalid")
			with self.assertRaises(DayBoxError) as cm:  # no new session for the revoked till
				self.start(TILL, T1, PROFILE, PIN)
			self.assertEqual(code(cm), "TerminalDisabled")
			with conf_override(daybox_terminal_enrolment="optional"), self.assertRaises(DayBoxError) as cm:
				self.start(C2, T1, PROFILE, "000000")  # the revoked id is on the deny list for any key, even on a dev site
			self.assertEqual(code(cm), "TerminalDisabled")
		finally:
			self.set_terminal(T1, "Active")

	def test_oi01_administrator_and_system_managers_never_work_a_till(self):
		for user, reason in (("Administrator", "administrator"), (SYSM, "system_manager")):
			frappe.set_user(user)
			with self.subTest(user=user), self.assertRaises(DayBoxError) as cm:
				self.status()
			self.assertEqual((code(cm), cm.exception.details["reason"]), ("PermissionDenied", reason))

	# ---- OI-08: lost or stolen till, end to end through the enrolment API ----------------------

	def test_oi08_lost_till_revoke_end_to_end(self):
		from daybox_adapter.tests.test_enrol import key_auth

		frappe.local.request_ip = IP
		try:
			tok = E.start(usr=MGR, pwd=PWD, terminal_id=T_E2E)["enrol_token"]
			minted = E.mint_till_key(enrol_token=tok, terminal_id=T_E2E, pos_profile=PROFILE, request_id=uid(), till_pin=PIN)
			till = minted["user"]
			self.assertEqual(key_auth(minted["api_key"], minted["api_secret"]), till)
			self.start(till, T_E2E, PROFILE, PIN)
			session = frappe.local.daybox_session_token
			self.status()
			frappe.set_user("Guest")
			out = E.revoke_till_key(enrol_token=tok, terminal_id=T_E2E)
			self.assertEqual((out["revoked"], out["sessions_revoked"]), (True, 1))
			frappe.db.rollback()
			self.assertIsNone(key_auth(minted["api_key"], minted["api_secret"]), "the stolen key no longer logs in")
			self.assertEqual(frappe.db.get_value("User", till, "enabled"), 0)
			self.assertEqual(frappe.db.get_value(TERM, {"terminal_id": T_E2E}, "status"), "Revoked")
			frappe.set_user(till)  # even a request that got past Frappe's key check
			frappe.local.daybox_session_token = session
			with self.assertRaises(DayBoxError) as cm:
				self.status()
			self.assertIn(code(cm), ("SessionInvalid", "TerminalDisabled"))
			with self.assertRaises(DayBoxError) as cm:
				self.start(till, T_E2E, PROFILE, PIN)
			self.assertEqual(code(cm), "TerminalDisabled")
			frappe.db.rollback()
			ev = frappe.db.get_value(AUD, {"event": "enrol.revoked", "terminal_id": T_E2E}, ["user", "details"], as_dict=True)
			self.assertEqual(ev.user, MGR)
			self.assertEqual(json.loads(ev.details)["sessions_revoked"], 1)
			self.assertNotIn(minted["api_secret"], json.dumps(frappe.get_all(AUD, filters={"terminal_id": T_E2E}, fields=["details"])))
		finally:
			frappe.local.request_ip = None  # the minted till user is removed by _clean

	# ---- OI-02: fail-closed defaults -----------------------------------------------------------

	def test_oi02_thresholds_and_caps_fail_closed_when_unset(self):
		with conf_override(**CLOSED, daybox_max_line_discount_pct=None, daybox_max_bill_discount_pct=None,
				daybox_supervisor_max_discount_pct=None, daybox_cash_variance_tolerance_minor=None):
			from daybox_adapter.api import cartbuild

			self.assertEqual(limits.threshold("cash_movement_supervisor_over_minor"), 0, "unset: every amount needs a supervisor")
			self.assertEqual(limits.threshold("return_supervisor_over_minor"), limits.RETURN_THRESHOLD_DEFAULT_MINOR)
			self.assertEqual((cartbuild.max_line_pct(), cartbuild.max_bill_pct(), cartbuild.supervisor_pct()), (10, 10, 50))
			self.assertEqual(int(limits.get("cash_variance_tolerance_minor", 0) or 0), 0)
		with conf_override(daybox_cash_movement_supervisor_over_minor="garbage"):
			self.assertEqual(limits.threshold("cash_movement_supervisor_over_minor"), 0, "a malformed value means always")
		for v, want in ((0, None), ("never", None), (5000, 5000), ("5000", 5000)):
			with conf_override(daybox_cash_movement_supervisor_over_minor=v):
				self.assertEqual(limits.threshold("cash_movement_supervisor_over_minor"), want, v)

	def test_oi02_unset_threshold_makes_a_one_rupee_pay_out_ask_for_a_supervisor(self):
		from daybox_adapter.api import cash_movement

		frappe.set_user(C2)
		with conf_override(**{**CLOSED, "daybox_terminal_enrolment": "optional"}), self.assertRaises(DayBoxError) as cm:
			cash_movement(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, kind="pay_in", mode_of_payment="Cash", amount_minor=100,
				reason_code="float", remarks="sec test")
		self.assertEqual(code(cm), "SupervisorRequired")

	def test_oi02_empty_profile_user_list_means_nobody(self):
		frappe.db.sql("delete from `tabPOS Profile User` where parent=%s", (PROFILE2,))  # rolled back in tearDown
		frappe.clear_document_cache("POS Profile", PROFILE2)
		try:
			frappe.set_user(C2)
			with self.assertRaises(DayBoxError) as cm:
				common.profile_for_user(PROFILE2)
			self.assertEqual((code(cm), cm.exception.details["reason"]), ("ProfileAccessDenied", "no_users"))
			with conf_override(daybox_empty_profile_users="everyone"):
				self.assertEqual(common.profile_for_user(PROFILE2).name, PROFILE2)
		finally:
			frappe.db.rollback()
			frappe.clear_document_cache("POS Profile", PROFILE2)

	def test_oi02_fail_open_settings_are_listed_and_block_a_production_health(self):
		from daybox_adapter.api import health

		with conf_override(**CLOSED, daybox_session_compat=0, daybox_role_approval_compat=0, daybox_pin_max_failures=None,
				daybox_empty_profile_users=None, daybox_max_body_bytes=None), mock.patch.dict(identity.COMPAT_OVERRIDE, {}, clear=True):
			self.assertEqual([f for f in security.fail_open_settings() if f["blocks_production"]], [])
		with conf_override(daybox_terminal_enrolment="optional", daybox_pin_max_failures=50, daybox_production=1,
				daybox_cash_movement_supervisor_over_minor=0):
			keys = {f["key"]: f["blocks_production"] for f in security.fail_open_settings()}
			self.assertTrue(keys["daybox_terminal_enrolment"] and keys["daybox_pin_max_failures"])
			self.assertFalse(keys["daybox_cash_movement_supervisor_over_minor"], "an explicit never is a tenant choice")
			frappe.set_user(SUP)  # R4-12: the posture is a supervisor's view
			h = health()
			self.assertFalse(h["ok"])
			self.assertIn("daybox_terminal_enrolment", [f["key"] for f in h["security"]["fail_open"]])

	# ---- OI-03: caps, rate limits, lockouts ----------------------------------------------------

	def test_oi03_request_shape_caps(self):
		check = security.check_request_shape
		check({"cart": {"lines": [{"item_code": "x"}] * 300}, "remarks": "r" * 500})
		for args, reason in (({"note": "n" * 5000}, "string_too_long"), ({"tenders": [{}] * 11}, "too_many_items"),
				({"rows": [1] * 1001}, "too_many_items"), ({"x": [[[[[[[[[[[[[[1]]]]]]]]]]]]]]}, "too_deep"),
				({"cart": {"lines": [{"note": "n" * 3000}] * 200}}, "body_too_large")):
			with self.subTest(reason=reason), self.assertRaises(DayBoxError) as cm:
				check(args)
			self.assertEqual((code(cm), cm.exception.details["reason"]), ("ValidationFailed", reason))
		# at the boundary of a real method: eleven tenders never reach the sale code
		from daybox_adapter.api import submit_sale

		frappe.set_user(C2)
		kw = sale(uid(), self.oe, [line("DBX-0011")], [{"mode_of_payment": "Cash", "amount_minor": 1}] * 11, 11)
		with self.assertRaises(DayBoxError) as cm:
			submit_sale(**kw)
		self.assertEqual(cm.exception.details["reason"], "too_many_items")

	def test_oi03_money_write_rate_limit(self):
		frappe.set_user(C2)
		method = f"sec_probe_{TAG}"
		with conf_override(daybox_rate_limits={method: [3, 60]}):
			for _ in range(3):
				security.throttle(method)
			with self.assertRaises(DayBoxError) as cm:
				security.throttle(method)
			self.assertEqual(code(cm), "RateLimited")
			self.assertTrue(cm.exception.retryable)
			self.assertGreaterEqual(cm.exception.details["retry_after_s"], 1)
		security.throttle(method)  # no limit configured for it outside the override
		self.assertIn("submit_sale", security.RATE_LIMITS)

	def test_oi03_ip_lockout_and_backoff(self):
		frappe.local.daybox_test_ip = IP
		with conf_override(daybox_ip_max_failures=3):
			for u in (TILL_B, SUPV, SYSM):  # three users guessed from one address
				with self.assertRaises(DayBoxError):
					identity.verify_pin(u, "999111", T2, PROFILE2)
			with self.assertRaises(DayBoxError) as cm:  # now even the right PIN of a fourth user is refused from that address
				identity.verify_pin(TILL, PIN, T1, PROFILE)
			self.assertEqual(code(cm), "AuthFailed")
			frappe.db.rollback()
			ev = frappe.get_all(AUD, filters={"event": "auth.locked", "user": TILL}, fields=["details"], order_by="occurred_at desc", limit=1)
			self.assertEqual(json.loads(ev[0].details).get("by"), "ip")
			frappe.local.daybox_test_ip = "10.99.0.1"  # another address is not locked
			identity.verify_pin(TILL, PIN, T1, PROFILE)
		security.ip_clear(IP)
		# backoff: each further lock of the user doubles the counting window
		self.assertEqual(security.backoff_factor(TILL_B), 1)
		for _ in range(3):
			identity.audit("auth.locked", user=TILL_B, terminal_id=T2, details={"purpose": "test", "crossed": True})
		self.assertEqual(security.backoff_factor(TILL_B), 4)
		frappe.db.rollback()

	# ---- OI-04: nothing secret in logs, audit rows or error bodies -----------------------------

	def test_oi04_scrub_rules(self):
		s = security.scrub({"pin": "482913", "supervisor_pin": "739105", "api_secret": "abc", "nested": {"token": "t", "ok": "v"},
			"pin_set": True, "remarks": f"card {PAN} and {SECRET_TOKEN} and Authorization: token k1:s1 and pin=482913"})
		self.assertEqual((s["pin"], s["supervisor_pin"], s["api_secret"], s["nested"]["token"], s["nested"]["ok"], s["pin_set"]),
			("***", "***", "***", "***", "v", True))
		for leak in ("482913", PAN, SECRET_TOKEN, "k1:s1"):
			self.assertNotIn(leak, s["remarks"])
		self.assertIn("****1111", s["remarks"])
		self.assertEqual(security.scrub_text("barcode 8901234567890 qty 2"), "barcode 8901234567890 qty 2", "a barcode is not a card")

	def test_oi04_a_day_of_errors_and_audit_leaves_no_secret_anywhere(self):
		from frappe.deferred_insert import save_to_db

		from daybox_adapter.api import session_start, supervisor_approve
		from daybox_adapter.api.enrol import config_audit
		from daybox_adapter.api.errors import ValidationFailed

		logs = {}
		logdir = os.path.join(frappe.utils.get_bench_path(), "logs")
		for f in os.listdir(logdir):
			if f.endswith(".log"):
				logs[f] = os.path.getsize(os.path.join(logdir, f))
		bodies = []
		since = now_datetime()
		# 1. a wrong PIN, then the right one
		frappe.set_user(TILL)
		with self.assertRaises(DayBoxError) as cm:
			session_start(terminal_id=T1, pos_profile=PROFILE, pin="999111")
		bodies.append(frappe.local.response.get("daybox_error"))
		self.start(TILL, T1, PROFILE, PIN)
		token = frappe.local.daybox_session_token
		# 2. a supervisor approval with a wrong supervisor PIN
		with self.assertRaises(DayBoxError):
			supervisor_approve(action="cash_movement", terminal_id=T1, request_id=uid(), supervisor_user=SUPV, supervisor_pin="111999",
				scope={"amount_minor": 100, "opening_entry": self.oe})
		bodies.append(frappe.local.response.get("daybox_error"))
		# 3. an unexpected server error in the middle of a session_start that carries a PIN, with secrets in its message
		frappe.local.daybox_session_token = None
		frappe.set_user(TILL)  # the till key again (the calls above ran as the person who signed in)
		boom = RuntimeError(f"boom pin={PIN} token {SECRET_TOKEN} card {PAN}")
		with mock.patch.object(identity, "issue_session", side_effect=boom), self.assertRaises(ValidationFailed) as cm:
			session_start(terminal_id=T1, pos_profile=PROFILE, pin=SUP_PIN, cashier=SUPV, device_info={"note": f"pan {PAN}"})
		self.assertEqual(cm.exception.details["reason"], "internal")
		bodies.append(frappe.local.response.get("daybox_error"))
		# 4. a config change on the till that tries to log a secret in clear, and a masked one
		frappe.local.daybox_session_token = token
		with self.assertRaises(DayBoxError):
			config_audit(terminal_id=T1, entries=[{"action": "set", "key": "api_secret", "old": "x", "new": SECRET_TOKEN}])
		bodies.append(frappe.local.response.get("daybox_error"))
		frappe.set_user(TILL)
		frappe.local.daybox_session_token = None
		config_audit(terminal_id=T1, entries=[{"action": "set", "key": "api_secret", "old": "***", "new": "***"}])
		# 5. a malformed request whose input echoes a card number
		frappe.set_user(C2)
		with self.assertRaises(DayBoxError):
			from daybox_adapter.api import submit_sale

			submit_sale(**sale(uid(), self.oe, [line(f"{PAN}")], [{"mode_of_payment": "Card", "amount_minor": 1, "reference_no": PAN}], 1))
		bodies.append(frappe.local.response.get("daybox_error"))
		frappe.db.rollback()
		frappe.set_user("Administrator")  # the scheduler flushes as Administrator (a cashier may not insert Error Log rows)
		save_to_db()  # the deferred Error Log rows
		frappe.db.commit()
		rows = frappe.get_all("Error Log", filters={"creation": [">=", since]}, fields=["name", "method", "error", "metadata"])
		self.assertTrue(any("daybox_adapter unexpected error" in (r.method or "") for r in rows),
			(since, frappe.cache.get_keys("insert_queue_for_"), frappe.get_all("Error Log", fields=["name", "creation", "method"],
				order_by="creation desc", limit=3)))
		for r in rows:
			self.assertNotIn("pin': '", r.error or "")  # no frame locals
		audit = frappe.get_all(AUD, filters={"occurred_at": [">=", since]}, fields=["event", "details", "user"])
		self.assertTrue(any(a.event == "auth.pin_failed" for a in audit))
		new_log_text = ""
		for f, size in logs.items():
			p = os.path.join(logdir, f)
			with open(p, "rb") as fh:
				fh.seek(size)
				new_log_text += fh.read().decode("utf-8", "replace")
		haystack = json.dumps({"errors": rows, "audit": audit, "bodies": bodies}, default=str) + new_log_text
		for secret in (PIN, "999111", "111999", SECRET_TOKEN, SECRET_TOKEN[5:], PAN, token, token[5:]):
			with self.subTest(secret=secret[:6]):
				self.assertNotIn(secret, haystack)
		for r in rows:
			frappe.delete_doc("Error Log", r.name, force=True, ignore_permissions=True)
		frappe.db.commit()

	# ---- OI-05: terminal_id in the money payload hash ------------------------------------------

	def test_oi05_terminal_id_is_hashed_in_the_shared_vectors(self):
		path = os.path.join(os.path.dirname(__file__), "payload_hash_vectors.json")
		g = json.load(open(path, encoding="utf-8"))
		by = {v["name"]: v for v in g["vectors"]}
		money = [v for v in g["vectors"] if v["kind"] in ("wire_sale", "wire_return", "wire_cash_movement")]
		self.assertGreaterEqual(len(money), 8)
		for v in money:
			self.assertTrue(v["input"].get("terminal_id"), v["name"])
			self.assertEqual(common.wire_canonical_json(v["input"]), v["canonical_json"], v["name"])
			self.assertEqual(common.wire_payload_hash(v["input"]), v["sha256"], v["name"])
		for a, b in (("wire_sale_plain", "wire_sale_plain_terminal_t2"), ("wire_return_no_remarks", "wire_return_no_remarks_terminal_t2")):
			self.assertNotEqual(by[a]["sha256"], by[b]["sha256"])
			self.assertEqual({k: v for k, v in by[a]["input"].items() if k != "terminal_id"},
				{k: v for k, v in by[b]["input"].items() if k != "terminal_id"})
		cm = by["adapter_cash_movement"]["input"]
		self.assertEqual(common.payload_hash(cm), by["adapter_cash_movement"]["sha256"])
		self.assertNotEqual(common.payload_hash(cm), common.payload_hash({**cm, "terminal_id": "T2"}))

	def test_oi05_the_same_key_from_another_terminal_is_refused(self):
		from daybox_adapter.api import cash_movement

		frappe.set_user(C2)
		rid = uid()
		kw = dict(request_id=rid, opening_entry=self.oe, kind="pay_in", mode_of_payment="Cash", amount_minor=100, reason_code="float",
			remarks="sec oi05")
		with conf_override(daybox_cash_movement_supervisor_over_minor=0, daybox_terminal_enrolment="optional"):
			first = cash_movement(terminal_id="T-9", **kw)
			self.assertTrue(cash_movement(terminal_id="T-9", **kw).get("replayed"), first)  # the same till replays
			with self.assertRaises(DayBoxError) as cm:
				cash_movement(terminal_id="T-OTHER", **kw)
			self.assertEqual(code(cm), "IdempotencyKeyReused")

	# ---- OI-06: card entry mode and the batch total at close -----------------------------------

	def test_oi06_entry_mode_manual_audit_and_card_batch_at_close(self):
		from daybox_adapter.api import payment_attempt_report, shift_close, shift_close_prepare, submit_sale, xreport, z_report

		self.assertTrue(frappe.get_meta("Sales Invoice Payment").has_field(cardbatch.ENTRY_FIELD), "fixture custom field not synced")
		frappe.set_user(C2)
		manual = submit_sale(**sale(uid(), self.oe, [line("DBX-0011")], [{"mode_of_payment": "Card", "amount_minor": 10000,
			"approval_code": "A" + uid().replace("-", "")[:4].upper() + "7788", "entry_mode": "integrated"}], 10000))  # a client claim of integrated is ignored
		aid = "sec-" + uid()[:12]
		for st, extra in (("created", {}), ("sent_to_device", {}), ("approved", {"approval_code": "AP9911"})):
			payment_attempt_report(attempt={"attempt_id": aid, "state": st, "mode_of_payment": "Card", "amount_minor": 10000, **extra},
				opening_entry=self.oe)
		frappe.set_user(C2)
		integrated = submit_sale(**sale(uid(), self.oe, [line("DBX-0011")], [{"mode_of_payment": "Card", "amount_minor": 10000,
			"attempt_id": aid}], 10000))
		frappe.db.rollback()
		em = {inv: frappe.db.get_value("Sales Invoice Payment", {"parent": inv, "mode_of_payment": "Card"}, cardbatch.ENTRY_FIELD)
			for inv in (manual["invoice"], integrated["invoice"])}
		self.assertEqual(em, {manual["invoice"]: "manual", integrated["invoice"]: "integrated"})
		ev = frappe.get_all(AUD, filters={"event": "payment.manual_approval", "opening_entry": self.oe}, fields=["amount_minor", "details"])
		self.assertEqual([(e.amount_minor, json.loads(e.details)["reference_tail"]) for e in ev], [(10000, "7788")])
		frappe.set_user(SUP)
		x = xreport(opening_entry=self.oe)
		frappe.set_user(C2)  # the shift's own cashier: a supervisor closing would approve by role (role-approval compat)
		card = next(r for r in x["card_batch"] if r["mode_of_payment"] == "Card")
		self.assertEqual((card["manual_count"], card["manual_minor"], card["integrated_count"], card["integrated_minor"]), (1, 10000, 1, 10000))
		# the batch total from the terminal is 100 short: blocked even with a large cash tolerance, until a supervisor approves
		shift_close_prepare(opening_entry=self.oe)
		rows = S.expected_rows(self.oe)
		counts = [{"mode_of_payment": r["mode_of_payment"], "counted_minor": max(0, r["expected_minor"]) - (100 if r["mode_of_payment"] == "Card" else 0)}
			for r in rows]
		with conf_override(daybox_cash_variance_tolerance_minor=100000), self.assertRaises(DayBoxError) as cm:
			shift_close(opening_entry=self.oe, request_id=uid(), counts=counts, checklist=S.checklist_done("close"))
		self.assertEqual(code(cm), "VarianceApprovalRequired", cm.exception.details)
		self.assertEqual(cm.exception.details["differences_minor"], {"Card": -100})
		frappe.db.rollback()
		from daybox_adapter.api.shift import shift_close_abort

		shift_close_abort(opening_entry=self.oe)
		frappe.db.commit()
		# the shift is closed for real at tearDown; the close result and the Z report carry the card batch
		out = S.close_shift(self.oe)
		frappe.db.commit()
		card = next(r for r in out["card_batch"] if r["mode_of_payment"] == "Card")
		self.assertEqual((card["batch_total_minor"], card["difference_minor"], card["manual_count"]), (card["tenders_minor"], 0, 1))
		frappe.set_user(SUP)
		z = z_report(closing_entry=out["closing_entry"])
		self.assertEqual(next(r for r in z["card_batch"] if r["mode_of_payment"] == "Card")["integrated_count"], 1)
		type(self).oe = S.open_shift(C2)  # later tests of the class get a fresh shift
		frappe.db.commit()

	def test_oi06_payment_terminal_hash_independent_of_client_entry_mode(self):
		# the client's entry_mode is part of the wire hash like any other field, but the server decides the stored mode
		a = sale("r", self.oe, [line("DBX-0011")], [{"mode_of_payment": "Card", "amount_minor": 1, "entry_mode": "integrated"}], 1)
		b = sale("r", self.oe, [line("DBX-0011")], [{"mode_of_payment": "Card", "amount_minor": 1}], 1)
		self.assertNotEqual(a["payload_hash"], b["payload_hash"])
		doc = SimpleNamespace(flags=frappe._dict())
		row = {"mode_of_payment": "Card", "amount": 1.0, "reference_no": "X"}
		cardbatch.mark_tender(doc, row, "Bank", {"entry_mode": "integrated"})
		self.assertEqual(row.get(cardbatch.ENTRY_FIELD, "manual"), "manual")
		cash = {"mode_of_payment": "Cash", "amount": 1.0}
		cardbatch.mark_tender(doc, cash, "Cash", {})
		self.assertNotIn(cardbatch.ENTRY_FIELD, cash)
