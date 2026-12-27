# SPDX-License-Identifier: GPL-3.0-only
"""Negative stock per ERPNext v16 (is_negative_stock_allowed): Stock Settings or the Item flag; there is no Warehouse flag. Rolled back.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_negstock_sweep -v
"""

import unittest

import frappe

from daybox_adapter.api import cartbuild, catalogue
from daybox_adapter.tests import support as S
from daybox_adapter.tests.test_serial_batch import Base, make_item, price, receive


class TestNegStock(Base):
	def bundle(self, comp_flag):
		p = self.profile
		a = make_item("DBX-NS-A")
		parent = make_item("DBX-NS-PARENT", is_stock_item=0)
		frappe.get_doc({"doctype": "Product Bundle", "new_item_code": parent, "items": [{"item_code": a, "qty": 2}]}).insert(ignore_permissions=True)
		price(parent, p)
		receive(a, p.warehouse, 1, p.company)
		frappe.db.set_value("Item", a, "allow_negative_stock", comp_flag)
		frappe.clear_document_cache("Item", a)
		return parent, a

	def test_helper_matches_erpnext_item_and_global(self):
		from erpnext.stock.stock_ledger import is_negative_stock_allowed

		a = make_item("DBX-NS-H")
		self.assertFalse(cartbuild.negative_allowed(a))
		frappe.db.set_value("Item", a, "allow_negative_stock", 1)
		frappe.clear_document_cache("Item", a)
		self.assertTrue(cartbuild.negative_allowed(a))
		self.assertEqual(cartbuild.negative_allowed(a), is_negative_stock_allowed(item_code=a))

	def test_warehouse_has_no_flag(self):
		self.assertFalse(frappe.get_meta("Warehouse").has_field("allow_negative_stock"))

	def test_bundle_component_item_flag_allows_short_stock(self):
		from daybox_adapter.api.errors import StockInsufficient

		parent, a = self.bundle(0)
		with self.assertRaises(StockInsufficient):
			cartbuild.recheck_after_lock([S.line(parent, 1)], self.profile)  # 2 needed, 1 on hand
		frappe.db.set_value("Item", a, "allow_negative_stock", 1)
		frappe.clear_document_cache("Item", a)
		cartbuild.recheck_after_lock([S.line(parent, 1)], self.profile)

	def test_catalogue_record_carries_item_flag(self):
		a, b = make_item("DBX-NS-C"), make_item("DBX-NS-D")
		frappe.db.set_value("Item", b, "allow_negative_stock", 1)
		rows = frappe.db.sql(f"select {catalogue.ITEM_FIELDS} from `tabItem` where name in (%s,%s)", (a, b), as_dict=True)
		recs = {r["item_code"]: r for r in catalogue.build_item_records(rows)}
		self.assertIs(recs[a]["allow_negative_stock"], False)
		self.assertIs(recs[b]["allow_negative_stock"], True)


if __name__ == "__main__":
	unittest.main()
