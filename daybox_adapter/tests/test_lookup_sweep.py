# SPDX-License-Identifier: GPL-3.0-only
"""stock_elsewhere, shift_item_sales, shift_hourly_sales (parity 04).

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_lookup_sweep
"""

import frappe

from daybox_adapter.tests.support import C1, C2, PROFILE, SUP, line
from daybox_adapter.tests.test_phase6 import Base6


class TestLookupSweep(Base6):
	def test_stock_elsewhere(self):
		from daybox_adapter.api.lookup import stock_elsewhere

		self.addCleanup(frappe.db.rollback)
		self.as_(C2)
		own = frappe.db.get_value("POS Profile", PROFILE, ["warehouse", "company"], as_dict=True)
		item = "DBX-0012"
		others = frappe.get_all("Warehouse", filters={"company": own.company, "is_group": 0, "disabled": 0, "name": ["!=", own.warehouse]},
			pluck="name", limit=2)
		self.assertTrue(others, "site needs a second warehouse")
		for i, w in enumerate(others):  # fixture Bin rows, rolled back (Bin is a plain table: no stock ledger needed for this read)
			frappe.db.sql("delete from `tabBin` where item_code=%s and warehouse=%s", (item, w))
			frappe.get_doc({"doctype": "Bin", "item_code": item, "warehouse": w, "actual_qty": 5 + 10 * i}).insert(ignore_permissions=True)
		frappe.db.sql("update `tabBin` set actual_qty = 99 where item_code=%s and warehouse=%s", (item, own.warehouse))
		out = stock_elsewhere(item_code=item)
		whs = [r["warehouse"] for r in out["rows"]]
		self.assertNotIn(own.warehouse, whs)
		for w in others:
			self.assertIn(w, whs)
		qtys = [r["actual_qty"] for r in out["rows"]]
		self.assertEqual(qtys, sorted(qtys, reverse=True))
		self.assertLessEqual(len(qtys), 20)
		self.assertEqual(out["own_warehouse"], own.warehouse)
		self.assertEqual(stock_elsewhere(item_code=item)["rows"], out["rows"])  # read only, repeatable
		e = self.error_of(stock_elsewhere, item_code="NO-SUCH-ITEM-X")
		self.assertEqual(type(e).__name__, "ItemNotFound")

	def test_item_and_hourly_sales_net_of_returns(self):
		from daybox_adapter.api import return_prepare
		from daybox_adapter.api.lookup import shift_hourly_sales, shift_item_sales

		a = self.sell([line("DBX-0012", 2)])
		b = self.sell([line("DBX-0009", 1)])
		self.as_(C2)
		items = shift_item_sales(opening_entry=self.oe)
		by = {r["item_code"]: r for r in items["rows"]}
		self.assertEqual(by["DBX-0012"]["qty"], 2.0)
		self.assertEqual(by["DBX-0009"]["qty"], 1.0)
		hours = shift_hourly_sales(opening_entry=self.oe)
		self.assertEqual(hours["count"], 2)
		self.assertEqual(hours["total_minor"], a["totals"]["payable_minor"] + b["totals"]["payable_minor"])
		self.assertEqual(sum(r["count"] for r in hours["rows"]), 2)
		# a one-unit return of DBX-0012 (full refund of that row) nets the item row and the hour down
		rows = self.row_names(a["invoice"])
		self.as_(C2)
		refund = return_prepare(invoice=a["invoice"], rows=[{"row": rows[0], "qty": 1}])["quote"]["refund_minor"]
		self.ret(a["invoice"], [{"row": rows[0], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": refund, "reference_no": "RRNL001"}], refund)
		self.as_(C2)
		by = {r["item_code"]: r for r in shift_item_sales(opening_entry=self.oe)["rows"]}
		self.assertEqual(by["DBX-0012"]["qty"], 1.0)
		hours = shift_hourly_sales(opening_entry=self.oe)
		self.assertEqual((hours["count"], sum(r["returns_count"] for r in hours["rows"])), (2, 1))
		self.assertEqual(hours["total_minor"], a["totals"]["payable_minor"] + b["totals"]["payable_minor"] - refund)
		self.as_(SUP)  # a supervisor may read another cashier's shift
		self.assertEqual(shift_hourly_sales(opening_entry=self.oe)["count"], 2)
		self.as_(C1)
		e = self.error_of(shift_item_sales, opening_entry=self.oe)
		self.assertEqual(type(e).__name__, "PermissionDenied")

	def test_shift_sales_lookups_check_the_caller_and_the_figures_setting(self):
		"""Guest refused; a cashier reads only their own shift and only with cashier figures on; a supervisor always."""
		from daybox_adapter.api.errors import AuthRequired
		from daybox_adapter.api.lookup import shift_hourly_sales, shift_item_sales
		from daybox_adapter.tests.support import conf_override

		self.addCleanup(frappe.db.rollback)
		for fn in (shift_hourly_sales, shift_item_sales):
			frappe.set_user("Guest")
			with self.assertRaises(AuthRequired):
				fn(opening_entry=self.oe)
			self.as_(C1)
			self.assertEqual(type(self.error_of(fn, opening_entry=self.oe)).__name__, "PermissionDenied")
			with conf_override(daybox_cashier_sees_figures=0):
				self.as_(C2)
				e = self.error_of(fn, opening_entry=self.oe)
				self.assertEqual(type(e).__name__, "PermissionDenied")
				self.as_(SUP)
				self.assertIn("rows", fn(opening_entry=self.oe))
			with conf_override(daybox_cashier_sees_figures=None):
				self.as_(C2)
				self.assertIn("rows", fn(opening_entry=self.oe))
