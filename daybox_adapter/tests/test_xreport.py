# SPDX-License-Identifier: GPL-3.0-only
"""xreport is read only and needs a session.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_xreport
"""

import frappe

from daybox_adapter.tests.support import C2, SUP, conf_override
from daybox_adapter.tests.test_phase6 import Base6, clear_token


class TestXReport(Base6):
	def call(self, **kw):
		from daybox_adapter.api.xreport import xreport

		self.as_(C2)
		return xreport(opening_entry=self.oe, **kw)

	def test_shape_and_read_only(self):
		before = frappe.db.get_value("POS Opening Entry", self.oe, ["status", "daybox_state", "modified"])
		out = self.call()
		frappe.db.rollback()
		self.assertEqual(before, frappe.db.get_value("POS Opening Entry", self.oe, ["status", "daybox_state", "modified"]))
		self.assertEqual((out["report"], out["closes_shift"], out["shift"]["status"]), ("X", False, "Open"))
		for k in ("payment_modes", "sales", "returns", "voids", "cash_movements", "expected_cash_minor"):
			self.assertIn(k, out)
		self.assertEqual(set(out["cash_movements"]) >= {"in_minor", "out_minor"}, True)
		self.assertIsNone(out["expected_cash_minor"])  # a cashier counts blind (XREPORT-BLIND)
		self.assertEqual(self.call()["sales"], out["sales"])

	def test_money_sides_reconcile_with_the_bill(self):
		"""DESIGN_REVIEW fix 4: a ₹507.36 grand total settled at ₹507.00 and a return of −116.03 refunded at −116.00 read
		Sales 507.00, Returns 116.00, net 391.00 with the rounding as its own figure (the X report said 507.36)."""
		from unittest.mock import patch

		from daybox_adapter.api.shift import money_sides

		inv = [frappe._dict(name="SI-1", grand_total=507.36, is_return=0, doctype="Sales Invoice"),
			frappe._dict(name="SI-2", grand_total=-116.03, is_return=1, doctype="Sales Invoice"),
			frappe._dict(name="SI-3", grand_total=10.0, is_return=0, doctype="Sales Invoice")]
		rows = [frappe._dict(name="SI-1", rounded_total=507.0), frappe._dict(name="SI-2", rounded_total=-116.0),
			frappe._dict(name="SI-3", rounded_total=0)]  # 0: rounding off, settled at grand
		with patch("frappe.get_all", return_value=rows):
			m = money_sides(inv)
		self.assertEqual(m["sales"], {"count": 2, "total_minor": 51736, "rounding_minor": -36})
		self.assertEqual(m["returns"], {"count": 1, "total_minor": 11603, "rounding_minor": -3})
		paid = lambda side: m[side]["total_minor"] + m[side]["rounding_minor"]
		self.assertEqual((paid("sales"), paid("returns"), paid("sales") - paid("returns")), (51700, 11600, 40100))
		self.assertEqual(money_sides([]), {k: {"count": 0, "total_minor": 0, "rounding_minor": 0} for k in ("sales", "returns")})

	def test_x_report_sales_are_as_paid(self):
		"""The X report's sales and returns carry the rounding (rounded_total or grand_total, less grand) of the shift's
		own invoices, read back from the database."""
		self.addCleanup(frappe.db.rollback)
		out = self.call_as(SUP)
		from daybox_adapter.api.shift import _session_invoices

		oe = frappe.get_doc("POS Opening Entry", self.oe)
		want = {"sales": 0, "returns": 0}
		for i in _session_invoices(oe):
			rt, gt = frappe.db.get_value("Sales Invoice", i.name, ["rounded_total", "grand_total"])
			settled = abs(frappe.utils.flt(rt) or frappe.utils.flt(gt))
			want["returns" if i.is_return else "sales"] += round(settled * 100) - abs(round(frappe.utils.flt(gt) * 100))
		self.assertEqual((out["sales"]["rounding_minor"], out["returns"]["rounding_minor"]), (want["sales"], want["returns"]))

	def test_needs_a_session(self):
		from daybox_adapter.api.errors import SessionInvalid

		self.as_(C2)
		frappe.local.daybox_session_token = "bogus"
		try:
			e = self.error_of(self.call)
			self.assertIsInstance(e, SessionInvalid)
		finally:
			clear_token()


	def call_as(self, user, fn_name="xreport"):
		from daybox_adapter.api import cash_reconciliation
		from daybox_adapter.api.xreport import xreport

		self.as_(user)
		return (xreport if fn_name == "xreport" else cash_reconciliation)(opening_entry=self.oe)

	def test_cashier_is_blind_supervisor_and_opt_in_see_expected(self):
		self.addCleanup(frappe.db.rollback)
		with conf_override(daybox_cashier_sees_expected_cash=0):
			out = self.call_as(C2)
			self.assertIsNone(out["expected_cash_minor"])
			self.assertTrue(out["payment_modes"])
			for m in out["payment_modes"]:
				self.assertNotIn("expected_minor", m)
				self.assertIn("sales_minor", m)
				self.assertIn("net_minor", m)
			self.assertIn("in_minor", out["cash_movements"])
			rec = self.call_as(C2, "rec")
			self.assertTrue(rec["expected"] and all("expected_minor" not in e for e in rec["expected"]))
			sup = self.call_as(SUP)
			self.assertIsInstance(sup["expected_cash_minor"], int)
			self.assertTrue(all("expected_minor" in m for m in sup["payment_modes"]))
			self.assertTrue(all("expected_minor" in e for e in self.call_as(SUP, "rec")["expected"]))
		with conf_override(daybox_cashier_sees_expected_cash=1):
			out = self.call_as(C2)
			self.assertIsInstance(out["expected_cash_minor"], int)
			self.assertEqual(out["expected_cash_minor"], sup["expected_cash_minor"])
			self.assertTrue(all("expected_minor" in e for e in self.call_as(C2, "rec")["expected"]))

	def test_my_shift_role_view_figures_setting_and_drop_advice(self):
		"""My shift (CASHIER_DASHBOARD_RECOMMENDATION.md 5): role view, the cashier-figures switch, held and drop hints."""
		self.addCleanup(frappe.db.rollback)
		with conf_override(daybox_cashier_sees_figures=None, daybox_held_bills_warn_at=None, daybox_cash_drop_limit_minor=None):
			out = self.call_as(C2)
			self.assertEqual(out["role_view"], "cashier")
			self.assertTrue(out["figures_shown"])  # default on
			self.assertIn("avg_bill_minor", out)
			n, t = out["sales"]["count"], out["sales"]["total_minor"] + out["sales"]["rounding_minor"]
			self.assertEqual(out["avg_bill_minor"], t // n if n else 0)  # as paid (DESIGN_REVIEW fix 4)
			self.assertIsNone(out["held_bills_warn_at"])
			self.assertEqual((out["drop_limit_set"], out["drop_advised"]), (False, False))
			self.assertEqual(self.call_as(SUP)["role_view"], "supervisor")
		with conf_override(daybox_cashier_sees_figures=0, daybox_held_bills_warn_at=3, daybox_cash_drop_limit_minor=1):
			out = self.call_as(C2)
			self.assertFalse(out["figures_shown"])
			for k in ("sales", "returns", "voids", "cash_movements", "avg_bill_minor"):
				self.assertNotIn(k, out)
			self.assertEqual(out["payment_modes"], [])
			self.assertIsNone(out["expected_cash_minor"])
			self.assertIn("unconfirmed_attempts", out)  # the to-do lines stay
			self.assertEqual(out["held_bills_warn_at"], 3)
			self.assertTrue(out["drop_limit_set"])
			sup = self.call_as(SUP)
			self.assertTrue(sup["figures_shown"])  # the switch never hides a supervisor's report
			self.assertIn("sales", sup)
			self.assertEqual(out["drop_advised"], (sup["expected_cash_minor"] or 0) > 1)
			self.assertNotIn("drop_limit_minor", out)  # a yes/no, never the amount
