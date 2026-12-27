# SPDX-License-Identifier: GPL-3.0-only
"""Script reports over DayBox Payment Attempt and DayBox Bill Send (parity 04 row 105 / 06 row 105): columns, filters, CSV export.
Rows are inserted inside each test and rolled back."""

import csv
import io
import json
import unittest

import frappe
from frappe.utils import add_days, today

from daybox_adapter.daybox_adapter.report.daybox_bill_sends.daybox_bill_sends import execute as bills_execute
from daybox_adapter.daybox_adapter.report.daybox_payment_attempts.daybox_payment_attempts import execute as pay_execute
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import uid


class ReportBase(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		for mod in ("daybox_payment_attempts", "daybox_bill_sends"):  # registers the Report rows, as migrate would
			frappe.reload_doc("daybox_adapter", "report", mod)
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		self.tag = uid()[:10]

	def add(self, dt, **kw):
		d = frappe.new_doc(dt)
		d.update(kw)
		d.flags.ignore_permissions = True
		d.flags.ignore_links = True
		d.insert()
		return d

	def csv_rows(self, report, filters):
		from frappe.desk.query_report import export_query

		frappe.local.form_dict.update({"report_name": report, "file_format_type": "CSV", "visible_idx": json.dumps([]),
			"filters": json.dumps(filters), "include_indentation": 0})
		export_query()
		text = frappe.response["filecontent"]
		text = text.decode() if isinstance(text, bytes) else text
		return list(csv.reader(io.StringIO(text)))


class TestPaymentAttemptsReport(ReportBase):
	def mk(self, n, **kw):
		return self.add("DayBox Payment Attempt", attempt_id=f"rp-{self.tag}-{n}", request_id=f"rq-{self.tag}-{n}", amount=10 + n,
			mode_of_payment=kw.pop("mode_of_payment", "Cash"), state=kw.pop("state", "created"), **kw)

	def run_report(self, **f):
		cols, data = pay_execute(f)
		return cols, [r for r in data if r.attempt_id.startswith(f"rp-{self.tag}-")]

	def test_columns(self):
		cols, _ = pay_execute({})
		self.assertEqual([c["fieldname"] for c in cols][:6], ["creation", "attempt_id", "request_id", "opening_entry", "mode_of_payment", "amount"])
		self.assertIn("state", [c["fieldname"] for c in cols])

	def test_filters(self):
		self.mk(1, state="approved")
		self.mk(2, state="declined")
		self.mk(3, state="approved", mode_of_payment="Wire Transfer")
		self.assertEqual(len(self.run_report()[1]), 3)
		self.assertEqual(len(self.run_report(state="approved")[1]), 2)
		self.assertEqual([r.attempt_id for r in self.run_report(state="declined")[1]], [f"rp-{self.tag}-2"])
		self.assertEqual(len(self.run_report(mode_of_payment="Wire Transfer")[1]), 1)
		self.assertEqual(len(self.run_report(from_date=today(), to_date=today())[1]), 3)
		self.assertEqual(self.run_report(from_date=add_days(today(), 1))[1], [])
		self.assertEqual(self.run_report(to_date=add_days(today(), -1))[1], [])

	def test_pos_profile_filter(self):
		oe = frappe.get_all("POS Opening Entry", fields=["name", "pos_profile"], limit=1)
		if not oe:
			self.skipTest("no POS Opening Entry on the site")
		self.mk(1, opening_entry=oe[0].name)
		self.mk(2)
		self.assertEqual([r.attempt_id for r in self.run_report(pos_profile=oe[0].pos_profile)[1]], [f"rp-{self.tag}-1"])
		self.assertEqual(self.run_report(pos_profile="No Such Profile")[1], [])

	def test_csv_export(self):
		self.mk(1, state="approved")
		table = self.csv_rows("DayBox Payment Attempts", {"state": "approved", "from_date": today(), "to_date": today()})
		self.assertIn("Attempt ID", table[0])
		self.assertTrue(any(f"rp-{self.tag}-1" in row for row in table[1:]))


class TestBillSendsReport(ReportBase):
	def mk(self, n, **kw):
		return self.add("DayBox Bill Send", send_id=f"bs-{self.tag}-{n}", request_id=f"rq-{self.tag}-{n}", invoice=f"SINV-{self.tag}", recipient=f"x{n}@example.com",
			channel=kw.pop("channel", "email"), source=kw.pop("source", "manual"), status=kw.pop("status", "sent"), **kw)

	def run_report(self, **f):
		cols, data = bills_execute(f)
		return cols, [r for r in data if r.send_id.startswith(f"bs-{self.tag}-")]

	def test_columns(self):
		cols, _ = bills_execute({})
		self.assertEqual([c["fieldname"] for c in cols][:5], ["creation", "send_id", "request_id", "invoice", "channel"])
		self.assertIn("status", [c["fieldname"] for c in cols])

	def test_filters(self):
		self.mk(1, channel="email", status="sent")
		self.mk(2, channel="sms", status="failed")
		self.mk(3, channel="whatsapp", status="queued", source="auto")
		self.assertEqual(len(self.run_report()[1]), 3)
		self.assertEqual([r.send_id for r in self.run_report(channel="sms")[1]], [f"bs-{self.tag}-2"])
		self.assertEqual([r.send_id for r in self.run_report(status="queued")[1]], [f"bs-{self.tag}-3"])
		self.assertEqual(len(self.run_report(source="manual")[1]), 2)
		self.assertEqual(len(self.run_report(from_date=today(), to_date=today())[1]), 3)
		self.assertEqual(self.run_report(from_date=add_days(today(), 1))[1], [])
		self.assertEqual(self.run_report(to_date=add_days(today(), -1))[1], [])

	def test_csv_export(self):
		self.mk(1)
		table = self.csv_rows("DayBox Bill Sends", {"channel": "email", "from_date": today(), "to_date": today()})
		self.assertIn("Send ID", table[0])
		self.assertTrue(any(f"bs-{self.tag}-1" in row for row in table[1:]))
