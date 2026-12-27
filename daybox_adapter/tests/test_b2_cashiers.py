# SPDX-License-Identifier: GPL-3.0-only
"""Lane B2: named cashiers on enrolled tills, one POS Profile and series per till, shift handover, day summary.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_b2_cashiers

The suite makes its own people (a manager, two cashiers, a supervisor), two tills (``TB<hex>``) with their own profiles and
removes all of it in ``tearDownClass``."""

import unittest

import frappe

from daybox_adapter.api import enrol as E
from daybox_adapter.api import identity
from daybox_adapter.api.day_summary import day_summary
from daybox_adapter.api.errors import ERRORS
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import PROFILE, conf_override, uid

PWD = "Zq7!mK2-b2-test"
MGR, CA, CB, CX, SUPV, SUP2 = (f"daybox.b2.{n}@dbxr.test" for n in ("mgr", "cashiera", "cashierb", "cashierx", "sup", "sup2"))
USERS = {MGR: ["System Manager", "DayBox Enroller"], CA: ["DayBox Cashier"], CB: ["DayBox Cashier"], CX: ["DayBox Cashier"],
	SUPV: ["DayBox Supervisor"], SUP2: ["DayBox Supervisor"]}  # SUP2 is on no roster (lane F2: a supervisor of another store)
PINS = {CA: "482913", CB: "739105", CX: "615204", SUPV: "281647", SUP2: "593127"}
IP = "10.78.0.1"


class TestB2(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		cls.tids, cls.profiles, cls.rids = [], [], set()
		cls._clean_users()
		for u, roles in USERS.items():
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "new_password": PWD, "roles": [{"role": r} for r in roles]})
			d.flags.ignore_permissions = True
			d.flags.ignore_password_policy = True
			d.insert(ignore_permissions=True)
		# the base profile's roster: the two cashiers and the supervisor (CX is a cashier who is not on it)
		for u in (CA, CB, SUPV):
			frappe.get_doc({"doctype": "POS Profile User", "parent": PROFILE, "parenttype": "POS Profile",
				"parentfield": "applicable_for_users", "user": u}).insert(ignore_permissions=True)
		frappe.clear_document_cache("POS Profile", PROFILE)
		with conf_override(daybox_pin_iterations=2000):
			for u, pin in PINS.items():
				identity.set_pin(u, pin, by="Administrator")
		frappe.db.commit()

	@classmethod
	def _clean_users(cls):
		frappe.db.rollback()
		users = [*USERS, *frappe.get_all("User", filters={"name": ["like", "till-tb%"]}, pluck="name")]
		frappe.db.sql("delete from `tabPOS Profile User` where user in %s", (users,))
		frappe.db.delete("DayBox Cashier PIN", {"user": ["in", users]})
		frappe.db.delete("DayBox Session", {"user": ["in", users]})
		frappe.db.delete("Version", {"ref_doctype": "User", "docname": ["in", users]})
		for u in users:
			if frappe.db.exists("User", u):
				frappe.delete_doc("User", u, force=True, ignore_permissions=True)
			frappe.db.sql("delete from `__Auth` where doctype='User' and name=%s", (u,))
		frappe.clear_document_cache("POS Profile", PROFILE)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.local.login_manager = None
		tids = [*cls.tids, *frappe.get_all("DayBox Terminal", filters={"terminal_id": ["like", "TB%"]}, pluck="terminal_id")]
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where daybox_terminal_id in %s and status='Open'", (tids or [""],))
		frappe.db.delete("DayBox Terminal", {"terminal_id": ["in", tids]})
		frappe.db.sql("delete from `tabDayBox Enrolment` where manager=%s or terminal_id in %s", (MGR, tids or [""]))
		frappe.db.sql("delete from `tabDayBox Audit Event` where user in %s or terminal_id in %s", ([*USERS], tids or [""]))
		for p in frappe.get_all("POS Profile", filters={"name": ["like", f"{PROFILE} - TB%"]}, pluck="name"):
			frappe.delete_doc("POS Profile", p, force=True, ignore_permissions=True)
		frappe.db.commit()
		cls._clean_users()
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Guest")
		frappe.local.request_ip = IP
		frappe.local.request = None
		frappe.local.daybox_session_token = None
		frappe.local.daybox_session_row = None
		frappe.db.rollback()

	def tearDown(self):
		frappe.db.rollback()
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where daybox_terminal_id in %s and status='Open'",
			(self.tids or [""],))  # a person holds one open shift: the next test starts clean
		frappe.db.delete("DayBox Enrolment", {"kind": "mint", "manager": MGR})
		frappe.db.commit()

	# ---- helpers ---------------------------------------------------------------------------------
	def till(self):
		"""A fresh till on a profile of its own: (minted, profile name)."""
		tid = "TB" + uid()[:6]
		self.tids.append(tid)
		frappe.set_user("Guest")
		tok = E.start(usr=MGR, pwd=PWD)["enrol_token"]
		pr = E.create_till_profile(enrol_token=tok, base_profile=PROFILE, terminal_id=tid)
		rid = uid()
		minted = E.mint_till_key(enrol_token=tok, terminal_id=tid, pos_profile=pr["pos_profile"], request_id=rid)
		self.rids.add(rid)
		frappe.db.commit()
		return minted, pr

	def sign_in(self, minted, pr, cashier, pin=None, **kw):
		frappe.set_user(minted["user"])
		frappe.local.daybox_session_token = None
		frappe.local.daybox_session_row = None
		with conf_override(daybox_pin_iterations=2000):
			r = __import__("daybox_adapter.api", fromlist=["session_start"]).session_start(
				terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin=pin or PINS.get(cashier), cashier=cashier, **kw)
		frappe.local.daybox_session_token = r["session"]["token"]
		frappe.local.daybox_session_row = None
		return r

	def at(self, minted):
		"""The request of a till again: its key is the caller and the session token (kept by ``sign_in``) names the person."""
		frappe.set_user(minted["user"])
		frappe.local.daybox_session_row = None

	def refused(self, code, fn, **kw):
		with self.assertRaises(ERRORS[code]) as cm:
			fn(**kw)
		frappe.db.rollback()
		return cm.exception

	def open_shift(self, minted, pr):
		from daybox_adapter.api import shift_open

		self.at(minted)
		return shift_open(terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], request_id=uid(),
			checklist=S.checklist_done("open"), balance_details=[{"mode_of_payment": "Cash", "amount_minor": 5000}])["shift"]

	def sell(self, minted, pr, oe, qty=1):
		from daybox_adapter.api import submit_sale

		self.at(minted)
		kw = S.sale(uid(), oe, [S.line("DBX-0011", qty)], [{"mode_of_payment": "Cash", "amount_minor": 10000 * qty}], 10000 * qty,
			terminal=minted["terminal_id"], profile=pr["pos_profile"])
		return submit_sale(**kw)

	def close(self, minted, oe):
		from daybox_adapter.api import shift_close, shift_close_prepare

		self.at(minted)
		shift_close_prepare(opening_entry=oe)
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"])} for e in S.expected_rows(oe)]
		self.at(minted)
		return shift_close(opening_entry=oe, request_id=uid(), counts=counts, variance_reason="test", checklist=S.checklist_done("close"))

	# ---- per-till profile and series -----------------------------------------------------------
	def test_till_profile_has_its_own_series_and_the_cashier_roster_but_no_other_till(self):
		minted, pr = self.till()
		name = pr["pos_profile"]
		self.assertTrue(pr["created"])
		self.assertEqual(name, f"{PROFILE} - {minted['terminal_id']}")
		self.assertEqual(frappe.db.get_value("POS Profile", name, "daybox_naming_series"), pr["naming_series"])
		self.assertNotEqual(pr["naming_series"], frappe.db.get_value("POS Profile", PROFILE, "daybox_naming_series"))
		self.assertIn(pr["naming_series"], frappe.get_meta("Sales Invoice").get_field("naming_series").options.split("\n"))
		users = set(frappe.get_all("POS Profile User", filters={"parent": name}, pluck="user"))
		self.assertTrue({CA, CB, SUPV, minted["user"]} <= users)  # the till was added by mint, the cashiers came from the base
		self.assertFalse(users & set(frappe.get_all("DayBox Terminal", filters={"till_user": ["!=", minted["user"]]}, pluck="till_user")))
		frappe.set_user("Guest")
		tok = E.start(usr=MGR, pwd=PWD)["enrol_token"]
		again = E.create_till_profile(enrol_token=tok, base_profile=PROFILE, terminal_id=minted["terminal_id"])
		self.assertEqual((again["pos_profile"], again["created"]), (name, False))  # idempotent
		second, pr2 = self.till()
		self.assertNotEqual(pr2["naming_series"], pr["naming_series"])

	# ---- named cashier sign-in -----------------------------------------------------------------
	def test_a_named_cashier_signs_in_on_a_till_with_their_own_pin(self):
		minted, pr = self.till()
		r = self.sign_in(minted, pr, CA)
		self.assertEqual((r["user"], r["till_user"]), (CA, minted["user"]))
		self.assertIn("DayBox Cashier", r["roles"])
		self.assertEqual(frappe.db.get_value("DayBox Session", {"session_id": r["session"]["session_id"]}, "cashier"), CA)
		self.assertTrue(frappe.get_all("DayBox Audit Event", filters={"event": "auth.session_start", "user": CA, "terminal_id": minted["terminal_id"]}))

	def test_named_sign_in_refusals_share_one_body(self):
		from daybox_adapter.api import session_start

		minted, pr = self.till()
		frappe.set_user(minted["user"])
		bodies = set()
		for who, pin in ((CA, "000000"), (CA, None), ("nobody@dbxr.test", PINS[CA]), (minted["user"] + "x", PINS[CA]), ("Administrator", PINS[CA])):
			e = self.refused("AuthFailed", session_start, terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin=pin, cashier=who)
			bodies.add((str(e), str({k: v for k, v in e.details.items() if k != "attempts_remaining"})))
		self.assertEqual(len(bodies), 1)

	def test_a_cashier_off_the_till_roster_is_refused(self):
		from daybox_adapter.api import session_start

		minted, pr = self.till()
		frappe.set_user(minted["user"])
		e = self.refused("ProfileAccessDenied", session_start, terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"],
			pin=PINS[CX], cashier=CX)
		self.assertEqual(e.details.get("reason"), "roster")

	def test_a_till_cannot_sign_in_without_naming_a_person(self):
		from daybox_adapter.api import session_start

		minted, pr = self.till()
		frappe.set_user(minted["user"])
		for who in (None, "", minted["user"]):
			e = self.refused("ValidationFailed", session_start, terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"],
				pin="123456", cashier=who)
			self.assertEqual(e.details.get("reason"), "cashier")

	def test_only_a_till_may_name_a_cashier(self):
		from daybox_adapter.api import session_start

		minted, pr = self.till()
		from daybox_adapter.api.session import _named_cashier

		frappe.set_user(CB)  # a personal login on an enrolled terminal id
		self.refused("TerminalMismatch", session_start, terminal_id=minted["terminal_id"], pos_profile=PROFILE, pin=PINS[CB], cashier=CB)
		frappe.set_user(CA)  # a personal login (no till row) naming someone else
		self.refused("ValidationFailed", _named_cashier, cashier=CB, user=CA, till=None, pos_profile=PROFILE)

	# ---- shifts, bills, handover ---------------------------------------------------------------
	def test_each_bill_and_shift_carries_the_person_and_handover_is_clean(self):
		from daybox_adapter.api import shift_close_abort, shift_close_prepare, shift_open, xreport  # noqa: F401

		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		a = self.open_shift(minted, pr)
		self.assertEqual(a["cashier"], CA)
		self.assertEqual(frappe.db.get_value("POS Opening Entry", a["opening_entry"], "user"), CA)
		oe_a = a["opening_entry"]
		self.assertEqual(frappe.db.get_value("POS Opening Entry", oe_a, "daybox_cashier"), CA)
		inv_a = self.sell(minted, pr, oe_a)["invoice"]
		self.assertEqual(frappe.db.get_value("Sales Invoice", inv_a, ["daybox_cashier", "owner", "naming_series"], as_dict=True),
			{"daybox_cashier": CA, "owner": CA, "naming_series": pr["naming_series"]})  # the ERPNext user is the identity
		self.assertEqual(frappe.db.get_value("Sales Invoice", inv_a, "daybox_terminal_id"), minted["terminal_id"])
		self.assertTrue(inv_a.startswith(pr["naming_series"].split(".")[0]))
		frappe.db.commit()

		# the evening person signs in while the morning shift is still open: nothing of A's is theirs. R2-08: not over A's live session
		tok_a = frappe.local.daybox_session_token
		e = self.refused("PermissionDenied", self.sign_in, minted=minted, pr=pr, cashier=CB)
		self.assertEqual((e.details.get("reason"), e.details.get("opening_entry")), ("till_in_use", oe_a))
		frappe.local.daybox_session_token = tok_a  # the refused sign-in changed nothing: A's session is still the live one
		self.at(minted)
		from daybox_adapter.api import session_lock

		session_lock()  # A locks the till (the till parks the cart first): the switch is allowed and A's shift stays open
		frappe.db.commit()
		self.sign_in(minted, pr, CB)
		self.assertEqual(frappe.db.get_value("POS Opening Entry", oe_a, "status"), "Open")
		self.at(minted)
		e = self.refused("ShiftAlreadyOpen", shift_open, terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], request_id=uid(),
			checklist=S.checklist_done("open"), balance_details=[])
		self.assertEqual((e.details.get("opening_entry"), e.details.get("cashier")), (oe_a, CA))
		self.refused("PermissionDenied", self.sell, minted=minted, pr=pr, oe=oe_a)
		self.at(minted)
		self.refused("PermissionDenied", shift_close_prepare, opening_entry=oe_a)
		# the morning person closes (their own session again), then the evening person opens
		self.sign_in(minted, pr, CA)
		self.close(minted, oe_a)
		frappe.db.commit()
		self.sign_in(minted, pr, CB)
		b = self.open_shift(minted, pr)
		self.assertEqual((b["cashier"], b["opening_entry"] != oe_a), (CB, True))
		inv_b = self.sell(minted, pr, b["opening_entry"])["invoice"]
		self.assertEqual(frappe.db.get_value("Sales Invoice", inv_b, "daybox_cashier"), CB)
		frappe.db.commit()

		# the day summary: both shifts of the till, by person, one total
		frappe.set_user(SUPV)
		frappe.local.daybox_session_token = None
		with conf_override(daybox_session_compat=1):
			out = day_summary(pos_profile=pr["pos_profile"])
		self.assertEqual([(s["shift_no"], s["cashier"], s["status"], s["sales"]["count"]) for s in out["shifts"]],
			[(1, CA, "Closed", 1), (2, CB, "Open", 1)])
		self.assertEqual({c["cashier"]: c["sales_count"] for c in out["by_cashier"]}, {CA: 1, CB: 1})
		self.assertEqual(out["totals"]["sales_count"], 2)
		self.assertEqual(out["open_shifts"], [b["opening_entry"]])
		self.assertFalse(out["all_closed"])
		self.assertGreater(out["totals"]["sales_minor"], 0)

	def test_a_supervisor_closes_a_forgotten_shift_and_a_person_cannot_hold_two_shifts(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		frappe.db.commit()
		other, pr2 = self.till()
		self.sign_in(other, pr2, CA)  # the same person on a second till
		from daybox_adapter.api import shift_open

		self.at(other)
		self.refused("ShiftAlreadyOpen", shift_open, terminal_id=other["terminal_id"], pos_profile=pr2["pos_profile"], request_id=uid(),
			checklist=S.checklist_done("open"), balance_details=[])
		self.sign_in(minted, pr, SUPV)  # a named supervisor on the first till closes A's forgotten shift
		self.close(minted, oe)
		self.assertEqual(frappe.db.get_value("POS Opening Entry", oe, "status"), "Closed")

	def test_r2_08_a_supervisor_takes_over_a_till_without_ending_the_shift(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		frappe.db.commit()
		tok_a = frappe.local.daybox_session_token
		self.refused("PermissionDenied", self.sign_in, minted=minted, pr=pr, cashier=CB)
		frappe.local.daybox_session_token = tok_a
		self.sign_in(minted, pr, SUPV)  # a supervisor may sign in over the sitting cashier: audited, shift stays open
		self.assertEqual(frappe.db.get_value("POS Opening Entry", oe, ["status", "user"], as_dict=True), {"status": "Open", "user": CA})
		self.assertTrue(frappe.db.exists("DayBox Audit Event", {"event": "auth.session_takeover", "opening_entry": oe}))
		self.sign_in(minted, pr, CA)  # the same person again is never refused
		self.close(minted, oe)

	# ---- every write and read gated on the shift's named user ------------------------------------
	def test_cash_movement_void_xreport_and_approvals_follow_the_named_user(self):
		from daybox_adapter.api import bill_void, cash_movement, session_end, shift_close_prepare, xreport  # noqa: F401
		from daybox_adapter.api import supervisor_approve

		minted, pr = self.till()
		tid = minted["terminal_id"]
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		self.sell(minted, pr, oe)
		frappe.db.commit()
		mv = dict(terminal_id=tid, opening_entry=oe, kind="pay_in", mode_of_payment="Cash", amount_minor=100, reason_code="float")
		self.at(minted)
		with conf_override(daybox_cash_movement_supervisor_over_minor=100000):
			r = cash_movement(request_id=uid(), **mv)
		row = frappe.db.get_value("DayBox Cash Movement", {"opening_entry": oe}, ["name", "owner", "journal_entry"], as_dict=True)
		self.assertEqual(row.owner, CA)  # the person, not the till key
		if row.journal_entry:
			self.assertIn(CA, frappe.db.get_value("Journal Entry", row.journal_entry, "user_remark"))
		self.assertTrue(frappe.get_all("DayBox Audit Event", filters={"event": "cash.movement", "opening_entry": oe, "user": CA}))
		vkw = dict(terminal_id=tid, opening_entry=oe, amount_minor=1000, lines_hash="sha256:" + "ab" * 32, reason_code="other", remarks="x")
		self.at(minted)
		bill_void(request_id=uid(), **vkw)
		self.assertTrue(frappe.get_all("DayBox Audit Event", filters={"event": "bill.void", "opening_entry": oe, "user": CA}))
		frappe.db.commit()

		self.at(minted)
		__import__("daybox_adapter.api", fromlist=["session_lock"]).session_lock()  # A locks (R2-08), then the evening person switches in
		frappe.db.commit()
		self.sign_in(minted, pr, CB)  # the evening person: none of A's shift is readable or writable
		self.at(minted)
		self.refused("PermissionDenied", cash_movement, request_id=uid(), **mv)
		self.at(minted)
		self.refused("PermissionDenied", bill_void, request_id=uid(), **vkw)
		self.at(minted)
		self.refused("PermissionDenied", xreport, opening_entry=oe)
		self.at(minted)
		self.refused("ShiftNotOpen", xreport)

		# a second supervisor approves for A's session: the token and the audit name both people
		self.sign_in(minted, pr, CA)
		self.at(minted)
		rid = uid()
		with conf_override(daybox_pin_iterations=2000):
			supervisor_approve(action="cash_movement", terminal_id=tid, request_id=rid, supervisor_user=SUPV,
				supervisor_pin=PINS[SUPV], scope={"amount_minor": 100, "opening_entry": oe})
		tok = frappe.db.get_value("DayBox Approval Token", {"request_id": rid}, ["cashier", "supervisor"], as_dict=True)
		self.assertEqual((tok.cashier, tok.supervisor), (CA, SUPV))
		ev = frappe.get_all("DayBox Audit Event", filters={"event": "supervisor.approve", "request_id": rid}, fields=["user", "approver"])
		self.assertEqual([(e.user, e.approver) for e in ev], [(CA, SUPV)])
		# the supervisor cannot approve their own shift (named supervisor session on the till)
		self.sign_in(minted, pr, SUPV)
		self.at(minted)
		self.refused("SupervisorRequired", supervisor_approve, action="cash_movement", terminal_id=tid, request_id=uid(), supervisor_user=SUPV,
			supervisor_pin=PINS[SUPV], scope={"amount_minor": 1, "opening_entry": oe})

	def test_closing_a_shift_ends_the_persons_sessions(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		frappe.db.commit()
		self.close(minted, oe)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("DayBox Session", {"cashier": CA, "terminal_id": minted["terminal_id"], "revoked_at": ["is", "not set"]}))

	# ---- lock, unlock, switch, and the credential seam --------------------------------------------
	def test_lock_unlock_and_switch_are_audited_and_the_other_person_cannot_sell(self):
		from daybox_adapter.api import session_lock

		minted, pr = self.till()
		tid = minted["terminal_id"]
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		frappe.db.commit()
		self.at(minted)
		session_lock()
		frappe.db.commit()
		events = lambda ev, **f: frappe.get_all("DayBox Audit Event", filters={"event": ev, "terminal_id": tid, **f}, fields=["user", "details"])  # noqa: E731
		self.assertEqual([e.user for e in events("auth.session_lock")], [CA])  # the person, not the till key
		self.at(minted)
		self.refused("SessionInvalid", self.sell, minted=minted, pr=pr, oe=oe)  # the lock ended the session: nothing sells
		self.sign_in(minted, pr, CA)  # PIN only for the same person
		frappe.db.commit()
		self.assertEqual([e.user for e in events("auth.session_unlock")], [CA])
		self.at(minted)
		session_lock()
		frappe.db.commit()
		self.sign_in(minted, pr, CB)  # another person takes the till
		frappe.db.commit()
		sw = events("auth.session_switch")
		self.assertEqual([e.user for e in sw], [CB])
		self.assertIn(CA, sw[0].details)
		self.refused("PermissionDenied", self.sell, minted=minted, pr=pr, oe=oe)  # handover rules: A's shift is not B's
		# a wrong PIN on the unlock is audited like any other
		self.at(minted)
		session_lock()
		frappe.db.commit()
		with self.assertRaises(ERRORS["AuthFailed"]):
			self.sign_in(minted, pr, CB, pin="000000")
		frappe.db.rollback()
		self.assertTrue(events("auth.pin_failed", user=CB))

	def test_a_credential_kind_is_a_seam_not_a_rework(self):
		from daybox_adapter.api import credential, session_start
		from daybox_adapter.api.errors import fail

		class FakeCard(credential.Credential):
			kind = "card_test"
			claim_is_user = False

			def revoke(self, user):
				return []

			def resolve(self, claim, secret, terminal_id, pos_profile, purpose="session_start"):
				if (claim, secret) != ("UID-7", "proof"):
					fail("AuthFailed", "PIN check failed")
				return CA

		minted, pr = self.till()
		frappe.set_user(minted["user"])
		self.refused("ValidationFailed", session_start, terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin="x",
			cashier="UID-7", credential_kind="card_test")  # not registered yet
		credential.register(FakeCard())
		try:
			frappe.set_user(minted["user"])
			r = session_start(terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin="proof", cashier="UID-7",
				credential_kind="card_test")
			self.assertEqual(r["user"], CA)  # same eligibility, roster and audit as a PIN
			frappe.set_user(minted["user"])
			self.refused("AuthFailed", session_start, terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin="bad",
				cashier="UID-7", credential_kind="card_test")
		finally:
			credential.KINDS.pop("card_test", None)

	# ---- PIN policy ---------------------------------------------------------------------------------
	def test_pin_policy_length_and_trivial_patterns(self):
		with conf_override(daybox_pin_min_length=6):
			for bad in ("123456", "654321", "000000", "111111", "121212", "123123", "234567", "876543", "890123", "12345678",
				"12121212", "55555555", "12345", "123456789", "12ab56", ""):
				self.assertIsNotNone(identity.pin_problem(bad), bad)
			for ok in ("482915", "7391046", "90531728", "135792"):
				self.assertIsNone(identity.pin_problem(ok), ok)
			self.assertEqual(identity.pin_problem("123456789"), "length")  # nine digits: over the maximum of 8
		with conf_override(daybox_pin_min_length=4):
			self.assertIsNone(identity.pin_problem("4829"))
			self.assertEqual(identity.pin_problem("1234"), "weak")
			self.assertEqual(identity.pin_problem("482"), "length")
		with conf_override(daybox_pin_min_length=2):
			self.assertEqual(identity.pin_min(), 4)  # the floor
		with conf_override(daybox_pin_min_length=20):
			self.assertEqual(identity.pin_min(), 8)  # never above the maximum
		e = self.refused("ValidationFailed", identity.set_pin, user=CA, pin="123456")
		self.assertEqual((e.details["reason"], e.details["problem"], e.details["min_length"], e.details["max_length"]), ("pin_policy", "weak", 6, 8))

	def test_a_pin_shorter_than_the_minimum_must_be_changed_at_sign_in(self):
		from daybox_adapter.api import session_start

		minted, pr = self.till()
		tid = minted["terminal_id"]
		with conf_override(daybox_pin_min_length=4, daybox_pin_iterations=2000):
			identity.set_pin(CB, "4829", by="Administrator")
		frappe.db.commit()
		try:
			kw = dict(terminal_id=tid, pos_profile=pr["pos_profile"], cashier=CB)
			frappe.set_user(minted["user"])
			with conf_override(daybox_pin_iterations=2000):
				e = self.refused("ValidationFailed", session_start, pin="4829", **kw)
				self.assertEqual((e.details["reason"], e.details["min_length"]), ("pin_change_required", 6))
				self.assertFalse(frappe.db.exists("DayBox Session", {"cashier": CB, "terminal_id": tid}), "no session without the change")
				frappe.set_user(minted["user"])
				e = self.refused("ValidationFailed", session_start, pin="4829", new_pin="123456", **kw)
				self.assertEqual(e.details["problem"], "weak")
				frappe.set_user(minted["user"])
				e = self.refused("ValidationFailed", session_start, pin="4829", new_pin="4829", **kw)
				frappe.set_user(minted["user"])
				r = session_start(pin="4829", new_pin="905317", **kw)
				self.assertEqual(r["user"], CB)
				self.assertTrue(frappe.get_all("DayBox Audit Event", filters={"event": "pin.set", "user": CB}))
				frappe.set_user(minted["user"])
				self.refused("AuthFailed", session_start, pin="4829", **kw)  # the old PIN is gone
				frappe.set_user(minted["user"])
				self.assertEqual(session_start(pin="905317", **kw)["user"], CB)  # the new one signs in with no change request
		finally:
			with conf_override(daybox_pin_iterations=2000):
				identity.set_pin(CB, PINS[CB], by="Administrator")
			frappe.db.commit()

	def test_attempts_remaining_is_the_same_sum_for_a_known_and_an_unknown_name(self):
		from daybox_adapter.api import session_start

		minted, pr = self.till()
		frappe.set_user(minted["user"])
		kw = dict(terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin="000000")
		ghost = "nobody.%s@dbxr.test" % uid()[:6]
		first_known = self.refused("AuthFailed", session_start, cashier=CX, **kw).details
		frappe.set_user(minted["user"])
		first_unknown = self.refused("AuthFailed", session_start, cashier=ghost, **kw).details
		self.assertEqual(first_known["attempts_remaining"], first_unknown["attempts_remaining"])  # the name says nothing
		frappe.set_user(minted["user"])
		second = self.refused("AuthFailed", session_start, cashier=ghost, **kw).details
		self.assertEqual(second["attempts_remaining"], first_unknown["attempts_remaining"] - 1)
		frappe.db.rollback()

	def test_day_summary_is_supervisor_only(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		self.at(minted)
		self.refused("PermissionDenied", day_summary)
		frappe.set_user(SUPV)
		with conf_override(daybox_session_compat=1):
			self.assertEqual(day_summary(date="2001-01-01", pos_profile=pr["pos_profile"])["shifts"], [])
			self.refused("ValidationFailed", day_summary, date="not-a-date")


if __name__ == "__main__":
	unittest.main()
