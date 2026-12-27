# SPDX-License-Identifier: GPL-3.0-only
"""Serial and batch lines (DEVIATIONS 73). Everything is created inside the test transaction and rolled back.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_serial_batch -v
"""

import unittest

import frappe
from frappe.utils import add_days, nowdate

from daybox_adapter.api import cartbuild
from daybox_adapter.api.errors import DayBoxError
from daybox_adapter.tests import support as S


def make_item(code, **kw):
	if frappe.db.exists("Item", code):
		return code
	d = frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": "All Item Groups", "stock_uom": "Nos",
		"is_stock_item": 1, "is_sales_item": 1, **kw})
	d.insert(ignore_permissions=True)
	return code


def price(code, profile, rate=100):
	frappe.get_doc({"doctype": "Item Price", "item_code": code, "price_list": profile.selling_price_list, "price_list_rate": rate,
		"selling": 1, "currency": frappe.db.get_value("Price List", profile.selling_price_list, "currency")}).insert(ignore_permissions=True)


def receive(code, wh, qty, company, serials=None, batch=None):
	row = {"item_code": code, "t_warehouse": wh, "qty": qty, "basic_rate": 50, "use_serial_batch_fields": 1}
	if serials:
		row["serial_no"] = "\n".join(serials)
	if batch:
		row["batch_no"] = batch
	se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Receipt", "company": company, "items": [row]})
	se.insert(ignore_permissions=True)
	se.submit()


class Base(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()

	def setUp(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		self.profile = S.profile_doc()

	def tearDown(self):
		frappe.db.rollback()

	def build(self, lines, **kw):
		return cartbuild.build_invoice({"lines": lines}, self.profile, {"customer": None}, kw.get("is_sup", False), for_preview=True)

	def refused(self, lines, reason):
		with self.assertRaises(DayBoxError) as cm:
			self.build(lines)
		self.assertEqual(cm.exception.details.get("reason"), reason, cm.exception.details)


class TestSerialBatch(Base):
	def test_serial_line_builds_and_submits(self):
		p = self.profile
		code = make_item("DBX-SB-SER", has_serial_no=1)
		price(code, p)
		receive(code, p.warehouse, 2, p.company, serials=["DBX-SB-SER-1", "DBX-SB-SER-2"])
		doc = self.build([S.line(code, 1, serial_nos=["DBX-SB-SER-1"])])
		self.assertEqual(doc.items[0].serial_no, "DBX-SB-SER-1")
		self.assertTrue(doc.items[0].use_serial_batch_fields)

	def test_serial_refusals(self):
		p = self.profile
		code = make_item("DBX-SB-SER2", has_serial_no=1)
		price(code, p)
		receive(code, p.warehouse, 2, p.company, serials=["DBX-SB-S2-1", "DBX-SB-S2-2"])
		self.refused([S.line(code, 1)], "serial_required")
		self.refused([S.line(code, 2, serial_nos=["DBX-SB-S2-1"])], "serial_count")
		self.refused([S.line(code, 2, serial_nos=["DBX-SB-S2-1", "DBX-SB-S2-1"])], "serial_count")
		self.refused([S.line(code, 1, serial_nos=["NOPE"])], "serial_not_found")
		self.refused([S.line(code, 1, lid="a", serial_nos=["DBX-SB-S2-1"]), S.line(code, 1, lid="b", serial_nos=["DBX-SB-S2-1"])], "serial_duplicate")
		self.refused([S.line(code, 1, serial_nos="DBX-SB-S2-1")], "serial_nos")
		frappe.db.set_value("Serial No", "DBX-SB-S2-2", "warehouse", "Finished Goods - DBX")
		self.refused([S.line(code, 1, serial_nos=["DBX-SB-S2-2"])], "serial_wrong_warehouse")
		frappe.db.set_value("Serial No", "DBX-SB-S2-2", {"warehouse": None, "status": "Delivered"})
		self.refused([S.line(code, 1, serial_nos=["DBX-SB-S2-2"])], "serial_not_available")

	def test_serial_on_plain_item_refused(self):
		code = make_item("DBX-SB-PLAIN")
		price(code, self.profile)
		self.refused([S.line(code, 1, serial_nos=["x"])], "serial_not_tracked")
		self.refused([S.line(code, 1, batch_no="x")], "batch_not_tracked")

	def _parked(self, serial, pid="PK-DBX-RSV"):
		import json

		d = frappe.new_doc("DayBox Parked Bill")
		# an open shift of the caller on T-RSV (raw row, rolled back with the test): a parked bill holds its serial only on a live
		# shift, and a sale may skip only its own terminal's bills of that shift
		frappe.db.sql("insert into `tabPOS Opening Entry` (name, status, docstatus, user, daybox_terminal_id, pos_profile, "
			"period_start_date) values ('DBX-RSV-OE', 'Open', 1, 'Administrator', 'T-RSV', %s, now())", (self.profile.name,))
		self.addCleanup(lambda: (frappe.db.sql("delete from `tabPOS Opening Entry` where name='DBX-RSV-OE'"), frappe.db.commit()))
		d.update({"park_id": pid, "request_id": pid, "terminal_id": "T-RSV", "opening_entry": "DBX-RSV-OE", "status": "parked", "cashier": "Administrator",
			"payload": json.dumps({"lines": [{"item_code": "x", "qty": 1, "serial_nos": [serial]}]}), "payload_hash": "h", "parked_at": frappe.utils.now_datetime()})
		d.flags.ignore_permissions = True
		d.insert()

	def test_serial_reserved_on_parked_bill(self):
		p = self.profile
		code = make_item("DBX-SB-RSV", has_serial_no=1)
		price(code, p)
		receive(code, p.warehouse, 3, p.company, serials=["DBX-RSV-1", "DBX-RSV-2", "DBX-RSV-3"])
		self._parked("DBX-RSV-1")
		self.refused([S.line(code, 1, serial_nos=["DBX-RSV-1"])], "serial_reserved")
		self.assertEqual(self.build([S.line(code, 1, serial_nos=["DBX-RSV-2"])]).items[0].serial_no, "DBX-RSV-2")
		# the bill this sale recalls does not block it, only from its own terminal and shift (the client's id is checked)
		doc = cartbuild.build_invoice({"lines": [S.line(code, 1, serial_nos=["DBX-RSV-1"])], "park_id": "PK-DBX-RSV"}, p,
			{"customer": None, "terminal_id": "T-RSV"}, False, for_preview=True)
		self.assertEqual(doc.items[0].serial_no, "DBX-RSV-1")
		with self.assertRaises(DayBoxError) as cm:
			cartbuild.build_invoice({"lines": [S.line(code, 1, serial_nos=["DBX-RSV-1"])], "park_id": "PK-DBX-RSV"}, p,
				{"customer": None, "terminal_id": "T-OTHER"}, False, for_preview=True)
		self.assertEqual(cm.exception.details.get("reason"), "serial_reserved")

	def test_line_note_and_bill_note(self):
		p = self.profile
		code = make_item("DBX-SB-NOTE")
		price(code, p)
		doc = cartbuild.build_invoice({"lines": [S.line(code, 1, note="  gift wrap ")]}, p, {"customer": None, "note": "bill remark"}, False, for_preview=True)
		self.assertEqual((doc.items[0].description, doc.remarks), ("gift wrap", "bill remark"))
		self.refused([S.line(code, 1, note="x" * 501)], "line_note")
		self.refused([S.line(code, 1, note=5)], "line_note")


	def test_batch_line(self):
		p = self.profile
		code = make_item("DBX-SB-BAT", has_batch_no=1, create_new_batch=1)
		price(code, p)
		for b, exp in (("DBX-SB-B1", None), ("DBX-SB-B2", add_days(nowdate(), -1))):
			frappe.get_doc({"doctype": "Batch", "batch_id": b, "item": code, "expiry_date": exp}).insert(ignore_permissions=True)
		receive(code, p.warehouse, 5, p.company, batch="DBX-SB-B1")
		doc = self.build([S.line(code, 3, batch_no="DBX-SB-B1")])
		self.assertEqual(doc.items[0].batch_no, "DBX-SB-B1")
		self.refused([S.line(code, 1)], "batch_required")
		self.refused([S.line(code, 1, batch_no="NOPE")], "batch_not_found")
		self.refused([S.line(code, 1, batch_no="DBX-SB-B2")], "batch_expired")
		with self.assertRaises(DayBoxError) as cm:
			self.build([S.line(code, 6, batch_no="DBX-SB-B1")])
		self.assertEqual(cm.exception.details.get("reason"), "batch_qty")
		frappe.db.set_value("Batch", "DBX-SB-B1", "disabled", 1)
		self.refused([S.line(code, 1, batch_no="DBX-SB-B1")], "batch_disabled")


if __name__ == "__main__":
	unittest.main()


class TestRecheckAfterLock(Base):
	"""The early check passes, then another till sells the serial / the stock before our Bin lock: the re-check after
	``lock_bins`` must refuse. Sequential stand-in for the two-session race (both sessions share one DB transaction here)."""

	def test_serial_sold_between_early_check_and_lock(self):
		p = self.profile
		code = make_item("DBX-SB-RACE", has_serial_no=1)
		price(code, p)
		receive(code, p.warehouse, 1, p.company, serials=["DBX-SB-RACE-1"])
		lines = [S.line(code, 1, serial_nos=["DBX-SB-RACE-1"])]
		cartbuild.check_lines(lines, p, False)  # early check passes
		cartbuild.lock_bins(lines, p)
		cartbuild.recheck_after_lock(lines, p)  # still available under the lock
		frappe.db.set_value("Serial No", "DBX-SB-RACE-1", {"warehouse": None, "status": "Delivered"})  # the winner committed
		with self.assertRaises(DayBoxError) as cm:
			cartbuild.recheck_after_lock(lines, p)
		self.assertEqual(cm.exception.details.get("reason"), "serial_not_available")

	def test_batch_quantity_taken_between_early_check_and_lock(self):
		p = self.profile
		code = make_item("DBX-SB-RACEB", has_batch_no=1, create_new_batch=1)
		price(code, p)
		frappe.get_doc({"doctype": "Batch", "batch_id": "DBX-SB-RB1", "item": code}).insert(ignore_permissions=True)
		receive(code, p.warehouse, 2, p.company, batch="DBX-SB-RB1")
		lines = [S.line(code, 2, batch_no="DBX-SB-RB1")]
		cartbuild.recheck_after_lock(lines, p)
		frappe.db.set_value("Batch", "DBX-SB-RB1", "disabled", 1)  # stand-in for the winner emptying the batch
		with self.assertRaises(DayBoxError):
			cartbuild.recheck_after_lock(lines, p)
