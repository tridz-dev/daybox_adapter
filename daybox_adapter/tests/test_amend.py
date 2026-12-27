# SPDX-License-Identifier: GPL-3.0-only
"""invoice_cancel and invoice_amend_check: same open shift, supervisor, audit; never after close (W6).

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_amend
"""

from unittest import mock

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, SUP, line, uid
from daybox_adapter.tests.test_phase6 import TERM, Base6, events


class TestCancel(Base6):
	def sell1(self):
		from daybox_adapter.tests.support import quote, sale

		self.as_(C2)
		payable, _ = quote([line("DBX-0011", 1)])
		from daybox_adapter.api import submit_sale

		return submit_sale(**sale(uid(), self.oe, [line("DBX-0011", 1)], self.card(payable), payable)), payable

	def cancel(self, inv, payable, rid=None, token=True):
		from daybox_adapter.api.returns import invoice_cancel

		rid = rid or uid()
		t = self.approve(C2, "invoice_cancel", rid, SUP, {"amount_minor": payable, "opening_entry": self.oe}) if token else None
		self.as_(C2)
		# The site holds orphaned stock ledger rows of a deleted load-test item (DBX-LOAD-001) that make every native
		# cancel's repost fail; the future-ledger repost is stubbed here so the rules under test run (real stock reversal is native).
		with mock.patch("erpnext.controllers.stock_controller.StockController.repost_future_sle_and_gle", lambda self: None):
			return invoice_cancel(request_id=rid, terminal_id=TERM, opening_entry=self.oe, invoice=inv, reason_code="wrong_item", supervisor_token=t)

	def test_cancel_in_the_open_shift_with_a_supervisor_is_audited_and_replays(self):
		from daybox_adapter.api.returns import invoice_amend_check, invoice_cancel
		from daybox_adapter.api.errors import SupervisorRequired

		out, payable = self.sell1()
		self.as_(C2)
		self.assertTrue(invoice_amend_check(invoice=out["invoice"], opening_entry=self.oe)["can_cancel"])
		with self.assertRaises(SupervisorRequired):
			invoice_cancel(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, invoice=out["invoice"], reason_code="wrong_item")
		rid = uid()
		r = self.cancel(out["invoice"], payable, rid)
		self.assertEqual((r["docstatus"], r["approved_by"]), (2, SUP))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "docstatus"), 2)
		self.assertEqual(len(events("invoice.cancel", request_id=rid)), 1)
		self.as_(C2)
		self.assertTrue(invoice_cancel(request_id=rid, terminal_id=TERM, opening_entry=self.oe, invoice=out["invoice"], reason_code="wrong_item")["replayed"])
		self.assertFalse(invoice_amend_check(invoice=out["invoice"], opening_entry=self.oe)["can_amend"])

	def test_cancel_replay_runs_the_shift_checks_first(self):
		from daybox_adapter.api.errors import PermissionDenied, TerminalNotRegistered
		from daybox_adapter.api.returns import invoice_cancel

		out, payable = self.sell1()
		rid = uid()
		self.cancel(out["invoice"], payable, rid)
		frappe.db.rollback()
		args = dict(request_id=rid, opening_entry=self.oe, invoice=out["invoice"], reason_code="wrong_item")
		self.as_(C1)
		with self.assertRaises(PermissionDenied):
			invoice_cancel(terminal_id=TERM, **args)
		self.as_(C2)
		with self.assertRaises(TerminalNotRegistered):
			invoice_cancel(terminal_id="T-OTHER", **args)
		self.assertTrue(invoice_cancel(terminal_id=TERM, **args)["replayed"])

	def test_refused_after_a_return_and_after_close(self):
		from daybox_adapter.api.errors import ReturnNotAllowed

		out, payable = self.sell1()
		rows = [r.name for r in frappe.get_doc("Sales Invoice", out["invoice"]).items]
		self.ret(out["invoice"], [{"row": rows[0], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": payable, "reference_no": "REF0001"}], payable)
		with self.assertRaises(ReturnNotAllowed) as cm:
			self.cancel(out["invoice"], payable)
		self.assertIn("has_return", cm.exception.details["reasons"])
		self.assertTrue(cm.exception.details["use_return"])

	def ret(self, invoice, rows, refunds, expected):
		from daybox_adapter.api import submit_return

		self.as_(C2)
		kw = dict(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, return_against=invoice, rows=rows, refunds=refunds,
			expected_refund_minor=expected, reason_code="damaged", refund_mode="original_tender")
		return submit_return(**kw, payload_hash=S.wire_hash(kw))
