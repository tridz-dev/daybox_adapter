# SPDX-License-Identifier: GPL-3.0-only
"""U14 (review R6): the supervisors a till offers as a pick list on the approval (``supervisors_available``).

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_u14_supervisors

The list is the rule ``supervisor_approve`` applies before it hashes a PIN, read ahead: enabled, the DayBox Supervisor role,
on the till's roster, a PIN set, not the person at the till and not the owner of the shift, and for a shift of another
profile on that roster too. Names only. The people who last approved on this till come first. Uses the named-cashier
fixtures of ``test_b2_cashiers`` (via ``test_g12_cross_till``) and removes everything it makes. The site may carry other
supervisors on the base profile's roster, so the assertions name only this suite's people."""

import frappe

from daybox_adapter.api import identity
from daybox_adapter.tests.support import uid
from daybox_adapter.tests.test_b2_cashiers import CA, CB, PINS, SUP2, SUPV
from daybox_adapter.tests import test_g12_cross_till as G12M


class TestU14Supervisors(G12M.TestG12CrossTill):  # the module, not the class: the loader would run G12's tests here
	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		if cls.tids:
			frappe.db.delete(identity.APPROVAL_DT, {"terminal_id": ["in", cls.tids]})
			frappe.db.commit()
		super().tearDownClass()

	def names(self, minted, opening_entry=None):
		from daybox_adapter.api import supervisors_available

		self.at(minted)
		out = supervisors_available(terminal_id=minted["terminal_id"], opening_entry=opening_entry)
		for row in out["supervisors"]:
			self.assertEqual(set(row), {"user", "full_name", "recent"}, "names only")
		return [r["user"] for r in out["supervisors"]], out["supervisors"]

	def mine(self, users):
		return [u for u in users if u in (CA, CB, SUPV, SUP2)]

	def test_the_tills_roster_supervisors_with_a_pin_and_never_the_person_asking(self):
		(a, pa), _ = self.two_tills()
		self.sign_in(a, pa, CA)
		users, _rows = self.names(a)
		self.assertEqual(self.mine(users), [SUPV], "SUP2 is on no roster; cashiers are not supervisors")
		self.roster(pa["pos_profile"], SUP2)
		users, rows = self.names(a)
		self.assertEqual(self.mine(users), [SUPV, SUP2], "by name when nobody approved here yet")
		self.assertFalse(any(r["recent"] for r in rows if r["user"] in (SUPV, SUP2)))
		# a supervisor at the till is not offered to approve their own request
		self.sign_in(a, pa, SUPV)
		users, _rows = self.names(a)
		self.assertEqual(self.mine(users), [SUP2])

	def test_the_last_approver_on_this_till_comes_first(self):
		from daybox_adapter.api import supervisor_approve

		(a, pa), (b, pb) = self.two_tills()
		self.roster(pa["pos_profile"], SUP2)
		self.roster(pb["pos_profile"], SUP2)
		self.sign_in(a, pa, CA)
		oe = self.open_shift(a, pa)["opening_entry"]
		frappe.db.commit()
		self.at(a)
		supervisor_approve(action="cash_movement", terminal_id=a["terminal_id"], request_id=uid(), supervisor_user=SUP2,
			supervisor_pin=PINS[SUP2], scope={"opening_entry": oe, "amount_minor": 100})
		users, rows = self.names(a)
		self.assertEqual(self.mine(users), [SUP2, SUPV], "SUP2 approved on this till")
		self.assertEqual(users[0], SUP2)
		self.assertTrue(next(r for r in rows if r["user"] == SUP2)["recent"])
		# another till keeps its own order
		self.sign_in(b, pb, CB)
		users, _rows = self.names(b)
		self.assertEqual(self.mine(users), [SUPV, SUP2])

	def test_disabled_or_without_a_pin_is_not_offered(self):
		(a, pa), _ = self.two_tills()
		self.roster(pa["pos_profile"], SUP2)
		# the rule itself, on the session row the endpoint would pass, inside one uncommitted transaction (rolled back:
		# nothing on the way may commit the disabled user or the deleted PIN)
		row = frappe._dict(user=a["user"], cashier=CA, terminal_id=a["terminal_id"], pos_profile=pa["pos_profile"])
		mine = lambda: self.mine([r["user"] for r in identity.approvers(row, a["terminal_id"])])  # noqa: E731
		self.assertEqual(mine(), [SUPV, SUP2])
		frappe.db.set_value("User", SUP2, "enabled", 0)
		self.assertEqual(mine(), [SUPV])
		frappe.db.rollback()
		frappe.db.delete(identity.PIN_DT, {"user": SUPV})
		self.assertEqual(mine(), [SUP2], "no PIN: nothing to approve with")
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists(identity.PIN_DT, SUPV))
		self.assertEqual(frappe.db.get_value("User", SUP2, "enabled"), 1)

	def test_a_forced_close_offers_neither_the_closer_nor_a_supervisor_off_the_shifts_roster(self):
		a, pa, b, pb, oe = self.forgotten_shift()  # CA's shift on till A, SUPV signed in on till B
		frappe.db.delete("POS Profile User", {"parent": pa["pos_profile"], "user": SUP2})
		frappe.clear_document_cache("POS Profile", pa["pos_profile"])
		frappe.db.commit()
		self.roster(pb["pos_profile"], SUP2)
		users, _rows = self.names(b, oe)
		self.assertEqual(self.mine(users), [], "SUPV closes (no self-approval); SUP2 is not on the shift's profile")
		users, _rows = self.names(b)
		self.assertEqual(self.mine(users), [SUP2], "without the shift: B's roster")
		self.roster(pa["pos_profile"], SUP2)
		users, _rows = self.names(b, oe)
		self.assertEqual(self.mine(users), [SUP2])

	def test_the_shifts_owner_is_not_offered(self):
		(a, pa), _ = self.two_tills()
		self.roster(pa["pos_profile"], SUP2)
		self.sign_in(a, pa, SUPV)
		oe = self.open_shift(a, pa)["opening_entry"]  # SUPV's own shift
		frappe.db.commit()
		self.sign_in(a, pa, SUP2)  # SUP2 at the till asks for an approval on SUPV's shift
		users, _rows = self.names(a, oe)
		self.assertEqual(self.mine(users), [], "SUP2 is asking, SUPV owns the shift")

	def test_another_tills_terminal_and_a_bad_shift_are_refused(self):
		from daybox_adapter.api import supervisors_available

		(a, pa), (b, _pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		self.at(a)
		e = self.refused("SessionInvalid", supervisors_available, terminal_id=b["terminal_id"])
		self.assertEqual(e.details["reason"], "terminal_mismatch")
		self.at(a)
		self.refused("ShiftNotOpen", supervisors_available, terminal_id=a["terminal_id"], opening_entry="POS-OPE-NOPE-" + uid()[:6])
		self.at(a)
		self.refused("ValidationFailed", supervisors_available, terminal_id=a["terminal_id"], opening_entry={"name": ["like", "%"]})


for _n in dir(G12M.TestG12CrossTill):  # the b2, f2 and g12 tests are run by their own modules
	if _n.startswith("test") and _n not in TestU14Supervisors.__dict__:
		setattr(TestU14Supervisors, _n, None)
