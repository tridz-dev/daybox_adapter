# SPDX-License-Identifier: GPL-3.0-only
"""exchange_submit: a return and a new sale, all or nothing, idempotent (W6).

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_exchange
"""

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, line, quote, uid
from daybox_adapter.tests.test_returns import Ret


class TestExchange(Ret):
	def parts(self, sold, new_lines, customer=None, mode="credit_note", extra_tenders=None, expected_total=None, expected_refund=None):
		rows = self.row_names(sold["invoice"])
		refund = sold["totals"]["payable_minor"]
		self.as_(C2)
		payable, _ = quote(new_lines, customer=customer)
		take = min(refund, payable)
		tenders = ([{"credit_note": "@return", "amount_minor": take}] if mode == "credit_note" else self.card(payable))
		if mode == "credit_note" and payable > take:
			tenders += extra_tenders or self.card(payable - take)
		rp = {"return_against": sold["invoice"], "rows": [{"row": rows[0], "qty": 1}], "refund_mode": mode, "reason_code": "damaged",
			"expected_refund_minor": refund if expected_refund is None else expected_refund,
			"refunds": [] if mode == "credit_note" else [{"mode_of_payment": "Card", "amount_minor": refund, "reference_no": "REFX01"}]}
		sp = {"cart": {"pos_profile": S.PROFILE, "lines": new_lines, **({"customer": customer} if customer else {})},
			"tenders": tenders, "expected_total_minor": payable if expected_total is None else expected_total}
		if customer:
			sp["customer"] = customer
		kw = dict(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, return_part=rp, sale_part=sp)
		return {**kw, "payload_hash": S.wire_hash(kw)}, refund, payable

	def test_exchange_net_by_credit_note_customer_pays_the_difference_and_replays(self):
		from daybox_adapter.api.returns import exchange_submit

		cust = S.new_customer("W6X")
		sold = self.sell([line("DBX-0007", 1)], customer=cust)
		kw, refund, payable = self.parts(sold, [line("DBX-0012", 1)], customer=cust)
		self.as_(C2)
		out = exchange_submit(**kw)
		self.assertFalse(out["replayed"])
		frappe.db.rollback()
		ret, new = frappe.get_doc("Sales Invoice", out["return"]["invoice"]), frappe.get_doc("Sales Invoice", out["sale"]["invoice"])
		self.assertEqual((ret.is_return, ret.return_against, new.is_return), (1, sold["invoice"], 0))
		self.assertEqual((ret.daybox_payload_hash, new.daybox_payload_hash), (new.daybox_payload_hash,) * 2)
		self.assertEqual(new.outstanding_amount, 0)
		self.assertEqual(out["settlement"]["credit_applied_minor"], min(refund, payable))
		self.as_(C2)
		again = exchange_submit(**kw)
		self.assertTrue(again["replayed"])
		self.assertEqual((again["return"]["invoice"], again["sale"]["invoice"]), (ret.name, new.name))
		from daybox_adapter.api.errors import IdempotencyKeyReused

		kw2 = {**kw, "sale_part": {**kw["sale_part"], "note": "changed"}}
		with self.assertRaises(IdempotencyKeyReused):
			exchange_submit(**{**kw2, "payload_hash": S.wire_hash(kw2)})

	def test_failure_of_the_sale_leaves_no_return(self):
		from daybox_adapter.api.returns import exchange_submit
		from daybox_adapter.api.errors import TotalsMismatch
		from daybox_adapter.api.returns import exchange_ids

		sold = self.sell([line("DBX-0007", 1)], customer=S.new_customer("W6F"))
		cust = frappe.db.get_value("Sales Invoice", sold["invoice"], "customer")
		kw, _, payable = self.parts(sold, [line("DBX-0012", 1)], customer=cust, expected_total=1)
		self.as_(C2)
		with self.assertRaises(TotalsMismatch):
			exchange_submit(**kw)
		frappe.db.rollback()
		r, s = exchange_ids(kw["request_id"])
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": ["in", [r, s]]}))
		self.assertFalse(frappe.db.exists("Sales Invoice", {"return_against": sold["invoice"], "docstatus": 1}))
		# the same request, corrected, goes through (nothing was half done)
		good, _, _ = self.parts(sold, [line("DBX-0012", 1)], customer=cust)
		self.as_(C2)
		self.assertFalse(exchange_submit(**good)["replayed"])

	def test_failure_of_the_return_creates_no_sale(self):
		from daybox_adapter.api.returns import exchange_submit
		from daybox_adapter.api.errors import TotalsMismatch
		from daybox_adapter.api.returns import exchange_ids

		sold = self.sell([line("DBX-0007", 1)], customer=S.new_customer("W6R"))
		cust = frappe.db.get_value("Sales Invoice", sold["invoice"], "customer")
		kw, _, _ = self.parts(sold, [line("DBX-0012", 1)], customer=cust, expected_refund=1)
		self.as_(C2)
		with self.assertRaises(TotalsMismatch):
			exchange_submit(**kw)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": ["in", list(exchange_ids(kw["request_id"]))]}))

	def test_gross_exchange_for_the_walk_in_customer(self):
		from daybox_adapter.api.returns import exchange_submit

		sold = self.sell([line("DBX-0007", 1)])
		kw, refund, payable = self.parts(sold, [line("DBX-0012", 1)], mode="original_tender")
		self.as_(C2)
		out = exchange_submit(**kw)
		self.assertEqual(out["settlement"]["refunded_minor"], refund)
		self.assertEqual(out["sale"]["paid_minor"], payable)

	def test_sale_failure_after_the_return_leaves_no_return_and_no_token_spent_and_a_stray_commit_is_caught(self):
		from unittest import mock

		from daybox_adapter.api import sale as sale_mod
		from daybox_adapter.api.errors import ValidationFailed
		from daybox_adapter.api.returns import exchange_ids, exchange_submit

		sold = self.sell([line("DBX-0007", 1)], customer=S.new_customer("W6S"))
		cust = frappe.db.get_value("Sales Invoice", sold["invoice"], "customer")

		def check_clean(kw):
			frappe.db.rollback()
			r, s = exchange_ids(kw["request_id"])
			self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": ["in", [r, s]]}))
			self.assertFalse(frappe.db.exists("Sales Invoice", {"return_against": sold["invoice"], "docstatus": 1}))
			self.assertFalse(frappe.db.exists("DayBox Audit Event", {"request_id": ["in", [r, s, kw["request_id"]]]}))

		# the sale part blows up after the return part succeeded
		kw, _, _ = self.parts(sold, [line("DBX-0012", 1)], customer=cust)
		self.as_(C2)

		def boom(**k):
			self.assertTrue(frappe.db.exists("Sales Invoice", {"daybox_request_id": exchange_ids(kw["request_id"])[0]}))  # return exists in-txn
			raise RuntimeError("injected")

		with mock.patch.object(sale_mod, "submit_sale", boom), self.assertRaises(ValidationFailed) as cm:
			exchange_submit(**kw)
		self.assertEqual(cm.exception.details["reason"], "internal")  # a bug, not retryable (review finding 3)
		check_clean(kw)

		# the sale part commits for real (raw SQL) in the middle: refused, and everything is still undone
		kw2, _, _ = self.parts(sold, [line("DBX-0012", 1)], customer=cust)
		self.as_(C2)

		def sneaky(**k):
			frappe.db.sql("commit")

		with mock.patch.object(sale_mod, "submit_sale", sneaky), self.assertRaises(ValidationFailed) as cm:
			exchange_submit(**kw2)
		self.assertEqual(cm.exception.details.get("native_exc"), "ExchangeTransactionBroken")
		check_clean(kw2)
		# commit/rollback are real again afterwards
		self.assertNotIn("commit", frappe.db.__dict__)
		self.assertNotIn("sql", frappe.db.__dict__)

	def test_paid_in_never_goes_negative_when_credit_exceeds_paid(self):
		from unittest import mock

		from daybox_adapter.api import common
		from daybox_adapter.api.returns import _exchange_result

		ret = {"totals": {"payable_minor": 500}, "refunded_minor": 0}
		sale = {"invoice": "X", "paid_minor": 300, "change_minor": 0}
		with mock.patch.object(frappe.db, "exists", return_value=True), mock.patch.object(frappe.db, "get_value", return_value=5000.0):
			self.assertEqual(_exchange_result("r", ret, sale, False)["settlement"]["paid_in_minor"], 0)
		with mock.patch.object(frappe.db, "exists", return_value=True), mock.patch.object(frappe.db, "get_value", return_value=100.0):
			self.assertEqual(_exchange_result("r", ret, sale, False)["settlement"]["paid_in_minor"], 300 - common.to_minor(100.0))

	def test_quote_is_the_refund_the_exchange_checks_not_the_per_unit_figure(self):
		"""Live 422 (X05): the client sent the per-unit refundable (123.90) while the server refunds the return document's
		rounded total (124.00). ``return_prepare`` with rows quotes the server's figure; that one passes the guard."""
		from daybox_adapter.api.errors import TotalsMismatch
		from daybox_adapter.api.returns import exchange_submit, return_prepare

		for code, qty in (("DBX-0006", 1), ("DBX-0011", 2)):  # 105 + 18% = 123.90; 2 x 85 + 18% = 200.60, one back = 100.30
			cust = S.new_customer("W6Q")
			sold = self.sell([line(code, qty)], customer=cust)
			rows = self.row_names(sold["invoice"])
			self.as_(C2)
			prep = return_prepare(sold["invoice"], rows=[{"row": rows[0], "qty": 1}])
			per_unit, quoted = prep["rows"][0]["refundable_per_unit_minor"], prep["quote"]["refund_minor"]
			self.assertNotEqual(per_unit, quoted, f"{code}: the case needs document rounding to differ")
			bad, _, _ = self.parts(sold, [line("DBX-0012", 1)], customer=cust, expected_refund=per_unit)
			self.as_(C2)
			with self.assertRaises(TotalsMismatch):
				exchange_submit(**bad)
			frappe.db.rollback()
			kw, _, _ = self.parts(sold, [line("DBX-0012", 1)], customer=cust, expected_refund=quoted)
			# the credit-note tender is what the return gives: the quote, capped by the new bill
			payable = kw["sale_part"]["expected_total_minor"]
			kw["sale_part"]["tenders"] = [{"credit_note": "@return", "amount_minor": min(quoted, payable)}] + (self.card(payable - quoted) if payable > quoted else [])
			kw.pop("payload_hash")
			kw["payload_hash"] = S.wire_hash(kw)
			self.as_(C2)
			out = exchange_submit(**kw)
			frappe.db.rollback()
			ret = frappe.get_doc("Sales Invoice", out["return"]["invoice"])
			self.assertEqual(abs(round((ret.rounded_total or ret.grand_total) * 100)), quoted)
