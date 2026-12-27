# SPDX-License-Identifier: GPL-3.0-only
"""recent_sales, return_prepare, submit_return, credit notes as tenders, loyalty on returns, on the real site."""

import unittest

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, PROFILE, SUP, conf_override, line, quote, sale, uid
from daybox_adapter.tests.test_review_fixes import Base


class Ret(Base):
	def sell(self, lines, mode_split=None, customer=None, **cart):
		"""A committed sale; returns the sale result. Paid by card unless mode_split = [(mode, minor)]."""
		self.as_(C2)
		payable, _ = quote(lines, customer=customer, **cart)
		tenders = self.card(payable) if not mode_split else [{"mode_of_payment": m, "amount_minor": a} for m, a in mode_split]
		if mode_split:
			tenders[-1]["amount_minor"] = payable - sum(a for _, a in mode_split[:-1])
		return self.submit(sale(uid(), self.oe, lines, tenders, payable, customer=customer, **cart))

	def row_names(self, invoice):
		frappe.db.rollback()
		return [r.name for r in frappe.get_doc("Sales Invoice", invoice).items]

	def ret(self, invoice, rows, refunds, expected, reason="damaged", mode="original_tender", remarks=None, user=C2, rid=None):
		from daybox_adapter.api import submit_return

		self.as_(user)
		kw = dict(request_id=rid or uid(), terminal_id="T-9", opening_entry=self.oe, return_against=invoice, rows=rows, refunds=refunds,
			expected_refund_minor=expected, reason_code=reason, remarks=remarks, refund_mode=mode)
		return submit_return(**kw, payload_hash=S.wire_hash(kw))


class TestRecentSales(Ret):
	def test_filters_and_paging(self):
		from daybox_adapter.api import recent_sales

		a = self.sell([line("DBX-0012", 1)], customer="DBX T Loyal")
		b = self.sell([line("DBX-0009", 2)], customer="DBX T Plain")
		self.as_(C2)
		r = recent_sales()
		names = [s["invoice"] for s in r["sales"]]
		self.assertEqual(names[:2], [b["invoice"], a["invoice"]])  # newest first
		self.assertEqual(recent_sales(number=a["invoice"][-5:])["sales"][0]["invoice"], a["invoice"])
		self.assertEqual([s["invoice"] for s in recent_sales(customer="DBX T Plain")["sales"]][:1], [b["invoice"]])
		self.assertEqual(recent_sales(mobile="98765 43210")["sales"][0]["invoice"], a["invoice"])
		self.assertEqual(recent_sales(mobile="9876543210")["sales"][0]["customer_name"], "DBX T Loyal")
		pay_b = b["totals"]["payable_minor"]
		got = [s["invoice"] for s in recent_sales(amount_min_minor=pay_b, amount_max_minor=pay_b)["sales"]]
		self.assertIn(b["invoice"], got)
		self.assertNotIn(a["invoice"], got)
		today = frappe.utils.nowdate()
		self.assertTrue(recent_sales(date_from=today, date_to=today)["sales"])
		self.assertEqual(recent_sales(date_to="2020-01-01")["sales"], [])
		p1 = recent_sales(limit=1)
		self.assertTrue(p1["has_more"])
		p2 = recent_sales(limit=1, cursor=p1["next_cursor"])
		self.assertNotEqual(p1["sales"][0]["invoice"], p2["sales"][0]["invoice"])
		self.assertTrue(recent_sales(status="paid")["sales"])
		self.assertEqual(recent_sales(status="return")["sales"], [])
		first = recent_sales()["sales"][0]
		self.assertTrue(first["returnable"])
		self.assertEqual(first["cashier"], C2)
		self.as_(C1)  # another cashier sees none of these in scope=profile
		seen = recent_sales(scope="profile", pos_profile=PROFILE, limit=100)["sales"]
		self.assertTrue(all(s["cashier"] == C1 for s in seen))
		self.assertNotIn(a["invoice"], [s["invoice"] for s in seen])
		self.as_(SUP)
		self.assertIn(a["invoice"], [s["invoice"] for s in recent_sales(scope="profile", pos_profile=PROFILE, limit=100)["sales"]])


class TestReturns(Ret):
	def test_full_return_refunds_exactly_the_payable_and_restocks(self):
		from daybox_adapter.api import return_prepare

		before = frappe.db.get_value("Bin", {"item_code": "DBX-0009", "warehouse": S.WH}, "actual_qty")
		sold = self.sell([line("DBX-0009", 2), line("DBX-0012", 1, "L2")], [("Cash", 5000), ("Card", 0)])
		rows = self.row_names(sold["invoice"])
		self.as_(C2)
		prep = return_prepare(invoice=sold["invoice"], rows=[{"row": r, "qty": q} for r, q in zip(rows, (2, 1), strict=True)])
		self.assertTrue(prep["returnable"])
		self.assertEqual(prep["quote"]["refund_minor"], sold["totals"]["payable_minor"])
		self.assertEqual({t["mode_of_payment"]: t["net_of_change_minor"] for t in prep["original_tenders"]},
			{"Cash": 5000, "Card": sold["totals"]["payable_minor"] - 5000})
		self.assertTrue(prep["refund_policy"]["reasons"])
		pay = sold["totals"]["payable_minor"]
		refunds = [{"mode_of_payment": "Cash", "amount_minor": 5000}, {"mode_of_payment": "Card", "amount_minor": pay - 5000, "reference_no": "RRN1"}]
		out = self.ret(sold["invoice"], [{"row": r, "qty": q} for r, q in zip(rows, (2, 1), strict=True)], refunds, pay)
		self.assertEqual((out["refunded_minor"], out["totals"]["payable_minor"]), (pay, -pay))
		frappe.db.rollback()
		inv = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((inv.is_return, inv.return_against, inv.daybox_return_reason, inv.owner), (1, sold["invoice"], "damaged", C2))
		self.assertEqual(frappe.db.get_value("Sales Invoice", sold["invoice"], "status"), "Credit Note Issued")
		self.assertEqual(inv.status, "Return")  # the submitted return carries its computed status, never "Draft"
		self.assertEqual(frappe.db.get_value("Bin", {"item_code": "DBX-0009", "warehouse": S.WH}, "actual_qty"), before)
		self.as_(C2)
		self.assertEqual(return_prepare(invoice=sold["invoice"])["reason_not_returnable"], "fully_returned")

	def test_partial_returns_with_bill_discount_sum_to_the_original_and_the_last_takes_the_remainder(self):
		from daybox_adapter.api.errors import ReturnCapExceeded

		sold = self.sell([line("DBX-0007", 2), line("DBX-0009", 1, "L2")], additional_discount_amount_minor=2000)
		pay = sold["totals"]["payable_minor"]
		rows = self.row_names(sold["invoice"])
		self.as_(C2)
		from daybox_adapter.api import return_prepare

		q1 = return_prepare(invoice=sold["invoice"], rows=[{"row": rows[0], "qty": 1}])["quote"]["refund_minor"]
		self.assertTrue(0 < q1 < pay)
		r1 = self.ret(sold["invoice"], [{"row": rows[0], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": q1, "reference_no": "REF0011"}], q1)
		self.assertEqual(r1["refunded_minor"], q1)
		q2 = return_prepare(invoice=sold["invoice"], rows=[{"row": rows[0], "qty": 1}, {"row": rows[1], "qty": 1}])["quote"]["refund_minor"]
		r2 = self.ret(sold["invoice"], [{"row": rows[0], "qty": 1}, {"row": rows[1], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": q2, "reference_no": "REF0012"}], q2)
		self.assertEqual(q1 + r2["refunded_minor"], pay)  # sums to what the original charged
		with self.assertRaises(ReturnCapExceeded):
			self.ret(sold["invoice"], [{"row": rows[0], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": 1, "reference_no": "REF0013"}], 1)

	def test_rows_caps_and_tenders_are_enforced_on_the_server(self):
		from daybox_adapter.api.errors import (RefundTenderInvalid, ReturnCapExceeded, ReturnNotAllowed, SupervisorRequired,
			TotalsMismatch, ValidationFailed)

		sold = self.sell([line("DBX-0012", 2)], [("Cash", 5000), ("Card", 0)])
		pay = sold["totals"]["payable_minor"]
		rows = self.row_names(sold["invoice"])
		half = pay // 2
		R = [{"row": rows[0], "qty": 1}]
		with self.assertRaises(ReturnNotAllowed) as cm:  # a row that is not on the original
			self.ret(sold["invoice"], [{"row": "nosuchrow", "qty": 1}], [], 0)
		self.assertEqual(cm.exception.details["reason"], "row_not_on_original")
		with self.assertRaises(ReturnCapExceeded):
			self.ret(sold["invoice"], [{"row": rows[0], "qty": 3}], [], 0)
		with self.assertRaises(ValidationFailed):
			self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half, "reference_no": "REFX01"}], half, reason="not_a_reason")
		with self.assertRaises(ValidationFailed) as cm:  # a reason that needs a note
			self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half, "reference_no": "REFX01"}], half, reason="other")
		self.assertEqual(cm.exception.details["reason"], "remarks")
		with self.assertRaises(TotalsMismatch):
			self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half + 1, "reference_no": "REFX01"}], half + 1)
		with self.assertRaises(RefundTenderInvalid) as cm:  # sums must match the refund
			self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half - 1, "reference_no": "REFX01"}], half)
		self.assertEqual(cm.exception.details["reason"], "sum")
		with self.assertRaises(RefundTenderInvalid) as cm:  # UPI did not pay this sale
			self.ret(sold["invoice"], R, [{"mode_of_payment": "UPI", "amount_minor": half, "reference_no": "REFX01"}], half)
		self.assertEqual(cm.exception.details["reason"], "not_original")
		with self.assertRaises(RefundTenderInvalid) as cm:  # cash refund above the cash that was taken, net of change
			self.ret(sold["invoice"], R, [{"mode_of_payment": "Cash", "amount_minor": half}], half)
		self.assertEqual(cm.exception.details["reason"], "exceeds_paid")
		with self.assertRaises(RefundTenderInvalid) as cm:  # a non-cash refund needs a reference
			self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half}], half)
		self.assertEqual(cm.exception.details["reason"], "reference_required")
		with self.assertRaises(SupervisorRequired):  # another tender is a supervisor decision
			self.ret(sold["invoice"], R, [{"mode_of_payment": "UPI", "amount_minor": half, "reference_no": "REFU01"}], half, mode="other_tender")
		with conf_override(daybox_return_supervisor_over_minor=half - 10):
			with self.assertRaises(SupervisorRequired):
				self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half, "reference_no": "REFX01"}], half)
		rid = uid()
		ok = self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half, "reference_no": "REFX01"}], half, rid=rid)
		again = self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half, "reference_no": "REFX01"}], half, rid=rid)
		self.assertTrue(again["replayed"])
		self.assertEqual(ok["invoice"], again["invoice"])
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sales Invoice", {"return_against": sold["invoice"], "docstatus": 1}), 1)
		from daybox_adapter.api.errors import IdempotencyKeyReused

		with self.assertRaises(IdempotencyKeyReused):
			self.ret(sold["invoice"], R, [{"mode_of_payment": "Card", "amount_minor": half, "reference_no": "REFY01"}], half, rid=rid)

	def test_the_return_window_applies_to_a_cashier_not_a_supervisor(self):
		from daybox_adapter.api import return_prepare

		sold = self.sell([line("DBX-0012", 1)])
		frappe.db.set_value("Sales Invoice", sold["invoice"], "posting_date", frappe.utils.add_days(frappe.utils.nowdate(), -45), update_modified=False)
		frappe.db.commit()
		self.as_(C2)
		p = return_prepare(invoice=sold["invoice"])
		self.assertEqual((p["returnable"], p["reason_not_returnable"]), (False, "window"))
		self.as_(SUP)
		self.assertTrue(return_prepare(invoice=sold["invoice"])["returnable"])

	def test_credit_note_return_then_applied_as_a_tender_on_a_later_sale(self):
		from daybox_adapter.api import customer_search, return_prepare
		from daybox_adapter.api.errors import ReturnNotAllowed, TenderInvalid

		cust = S.new_customer("DBX T Credit")  # a fresh customer: no credit notes from earlier runs
		sold = self.sell([line("DBX-0009", 2)], customer=cust)
		pay = sold["totals"]["payable_minor"]
		rows = self.row_names(sold["invoice"])
		with self.assertRaises(ReturnNotAllowed):  # walk-in cannot take a credit note
			w = self.sell([line("DBX-0012", 1)])
			self.ret(w["invoice"], [{"row": self.row_names(w["invoice"])[0], "qty": 1}], [], w["totals"]["payable_minor"], mode="credit_note")
		out = self.ret(sold["invoice"], [{"row": rows[0], "qty": 2}], [], pay, mode="credit_note")
		self.assertEqual((out["refund_mode"], out["refunded_minor"], out["credit_note"]["balance_minor"]), ("credit_note", 0, pay))
		cn = out["invoice"]
		self.as_(C2)
		c = customer_search(term=cust, include_balances=True)["customers"][0]
		self.assertEqual((c["credit_balance_minor"], c["credit_notes"][0]["invoice"]), (pay, cn))
		# sell something smaller and pay it from the credit note plus cash
		lines = [line("DBX-0012", 1)]
		due, _ = quote(lines, customer=cust)
		self.assertLess(due, pay)
		tenders = [{"mode_of_payment": "Cash", "amount_minor": 1000}, {"credit_note": cn, "amount_minor": due - 1000}]
		out2 = self.submit(sale(uid(), self.oe, lines, tenders, due, customer=cust))
		self.assertEqual(out2["receipt"]["credit_applied_minor"], due - 1000)
		frappe.db.rollback()
		inv = frappe.get_doc("Sales Invoice", out2["invoice"])
		self.assertEqual((inv.status, float(inv.outstanding_amount)), ("Paid", 0.0))
		self.assertEqual(round(float(frappe.db.get_value("Sales Invoice", cn, "outstanding_amount")) * 100), -(pay - (due - 1000)))
		self.assertEqual(frappe.db.get_value("POS Profile", PROFILE, "allow_partial_payment"), 0)  # the lift was this transaction only
		self.as_(C2)
		self.assertEqual(customer_search(term=cust, include_balances=True)["customers"][0]["credit_balance_minor"], pay - (due - 1000))
		# more than the balance, someone else's note, no note at all
		with self.assertRaises(TenderInvalid):
			self.submit(sale(uid(), self.oe, lines, [{"credit_note": cn, "amount_minor": pay * 5}], due, customer=cust))
		with self.assertRaises(TenderInvalid):
			self.submit(sale(uid(), self.oe, lines, [{"credit_note": cn, "amount_minor": due}], due, customer="DBX T Plain"))
		with self.assertRaises(TenderInvalid):
			self.submit(sale(uid(), self.oe, lines, [{"credit_note": "ACC-SINV-NOPE", "amount_minor": due}], due, customer=cust))
		# the same note twice (each row under the balance, the sum over it), zero, negative and non-integer amounts:
		# refused at the sale boundary and again by credit.validate itself
		from types import SimpleNamespace

		from daybox_adapter.api import credit as credit_api
		from daybox_adapter.api.errors import ValidationFailed

		bal = pay - (due - 1000)
		half = bal // 2 + 1
		for bad in ([{"credit_note": cn, "amount_minor": half}, {"credit_note": cn, "amount_minor": half}],
				[{"credit_note": cn, "amount_minor": 0}], [{"credit_note": cn, "amount_minor": -100}],
				[{"credit_note": cn, "amount_minor": 12.5}], [{"credit_note": cn, "amount_minor": "abc"}]):
			with self.assertRaises((TenderInvalid, ValidationFailed)):
				self.submit(sale(uid(), self.oe, lines, bad, due, customer=cust))
		doc = SimpleNamespace(customer=cust, company=frappe.db.get_value("Sales Invoice", cn, "company"))
		prof = SimpleNamespace(customer="Walk-in Customer DBX-NONE")
		for bad, reason in (([{"credit_note": cn, "amount_minor": half}, {"credit_note": cn, "amount_minor": half}], "credit_note_duplicate"),
				([{"credit_note": cn, "amount_minor": 0}], "credit_amount"), ([{"credit_note": cn, "amount_minor": -1}], "credit_amount"),
				([{"credit_note": cn, "amount_minor": 1.0}], "credit_amount"), ([{"credit_note": cn, "amount_minor": "5"}], "credit_amount"),
				([{"credit_note": cn, "amount_minor": True}], "credit_amount")):
			with self.assertRaises(TenderInvalid) as ctx:
				credit_api.validate(doc, bad, prof)
			self.assertEqual(ctx.exception.details.get("reason"), reason)
		credit_api.validate(doc, [{"credit_note": cn, "amount_minor": bal}], prof)  # the whole balance once is fine
		frappe.db.rollback()

	def test_find_sale_answers_committed_elsewhere_for_rows_another_request_returned(self):
		"""ADAPTER_REQUESTS 1: a return key whose rows were fully returned by a different request."""
		from daybox_adapter.api import find_sale, return_prepare
		from daybox_adapter.api.errors import ReturnCapExceeded

		sold = self.sell([line("DBX-0009", 2)], customer="DBX T Plain")
		row = self.row_names(sold["invoice"])[0]
		self.as_(C2)
		qt = return_prepare(invoice=sold["invoice"], rows=[{"row": row, "qty": 2}])["quote"]["refund_minor"]
		rows = [{"row": row, "qty": 2}]
		refund = [{"mode_of_payment": "Card", "amount_minor": qt, "reference_no": "REFX01"}]
		first = self.ret(sold["invoice"], rows, refund, qt)
		self.as_(C2)
		self.assertEqual(find_sale(request_id=first["request_id"])["state"], "committed")
		late = uid()
		with self.assertRaises(ReturnCapExceeded):
			self.ret(sold["invoice"], rows, refund, qt, rid=late)
		frappe.db.rollback()
		self.as_(C2)
		got = find_sale(request_id=late)
		self.assertEqual((got["found"], got["state"]), (True, "committed_elsewhere"))
		self.assertEqual((got["elsewhere"]["invoice"], got["elsewhere"]["request_id"]), (first["invoice"], first["request_id"]))
		self.assertEqual(find_sale(request_id=uid())["state"], "absent")  # a key nobody used
		self.as_(C1)
		self.assertEqual(find_sale(request_id=late)["state"], "absent")  # another cashier's attempt is not visible

	def test_a_return_is_refused_once_its_points_were_redeemed(self):
		from daybox_adapter.api import return_prepare
		from daybox_adapter.api.errors import ReturnNotAllowed

		cust = S.new_customer("DBX T Block", "DBX Loyalty")
		earn = self.sell([line("DBX-0009", 3)], customer=cust)  # earns points
		frappe.db.rollback()  # fresh snapshot: the sale committed on its own connection state
		bal = int(frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where customer=%s and docstatus<2 "
			"and expiry_date>=curdate()", (cust,))[0][0])
		self.assertGreater(bal, 0)
		lines = [line("DBX-0009", 4)]  # redeem the whole balance, which consumes the earn rows
		self.as_(C2)
		payable, _ = quote(lines, customer=cust, redeem_loyalty_points=True, loyalty_points=bal)
		self.submit(sale(uid(), self.oe, lines, self.card(payable - bal * 100), payable, customer=cust, redeem_loyalty_points=True, loyalty_points=bal))
		self.as_(C2)
		p = return_prepare(invoice=earn["invoice"])
		self.assertEqual((p["returnable"], p["reason_not_returnable"]), (False, "loyalty_points_redeemed"))
		self.assertTrue(p["blocked_by_invoices"])
		with self.assertRaises(ReturnNotAllowed):
			self.ret(earn["invoice"], [{"row": self.row_names(earn["invoice"])[0], "qty": 1}], [], 1)

	def test_a_non_native_loyalty_provider_leaves_no_native_points_on_sale_or_return(self):
		"""Review D3 (e): an enrolled customer, another provider on the site: a sale and a partial return leave
		zero Loyalty Point Entry rows and the invoices carry no native programme."""
		from daybox_adapter.api import return_prepare

		cust = "DBX T Loyal"
		before = frappe.db.sql("select count(*) from `tabLoyalty Point Entry` where customer=%s", (cust,))[0][0]
		with conf_override(daybox_loyalty_provider="happiol"):
			sold = self.sell([line("DBX-0009", 3)], customer=cust)
			rows = self.row_names(sold["invoice"])
			frappe.db.rollback()
			inv = frappe.get_doc("Sales Invoice", sold["invoice"])
			self.assertEqual((inv.loyalty_program or "", inv.dont_create_loyalty_points), ("", 1))
			self.as_(C2)
			qt = return_prepare(invoice=sold["invoice"], rows=[{"row": rows[0], "qty": 1}])["quote"]["refund_minor"]
			out = self.ret(sold["invoice"], [{"row": rows[0], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": qt, "reference_no": "REFX01"}], qt)
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], ["loyalty_program", "dont_create_loyalty_points"]), ("", 1))
		after = frappe.db.sql("select count(*) from `tabLoyalty Point Entry` where customer=%s", (cust,))[0][0]
		self.assertEqual(after, before, "zero native Loyalty Point Entry rows for a sale and a partial return under another provider")


class TestLineRefs(Ret):
	"""Returns name original lines by ``line_ref`` (``<sale request_id>:<n>``), so a return made after the last backup replays
	against the re-created sale (new invoice name, new row names) and creates exactly one return (docs/BACKUP_RESTORE.md 6)."""

	def recreate(self, sale_kw, invoice):
		"""What a restore plus a re-sent sale does: the sale is gone and comes back under the same request id with new row
		names and a new invoice name. Here the old one is cancelled and its request id freed, then the same request is sent."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		old = frappe.get_doc("Sales Invoice", invoice)
		old.flags.ignore_permissions = True
		old.cancel()
		frappe.db.sql("update `tabSales Invoice` set daybox_request_id=null where name=%s", (invoice,))
		frappe.db.commit()
		self.as_(C2)
		again = self.submit(sale_kw)
		self.assertFalse(again["replayed"])
		return again

	def test_return_made_after_the_backup_replays_against_the_re_created_sale_once(self):
		from daybox_adapter.api import return_prepare

		self.as_(C2)
		lines = [line("DBX-0009", 2), line("DBX-0012", 1, "L2")]
		payable, _ = quote(lines)
		kw = sale(uid(), self.oe, lines, self.card(payable), payable)
		sold = self.submit(kw)
		self.as_(C2)
		prep = return_prepare(invoice=sold["invoice"])
		self.assertEqual([r["line_ref"] for r in prep["rows"]], [f"{kw['request_id']}:1", f"{kw['request_id']}:2"])
		rows = [{"row": prep["rows"][1]["row"], "line_ref": prep["rows"][1]["line_ref"], "qty": 1}]
		qt = return_prepare(invoice=sold["invoice"], rows=rows)["quote"]["refund_minor"]
		refund = [{"mode_of_payment": "Card", "amount_minor": qt, "reference_no": "LRF001"}]
		rid = uid()
		# the return the till sent after the backup; it is lost with the restore, so it is never committed here
		new = self.recreate(kw, sold["invoice"])
		self.assertNotEqual(new["invoice"], sold["invoice"])
		frappe.db.rollback()
		self.assertNotIn(rows[0]["row"], [r.name for r in frappe.get_doc("Sales Invoice", new["invoice"]).items])
		# without its line_ref the old row name is not on the re-created sale (the failure before line refs)
		from daybox_adapter.api.errors import ReturnNotAllowed

		with self.assertRaises(ReturnNotAllowed) as cm:
			self.ret(new["invoice"], [{"row": rows[0]["row"], "qty": 1}], refund, qt)
		self.assertEqual(cm.exception.details["reason"], "row_not_on_original")
		# the same request, unchanged: found by its line_ref, against the re-created sale, exactly once
		out = self.ret(sold["invoice"], rows, refund, qt, rid=rid)
		again = self.ret(sold["invoice"], rows, refund, qt, rid=rid)
		self.assertEqual((out["replayed"], again["replayed"], again["invoice"]), (False, True, out["invoice"]))
		frappe.db.rollback()
		ret = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((ret.return_against, [(i.item_code, i.qty) for i in ret.items]), (new["invoice"], [("DBX-0012", -1)]))
		self.assertEqual(frappe.db.count("Sales Invoice", {"return_against": new["invoice"], "docstatus": 1, "is_return": 1}), 1)
		self.assertEqual(frappe.db.count("Sales Invoice", {"return_against": sold["invoice"], "docstatus": 1, "is_return": 1}), 0)

	def test_line_refs_are_exact_and_old_payloads_still_work(self):
		from daybox_adapter.api import return_prepare
		from daybox_adapter.api.errors import ReturnNotAllowed

		a = self.sell([line("DBX-0009", 1)])
		b = self.sell([line("DBX-0009", 1)])
		self.as_(C2)
		pa, pb = return_prepare(invoice=a["invoice"]), return_prepare(invoice=b["invoice"])
		ra, rb = pa["rows"][0], pb["rows"][0]
		qt = return_prepare(invoice=a["invoice"], rows=[{"row": ra["row"], "qty": 1}])["quote"]["refund_minor"]
		refund = [{"mode_of_payment": "Card", "amount_minor": qt, "reference_no": "LRF002"}]
		# a line_ref this sale does not have is never matched by the row name, and a wrong item_code is refused
		with self.assertRaises(ReturnNotAllowed):
			return_prepare(invoice=a["invoice"], rows=[{"row": ra["row"], "line_ref": ra["line_ref"] + "9", "qty": 1}])
		with self.assertRaises(ReturnNotAllowed):
			return_prepare(invoice=a["invoice"], rows=[{"row": ra["row"], "line_ref": ra["line_ref"], "item_code": "DBX-0012", "qty": 1}])
		# the line_ref names the sale: a return sent against the wrong invoice number goes to the sale the line belongs to
		out = self.ret(b["invoice"], [{"row": ra["row"], "line_ref": ra["line_ref"], "qty": 1}], refund, qt)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "return_against"), a["invoice"])
		# a payload from before line refs ({row, qty}) still works
		old = self.ret(b["invoice"], [{"row": rb["row"], "qty": 1}], [dict(refund[0], reference_no="LRF003")], qt)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", old["invoice"], "return_against"), b["invoice"])


class TestPointsReturns(Ret):
	"""A bill paid partly with redeemed points, returned the ERPNext way (LOYALTY_NATIVE_CHECK.md): ERPNext gives every
	redeemed point back on the first return and re-earns on what is left; the money tenders cover the return less the
	points share (min(loyalty amount, return value), first return only), the share stays on the return as credit."""

	def points_bill(self, lines, use):
		"""A fresh enrolled customer who earns, then a bill of ``lines`` paying ``use`` points and the rest by card."""
		cust = S.new_customer("DBX T PtsRet", "DBX Loyalty")
		self.sell([line("DBX-0009", 6)], customer=cust)
		frappe.db.rollback()
		cf = frappe.db.get_value("Loyalty Program", "DBX Loyalty", "conversion_factor")
		self.as_(C2)
		payable, _ = quote(lines, customer=cust, redeem_loyalty_points=True, loyalty_points=use)
		pts_minor = round(use * cf * 100)
		out = self.submit(sale(uid(), self.oe, lines, self.card(payable - pts_minor), payable, customer=cust,
			redeem_loyalty_points=True, loyalty_points=use))
		return cust, out["invoice"], payable, pts_minor

	def balance(self, cust):
		frappe.db.rollback()
		return int(frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where customer=%s "
			"and (expiry_date is null or expiry_date>=curdate())", (cust,))[0][0])

	def earned(self, inv):
		return int(frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where invoice=%s and loyalty_points>0",
			(inv,))[0][0])

	def redemptions(self, inv):
		return frappe.db.count("Loyalty Point Entry", {"invoice": inv, "loyalty_points": ("<", 0)})

	def prep(self, inv, rows=None):
		from daybox_adapter.api import return_prepare

		self.as_(C2)
		return return_prepare(invoice=inv, rows=rows)

	def test_full_return_gives_all_points_back_natively_and_the_money_share_to_the_card(self):
		cust, inv, payable, pts_minor = self.points_bill([line("DBX-0009", 4)], 5)
		bal0, earned = self.balance(cust), self.earned(inv)
		rows = [{"row": r, "qty": 4} for r in self.row_names(inv)]
		p = self.prep(inv, rows)
		self.assertEqual(p["points_redeemed"], {"points": 5, "amount_minor": pts_minor, "returned": False})
		lt = [t for t in p["original_tenders"] if t["mode_of_payment"] == "Loyalty Points"]
		self.assertEqual((lt[0]["remaining_minor"], lt[0]["allow_refund"]), (pts_minor, False))
		q = p["quote"]
		self.assertEqual((q["refund_minor"], q["points_minor"], q["points"], q["money_minor"]), (payable, pts_minor, 5, payable - pts_minor))
		self.assertNotIn("earned_points_reversed", q)
		out = self.ret(inv, rows, [{"mode_of_payment": "Card", "amount_minor": q["money_minor"], "reference_no": "REFX01"}], payable)
		self.assertEqual(out["refunded_minor"], payable - pts_minor)
		self.assertEqual(out["credit_note"]["balance_minor"], pts_minor, "the points share stays on the return as credit (native)")
		self.assertEqual((out["loyalty"]["points_restored"], out["loyalty"]["points_minor"]), (5, pts_minor))
		frappe.db.rollback()
		self.assertEqual(self.redemptions(inv), 0, "ERPNext deleted the redemption on the first return")
		self.assertEqual(self.earned(inv), 0, "fully returned: nothing earned")
		self.assertEqual(self.balance(cust), bal0 + 5 - earned)
		self.assertFalse(frappe.db.exists("Journal Entry Account", {"reference_name": out["invoice"]}), "no parallel ledger")
		self.assertFalse(self.prep(inv)["returnable"])

	def ledger(self, inv):
		frappe.db.rollback()
		return int(round(float(frappe.db.sql("select coalesce(sum(amount),0) from `tabPayment Ledger Entry` where against_voucher_no=%s "
			"and delinked=0", (inv,))[0][0]) * 100))

	def test_reconcile_setting_clears_the_points_share_credit_with_erpnexts_reconciliation(self):
		"""daybox_loyalty_return_reconcile = 1: the share is written off to the redemption account and ERPNext's Payment
		Reconciliation allocates the return's credit against the original: both settled, points still back, no credit."""
		cust, inv, payable, pts_minor = self.points_bill([line("DBX-0009", 4)], 5)
		bal0, earned = self.balance(cust), self.earned(inv)
		rows = [{"row": r, "qty": 4} for r in self.row_names(inv)]
		q = self.prep(inv, rows)["quote"]
		with conf_override(daybox_loyalty_return_reconcile=1):
			out = self.ret(inv, rows, [{"mode_of_payment": "Card", "amount_minor": q["money_minor"], "reference_no": "REFX01"}], payable)
		self.assertEqual(out["refunded_minor"], payable - pts_minor)
		self.assertNotIn("credit_note", out, "no points-share credit left on the return")
		je = out["loyalty"]["points_share_reconciled_by"]
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Journal Entry", je, ["voucher_type", "docstatus"]), ("Credit Note", 1))
		self.assertEqual(frappe.db.get_value("Sales Invoice", inv, "outstanding_amount"), 0)
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "outstanding_amount"), 0)
		self.assertEqual((self.ledger(inv), self.ledger(out["invoice"])), (0, 0), "Payment Ledger settled on both bills")
		party = frappe.db.sql("select coalesce(sum(debit)-sum(credit),0) from `tabGL Entry` where party=%s and is_cancelled=0", (cust,))
		self.assertEqual(int(round(float(party[0][0]) * 100)), 0, "the customer owes and is owed nothing")
		self.assertEqual(self.balance(cust), bal0 + 5 - earned, "the points still come back natively")

	def test_reconcile_setting_off_by_default_keeps_the_native_credit(self):
		from daybox_adapter.api.returns import loyalty_return_reconcile

		with conf_override(daybox_loyalty_return_reconcile=0):
			self.assertFalse(loyalty_return_reconcile())

	def test_partial_then_rest_points_back_once_on_the_first_return(self):
		cust, inv, payable, pts_minor = self.points_bill([line("DBX-0009", 4)], 5)
		bal0, earned = self.balance(cust), self.earned(inv)
		row = self.row_names(inv)[0]
		q1 = self.prep(inv, [{"row": row, "qty": 1}])["quote"]
		self.assertEqual((q1["points_minor"], q1["points"], q1["money_minor"]), (pts_minor, 5, q1["refund_minor"] - pts_minor))
		o1 = self.ret(inv, [{"row": row, "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": q1["money_minor"], "reference_no": "REFX01"}],
			q1["refund_minor"])
		self.assertEqual((o1["loyalty"]["points_restored"], o1["credit_note"]["balance_minor"]), (5, pts_minor))
		frappe.db.rollback()
		self.assertEqual(self.redemptions(inv), 0)
		mid_earned = self.earned(inv)
		self.assertLess(mid_earned, earned, "ERPNext re-earns on what is left")
		self.assertEqual(self.balance(cust), bal0 + 5 - earned + mid_earned)
		p2 = self.prep(inv, [{"row": row, "qty": 3}])
		self.assertTrue(p2["points_redeemed"]["returned"])
		q2 = p2["quote"]
		self.assertEqual((q2["points_minor"], q2["points"], q2["money_minor"]), (0, 0, q2["refund_minor"]))
		o2 = self.ret(inv, [{"row": row, "qty": 3}], [{"mode_of_payment": "Card", "amount_minor": q2["money_minor"], "reference_no": "REFX01"}],
			q2["refund_minor"])
		self.assertEqual((o2["loyalty"]["points_restored"], o2["loyalty"]["points_minor"]), (0, 0))
		self.assertNotIn("credit_note", o2)
		self.assertEqual(q1["refund_minor"] + q2["refund_minor"], payable)
		self.assertEqual(self.balance(cust), bal0 + 5 - earned, "points came back once")

	def test_a_points_row_or_cashing_the_share_is_refused_and_a_replay_books_nothing_twice(self):
		from daybox_adapter.api.errors import RefundTenderInvalid

		cust, inv, payable, pts_minor = self.points_bill([line("DBX-0009", 2)], 4)
		rows = [{"row": self.row_names(inv)[0], "qty": 2}]
		q = self.prep(inv, rows)["quote"]
		for refunds, reason in (
			([{"mode_of_payment": "Card", "amount_minor": payable, "reference_no": "REFX01"}], "sum"),  # the points share paid out as money
			([{"mode_of_payment": "Card", "amount_minor": q["money_minor"], "reference_no": "REFX01"},
				{"mode_of_payment": "Loyalty Points", "amount_minor": pts_minor}], "points_row"),
		):
			with self.assertRaises(RefundTenderInvalid) as cm:
				self.ret(inv, rows, refunds, payable)
			self.assertEqual(cm.exception.details["reason"], reason)
			frappe.db.rollback()
		rid = uid()
		out = self.ret(inv, rows, [{"mode_of_payment": "Card", "amount_minor": q["money_minor"], "reference_no": "REFX01"}], payable, rid=rid)
		self.assertEqual(out["loyalty"]["points_restored"], 4)
		frappe.db.rollback()
		n = frappe.db.count("Loyalty Point Entry", {"customer": cust})
		again = self.ret(inv, rows, [{"mode_of_payment": "Card", "amount_minor": q["money_minor"], "reference_no": "REFX01"}], payable, rid=rid)
		self.assertTrue(again["replayed"])
		self.assertEqual((again["invoice"], again["loyalty"]["points_restored"]), (out["invoice"], 4))
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Loyalty Point Entry", {"customer": cust}), n, "a replay books nothing twice")

	def test_a_credit_note_return_credits_the_whole_return(self):
		cust, inv, payable, pts_minor = self.points_bill([line("DBX-0009", 2)], 2)
		rows = [{"row": self.row_names(inv)[0], "qty": 2}]
		out = self.ret(inv, rows, [], payable, mode="credit_note")
		self.assertEqual((out["credit_note"]["balance_minor"], out["refunded_minor"]), (payable, 0))
		self.assertEqual(out["loyalty"]["points_restored"], 2)

	def test_an_exchange_of_a_points_bill_settles_only_the_money_share(self):
		from daybox_adapter.api.errors import RefundTenderInvalid
		from daybox_adapter.api.returns import exchange_submit

		cust, inv, payable, pts_minor = self.points_bill([line("DBX-0009", 2)], 2)
		rows = [{"row": self.row_names(inv)[0], "qty": 2}]
		bal0, earned = self.balance(cust), self.earned(inv)
		self.as_(C2)
		new_lines = [line("DBX-0009", 3)]
		new_pay, _ = quote(new_lines, customer=cust)
		money = payable - pts_minor
		self.assertGreater(new_pay, money)

		def go(take):
			tenders = [{"credit_note": "@return", "amount_minor": take}] + self.card(new_pay - take)
			rp = {"return_against": inv, "rows": rows, "refund_mode": "credit_note", "reason_code": "damaged", "expected_refund_minor": payable,
				"refunds": []}
			sp = {"cart": {"pos_profile": S.PROFILE, "lines": new_lines, "customer": cust}, "customer": cust, "tenders": tenders,
				"expected_total_minor": new_pay}
			kw = dict(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, return_part=rp, sale_part=sp)
			return exchange_submit(**kw, payload_hash=S.wire_hash(kw))

		with self.assertRaises(RefundTenderInvalid) as cm:
			go(money + 1)
		self.assertEqual(cm.exception.details["reason"], "points_share")
		self.as_(C2)
		out = go(money)
		self.assertEqual(out["return"]["loyalty"]["points_restored"], 2)
		self.assertEqual((out["settlement"]["credit_applied_minor"], out["settlement"]["credit_left_minor"]), (money, pts_minor))
		self.assertGreaterEqual(self.balance(cust), bal0 + 2 - earned)

	def test_cancelling_the_return_of_a_points_bill_needs_a_supervisor_and_is_audited(self):
		from daybox_adapter.api import invoice_amend_check

		cust, inv, payable, pts_minor = self.points_bill([line("DBX-0009", 1)], 1)
		rows = [{"row": self.row_names(inv)[0], "qty": 1}]
		q = self.prep(inv, rows)["quote"]
		out = self.ret(inv, rows, [{"mode_of_payment": "Card", "amount_minor": q["money_minor"], "reference_no": "REFX01"}], payable)
		self.as_(C2)
		self.assertIn("points_bill_return", invoice_amend_check(invoice=out["invoice"], opening_entry=self.oe)["reasons"])
		self.addCleanup(frappe.db.rollback)
		doc = frappe.get_doc("Sales Invoice", out["invoice"])
		doc.flags.ignore_permissions = True
		with self.assertRaisesRegex(frappe.ValidationError, "only a supervisor may cancel"):
			doc.cancel()
		frappe.db.rollback()
		frappe.set_user(SUP)
		frappe.get_doc("Sales Invoice", out["invoice"]).run_method("before_cancel")  # the hook lets a supervisor through, audited
		ev = frappe.get_all("DayBox Audit Event", filters={"event": "return.cancel_points_bill"}, fields=["details", "approver"],
			order_by="creation desc", limit=1)
		self.assertEqual((frappe.parse_json(ev[0].details)["invoice"], ev[0].approver), (out["invoice"], SUP))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "docstatus"), 1, "rolled back: the return stays")

if __name__ == "__main__":
	unittest.main()
