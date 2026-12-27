# SPDX-License-Identifier: GPL-3.0-only
"""Lane F2: the fixes for REVIEW_R2_SECURITY (R2-01 to R2-12): sessions, till binding, lockout, PIN reset, one open shift.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_f2_security

Uses the named-cashier fixtures of ``test_b2_cashiers`` (people, tills, per-till profiles) and removes everything it makes."""

import types
import unittest

import frappe

from daybox_adapter.api import credential, identity
from daybox_adapter.api import enrol as E
from daybox_adapter.tests import support as S
from daybox_adapter.tests import test_b2_cashiers as B2
from daybox_adapter.tests.support import conf_override, uid
from daybox_adapter.tests.test_b2_cashiers import CA, CB, CX, PINS, SUP2, SUPV

AUD = "DayBox Audit Event"
SES = "DayBox Session"


class F2(B2.TestB2):
	"""The b2 fixtures without the b2 tests."""

	def setUp(self):
		super().setUp()
		frappe.local.request = None

	# ---- helpers ---------------------------------------------------------------------------
	def two_tills(self):
		a, pa = self.till()
		b, pb = self.till()
		return (a, pa), (b, pb)

	def token(self):
		return frappe.local.daybox_session_token

	def use(self, minted, token):
		frappe.set_user(minted["user"])
		frappe.local.daybox_session_token = token
		frappe.local.daybox_session_row = None

	def live(self, cashier, terminal=None):
		f = {"cashier": cashier, "revoked_at": ["is", "not set"]}
		if terminal:
			f["terminal_id"] = terminal
		frappe.db.rollback()
		return frappe.get_all(SES, filters=f, pluck="name")

	def reason(self, token):
		return frappe.db.get_value(SES, {"token_hash": identity._hash_token(token)}, "revoked_reason")

	def fail_pin(self, minted, pr, who, n, pin="000000"):
		from daybox_adapter.api import session_start

		frappe.set_user(minted["user"])
		for _ in range(n):
			with self.assertRaises(B2.ERRORS["AuthFailed"]):
				with conf_override(daybox_pin_iterations=2000):
					session_start(terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin=pin, cashier=who)
			frappe.db.rollback()

	def try_sign_in(self, minted, pr, who, **kw):
		try:
			self.sign_in(minted, pr, who, **kw)
			return True
		except B2.ERRORS["AuthFailed"]:
			frappe.db.rollback()
			return False

	def restore_user(self, user, roles=None, enabled=1):
		frappe.db.rollback()
		frappe.db.set_value("User", user, "enabled", enabled)
		if roles is not None:
			frappe.db.delete("Has Role", {"parent": user, "parenttype": "User", "role": ["like", "DayBox %"]})
			for r in roles:
				frappe.get_doc({"doctype": "Has Role", "parent": user, "parenttype": "User", "parentfield": "roles", "role": r}).insert(ignore_permissions=True)
		frappe.db.commit()

	# ---- R2-01 ------------------------------------------------------------------------------
	def test_r2_01_disabled_user_loses_the_live_session(self):
		from daybox_adapter.api import shift_status

		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		tok = self.token()
		self.at(minted)
		self.assertIn("meta", shift_status(pos_profile=pr["pos_profile"]))
		frappe.db.commit()
		try:
			frappe.db.set_value("User", CA, "enabled", 0)
			frappe.db.commit()
			self.use(minted, tok)
			e = self.refused("SessionInvalid", shift_status, pos_profile=pr["pos_profile"])
			self.assertEqual(e.details["reason"], "user_disabled")
			self.assertEqual(self.reason(tok), "user_disabled")
			self.use(minted, tok)  # stays refused, now as a revoked session
			self.refused("SessionInvalid", shift_status, pos_profile=pr["pos_profile"])
		finally:
			self.restore_user(CA)

	def test_r2_01_role_removed_and_roster_removed_end_the_session(self):
		from daybox_adapter.api import shift_status

		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		tok = self.token()
		frappe.db.commit()
		try:
			frappe.db.delete("Has Role", {"parent": CA, "parenttype": "User", "role": "DayBox Cashier"})
			frappe.db.commit()
			frappe.clear_cache(user=CA)
			self.use(minted, tok)
			e = self.refused("SessionInvalid", shift_status, pos_profile=pr["pos_profile"])
			self.assertEqual(e.details["reason"], "role_removed")
		finally:
			self.restore_user(CA, ["DayBox Cashier"])
			frappe.clear_cache(user=CA)
		self.sign_in(minted, pr, CA)
		tok = self.token()
		frappe.db.commit()
		row = frappe.db.get_value("POS Profile User", {"parent": pr["pos_profile"], "user": CA}, ["name", "idx"], as_dict=True)
		frappe.db.delete("POS Profile User", {"name": row.name})
		frappe.db.commit()
		try:
			self.use(minted, tok)
			e = self.refused("SessionInvalid", shift_status, pos_profile=pr["pos_profile"])
			self.assertEqual(e.details["reason"], "roster_removed")
		finally:
			frappe.get_doc({"doctype": "POS Profile User", "parent": pr["pos_profile"], "parenttype": "POS Profile",
				"parentfield": "applicable_for_users", "user": CA}).insert(ignore_permissions=True)
			frappe.clear_document_cache("POS Profile", pr["pos_profile"])
			frappe.db.commit()

	def test_r2_01_user_and_profile_hooks_revoke_sessions(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		tok = self.token()
		frappe.db.commit()
		doc = frappe.get_doc("User", CA)
		doc.enabled = 0
		identity.on_user_change(doc, "on_update")
		self.assertEqual(self.reason(tok), "user_disabled")
		hooks = frappe.get_hooks("doc_events")
		self.assertIn("daybox_adapter.api.identity.on_user_change", str(hooks.get("User")))
		self.assertIn("daybox_adapter.api.identity.on_profile_change", str(hooks.get("POS Profile")))
		self.sign_in(minted, pr, CA)
		tok = self.token()
		pdoc = frappe.get_doc("POS Profile", pr["pos_profile"])
		pdoc.applicable_for_users = [r for r in pdoc.applicable_for_users if r.user != CA]
		identity.on_profile_change(pdoc, "on_update")
		self.assertEqual(self.reason(tok), "roster_removed")

	# ---- R2-02 ------------------------------------------------------------------------------
	def _form_request(self, **form):
		frappe.local.request = types.SimpleNamespace(method="POST", mimetype="application/x-www-form-urlencoded", headers={},
			get_json=lambda silent=True: None)
		frappe.local.form_dict = frappe._dict(form)

	def test_r2_02_form_encoded_request_still_meets_the_till_binding(self):
		from daybox_adapter.api import shift_status

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		self.at(a)
		self._form_request(terminal_id=b["terminal_id"])
		try:
			e = self.refused("SessionInvalid", identity.require_session)
			self.assertEqual(e.details["reason"], "terminal_mismatch")
			self._form_request(pos_profile=pb["pos_profile"])
			frappe.local.daybox_session_row = None
			e = self.refused("SessionInvalid", identity.require_session)
			self.assertEqual(e.details["reason"], "profile_mismatch")
			self._form_request(terminal_id=a["terminal_id"], pos_profile=pa["pos_profile"])  # its own till: fine
			frappe.local.daybox_session_row = None
			self.assertEqual(identity.require_session().terminal_id, a["terminal_id"])
		finally:
			frappe.local.request = None
			frappe.local.form_dict = frappe._dict()
		self.at(a)
		self.assertIn("meta", shift_status(pos_profile=pa["pos_profile"]))

	def test_r2_02_shift_open_cannot_name_another_till(self):
		from daybox_adapter.api import shift_open

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		self.at(a)
		e = self.refused("SessionInvalid", shift_open, terminal_id=b["terminal_id"], pos_profile=pb["pos_profile"], request_id=uid(),
			balance_details=[])
		self.assertEqual(e.details["reason"], "terminal_mismatch")
		self.assertFalse(frappe.db.exists("POS Opening Entry", {"pos_profile": pb["pos_profile"], "status": "Open"}))

	# ---- R2-03 ------------------------------------------------------------------------------
	def test_r2_03_one_live_session_per_person_and_shift_stays_on_its_till(self):
		from daybox_adapter.api import shift_close_prepare

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		tok_a = self.token()
		oe = self.open_shift(a, pa)["opening_entry"]
		frappe.db.commit()
		self.sign_in(b, pb, CA)  # the same person at till 2 ends their session at till 1
		self.assertEqual(self.reason(tok_a), "signed_in_elsewhere")
		self.at(b)
		e = self.refused("PermissionDenied", shift_close_prepare, opening_entry=oe)  # and cannot fence till 1's shift from till 2
		self.assertEqual(e.details["reason"], "terminal_mismatch")
		self.assertEqual(frappe.db.get_value("POS Opening Entry", oe, "daybox_state"), "Open")

	def test_r2_03_supervisor_acts_on_other_till_only_within_own_profiles_with_audit(self):
		from daybox_adapter.api import cash_reconciliation, shift_close_abort, shift_status, xreport

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		oe = self.open_shift(a, pa)["opening_entry"]
		frappe.db.commit()
		frappe.get_doc({"doctype": "POS Profile User", "parent": pb["pos_profile"], "parenttype": "POS Profile",
			"parentfield": "applicable_for_users", "user": SUP2}).insert(ignore_permissions=True)
		frappe.clear_document_cache("POS Profile", pb["pos_profile"])
		frappe.db.commit()
		# SUP2 is on till 2's roster only
		self.sign_in(b, pb, SUP2)
		for fn in (shift_status, shift_close_abort, cash_reconciliation, xreport):
			self.at(b)
			e = self.refused("PermissionDenied", fn, opening_entry=oe)
			self.assertEqual(e.details["reason"], "profile_scope", fn.__name__)
		# SUPV is on till 1's roster: allowed, and audited
		self.sign_in(b, pb, SUPV)
		self.at(b)
		self.assertIn("shift", shift_status(opening_entry=oe))
		rows = frappe.get_all(AUD, filters={"event": "shift.cross_till", "opening_entry": oe, "user": SUPV}, fields=["terminal_id", "details"])
		self.assertTrue(rows and rows[0].terminal_id == b["terminal_id"])

	def test_r2_03_day_summary_and_closing_list_stay_in_the_supervisors_profiles(self):
		from daybox_adapter.api import closing_list
		from daybox_adapter.api.day_summary import day_summary

		(a, pa), (b, pb) = self.two_tills()
		frappe.get_doc({"doctype": "POS Profile User", "parent": pb["pos_profile"], "parenttype": "POS Profile",
			"parentfield": "applicable_for_users", "user": SUP2}).insert(ignore_permissions=True)
		frappe.clear_document_cache("POS Profile", pb["pos_profile"])
		frappe.db.commit()
		self.sign_in(b, pb, SUP2)
		self.at(b)
		e = self.refused("SessionInvalid", day_summary, pos_profile=pa["pos_profile"])  # another till's profile: the session binding
		self.assertEqual(e.details["reason"], "profile_mismatch")
		self.at(b)
		shifts = day_summary()["shifts"]
		self.assertFalse([s for s in shifts if s["pos_profile"] == pa["pos_profile"]])
		self.at(b)
		e = self.refused("SessionInvalid", closing_list, terminal_id=a["terminal_id"])
		self.assertEqual(e.details["reason"], "terminal_mismatch")
		self.at(b)
		self.assertEqual([c for c in closing_list(terminal_id=b["terminal_id"])["closings"] if c["cashier"] == CA], [])

	# ---- R2-04 ------------------------------------------------------------------------------
	def test_r2_04_lockout_at_one_till_does_not_lock_the_person_out_of_the_other(self):
		(a, pa), (b, pb) = self.two_tills()
		self.fail_pin(a, pa, CA, 5)
		self.assertFalse(self.try_sign_in(a, pa, CA))  # locked at till 1 (the right PIN is refused)
		self.assertTrue(self.try_sign_in(b, pb, CA))  # but not at till 2
		self.assertTrue(frappe.get_all(AUD, filters={"event": "auth.locked", "user": CA, "terminal_id": a["terminal_id"]}))

	def test_r2_04_the_person_locks_everywhere_only_beyond_the_global_bar(self):
		(a, pa), (b, pb) = self.two_tills()
		with conf_override(daybox_pin_max_failures=2, daybox_pin_max_failures_global=3):
			self.fail_pin(a, pa, CA, 2)  # locks till 1 only
			self.assertFalse(self.try_sign_in(a, pa, CA))
			self.assertTrue(self.try_sign_in(b, pb, CA))  # the person's tally restarted by the sign-in
			self.fail_pin(a, pa, CB, 2)
			self.fail_pin(b, pb, CB, 1)  # 3 across tills: past the global bar, the right PIN is refused at till 2 as well
			self.assertFalse(self.try_sign_in(b, pb, CB))

	def test_r2_04_terminal_tally_resets_on_good_sign_in_and_admin_unlock_is_exempt(self):
		from daybox_adapter.api import session_start

		a, pa = self.till()
		with conf_override(daybox_terminal_max_failures=4, daybox_pin_max_failures=50):
			self.fail_pin(a, pa, "nobody1@dbxr.test", 3)
			self.assertEqual(identity._failures(terminal_id=a["terminal_id"]), 3)
			self.assertTrue(self.try_sign_in(a, pa, CA))
			frappe.db.rollback()
			self.assertEqual(identity._failures(terminal_id=a["terminal_id"]), 0)  # one honest sign-in restarts the count
			self.fail_pin(a, pa, "nobody2@dbxr.test", 4)  # the till is locked now
			self.assertFalse(self.try_sign_in(a, pa, CB))
			# the supervisor unlock is exempt from the till's own lock and lifts it
			frappe.set_user(a["user"])
			with conf_override(daybox_pin_iterations=2000):
				out = E.admin_unlock(terminal_id=a["terminal_id"], supervisor_user=SUPV, supervisor_pin=PINS[SUPV])
			self.assertTrue(out["ok"])
			frappe.db.rollback()
			self.assertEqual(identity._failures(terminal_id=a["terminal_id"]), 0)
			self.assertTrue(self.try_sign_in(a, pa, CB))
		self.assertTrue(session_start)

	def test_r2_04_locked_audit_rows_are_capped(self):
		a, pa = self.till()
		with conf_override(daybox_terminal_max_failures=2, daybox_pin_max_failures=50):
			self.fail_pin(a, pa, "nobody3@dbxr.test", 2)
			for i in range(6):
				self.try_sign_in(a, pa, f"nobody-x{i}@dbxr.test")
		n = frappe.db.sql("select count(*) from `tabDayBox Audit Event` where event='auth.locked' and terminal_id=%s", (a["terminal_id"],))[0][0]
		self.assertLessEqual(n, 3)  # not one row per typed name (the two crossing ones, then one per name per minute at most)

	# ---- R2-05 ------------------------------------------------------------------------------
	def test_r2_05_attempts_are_counted_atomically_before_the_hash(self):
		from unittest import mock

		a, pa = self.till()
		identity.clear_attempts(CA, a["terminal_id"])
		with conf_override(daybox_pin_iterations=2000):
			with mock.patch.object(identity, "_failures", return_value=0):  # every in-flight request read the same stale tally
				outcomes = []
				for _ in range(8):
					try:
						identity.verify_pin(CA, "000000", a["terminal_id"], pa["pos_profile"])
					except B2.ERRORS["AuthFailed"] as e:
						outcomes.append(e.details.get("attempts_remaining"))
					frappe.db.rollback()
		n = frappe.db.sql("select count(*) from `tabDayBox Audit Event` where event='auth.pin_failed' and user=%s and terminal_id=%s",
			(CA, a["terminal_id"]))[0][0]
		self.assertEqual(n, 5)  # the 6th to 8th were refused before they could be a guess
		identity.clear_attempts(CA, a["terminal_id"])

	# ---- R2-06 ------------------------------------------------------------------------------
	def test_r2_06_named_supervisor_resets_a_pin_it_must_be_replaced_and_sessions_end(self):
		from daybox_adapter.api import pin_set, session_start

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(b, pb, CA)
		tok_ca = self.token()
		self.sign_in(a, pa, SUPV)
		frappe.set_user(a["user"])
		with conf_override(daybox_pin_iterations=2000):
			out = pin_set(user=CA, pin="835120")
		self.assertEqual((out["pin_set"], out["must_change"]), (True, True))
		self.assertEqual(self.reason(tok_ca), "pin_changed")  # the target's live session ended
		self.assertTrue(identity.must_change(CA))
		frappe.set_user(a["user"])
		frappe.local.daybox_session_token = None
		with conf_override(daybox_pin_iterations=2000):
			e = self.refused("ValidationFailed", session_start, terminal_id=a["terminal_id"], pos_profile=pa["pos_profile"], pin="835120",
				cashier=CA)
			self.assertEqual(e.details["reason"], "pin_change_required")
			PINS_CA = "906417"
			r = session_start(terminal_id=a["terminal_id"], pos_profile=pa["pos_profile"], pin="835120", cashier=CA, new_pin=PINS_CA)
			self.assertEqual(r["user"], CA)
		self.assertFalse(identity.must_change(CA))
		with conf_override(daybox_pin_iterations=2000):
			identity.set_pin(CA, PINS[CA], by="Administrator")
		frappe.db.commit()

	def test_r2_06_supervisor_reset_is_scoped_to_shared_profiles(self):
		from daybox_adapter.api import pin_set

		a, pa = self.till()
		self.sign_in(a, pa, SUPV)
		frappe.set_user(a["user"])
		e = self.refused("PermissionDenied", pin_set, user=CX, pin="835120")  # CX works on no profile of SUPV
		self.assertEqual(e.details["reason"], "profile_scope")
		self.assertTrue(frappe.get_all(AUD, filters={"event": "pin.set_refused", "user": CX, "approver": SUPV}))
		self.at(a)
		e = self.refused("PermissionDenied", pin_set, user=SUP2, pin="835120")  # a supervisor PIN is a System Manager's
		self.assertIn("System Manager", str(e))

	def test_r2_06_a_trivial_legacy_pin_must_be_replaced_at_sign_in(self):
		from daybox_adapter.api import session_start

		a, pa = self.till()
		salt = "ab" * 16
		frappe.db.set_value("DayBox Cashier PIN", CB, {"pin_salt": salt, "iterations": 2000, "pin_hash": identity._digest("654321", salt, 2000),
			"set_by": CB})
		frappe.db.commit()
		frappe.set_user(a["user"])
		try:
			with conf_override(daybox_pin_iterations=2000):
				e = self.refused("ValidationFailed", session_start, terminal_id=a["terminal_id"], pos_profile=pa["pos_profile"], pin="654321",
					cashier=CB)
				self.assertEqual(e.details["reason"], "pin_change_required")
		finally:
			with conf_override(daybox_pin_iterations=2000):
				identity.set_pin(CB, PINS[CB], by="Administrator")
			frappe.db.commit()

	# ---- R2-07 ------------------------------------------------------------------------------
	def test_r2_07_user_lock_serialises_two_openings_and_is_released(self):
		import pymysql

		from daybox_adapter.api import shift_open

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		name = f"dbx:{frappe.local.site}:shiftuser:{CA}"
		other = pymysql.connect(host=frappe.conf.get("db_host") or "127.0.0.1", port=int(frappe.conf.get("db_port") or 3306),
			user=frappe.conf.db_name, password=frappe.conf.db_password, database=frappe.conf.db_name)
		try:
			cur = other.cursor()
			cur.execute("select get_lock(%s, 0)", (name,))
			self.assertEqual(cur.fetchone()[0], 1)  # a second tills' opening of the same person is in flight
			self.at(a)
			with conf_override(daybox_shift_user_lock_wait_s=1):
				e = self.refused("DuplicateInFlight", shift_open, terminal_id=a["terminal_id"], pos_profile=pa["pos_profile"], request_id=uid(),
					balance_details=[])
			self.assertEqual(e.details["reason"], "user_lock")
		finally:
			other.close()
		self.assertEqual(self.open_shift(a, pa)["cashier"], CA)  # free again once the other opening ended
		self.assertIsNone(frappe.db.sql("select is_used_lock(%s)", (name,))[0][0])  # and this call released its own

	def test_r2_07_database_guard_refuses_a_second_open_shift_of_one_person(self):
		from daybox_adapter.patches import add_open_shift_user_guard as G

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		oe_a = self.open_shift(a, pa)["opening_entry"]
		self.sign_in(b, pb, CB)
		oe_b = self.open_shift(b, pb)["opening_entry"]
		frappe.db.commit()
		self.assertIn(G.apply(), ("present", "added", "skipped_duplicates"))
		if not frappe.db.sql("show index from `tabPOS Opening Entry` where Key_name='daybox_open_user'"):
			self.skipTest("the site holds duplicate open shifts, the guard was skipped by the patch")
		self.assertTrue(oe_a and oe_b)
		with self.assertRaises(Exception) as cm:
			frappe.db.sql("update `tabPOS Opening Entry` set `user`=%s where name=%s", (CA, oe_b))
		self.assertIn("daybox_open_user", str(cm.exception))
		frappe.db.rollback()

	# ---- R2-08 / R2-09 / R2-10 / R2-11 / R2-12 ---------------------------------------------------
	def test_r2_08_one_live_session_per_till_and_the_till_lock_is_released(self):
		a, pa = self.till()
		self.sign_in(a, pa, CA)
		self.sign_in(a, pa, CB)
		frappe.db.rollback()
		live = frappe.get_all(SES, filters={"user": a["user"], "revoked_at": ["is", "not set"]}, pluck="cashier")
		self.assertEqual(live, [CB])
		self.assertIsNone(frappe.db.sql("select is_used_lock(%s)", (f"dbx:{frappe.local.site}:till:{a['user']}",))[0][0])

	def test_r2_09_replay_of_another_tills_shift_open_is_refused(self):
		from daybox_adapter.api import shift_open

		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		rid = uid()
		self.at(a)
		shift_open(terminal_id=a["terminal_id"], pos_profile=pa["pos_profile"], request_id=rid,
			balance_details=[{"mode_of_payment": "Cash", "amount_minor": 5000}], checklist=S.checklist_done("open"))
		frappe.db.commit()
		self.sign_in(b, pb, SUPV)
		self.at(b)
		self.refused("IdempotencyKeyReused", shift_open, terminal_id=b["terminal_id"], pos_profile=pb["pos_profile"], request_id=rid,
			balance_details=[{"mode_of_payment": "Cash", "amount_minor": 5000}], checklist=S.checklist_done("open"))

	def test_r2_10_typed_name_is_canonicalised(self):
		a, pa = self.till()
		r = self.sign_in(a, pa, CA.upper(), pin=PINS[CA])
		self.assertEqual(r["user"], CA)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(SES, {"session_id": r["session"]["session_id"]}, "cashier"), CA)

	def test_r2_11_named_locks_are_site_scoped(self):
		from daybox_adapter.api import common

		self.assertEqual(common.lock_name("abc"), f"dbx:{frappe.local.site}:abc")

	def test_r2_12_credential_kinds_need_a_lockout_key_and_revocation(self):
		class Weak(credential.Credential):
			kind = "weakcard"
			claim_is_user = False

		with self.assertRaises(ValueError):
			credential.register(Weak())

		class Card(Weak):
			kind = "testcard"
			lockout_key = "card+terminal"

			def revoke(self, user):
				return []

		try:
			credential.register(Card())
			self.assertIn("testcard", credential.kinds())
		finally:
			credential.KINDS.pop("testcard", None)
		self.assertEqual(credential.kinds(), ["pin"])
		self.assertIsInstance(credential.KINDS["pin"].revoke(CA), list)


for _n in dir(B2.TestB2):  # the b2 tests are run by their own module
	if _n.startswith("test") and _n not in F2.__dict__:
		setattr(F2, _n, None)

if __name__ == "__main__":
	unittest.main()
