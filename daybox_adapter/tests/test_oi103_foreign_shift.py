# SPDX-License-Identifier: GPL-3.0-only
"""OI-103: a person signed in on a till whose open shift is someone else's (a supervisor switched in from the lock screen of
a cashier's till) can move no money on that shift. The shift's own cashier sells, holds, voids, moves cash and starts card
and UPI payments; another person, supervisor or not, is refused with PermissionDenied (the role-approval compatibility switch,
never production, is the one exception, as for the sale itself). Before OI-103 a supervisor could start a card payment
attempt or a UPI intent (a QR the customer can pay) on the cashier's shift, though the sale it was for was refused.

The role-approval compatibility switch is OFF here (production): approvals are supervisor tokens only.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_oi103_foreign_shift
"""

import unittest

import frappe

from daybox_adapter.api import identity
from daybox_adapter.tests.support import C2, PROFILE, SUP, conf_override, line, sale, uid
from daybox_adapter.tests.test_phase6 import TERM, Base6


def code(e):
	return type(e).__name__


class TestForeignShift(Base6):
	"""``self.oe`` is C2's open shift on ``TERM``; SUP is signed in on the same till."""

	@classmethod
	def tearDownClass(cls):
		# the attempts these tests started (the cashier's own, and on the old code the supervisor's) are left open: an open card
		# or UPI attempt stops the close (PaymentAttemptUnknown), so they are cancelled before the clean-up closes the shift
		frappe.db.rollback()
		frappe.set_user("Administrator")
		for n in frappe.get_all("DayBox Payment Attempt", filters={"opening_entry": cls.oe, "state": ["in", ["created", "sent_to_device"]]}, pluck="name"):
			frappe.db.set_value("DayBox Payment Attempt", n, "state", "cancelled", update_modified=False)
		frappe.db.commit()
		super().tearDownClass()

	def refused(self, fn, *a, **kw):
		e = self.error_of(fn, *a, **kw)
		self.assertEqual(code(e), "PermissionDenied", (code(e), getattr(e, "details", None)))
		return e

	def attempt(self, user, aid=None):
		from daybox_adapter.api import payment_attempt_report

		self.as_(user)
		return payment_attempt_report(attempt={"attempt_id": aid or "att-oi103-" + uid()[:10], "state": "created",
			"mode_of_payment": "Card", "amount_minor": 10000}, opening_entry=self.oe)

	def upi(self, user, **kw):
		from daybox_adapter.api import upi_intent_create

		self.as_(user)
		return upi_intent_create(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, amount_minor=10000, **kw)

	def upi_conf(self):
		from daybox_adapter.tests.test_crosscutting import TestUpi

		return conf_override(**TestUpi.CONF)

	def attempts_on_shift(self):
		frappe.db.rollback()
		return frappe.db.count("DayBox Payment Attempt", {"opening_entry": self.oe})

	# ---- the sale and the bill: refused already before OI-103 (kept here so the whole hole is pinned in one place) ----
	def test_a_supervisor_signed_in_cannot_sell_on_the_cashiers_shift(self):
		self.as_(SUP)
		kw = sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000, terminal=TERM)
		self.refused(self.submit, kw)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sales Invoice", {"daybox_request_id": kw["request_id"]}), 0)

	def test_a_supervisor_signed_in_cannot_hold_or_void_a_bill_or_move_cash_on_the_cashiers_shift(self):
		from daybox_adapter.api import barcode, bill_void, cash_movement, park

		self.as_(SUP)
		self.refused(park, request_id=uid(), terminal_id=TERM, opening_entry=self.oe, cart={"lines": [line("DBX-0011")]})
		reasons = barcode.pos_settings(PROFILE)["void_reasons"]
		self.refused(bill_void, request_id=uid(), terminal_id=TERM, opening_entry=self.oe, amount_minor=100, lines_hash="sha256:" + "a" * 64,
			reason_code=reasons[0] if reasons else "Customer left")
		self.refused(cash_movement, request_id=uid(), terminal_id=TERM, opening_entry=self.oe, kind="pay_in", mode_of_payment="Cash",
			amount_minor=100, reason_code="float")

	# ---- the payment step: the OI-103 server fix ------------------------------------------------------------------------
	def test_a_supervisor_signed_in_cannot_start_a_card_payment_on_the_cashiers_shift(self):
		before = self.attempts_on_shift()
		self.refused(self.attempt, SUP)
		self.assertEqual(self.attempts_on_shift(), before, "no attempt row on the cashier's shift")

	def test_a_supervisor_signed_in_cannot_ask_for_a_upi_qr_on_the_cashiers_shift(self):
		before = self.attempts_on_shift()
		with self.upi_conf():
			self.refused(self.upi, SUP)
		self.assertEqual(self.attempts_on_shift(), before, "no UPI intent on the cashier's shift")

	def test_another_cashier_cannot_start_a_payment_on_the_shift_either(self):
		from daybox_adapter.tests.support import C1

		self.refused(self.attempt, C1)
		with self.upi_conf():
			self.refused(self.upi, C1)

	def test_the_shifts_own_cashier_still_starts_card_and_upi_payments(self):
		a = self.attempt(C2)
		self.assertEqual(a["attempt"]["state"] if "attempt" in a else a.get("state"), "created", a)
		with self.upi_conf():
			u = self.upi(C2)
		self.assertTrue(u["attempt"]["attempt_id"], u)

	def test_a_supervisor_still_advances_the_cashiers_existing_attempt(self):
		"""Resolving an attempt the cashier started (the close, a stuck terminal) stays a supervisor's job."""
		from daybox_adapter.api import payment_attempt_report

		aid = "att-oi103-" + uid()[:10]
		self.attempt(C2, aid)
		self.as_(SUP)
		r = payment_attempt_report(attempt={"attempt_id": aid, "state": "sent_to_device", "mode_of_payment": "Card", "amount_minor": 10000},
			opening_entry=self.oe)
		self.assertEqual(r["attempt"]["state"] if "attempt" in r else r.get("state"), "sent_to_device", r)

	def test_the_role_approval_compat_switch_keeps_its_legacy_meaning(self):
		identity.COMPAT_OVERRIDE["role_approval"] = True
		try:
			self.attempt(SUP)
		finally:
			identity.COMPAT_OVERRIDE["role_approval"] = False


if __name__ == "__main__":
	unittest.main()
