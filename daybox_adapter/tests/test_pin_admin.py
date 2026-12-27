# SPDX-License-Identifier: GPL-3.0-only
"""Desk PIN management (api/pinadmin.py and the "DayBox PIN Status" report): who may set a PIN, for whom, the PIN rules, the
audit event, the rate limit, and that the PIN is nowhere afterwards.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_pin_admin

Makes its own users (``daybox.pa.*@dbxr.test``) and one revoked terminal row, and removes them in ``tearDownClass``."""

import json
import unittest

import frappe

from daybox_adapter.api import identity, security
from daybox_adapter.api import pinadmin as P
from daybox_adapter.daybox_adapter.report.daybox_pin_status import daybox_pin_status as R
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import conf_override

ADMIN, CASHIER, SUP, PLAIN, BOTH, OFF, TILL = (f"daybox.pa.{n}@dbxr.test" for n in ("admin", "cashier", "sup", "plain", "boss", "off", "till"))
USERS = {ADMIN: ["System Manager"], CASHIER: ["DayBox Cashier"], SUP: ["DayBox Supervisor"], PLAIN: [],
	BOTH: ["System Manager", "DayBox Cashier"], OFF: ["DayBox Cashier"], TILL: ["DayBox Cashier"]}
PIN, PIN2 = "739204", "582913"
TERMINAL = "PA-TILL-1"


class TestPinAdmin(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		cls._clean()
		for u, roles in USERS.items():
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0,
				"enabled": 0 if u == OFF else 1, "user_type": "System User", "roles": [{"role": r} for r in roles]})
			d.flags.ignore_permissions = True
			d.insert(ignore_permissions=True)
		t = frappe.get_doc({"doctype": "DayBox Terminal", "terminal_id": TERMINAL, "pos_profile": "Main Counter", "till_user": TILL,
			"status": "Revoked"})
		t.flags.ignore_permissions = True
		t.flags.ignore_links = True
		t.flags.ignore_mandatory = True
		t.insert(ignore_permissions=True)
		frappe.db.commit()

	@classmethod
	def _clean(cls):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		users = list(USERS)
		frappe.db.delete("DayBox Terminal", {"terminal_id": TERMINAL})
		frappe.db.delete("DayBox Cashier PIN", {"user": ["in", users]})
		frappe.db.delete("DayBox Session", {"user": ["in", users]})
		frappe.db.sql("delete from `tabDayBox Audit Event` where user in %s or approver in %s", (users, users))
		for u in users:
			if frappe.db.exists("User", u):
				frappe.delete_doc("User", u, force=True, ignore_permissions=True)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		cls._clean()

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.delete("DayBox Cashier PIN", {"user": ["in", list(USERS)]})  # some calls commit (audited refusals, sessions)
		frappe.db.commit()
		frappe.set_user(ADMIN)
		security.counter_delete_matching("dbx:rl:set_user_pin:*")
		self.conf = conf_override(daybox_pin_iterations=2000, daybox_rate_limits={})
		self.conf.__enter__()

	def tearDown(self):
		self.conf.__exit__(None, None, None)
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def events(self, event, user):
		return frappe.get_all("DayBox Audit Event", filters={"event": event, "user": user}, fields=["approver", "details"])

	def test_a_system_manager_sets_and_resets_a_pin(self):
		self.assertFalse(P.pin_status(CASHIER)["has_pin"])
		out = P.set_user_pin(CASHIER, PIN)
		self.assertEqual(out, {"user": CASHIER, "pin_set": True, "must_change": True})
		self.assertTrue(identity._check_pin(CASHIER, PIN))
		self.assertTrue(identity.must_change(CASHIER), "the administrator knows it, so the person replaces it at sign-in")
		self.assertTrue(P.pin_status(CASHIER)["has_pin"])
		P.set_user_pin(CASHIER, PIN2)
		self.assertTrue(identity._check_pin(CASHIER, PIN2))
		self.assertFalse(identity._check_pin(CASHIER, PIN))
		P.set_user_pin(SUP.upper(), PIN)  # the id is taken as ERPNext spells it
		self.assertTrue(identity._check_pin(SUP, PIN))
		ev = frappe.get_all("DayBox Audit Event", filters={"event": "pin.set", "user": CASHIER, "approver": ADMIN},
			fields=["approver", "details"], order_by="creation desc", limit=2)
		self.assertEqual(len(ev), 2)
		self.assertEqual(ev[0].approver, ADMIN)
		self.assertEqual(json.loads(ev[0].details), {"forced_change": True, "via": "desk"})

	def test_the_pin_is_not_returned_or_audited(self):
		said = json.dumps([P.set_user_pin(CASHIER, PIN), P.pin_status(CASHIER), R.execute({})[1]], default=str)
		audit = json.dumps(frappe.get_all("DayBox Audit Event", filters={"user": CASHIER}, fields=["*"]), default=str)
		for text in (said, audit):
			self.assertNotIn(PIN, text)

	def test_a_reset_ends_live_sessions(self):
		P.set_user_pin(CASHIER, PIN)
		identity.issue_session(CASHIER, "PA-T", "Main Counter")
		live = {"user": CASHIER, "revoked_at": ["is", "not set"], "terminal_id": "PA-T"}
		self.assertTrue(frappe.db.exists("DayBox Session", live))
		P.set_user_pin(CASHIER, PIN2)
		self.assertFalse(frappe.db.exists("DayBox Session", live))

	def test_only_a_system_manager_may_and_the_refusal_is_audited(self):
		for caller in (SUP, CASHIER, "Guest"):
			frappe.set_user(caller)
			for call in (lambda: P.set_user_pin(CASHIER, PIN), lambda: P.pin_status(CASHIER)):
				with self.assertRaises(frappe.PermissionError) as e:
					call()
				self.assertTrue(e.exception.skip_error_log)
		self.assertFalse(frappe.db.exists("DayBox Cashier PIN", CASHIER))
		refused = self.events("pin.set_refused", CASHIER)
		self.assertEqual(sorted({r.approver for r in refused}), sorted([SUP, CASHIER, "Guest"]))

	def refused(self, user, pin=PIN):
		with self.assertRaises(P.PinRefused) as e:
			P.set_user_pin(user, pin)
		self.assertTrue(e.exception.skip_error_log, "no Error Log row for a request that carries a PIN")
		self.assertNotIn(str(pin), str(e.exception))
		return str(e.exception)

	def test_the_pin_rules_of_set_pin(self):
		for bad in ("123456", "654321", "111111", "121212", "739204739204", "12ab56", "73920", "739204158"):
			frappe.clear_messages()
			security.counter_delete_matching("dbx:rl:set_user_pin:*")
			self.refused(CASHIER, bad)
		self.assertFalse(frappe.db.exists("DayBox Cashier PIN", CASHIER))
		self.assertIn("6 to 8 digits", self.refused(CASHIER, "73920"))
		with conf_override(daybox_pin_min_length=8):
			self.assertIn("8 to 8 digits", self.refused(CASHIER, PIN))
			self.assertEqual(P.pin_status(CASHIER)["min_length"], 8)

	def test_who_cannot_be_given_a_pin(self):
		for user, why in ((PLAIN, "role"), (BOTH, "System Manager"), (OFF, "disabled"), (TILL, "till"), ("Administrator", "System Manager")):
			self.assertIn(why, P.pin_status(user)["reason"], user)
			self.assertIn(why, self.refused(user), user)
			self.assertFalse(frappe.db.exists("DayBox Cashier PIN", user))
		self.assertIn("Unknown user", self.refused("daybox.pa.nobody@dbxr.test"))

	def test_rate_limit(self):
		with conf_override(daybox_rate_limits={"set_user_pin": [2, 3600]}):
			P.set_user_pin(CASHIER, PIN)
			P.set_user_pin(CASHIER, PIN2)
			self.assertIn("Too many", self.refused(CASHIER))
		self.assertTrue(identity._check_pin(CASHIER, PIN2), "the refused call changed nothing")

	def test_post_only_and_no_guests(self):
		for fn in (P.set_user_pin, P.pin_status):
			self.assertIn(fn, frappe.whitelisted)
			self.assertNotIn(fn, frappe.guest_methods)
			self.assertEqual(list(frappe.allowed_http_methods_for_whitelisted_func[fn]), ["POST"])

	def test_report_lists_who_has_a_pin(self):
		P.set_user_pin(CASHIER, PIN)
		frappe.set_user("Administrator")
		rows = {r["user"]: r for r in R.execute({})[1] if r["user"] in USERS}
		self.assertEqual(sorted(rows), sorted([CASHIER, SUP]), "no plain user, System Manager, disabled user or till user")
		self.assertEqual((rows[CASHIER]["pin"], rows[CASHIER]["change_at_sign_in"], rows[CASHIER]["set_by"]), ("Set", "Yes", ADMIN))
		self.assertEqual((rows[SUP]["pin"], rows[SUP]["set_on"]), ("Not set", None))
		self.assertEqual(set(rows[CASHIER]), {c["fieldname"] for c in R.get_columns()})
		self.assertIn(OFF, [r["user"] for r in R.execute({"include_disabled": 1})[1]])

	def test_user_form_script_is_hooked_and_never_rates_the_pin(self):
		from daybox_adapter import hooks

		path = frappe.get_app_path("daybox_adapter", *hooks.doctype_js["User"].split("/"))
		with open(path, encoding="utf-8") as fh:
			js = fh.read()
		self.assertIn("disable_password_checks()", js, "Frappe's password field would post the PIN to test_password_strength")
		for method in ("daybox_adapter.api.pinadmin.pin_status", "daybox_adapter.api.pinadmin.set_user_pin"):
			self.assertIn(method, js)


if __name__ == "__main__":
	unittest.main()
