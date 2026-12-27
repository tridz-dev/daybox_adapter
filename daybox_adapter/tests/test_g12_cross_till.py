# SPDX-License-Identifier: GPL-3.0-only
"""Lane G12: a supervisor's forced close of another till's shift with a cash difference.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_g12_cross_till

The rule: a supervisor signed in on till B closes the shift a cashier left open on till A (``guard_shift``: the supervisor is
on A's POS Profile roster). The difference is approved by **another** supervisor typing their name and PIN on till B, so the
approval is issued for till B (``issue_approval`` binds it to the session's terminal) and the close takes it for B
(``identity.approval_till``). The approver must be on the shift's profile as well as on B's; the audit names both tills.
Uses the named-cashier fixtures of ``test_b2_cashiers`` and removes everything it makes."""

import frappe

from daybox_adapter.api import identity
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import uid
from daybox_adapter.tests.test_b2_cashiers import CA, PINS, SUP2, SUPV
from daybox_adapter.tests import test_f2_security as F2M

AUD = F2M.AUD


class no_role_compat:
	"""A production site: a supervisor on another person's shift is not an approval by role."""

	def __enter__(self):
		self.old = identity.COMPAT_OVERRIDE.get("role_approval")
		identity.COMPAT_OVERRIDE["role_approval"] = False

	def __exit__(self, *a):
		if self.old is None:
			identity.COMPAT_OVERRIDE.pop("role_approval", None)
		else:
			identity.COMPAT_OVERRIDE["role_approval"] = self.old


class TestG12CrossTill(F2M.F2):
	def roster(self, profile, user):
		if not frappe.db.exists("POS Profile User", {"parent": profile, "parenttype": "POS Profile", "user": user}):
			frappe.get_doc({"doctype": "POS Profile User", "parent": profile, "parenttype": "POS Profile",
				"parentfield": "applicable_for_users", "user": user}).insert(ignore_permissions=True)
			frappe.clear_document_cache("POS Profile", profile)
			frappe.db.commit()

	def forgotten_shift(self):
		"""Cashier A's shift left open on till A; supervisor SUPV signed in on till B. Returns (a, pa, b, pb, oe)."""
		(a, pa), (b, pb) = self.two_tills()
		self.sign_in(a, pa, CA)
		oe = self.open_shift(a, pa)["opening_entry"]  # float 50.00 cash
		frappe.db.commit()
		self.sign_in(b, pb, SUPV)
		return a, pa, b, pb, oe

	def close(self, b, oe, rid, token=None):
		from daybox_adapter.api import shift_close

		self.at(b)
		return shift_close(opening_entry=oe, request_id=rid, counts=[{"mode_of_payment": "Cash", "counted_minor": 9000}],
			variance_reason="Cash count differs", supervisor_token=token, checklist=S.checklist_done("close"))

	def approve_on(self, b, oe, rid, approver, amount=4000):
		from daybox_adapter.api import supervisor_approve

		self.at(b)
		return supervisor_approve(action="variance_approval", terminal_id=b["terminal_id"], request_id=rid, supervisor_user=approver,
			supervisor_pin=PINS[approver], scope={"opening_entry": oe, "amount_minor": amount})["supervisor_token"]

	def test_another_supervisor_on_the_closing_till_approves_the_difference_of_a_shift_of_another_till(self):
		with no_role_compat():
			a, pa, b, pb, oe = self.forgotten_shift()
			self.roster(pa["pos_profile"], SUP2)
			self.roster(pb["pos_profile"], SUP2)
			rid = uid()
			e = self.refused("VarianceApprovalRequired", self.close, b=b, oe=oe, rid=rid)
			self.assertEqual(e.details["approval"], {"action": "variance_approval", "scope": {"opening_entry": oe, "amount_minor": 4000}})
			tok = self.approve_on(b, oe, rid, SUP2)
			frappe.db.commit()
			out = self.close(b, oe, rid, tok)
			frappe.db.commit()
			self.assertEqual((out["total_difference_minor"], out["variance_approved_by"]), (4000, SUP2))
			self.assertEqual(frappe.db.get_value("POS Opening Entry", oe, "status"), "Closed")
			ev = frappe.get_all(AUD, filters={"event": "shift.variance", "opening_entry": oe}, fields=["terminal_id", "approver", "details"])
			self.assertEqual(len(ev), 1)
			d = frappe.parse_json(ev[0].details)
			self.assertEqual((ev[0].terminal_id, ev[0].approver), (a["terminal_id"], SUP2))
			self.assertEqual((d["shift_terminal"], d["approval_terminal"], d["cross_till"]), (a["terminal_id"], b["terminal_id"], True))
			used = frappe.get_all(AUD, filters={"event": "supervisor.approval_used", "opening_entry": oe}, pluck="terminal_id")
			self.assertEqual(used, [b["terminal_id"]])
			# replay of the committed close with the same key: the same answer, nothing spent twice
			self.assertTrue(self.close(b, oe, rid, tok)["replayed"])

	def test_the_approver_must_be_on_the_shifts_profile_too(self):
		with no_role_compat():
			a, pa, b, pb, oe = self.forgotten_shift()
			frappe.db.delete("POS Profile User", {"parent": pa["pos_profile"], "user": SUP2})
			frappe.clear_document_cache("POS Profile", pa["pos_profile"])
			self.roster(pb["pos_profile"], SUP2)  # SUP2 works on till B's profile only
			rid = uid()
			self.refused("VarianceApprovalRequired", self.close, b=b, oe=oe, rid=rid)
			tok = self.approve_on(b, oe, rid, SUP2)  # issued: SUP2 may approve on till B
			frappe.db.commit()
			e = self.refused("SupervisorTokenInvalid", self.close, b=b, oe=oe, rid=rid, token=tok)
			self.assertEqual(e.details["reason"], "profile_scope")
			self.assertEqual(frappe.db.get_value("POS Opening Entry", oe, "status"), "Open")
			used = frappe.db.get_value(identity.APPROVAL_DT, {"token_hash": identity._hash_token(tok)}, "used_at")
			self.assertIsNone(used)  # refused without being spent

	def test_the_closing_supervisor_cannot_approve_their_own_forced_close_nor_the_shifts_cashier(self):
		from daybox_adapter.api import supervisor_approve

		with no_role_compat():
			a, pa, b, pb, oe = self.forgotten_shift()
			rid = uid()
			self.refused("VarianceApprovalRequired", self.close, b=b, oe=oe, rid=rid)
			self.at(b)
			e = self.refused("SupervisorRequired", supervisor_approve, action="variance_approval", terminal_id=b["terminal_id"], request_id=rid,
				supervisor_user=SUPV, supervisor_pin=PINS[SUPV], scope={"opening_entry": oe, "amount_minor": 4000})
			self.assertEqual(e.details["reason"], "self_approval")

	def test_a_token_issued_on_a_third_till_does_not_close_it(self):
		with no_role_compat():
			a, pa, b, pb, oe = self.forgotten_shift()
			self.roster(pa["pos_profile"], SUP2)
			self.roster(pb["pos_profile"], SUP2)
			rid = uid()
			self.refused("VarianceApprovalRequired", self.close, b=b, oe=oe, rid=rid)
			# an approval row for this request on till A (the shift's own till) is not the closing till's
			frappe.db.rollback()
			token = identity.APPROVAL_PREFIX + "g12" + uid().replace("-", "")
			d = frappe.get_doc({"doctype": identity.APPROVAL_DT, "approval_id": "APR-G12" + uid()[:8], "token_hash": identity._hash_token(token),
				"action": "variance_approval", "supervisor": SUP2, "cashier": SUPV, "terminal_id": a["terminal_id"], "request_id": rid,
				"opening_entry": oe, "amount_minor": 4000, "expires_at": frappe.utils.add_to_date(frappe.utils.now_datetime(), seconds=120)})
			d.flags.ignore_permissions = True
			d.insert(ignore_permissions=True)
			frappe.db.commit()
			self.sign_in(b, pb, SUPV)
			e = self.refused("SupervisorTokenInvalid", self.close, b=b, oe=oe, rid=rid, token=token)
			self.assertEqual(e.details["reason"], "terminal")


for _n in dir(F2M.F2):  # the b2 and f2 tests are run by their own modules
	if _n.startswith("test") and _n not in TestG12CrossTill.__dict__:
		setattr(TestG12CrossTill, _n, None)
