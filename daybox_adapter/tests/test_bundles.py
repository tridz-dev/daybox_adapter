# SPDX-License-Identifier: GPL-3.0-only
"""Product Bundle lines (DEVIATIONS 73): catalogue exposure, packed rows, Bin locks. Rolled back.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_bundles -v
"""

import unittest

import frappe

from daybox_adapter.api import cartbuild, catalogue
from daybox_adapter.tests import support as S
from daybox_adapter.tests.test_serial_batch import Base, make_item, price, receive


class TestBundles(Base):
	def make_bundle(self, serial_component=False):
		p = self.profile
		a, b = make_item("DBX-BD-A"), make_item("DBX-BD-B", **({"has_serial_no": 1} if serial_component else {}))
		parent = make_item("DBX-BD-PARENT", is_stock_item=0)
		frappe.get_doc({"doctype": "Product Bundle", "new_item_code": parent,
			"items": [{"item_code": a, "qty": 2}, {"item_code": b, "qty": 1}]}).insert(ignore_permissions=True)
		price(parent, p)
		receive(a, p.warehouse, 10, p.company)
		if not serial_component:
			receive(b, p.warehouse, 10, p.company)
		return parent, a, b

	def test_catalogue_exposes_components_and_flags(self):
		parent, a, b = self.make_bundle()
		rows = frappe.db.sql(f"select {catalogue.ITEM_FIELDS} from `tabItem` where name in (%s,%s)", (parent, a), as_dict=True)
		recs = {r["item_code"]: r for r in catalogue.build_item_records(rows)}
		self.assertTrue(recs[parent]["is_product_bundle"])
		self.assertEqual([(c["item_code"], c["qty"]) for c in recs[parent]["bundle_items"]], [(a, 2.0), (b, 1.0)])
		self.assertFalse(recs[a]["is_product_bundle"])
		self.assertIn("has_serial_no", recs[a])
		self.assertIn("has_batch_no", recs[a])

	def test_bundle_line_gets_packed_items(self):
		parent, a, b = self.make_bundle()
		doc = self.build([S.line(parent, 3)])
		from erpnext.stock.doctype.packed_item.packed_item import make_packing_list

		make_packing_list(doc)
		packed = {r.item_code: r.qty for r in doc.packed_items}
		self.assertEqual(packed, {a: 6, b: 3})
		self.assertEqual(len(doc.items), 1)
		self.assertEqual(sorted(cartbuild.bundle_components(parent), key=lambda c: c["item_code"])[0]["item_code"], a)

	def test_bin_lock_includes_components(self):
		parent, a, b = self.make_bundle()
		seen = []
		orig = frappe.db.sql
		frappe.db.sql = lambda q, v=None, *x, **k: (seen.append(v), orig(q, v, *x, **k))[1]
		try:
			cartbuild.lock_bins([S.line(parent, 1)], self.profile)
		finally:
			frappe.db.sql = orig
		self.assertEqual({v[0] for v in seen if isinstance(v, (tuple, list)) and v and v[0] in (a, b)}, {a, b})

	def test_serial_component_refused(self):
		parent, a, b = self.make_bundle(serial_component=True)
		self.refused([S.line(parent, 1)], "bundle_serial_batch_unsupported")


if __name__ == "__main__":
	unittest.main()


class TestBundleRecheck(Base):
	def test_bundle_component_stock_is_checked_and_scan_uses_new_item_code(self):
		from daybox_adapter.api.errors import StockInsufficient

		p = self.profile
		a, b = make_item("DBX-BR-A"), make_item("DBX-BR-B")
		parent = make_item("DBX-BR-PARENT", is_stock_item=0)
		pb = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": parent, "items": [{"item_code": a, "qty": 2}, {"item_code": b, "qty": 1}]})
		pb.insert(ignore_permissions=True)
		price(parent, p)
		receive(a, p.warehouse, 3, p.company)
		receive(b, p.warehouse, 10, p.company)
		lines = [S.line(parent, 1)]
		cartbuild.recheck_after_lock(lines, p)  # 2 of A needed, 3 on hand
		with self.assertRaises(StockInsufficient):
			cartbuild.recheck_after_lock([S.line(parent, 2)], p)  # 4 of A needed
		# the serial scan finds the component through new_item_code even when the bundle is named differently
		frappe.db.set_value("Item", b, "has_serial_no", 1)
		frappe.get_cached_doc("Item", b).clear_cache() if hasattr(frappe.get_cached_doc("Item", b), "clear_cache") else None
		frappe.clear_document_cache("Item", b)
		with self.assertRaises(Exception) as cm:
			cartbuild.check_lines(lines, p, False)
		self.assertEqual(getattr(cm.exception, "details", {}).get("reason"), "bundle_serial_batch_unsupported")
