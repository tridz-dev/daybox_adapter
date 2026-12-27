# SPDX-License-Identifier: GPL-3.0-only
"""Phase 3 correctness gate (docs/research/ui-framework/ADAPTER_REVIEW_2.md): N2 to N8, N9, N10, N14, B4, H2, H4, H6, the
naming series, the wire hash on the optional-hash writes, on the real site. Own profiles and users (``p3_support``).

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_phase3 -v
"""

import time
import unittest
from unittest import mock

import frappe
from frappe.utils import add_days, nowdate

from daybox_adapter.api import common
from daybox_adapter.api import errors as E
from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, C2, ITEM, NS, P3A, P3B, S1, S2, code_of, return_kw, run_together
from daybox_adapter.tests.support import conf_override, line, quote, sale, uid


OPENING = [{"mode_of_payment": "Cash", "amount_minor": 0}]


class Base3(unittest.TestCase):
	shifts = {P3A: C1, P3B: C2}  # who opens a shift on each profile
	oe: dict = {}

	@classmethod
	def setUpClass(cls):
		S.init_site()
		P.ensure_p3()
		P.close_all(P3A)
		P.close_all(P3B)
		cls.oe = {}
		for profile, user in cls.shifts.items():
			if user:
				cls.oe[profile] = S.open_shift(user, profile=profile)

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		for profile in cls.oe:
			P.close_all(profile)

	def as_(self, user):
		frappe.db.rollback()
		frappe.set_user(user)

	def card(self, minor):
		return [{"mode_of_payment": "Card", "amount_minor": minor}]

	def sell(self, user, profile, lines, tenders=None, customer=None, **cart):
		"""A committed sale by ``user`` on the shift of ``profile`` (card unless tenders are given)."""
		from daybox_adapter.api import submit_sale

		self.as_(user)
		payable, _ = quote(lines, profile=profile, customer=customer, **cart)
		tenders = tenders or self.card(payable)
		return submit_sale(**sale(uid(), self.oe[profile], lines, tenders, payable, profile=profile, customer=customer, **cart))

	def rows(self, invoice, qty=None):
		frappe.db.rollback()
		return [{"row": r.name, "qty": qty if qty is not None else r.qty} for r in frappe.get_doc("Sales Invoice", invoice).items]

	def refund_quote(self, user, invoice, rows):
		from daybox_adapter.api import return_prepare

		self.as_(user)
		return return_prepare(invoice=invoice, rows=rows)["quote"]["refund_minor"]

	def do_return(self, user, profile, invoice, rows, refunds, expected, **kw):
		from daybox_adapter.api import submit_return

		self.as_(user)
		return submit_return(**return_kw(self.oe[profile], invoice, rows, refunds, expected, **kw))

	def doc(self, name, dt="Sales Invoice"):
		frappe.db.rollback()
		return frappe.get_doc(dt, name)


# ---- N2, H4, B4: a supervisor is a second person -------------------------------------------------------------------


class TestSupervisorRules(Base3):
	shifts = {P3A: C1, P3B: S1}  # a cashier on A, a supervisor with their own shift on B; S2 is the second supervisor

	def test_return_to_another_tender_needs_a_second_supervisor(self):
		inv = self.sell(C1, P3A, [line(ITEM)])["invoice"]
		rows = self.rows(inv)
		exp = self.refund_quote(C1, inv, rows)
		cash = [{"mode_of_payment": "Cash", "amount_minor": exp}]
		with self.assertRaises(E.SupervisorRequired) as cm:
			self.do_return(C1, P3A, inv, rows, cash, exp, mode="other_tender")
		self.assertNotEqual(cm.exception.details.get("reason"), "self_approval")
		out = self.do_return(S2, P3A, inv, rows, cash, exp, mode="other_tender")  # another supervisor, on the cashier's shift
		ret = self.doc(out["invoice"])
		self.assertEqual((ret.owner, ret.modified_by, ret.daybox_approved_by), (C1, C1, S2))
		self.assertTrue(frappe.db.sql("select 1 from `tabGL Entry` where voucher_no=%s and owner=%s", (ret.name, C1)))
		# the supervisor on their own shift approves nothing
		own = self.sell(S1, P3B, [line(ITEM)])["invoice"]
		orows = self.rows(own)
		oexp = self.refund_quote(S1, own, orows)
		with self.assertRaises(E.SupervisorRequired) as cm:
			self.do_return(S1, P3B, own, orows, [{"mode_of_payment": "Cash", "amount_minor": oexp}], oexp, mode="other_tender")
		self.assertEqual(cm.exception.details["reason"], "self_approval")
		self.assertEqual(cm.exception.details["approval_for"], "other_tender")

	def test_return_outside_the_window_needs_a_second_supervisor(self):
		inv = self.sell(C1, P3A, [line(ITEM)])["invoice"]
		own = self.sell(S1, P3B, [line(ITEM)])["invoice"]
		frappe.db.sql("update `tabSales Invoice` set posting_date=%s where name in (%s, %s)", (add_days(nowdate(), -45), inv, own))
		frappe.db.commit()
		rows, orows = self.rows(inv), self.rows(own)
		exp = self.refund_quote(S2, inv, rows)
		card = lambda m: [{"mode_of_payment": "Card", "amount_minor": m, "reference_no": "REF0001"}]  # noqa: E731
		with self.assertRaises(E.ReturnNotAllowed) as cm:
			self.do_return(C1, P3A, inv, rows, card(exp), exp)
		self.assertEqual(cm.exception.details["reason"], "window")
		with self.assertRaises(E.SupervisorRequired) as cm:
			self.do_return(S1, P3B, own, orows, card(exp), exp)
		self.assertEqual((cm.exception.details["reason"], cm.exception.details["approval_for"]), ("self_approval", "window"))
		out = self.do_return(S2, P3A, inv, rows, card(exp), exp)
		self.assertEqual(self.doc(out["invoice"]).daybox_approved_by, S2)

	def test_a_refund_over_the_threshold_needs_a_second_supervisor_and_records_who(self):
		inv = self.sell(C1, P3A, [line(ITEM)])["invoice"]
		own = self.sell(S1, P3B, [line(ITEM)])["invoice"]
		rows, orows = self.rows(inv), self.rows(own)
		exp = self.refund_quote(C1, inv, rows)
		card = [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}]
		with conf_override(daybox_return_supervisor_over_minor=1):
			with self.assertRaises(E.SupervisorRequired):
				self.do_return(C1, P3A, inv, rows, card, exp)
			with self.assertRaises(E.SupervisorRequired) as cm:
				self.do_return(S1, P3B, own, orows, card, exp)
			self.assertEqual(cm.exception.details["reason"], "self_approval")
			out = self.do_return(S2, P3A, inv, rows, card, exp)
		ret = self.doc(out["invoice"])
		self.assertEqual((ret.owner, ret.daybox_approved_by), (C1, S2))

	def test_cash_movement_threshold_is_a_second_supervisor(self):
		from daybox_adapter.api import cash_movement

		def move(user, profile, amount=500):
			self.as_(user)
			return cash_movement(request_id=uid(), terminal_id="T-9", opening_entry=self.oe[profile], kind="pay_in",
				mode_of_payment="Cash", amount_minor=amount, reason_code="float")

		with conf_override(daybox_cash_movement_supervisor_over_minor=100):
			with self.assertRaises(E.SupervisorRequired):
				move(C1, P3A)
			with self.assertRaises(E.SupervisorRequired) as cm:
				move(S1, P3B)
			self.assertEqual(cm.exception.details["reason"], "self_approval")
			out = move(S2, P3A)
		m = self.doc(out["movement_id"], "DayBox Cash Movement")
		self.assertEqual((m.owner, m.approved_by), (C1, S2))
		small = move(C1, P3A, 50)  # under the threshold: no approver needed
		self.assertIsNone(self.doc(small["movement_id"], "DayBox Cash Movement").approved_by)
		with conf_override(daybox_cash_movement_supervisor_over_minor=0):  # a supervisor on another shift needs no threshold to act
			self.assertTrue(move(S2, P3A, 60)["movement_id"])

	def test_discount_above_the_cashier_cap_is_an_override_that_needs_a_second_supervisor(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM, discount_pct=30)]
		with conf_override(daybox_max_line_discount_pct=10):
			self.as_(S1)
			payable, _ = quote(lines, profile=P3B)
			with self.assertRaises(E.SupervisorRequired) as cm:  # S1 on their own shift
				submit_sale(**sale(uid(), self.oe[P3B], lines, self.card(payable), payable, profile=P3B))
			self.assertEqual(cm.exception.details["reason"], "self_approval")
			self.as_(C1)
			with self.assertRaises(E.DiscountCapExceeded):  # the cashier's own cap
				quote(lines, profile=P3A)
			self.as_(S2)
			payable, _ = quote(lines, profile=P3A)
			out = submit_sale(**sale(uid(), self.oe[P3A], lines, self.card(payable), payable, profile=P3A))
		inv = self.doc(out["invoice"])
		self.assertEqual((inv.owner, inv.daybox_approved_by), (C1, S2))
		self.assertTrue(frappe.db.sql("select 1 from `tabGL Entry` where voucher_no=%s and owner=%s", (inv.name, C1)))
		# a discount the cashier may give is not an override: the supervisor sells it on their own shift
		with conf_override(daybox_max_line_discount_pct=25):  # (the default cashier cap is 10 since phase 4)
			self.as_(S1)
			payable, _ = quote([line(ITEM, discount_pct=20)], profile=P3B)
			self.assertTrue(submit_sale(**sale(uid(), self.oe[P3B], [line(ITEM, discount_pct=20)], self.card(payable), payable, profile=P3B)))

	def test_supervisor_ceiling_defaults_to_50_and_is_tenant_configurable(self):
		from daybox_adapter.api import bootstrap

		self.as_(S1)
		self.assertEqual(bootstrap(pos_profile=P3B)["permissions"]["supervisor_max_discount_pct"], 50)
		with self.assertRaises(E.DiscountCapExceeded) as cm:
			quote([line(ITEM, discount_pct=60)], profile=P3B)
		self.assertEqual(cm.exception.details["cap_pct"], 50)
		with self.assertRaises(E.DiscountCapExceeded):
			quote([line(ITEM)], profile=P3B, additional_discount_pct=60)
		with conf_override(daybox_supervisor_max_discount_pct=70):
			self.assertEqual(bootstrap(pos_profile=P3B)["permissions"]["supervisor_max_discount_pct"], 70)
			self.assertTrue(quote([line(ITEM, discount_pct=60)], profile=P3B)[0])
		with conf_override(daybox_supervisor_max_discount_pct=0):  # no more than the cashier cap (10 by default)
			self.assertTrue(quote([line(ITEM, discount_pct=10)], profile=P3B)[0])
			with self.assertRaises(E.DiscountCapExceeded):
				quote([line(ITEM, discount_pct=11)], profile=P3B)


# ---- N3, N4, N8: returns and cash under concurrency ----------------------------------------------------------------------


class TestReturnsAndCash(Base3):
	def test_two_concurrent_returns_of_the_same_row_cannot_both_pass(self):
		from daybox_adapter.api import submit_return

		for code in (ITEM, NS):  # a stock item, and a non-stock item that has no Bin row to lock
			for _ in range(2):
				inv = self.sell(C1, P3A, [line(code)])["invoice"]
				rows = self.rows(inv)
				exp = self.refund_quote(C1, inv, rows)
				card = [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}]
				kws = [return_kw(self.oe[P3A], inv, rows, card, exp) for _ in range(2)]
				res = run_together([(C1, lambda kw=kw: submit_return(**kw)) for kw in kws])
				self.assertEqual(sorted(code_of(r) for r in res).count("ok"), 1, (code, [code_of(r) for r in res]))
				other = [r for r in res if r[0] == "err"][0][1]
				self.assertIsInstance(other, (E.ReturnCapExceeded, E.ReturnNotAllowed, E.TotalsMismatch), other)
				frappe.db.rollback()
				self.assertEqual(frappe.db.count("Sales Invoice", {"return_against": inv, "docstatus": 1}), 1)

	def test_two_concurrent_pay_outs_cannot_both_pass_the_drawer_check(self):
		from daybox_adapter.api import cash_movement, shift_status

		self.sell(C1, P3A, [line(ITEM)], tenders=[{"mode_of_payment": "Cash", "amount_minor": quote([line(ITEM)], profile=P3A)[0]}])
		self.as_(C1)
		from daybox_adapter.api.cash import _expected_cash

		have = _expected_cash(self.oe[P3A], "Cash")
		self.assertGreater(have, 0)
		amount = int(have * 0.6)
		for _ in range(2):
			kws = [dict(request_id=uid(), terminal_id="T-9", opening_entry=self.oe[P3A], kind="pay_out", mode_of_payment="Cash",
				amount_minor=amount, reason_code="expense") for _ in range(2)]
			res = run_together([(C1, lambda kw=kw: cash_movement(**kw)) for kw in kws])
			codes = sorted(code_of(r) for r in res)
			self.assertEqual(codes, ["CashMovementInvalid", "ok"], codes)
			frappe.db.rollback()
			self.sell(C1, P3A, [line(ITEM)], tenders=[{"mode_of_payment": "Cash", "amount_minor": quote([line(ITEM)], profile=P3A)[0]}] * 1)
			# top the drawer up again so the next round starts from at least the same figure
			self.as_(C1)
			cash_movement(request_id=uid(), terminal_id="T-9", opening_entry=self.oe[P3A], kind="pay_in", mode_of_payment="Cash",
				amount_minor=have * 2, reason_code="float")
			have = _expected_cash(self.oe[P3A], "Cash")
			amount = int(have * 0.6)
		self.assertTrue(shift_status)

	def test_the_last_return_takes_the_remainder_in_the_document_too(self):
		"""N8: three thirds of one line. The refunds add up to the payable and the last return document equals its refund."""
		inv_out = self.sell(C1, P3A, [line(ITEM, qty=3)])
		inv = inv_out["invoice"]
		payable = inv_out["totals"]["payable_minor"]
		rows = self.rows(inv)
		total_refunded = 0
		for i in range(3):
			part = [{"row": rows[0]["row"], "qty": 1}]
			exp = self.refund_quote(C1, inv, part)
			card = [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": f"REF{i:04d}"}]
			out = self.do_return(C1, P3A, inv, part, card, exp)
			ret = self.doc(out["invoice"])
			self.assertEqual(abs(common.to_minor(ret.rounded_total or ret.grand_total)), out["refunded_minor"], i)
			self.assertEqual(abs(common.to_minor(ret.paid_amount)), common.to_minor(abs(ret.rounded_total or ret.grand_total)))
			total_refunded += out["refunded_minor"]
		self.assertEqual(total_refunded, payable)


# ---- N5: payment attempts --------------------------------------------------------------------------------------------------


class TestPaymentAttempts(Base3):
	def report(self, user, aid, state, profile=P3A, **kw):
		from daybox_adapter.api import payment_attempt_report

		self.as_(user)
		return payment_attempt_report(attempt={"attempt_id": aid, "state": state, "mode_of_payment": "Card", "amount_minor": 10000, **kw},
			opening_entry=self.oe[profile])

	def approved(self, user, profile):
		aid = "p3-" + uid()[:12]
		self.report(user, aid, "created", profile)
		self.report(user, aid, "sent_to_device", profile)
		self.report(user, aid, "approved", profile, approval_code="AP1")
		return aid

	def test_an_attempt_is_bound_to_its_cashier_and_shift(self):
		from daybox_adapter.api import submit_sale
		from daybox_adapter.api import payment

		aid = self.approved(C2, P3B)
		self.as_(C1)
		tenders = [{"mode_of_payment": "Card", "amount_minor": 10000, "attempt_id": aid}]
		with self.assertRaises(E.TenderInvalid) as cm:
			submit_sale(**sale(uid(), self.oe[P3A], [line(ITEM)], tenders, 10000, profile=P3A))
		self.assertEqual(cm.exception.details["reason"], "attempt_owner")
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("DayBox Payment Attempt", aid, "state"), "approved")  # untouched
		with self.assertRaises(E.TenderInvalid):  # right owner, another shift
			payment.claim_for_tender(aid, "Card", 10000, opening_entry=self.oe[P3A], actor=C2)
		self.as_(C2)
		out = submit_sale(**sale(uid(), self.oe[P3B], [line(ITEM)], tenders, 10000, profile=P3B))  # its own cashier may
		self.assertEqual(self.doc(aid, "DayBox Payment Attempt").invoice, out["invoice"])

	def test_no_new_attempt_once_the_shift_is_closing_and_existing_ones_can_still_be_resolved(self):
		from daybox_adapter.api import shift_close_abort, shift_close_prepare

		pending = "p3-" + uid()[:12]
		self.report(C1, pending, "created")
		self.report(C1, pending, "sent_to_device")
		self.as_(C1)
		shift_close_prepare(opening_entry=self.oe[P3A])
		try:
			with self.assertRaises(E.ShiftClosing):
				self.report(C1, "p3-" + uid()[:12], "created")
			self.assertEqual(self.report(C1, pending, "cancelled")["state"], "cancelled")  # an existing attempt moves on
		finally:
			self.as_(C1)
			shift_close_abort(opening_entry=self.oe[P3A])

	def test_applied_to_refunded_is_the_servers_alone_and_a_return_sets_it(self):
		from daybox_adapter.api import submit_sale

		aid = self.approved(C1, P3A)
		self.as_(C1)
		tenders = [{"mode_of_payment": "Card", "amount_minor": 10000, "attempt_id": aid}]
		inv = submit_sale(**sale(uid(), self.oe[P3A], [line(ITEM)], tenders, 10000, profile=P3A))["invoice"]
		with self.assertRaises(E.ValidationFailed) as cm:
			self.report(C1, aid, "refunded")  # no client report moves it
		self.assertEqual(cm.exception.details["reason"], "illegal_transition")
		rows = self.rows(inv)
		exp = self.refund_quote(C1, inv, rows)
		with self.assertRaises(E.RefundTenderInvalid):  # an attempt of another sale is no refund evidence
			other = self.approved(C1, P3A)
			self.do_return(C1, P3A, inv, rows, [{"mode_of_payment": "Card", "amount_minor": exp, "attempt_id": other}], exp)
		out = self.do_return(C1, P3A, inv, rows, [{"mode_of_payment": "Card", "amount_minor": exp, "attempt_id": aid}], exp)
		self.assertEqual(self.doc(aid, "DayBox Payment Attempt").state, "refunded")
		self.assertEqual(self.doc(out["invoice"]).payments[0].reference_no, "AP1")

	def test_a_duplicate_attempt_id_of_another_cashier_is_not_shown(self):
		aid = self.approved(C2, P3B)
		with self.assertRaises(E.PermissionDenied):
			self.report(C1, aid, "created", P3A)


# ---- N6: credit note tender ---------------------------------------------------------------------------------------------------


class TestCreditNote(Base3):
	def make_note(self, customer, cashier=C1, profile=P3A, qty=2):
		"""A credit note for ``customer``: a sale of ``qty`` units and a credit-note return of one unit."""
		inv = self.sell(cashier, profile, [line(ITEM, qty)], customer=customer)["invoice"]
		rows = self.rows(inv, qty=1)
		exp = self.refund_quote(cashier, inv, rows)
		out = self.do_return(cashier, profile, inv, rows, [], exp, mode="credit_note")
		return out["invoice"], out["credit_note"]["balance_minor"]

	def tender_sale(self, user, profile, customer, notes, lines=None):
		from daybox_adapter.api import submit_sale

		lines = lines or [line(ITEM, 2)]
		self.as_(user)
		payable, _ = quote(lines, profile=profile, customer=customer)
		credit = [{"credit_note": n, "amount_minor": a} for n, a in notes]
		rest = payable - sum(a for _, a in notes)
		tenders = credit + ([{"mode_of_payment": "Card", "amount_minor": rest}] if rest > 0 else [])
		return submit_sale(**sale(uid(), self.oe[profile], lines, tenders, payable, profile=profile, customer=customer))

	def test_the_sale_never_writes_the_profile_row_and_a_short_sale_is_still_refused(self):
		from daybox_adapter.api import submit_sale

		cust = S.new_customer("P3 CN")
		note, bal = self.make_note(cust)
		real = frappe.db.set_value
		seen = []

		def spy(dt, *a, **k):
			seen.append(dt)
			return real(dt, *a, **k)

		with mock.patch.object(frappe.db, "set_value", spy):
			out = self.tender_sale(C1, P3A, cust, [(note, bal)])
		self.assertNotIn("POS Profile", seen)
		inv = self.doc(out["invoice"])
		self.assertEqual((inv.docstatus, inv.status, common.to_minor(inv.daybox_credit_applied)), (1, "Paid", bal))
		# short with no credit tender: the native partial payment check still refuses it
		self.as_(C1)
		payable, _ = quote([line(ITEM)], profile=P3A)
		with self.assertRaises(E.TenderShort):
			submit_sale(**sale(uid(), self.oe[P3A], [line(ITEM)], self.card(payable - 100), payable, profile=P3A))

	def test_the_reconciliation_names_its_invoice_and_note_so_the_50_document_limit_does_not_bite(self):
		from erpnext.accounts.doctype.payment_reconciliation import payment_reconciliation as pr_mod

		cust = S.new_customer("P3 CN")
		a, abal = self.make_note(cust)
		b, bbal = self.make_note(cust)  # two notes: with a limit of 1 the unfiltered scan would list one of them
		orig = pr_mod.PaymentReconciliation.get_unreconciled_entries
		seen = []

		def squeezed(self_):
			seen.append((self_.invoice_name, self_.payment_name))
			self_.invoice_limit = self_.payment_limit = 1
			return orig(self_)

		with mock.patch.object(pr_mod.PaymentReconciliation, "get_unreconciled_entries", squeezed):
			out = self.tender_sale(C1, P3A, cust, [(a, abal), (b, bbal)])
		self.assertEqual(self.doc(out["invoice"]).status, "Paid")
		self.assertEqual(list(dict.fromkeys(n for _, n in seen)), sorted([a, b]))  # applied in name order
		self.assertTrue(all(i == out["invoice"] for i, _ in seen))

	def test_two_tills_spending_the_same_two_notes_in_opposite_order_do_not_deadlock(self):
		from daybox_adapter.api import submit_sale

		cust = S.new_customer("P3 CN")
		a, abal = self.make_note(cust)
		b, bbal = self.make_note(cust)
		lines = [line(ITEM, 2)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P3A, customer=cust)

		def kw(profile, notes):
			credit = [{"credit_note": n, "amount_minor": x} for n, x in notes]
			rest = payable - sum(x for _, x in notes)
			return sale(uid(), self.oe[profile], lines, credit + ([{"mode_of_payment": "Card", "amount_minor": rest}] if rest > 0 else []),
				payable, profile=profile, customer=cust)

		k1, k2 = kw(P3A, [(a, abal), (b, bbal)]), kw(P3B, [(b, bbal), (a, abal)])
		res = run_together([(C1, lambda: submit_sale(**k1)), (C2, lambda: submit_sale(**k2))])
		codes = sorted(code_of(r) for r in res)
		self.assertEqual(codes, ["TenderInvalid", "ok"], codes)  # the loser finds the notes spent, never a lock error

	def test_a_running_auto_reconcile_job_is_retryable(self):
		from erpnext.accounts.doctype.payment_reconciliation import payment_reconciliation as pr_mod

		cust = S.new_customer("P3 CN")
		note, bal = self.make_note(cust)
		real = frappe.get_single_value

		def setting(dt, field=None, *a, **k):
			return 1 if field == "auto_reconcile_payments" else real(dt, field, *a, **k)

		with mock.patch.object(pr_mod, "is_any_doc_running", lambda *a, **k: "AUTO-RECON-1"), mock.patch.object(frappe, "get_single_value", setting):
			with self.assertRaises(E.Unavailable) as cm:
				self.tender_sale(C1, P3A, cust, [(note, bal)])
		self.assertEqual(cm.exception.details["reason"], "auto_reconcile")
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", note, "outstanding_amount"), -common.to_money(bal))  # untouched


# ---- N7: the audit trail ----------------------------------------------------------------------------------------------------------


class TestAuditTrail(Base3):
	def owners(self, voucher, dt="Sales Invoice"):
		frappe.db.rollback()
		out = {}
		for table in ("GL Entry", "Stock Ledger Entry", "Payment Ledger Entry"):
			out[table] = frappe.db.sql(f"select distinct owner, modified_by from `tab{table}` where voucher_type=%s and voucher_no=%s", (dt, voucher))
		d = frappe.get_doc(dt, voucher)
		for child in ("items", "payments", "taxes"):
			if d.meta.get_field(child):
				out[child] = {(r.owner, r.modified_by) for r in d.get(child)}
		return out

	def assert_cashier(self, owners, cashier):
		for table, rows in owners.items():
			self.assertTrue(rows, table)
			self.assertEqual({tuple(r) for r in rows} if table in ("items", "payments", "taxes") else {tuple(r) for r in rows},
				{(cashier, cashier)}, table)

	def test_every_ledger_and_child_row_of_a_sale_belongs_to_the_cashier(self):
		out = self.sell(C1, P3A, [line(ITEM, 2), line("DBX-0012", lid="L2")])
		self.assert_cashier(self.owners(out["invoice"]), C1)

	def test_a_sale_approved_by_a_supervisor_is_stamped_to_the_cashier_not_the_supervisor(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM, rate_minor=8000)]
		self.as_(S2)
		payable, _ = quote(lines, profile=P3A)
		out = submit_sale(**sale(uid(), self.oe[P3A], lines, self.card(payable), payable, profile=P3A))
		self.assert_cashier(self.owners(out["invoice"]), C1)
		self.assertEqual(self.doc(out["invoice"]).daybox_approved_by, S2)

	def test_a_return_and_a_cash_movement_journal_belong_to_the_cashier(self):
		inv = self.sell(C1, P3A, [line(ITEM)])["invoice"]
		rows = self.rows(inv)
		exp = self.refund_quote(C1, inv, rows)
		out = self.do_return(S2, P3A, inv, rows, [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], exp)
		self.assert_cashier(self.owners(out["invoice"]), C1)
		from daybox_adapter.api import cash_movement

		acct = frappe.db.get_value("Mode of Payment Account", {"parent": "Cash", "company": "DayBox Test Co"}, "default_account")
		bank = frappe.db.get_value("Account", {"account_type": "Bank", "company": "DayBox Test Co", "is_group": 0, "name": ["!=", acct]}, "name")
		if bank:
			with conf_override(daybox_cash_movement_account=bank):
				self.as_(S2)
				m = cash_movement(request_id=uid(), terminal_id="T-9", opening_entry=self.oe[P3A], kind="pay_in", mode_of_payment="Cash",
					amount_minor=700, reason_code="float")
			self.assertTrue(m["journal_entry"])
			self.assert_cashier({"GL Entry": self.owners(m["journal_entry"], "Journal Entry")["GL Entry"]}, C1)

	def test_the_legacy_elevated_insert_is_stamped_too(self):
		frappe.flags.daybox_legacy_elevation = True
		try:
			out = self.sell(C1, P3A, [line(ITEM)])
		finally:
			frappe.flags.daybox_legacy_elevation = False
		self.assert_cashier(self.owners(out["invoice"]), C1)

	def test_the_insert_runs_as_the_cashier_not_administrator(self):
		seen = []
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

		orig = SalesInvoice.on_submit

		def spy(self_):
			seen.append(frappe.session.user)
			return orig(self_)

		with mock.patch.object(SalesInvoice, "on_submit", spy):
			self.sell(C1, P3A, [line(ITEM)])
		self.assertEqual(seen, [C1])


# ---- H2, H6, naming series, N9, N10, N14, the wire hash on the optional-hash writes ---------------------------------------------------


class TestHardening(Base3):
	shifts = {P3A: C1, P3B: None}

	def test_h2_the_duplicate_request_id_index_is_dropped_and_the_unique_one_stays(self):
		from daybox_adapter.patches import drop_duplicate_request_id_index as patch

		frappe.db.rollback()
		patch.execute()
		for dt in ("Sales Invoice", "POS Opening Entry"):
			keys = {r[2]: r[1] for r in frappe.db.sql(f"show index from `tab{dt}` where Column_name='daybox_request_id'")}
			self.assertEqual(keys, {"daybox_request_id": 0}, dt)  # only the unique index
			self.assertFalse(patch.drop_duplicate(dt))  # idempotent

	def test_h6_the_currency_fraction_wins_over_the_system_precision(self):
		frappe.db.rollback()
		try:
			frappe.db.set_single_value("System Settings", "currency_precision", 2)
			frappe.db.set_value("Currency", "KWD", "smallest_currency_fraction_value", 0.001)
			self.assertEqual(common.precision("KWD"), 3)  # a site precision of 2 must not turn KWD into 2 digits
			frappe.db.set_value("Currency", "KWD", "smallest_currency_fraction_value", 0)
			self.assertEqual(common.precision("KWD"), 2)  # no fraction: the system precision
			frappe.db.set_single_value("System Settings", "currency_precision", 3)
			self.assertEqual(common.precision("KWD"), 3)
			frappe.db.set_single_value("System Settings", "currency_precision", "")
			self.assertEqual(common.precision("KWD"), 2)
			frappe.db.set_value("Currency", "JPY", "smallest_currency_fraction_value", 1)
			self.assertEqual(common.precision("JPY"), 0)
		finally:
			frappe.db.rollback()

	def test_the_per_request_cache_lives_for_one_api_call_only(self):
		from daybox_adapter.api import health

		self.assertIsNone(common.request_cache())
		self.as_(C1)
		health()
		self.assertIsNone(common.request_cache())  # cleared when the call ends
		frappe.local.daybox_cache = {}
		try:
			a = common.precision("INR")
			with mock.patch.object(frappe.db, "get_value", side_effect=AssertionError("read twice")):
				self.assertEqual(common.precision("INR"), a)
		finally:
			frappe.local.daybox_cache = None

	def test_a_profile_without_a_naming_series_cannot_open_a_shift_unless_the_site_flag_is_off(self):
		from daybox_adapter.api import shift_open

		old = frappe.db.get_value("POS Profile", P3B, "daybox_naming_series")
		try:
			frappe.db.set_value("POS Profile", P3B, "daybox_naming_series", None)
			frappe.clear_document_cache("POS Profile", P3B)
			frappe.db.commit()
			self.as_(C2)
			with self.assertRaises(E.ValidationFailed) as cm:
				shift_open(terminal_id="T-9", pos_profile=P3B, request_id=uid(), balance_details=OPENING)
			self.assertEqual(cm.exception.details["reason"], "naming_series")
			with conf_override(daybox_require_naming_series=0):
				oe = shift_open(terminal_id="T-9", pos_profile=P3B, request_id=uid(), balance_details=OPENING)["shift"]["opening_entry"]
			P.close_all(P3B)
		finally:
			frappe.db.set_value("POS Profile", P3B, "daybox_naming_series", old)
			frappe.clear_document_cache("POS Profile", P3B)
			frappe.db.commit()

	def test_n9_customer_methods_need_a_profile(self):
		from daybox_adapter.api import customer_create, customer_search, customer_update

		self.as_(C2)  # a cashier with no open shift and no pos_profile
		with self.assertRaises(E.ShiftNotOpen):
			customer_search(term="DBX")
		with self.assertRaises(E.ShiftNotOpen):
			customer_create(request_id=uid(), customer_name="P3 Nobody")
		with self.assertRaises(E.ShiftNotOpen):
			customer_update(request_id=uid(), customer="DBX T Plain", email_id="x@example.test")
		self.assertIn("customers", customer_search(term="DBX", pos_profile=P3B))  # an explicit, allowed profile works

	def test_n10_a_preview_does_not_wait_for_the_customer_row(self):
		cust = P.new_loyal()
		held, release = [], []

		def hold():
			frappe.db.sql("select name from `tabCustomer` where name=%s for update", (cust,))
			held.append(1)
			while not release:
				time.sleep(0.05)
			frappe.db.rollback()

		res = {}
		t = S.in_ctx("Administrator", hold, res, "h")
		for _ in range(100):
			if held:
				break
			time.sleep(0.05)
		self.assertTrue(held)
		try:
			self.as_(C1)
			t0 = time.monotonic()
			payable, r = quote([line(ITEM)], profile=P3A, customer=cust, redeem_loyalty_points=True, loyalty_points=10)
			self.assertLess(time.monotonic() - t0, 3)
			self.assertTrue(payable)
		finally:
			release.append(1)
			t.join(10)

	def test_n14_the_price_stream_has_no_customer_prices_and_item_groups_expand(self):
		from daybox_adapter.api import catalogue_delta

		frappe.set_user("Administrator")
		ip = frappe.new_doc("Item Price")
		ip.update({"item_code": ITEM, "price_list": "Standard Selling", "price_list_rate": 1, "selling": 1, "customer": "DBX T Plain"})
		ip.insert()
		frappe.db.commit()
		try:
			self.as_(C1)
			cur, seen = None, []
			for _ in range(200):
				d = catalogue_delta(cursor=cur, pos_profile=P3A, limit=500) if cur else catalogue_delta(pos_profile=P3A, limit=500)
				seen += d["prices"]
				cur = d.get("next_cursor") or d.get("cursor")
				if not d.get("has_more"):
					break
			self.assertTrue(seen)
			self.assertFalse([p for p in seen if p.get("customer")])
		finally:
			frappe.set_user("Administrator")
			frappe.delete_doc("Item Price", ip.name, force=True, ignore_permissions=True)
			frappe.db.commit()

	def test_the_wire_hash_guards_shift_open_close_and_customer_create(self):
		from daybox_adapter.api import customer_create, shift_close, shift_close_prepare, shift_open

		bad = "sha256:" + "1" * 64
		self.as_(C1)
		with self.assertRaises(E.ValidationFailed) as cm:
			customer_create(request_id=uid(), customer_name="P3 Hash", payload_hash=bad)
		self.assertEqual(cm.exception.details["reason"], "payload_hash_mismatch")
		kw = dict(request_id=uid(), customer_name="P3 Hash " + uid()[:6])
		self.assertTrue(customer_create(**kw, payload_hash=S.wire_hash(kw))["customer"])
		with self.assertRaises(E.ValidationFailed) as cm:
			shift_open(terminal_id="T-9", pos_profile=P3A, request_id=uid(), balance_details=[], payload_hash=bad)
		self.assertEqual(cm.exception.details["reason"], "payload_hash_mismatch")
		prep = shift_close_prepare(opening_entry=self.oe[P3A])
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in S.expected_rows(self.oe[P3A])]
		with self.assertRaises(E.ValidationFailed) as cm:
			shift_close(opening_entry=self.oe[P3A], request_id=uid(), counts=counts, payload_hash=bad)
		self.assertEqual(cm.exception.details["reason"], "payload_hash_mismatch")
		from daybox_adapter.api import shift_close_abort

		shift_close_abort(opening_entry=self.oe[P3A])

	def test_the_wire_hash_of_a_sale_and_a_return_is_the_body_as_received(self):
		"""A coupon, a loyalty redemption and a return without remarks hash from the request itself (N1)."""
		from daybox_adapter.api import submit_return, submit_sale

		self.as_(C1)
		payable, _ = quote([line(ITEM)], profile=P3A)
		kw = sale(uid(), self.oe[P3A], [line(ITEM)], self.card(payable), payable, profile=P3A)
		bad = dict(kw, payload_hash="sha256:" + "2" * 64)
		with self.assertRaises(E.ValidationFailed) as cm:
			submit_sale(**bad)
		self.assertEqual(cm.exception.details["reason"], "payload_hash_mismatch")
		self.assertEqual(cm.exception.details["server_payload_hash"], kw["payload_hash"])
		inv = submit_sale(**kw)["invoice"]
		rows = self.rows(inv, qty=1)
		exp = self.refund_quote(C1, inv, rows)
		rkw = return_kw(self.oe[P3A], inv, rows, [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], exp)
		self.assertNotIn("remarks", rkw)  # omitted, not null: the adapter hashes what it received
		self.as_(C1)
		self.assertTrue(submit_return(**rkw)["invoice"])


if __name__ == "__main__":
	unittest.main()
