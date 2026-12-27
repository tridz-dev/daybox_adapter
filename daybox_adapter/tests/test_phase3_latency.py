# SPDX-License-Identifier: GPL-3.0-only
"""Phase 3 latency changes behind a parity corpus (review: Latency, optimisations 1 to 5).

Each optimisation can be switched off with ``frappe.flags.daybox_legacy_<name>`` (``common.legacy``): ``smv`` (no second
set_missing_values), ``links`` (link validation skipped), ``elevation`` (insert as Administrator), ``reload`` (reload
after the insert), ``cache`` (per-request caches). A case is one wire request. It is run once with everything legacy and
then with each optimisation alone and with all of them; every run is rolled back (``frappe.db.commit`` is a no-op for the
run), so each starts from the same database and the invoices even have the same names. The runs must agree on every
field of the invoice and its rows, on GL Entry, Stock Ledger Entry, Payment Ledger Entry, Loyalty Point Entry, Bin and
Coupon Code, and on the response.

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_phase3_latency -v
"""

import os
import unittest

import frappe

from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, C2, ITEM, P3A, P3B, S2
from daybox_adapter.tests.test_phase3 import Base3
from daybox_adapter.tests.support import line, quote, sale, uid

OPTIMISATIONS = ("smv", "links", "elevation", "reload", "cache")
# The insert as the cashier needs no second set_missing_values: that call asks for Account permission as the session
# user (DEVIATIONS 3), so those two are switched together.
GROUPS = (("smv",), ("links",), ("smv", "elevation"), ("reload",), ("cache",))
# item_row / tax_row are random child names; owner and modified_by of the document and its rows are what N7 changes on purpose
# (the insert runs as the cashier; the ledgers are compared on their own, with owner)
VOLATILE = {"item_row", "tax_row", "row", "owner", "modified_by", "creation", "modified", "posting_time", "_user_tags", "_comments", "_assign", "_liked_by", "name", "idx_"}


def scrub(x, keep_name=False):
	if x is None:
		return ""  # NULL and '' are the same empty text (the skipped set_missing_values leaves some text columns NULL)
	if isinstance(x, dict):
		# child_docname is a random row name: snapshot() has already replaced it by the linked row's (item_code, idx)
		return {k: scrub(v) for k, v in x.items() if k not in VOLATILE or (keep_name and k == "name")}
	if isinstance(x, list):
		return [scrub(v) for v in x]
	return x


def rows(sql, *a):
	return [list(map(str, r)) for r in frappe.db.sql(sql, a)]


def link_targets(d):
	"""Replace the random row name in each Pricing Rule Detail's ``child_docname`` by the row it points at: ``item_code#idx``
	of the item row, ``<unlinked>`` when it points at nothing, so the parity compares the target, not whether there is one
	(review D5)."""
	targets = {r.name: f"{r.item_code}#{r.idx}" for r in d.get("items") or []}
	for pr in d.get("pricing_rules") or []:
		v = pr.get("child_docname")
		pr["child_docname"] = targets.get(v, f"<dangling {v}>") if v else "<unlinked>"


def credit_rows(inv):
	"""What a credit note tender posted besides the invoice: the Journal Entry that references the invoice, its accounts,
	GL Entry and Payment Ledger Entry rows, each with owner and modified_by (review D4)."""
	jes = frappe.db.sql_list("select distinct parent from `tabJournal Entry Account` where reference_type='Sales Invoice' and reference_name=%s order by parent", (inv,))
	out = []
	for je in jes:
		out.append({
			"je": rows("select name, voucher_type, total_debit, total_credit, docstatus, owner, modified_by from `tabJournal Entry` where name=%s", je),
			"accounts": rows("select account, debit, credit, reference_type, reference_name, owner, modified_by from `tabJournal Entry Account` "
				"where parent=%s order by account, debit, credit", je),
			"gl": rows("select account, party, debit, credit, against_voucher, is_cancelled, owner, modified_by from `tabGL Entry` "
				"where voucher_type='Journal Entry' and voucher_no=%s order by account, debit, credit", je),
			"ple": rows("select account, party, amount, against_voucher_type, against_voucher_no, owner, modified_by from `tabPayment Ledger Entry` "
				"where voucher_type='Journal Entry' and voucher_no=%s order by account, amount", je),
		})
	return out


def snapshot(out, doctype="Sales Invoice", extra=None):
	inv = out["invoice"]
	d = frappe.get_doc(doctype, inv).as_dict(convert_dates_to_str=True)
	link_targets(d)
	codes = [r.item_code for r in d.get("items") or []]
	snap = {
		"credit": credit_rows(inv),
		"extra": extra() if extra else None,
		"invoice": scrub(d, keep_name=True),
		"gl": rows("select account, party_type, party, debit, credit, debit_in_account_currency, credit_in_account_currency, against, cost_center, "
			"is_cancelled, remarks, owner, modified_by from `tabGL Entry` where voucher_no=%s order by account, debit, credit, against", inv),
		"sle": rows("select item_code, warehouse, actual_qty, qty_after_transaction, valuation_rate, incoming_rate, stock_value_difference, "
			"stock_value, owner, modified_by from `tabStock Ledger Entry` where voucher_no=%s order by item_code, actual_qty", inv),
		"ple": rows("select account, party, amount, amount_in_account_currency, against_voucher_no, owner from `tabPayment Ledger Entry` "
			"where voucher_no=%s order by account, amount", inv),
		"loyalty": rows("select loyalty_program, customer, loyalty_points, purchase_amount, invoice_type, redeem_against from `tabLoyalty Point Entry` "
			"where invoice=%s order by loyalty_points", inv),
		"bin": rows("select item_code, actual_qty, stock_value from tabBin where warehouse=%s and item_code in %s order by item_code", S.WH, tuple(codes) or ("",)),
		"coupons": rows("select name, used from `tabCoupon Code` order by name"),
		"response": scrub({k: v for k, v in out.items() if k != "meta"}),
	}
	snap["response"].pop("posting_datetime", None)
	snap["response"].get("receipt", {}).pop("posting_datetime", None)
	return snap


def diff(a, b, path=""):
	"""Paths at which two snapshots differ."""
	if isinstance(a, dict) and isinstance(b, dict):
		out = []
		for k in sorted(set(a) | set(b)):
			out += diff(a.get(k, "<absent>"), b.get(k, "<absent>"), f"{path}.{k}")
		return out
	if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
		out = []
		for i, (x, y) in enumerate(zip(a, b, strict=True)):
			out += diff(x, y, f"{path}[{i}]")
		return out
	return [] if a == b else [f"{path}: {a!r} != {b!r}"]


class TestParity(Base3):
	shifts = {P3A: C1, P3B: C2}
	maxDiff = None

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._coupon = S.fresh_coupon("R1-CART15").__enter__()  # the "coupon" case needs the seed coupon unused
		cls.plain, cls.loyal = S.new_customer("P3 Plain"), P.new_loyal()
		cls.credit_customer = S.new_customer("P3 Credit")
		cls.note, cls.note_balance = cls._make_note(cls.credit_customer)
		cls.returnable = cls._committed_sale()
		cls.returnable_named = cls._committed_sale(cls.plain)
		S.set_profile(P3B, apply_discount_on="Net Total")
		cls.cases = cls._corpus()

	@classmethod
	def tearDownClass(cls):
		S.set_profile(P3B, apply_discount_on="Grand Total")
		cls._coupon.__exit__()
		super().tearDownClass()

	@classmethod
	def _make_note(cls, customer):
		from daybox_adapter.api import return_prepare, submit_return, submit_sale

		frappe.set_user(C1)
		lines = [line(ITEM, 2)]
		payable, _ = quote(lines, profile=P3A, customer=customer)
		inv = submit_sale(**sale(uid(), cls.oe[P3A], lines, [{"mode_of_payment": "Card", "amount_minor": payable}], payable, profile=P3A,
			customer=customer))["invoice"]
		frappe.db.rollback()
		rws = [{"row": r.name, "qty": 1} for r in frappe.get_doc("Sales Invoice", inv).items]
		exp = return_prepare(invoice=inv, rows=rws)["quote"]["refund_minor"]
		out = submit_return(**P.return_kw(cls.oe[P3A], inv, rws, [], exp, mode="credit_note"))
		return out["invoice"], out["credit_note"]["balance_minor"]

	@classmethod
	def _committed_sale(cls, customer=None):
		from daybox_adapter.api import submit_sale

		frappe.set_user(C1)
		lines = [line("DBX-0012", 2)]
		payable, _ = quote(lines, profile=P3A, customer=customer)
		out = submit_sale(**sale(uid(), cls.oe[P3A], lines, [{"mode_of_payment": "Card", "amount_minor": payable}], payable, profile=P3A,
			customer=customer))
		frappe.db.rollback()
		return out["invoice"]

	@classmethod
	def _corpus(cls):
		"""(name, user, profile, lines, cart extras, customer, tenders override (callable(payable, due) or None))"""
		card = None

		def credit(payable, due):
			return [{"credit_note": cls.note, "amount_minor": cls.note_balance}, {"mode_of_payment": "Card", "amount_minor": due - cls.note_balance}]

		def cash_change(payable, due):
			return [{"mode_of_payment": "Cash", "amount_minor": due, "tendered_minor": due + 1000}]

		def split(payable, due):
			return [{"mode_of_payment": "Cash", "amount_minor": 2000}, {"mode_of_payment": "Card", "amount_minor": due - 2000}]

		return [
			("plain", C1, P3A, [line(ITEM)], {}, None, card),
			("two lines, quantities", C1, P3A, [line("DBX-0002", 3), line("DBX-0006", 2, lid="L2")], {}, None, card),
			("line percent discount", C1, P3A, [line(ITEM, discount_pct=10)], {}, None, card),
			("line amount discount", C1, P3A, [line("DBX-0009", discount_amount_minor=500)], {}, None, card),
			("bill discount percent, grand total", C1, P3A, [line("DBX-0012", 2)], {"additional_discount_pct": 5}, None, card),
			("bill discount amount, grand total", C1, P3A, [line("DBX-0003", 2)], {"additional_discount_amount_minor": 300}, None, card),
			("bill discount percent, net total", C2, P3B, [line("DBX-0012", 2)], {"additional_discount_pct": 5}, None, card),
			("pricing rule: percent on 5 or more", C1, P3A, [line("DBX-0006", 6)], {}, None, card),
			("pricing rule: amount off", C1, P3A, [line("DBX-0002")], {}, None, card),
			("pricing rule: buy 2 get 1 free", C1, P3A, [line("DBX-0003", 2)], {}, None, card),
			("pricing rule: free other item", C1, P3A, [line("DBX-0004")], {}, None, card),
			("coupon", C1, P3A, [line("DBX-0012", 3)], {"coupon_code": "R-CART"}, cls.plain, card),
			("loyalty earn", C1, P3A, [line("DBX-0009", 3)], {}, cls.loyal, card),
			("loyalty redemption", C1, P3A, [line("DBX-0009", 4)], {"redeem_loyalty_points": True, "loyalty_points": 30}, cls.loyal, card),
			("credit note tender", C1, P3A, [line(ITEM, 3)], {}, cls.credit_customer, credit),
			("cash with change", C1, P3A, [line(ITEM)], {}, None, cash_change),
			("split cash and card", C1, P3A, [line("DBX-0007", 2)], {}, None, split),
			("rate override approved by a supervisor on the cashier's shift", S2, P3A, [line(ITEM, rate_minor=8000)], {}, None, card),
		]

	def build(self, case):
		from daybox_adapter.api import submit_sale

		name, user, profile, lines, extra, customer, tenders = case
		self.as_(user)
		payable, prev = quote(lines, profile=profile, customer=customer, **extra)
		due = prev["totals"]["tender_due_minor"]
		t = tenders(payable, due) if tenders else [{"mode_of_payment": "Card", "amount_minor": due}]
		kw = sale(uid(), self.oe[profile], lines, t, payable, profile=profile, customer=customer, **extra)
		return lambda: submit_sale(**kw), user

	def run_variant(self, make, legacy):
		"""One run, rolled back. Returns the snapshot."""
		fn, user = make
		frappe.db.rollback()
		names = {f"daybox_legacy_{n}": True for n in legacy}
		frappe.flags.update(names)
		real = frappe.db.commit
		frappe.db.commit = lambda *a, **k: None
		try:
			frappe.set_user(user)
			out = fn()
			return snapshot(out)
		finally:
			frappe.db.commit = real
			for k in names:
				frappe.flags.pop(k, None)
			frappe.db.rollback()

	def run_return(self, kw_fn, user, legacy):
		frappe.db.rollback()
		names = {f"daybox_legacy_{n}": True for n in legacy}
		frappe.flags.update(names)
		real = frappe.db.commit
		frappe.db.commit = lambda *a, **k: None
		try:
			frappe.set_user(user)
			return snapshot(kw_fn())
		finally:
			frappe.db.commit = real
			for k in names:
				frappe.flags.pop(k, None)
			frappe.db.rollback()

	def parity(self, label, runner):
		base = runner(OPTIMISATIONS)
		self.assertTrue(base["gl"] and base["response"], label)
		problems = {}
		for group in GROUPS:  # each optimisation alone (elevation only with smv: see GROUPS)
			d = diff(base, runner(tuple(o for o in OPTIMISATIONS if o not in group)))
			if d:
				problems["+".join(group)] = d[:12]
		d = diff(base, runner(()))  # all together
		if d:
			problems["all"] = d[:6]
		self.assertEqual(problems, {}, label)  # each entry: a path and the two values

	def test_sales_have_identical_invoice_gl_stock_and_response_with_every_optimisation(self):
		only = os.environ.get("DAYBOX_LAT_CASE")  # run one case while developing
		for case in [c for c in self.cases if not only or c[0].startswith(only)]:
			with self.subTest(case=case[0]):
				make = self.build(case)
				self.parity(case[0], lambda legacy, make=make: self.run_variant(make, legacy))

	def test_returns_have_identical_documents_with_every_optimisation(self):
		from daybox_adapter.api import return_prepare, submit_return

		self.as_(C1)
		inv = self.returnable
		rws = [{"row": r.name, "qty": 1} for r in frappe.get_doc("Sales Invoice", inv).items]
		exp = return_prepare(invoice=inv, rows=rws)["quote"]["refund_minor"]
		cases = {
			"card refund": return_kw_card(self.oe[P3A], inv, rws, exp),
		}
		named = self.returnable_named
		nrws = [{"row": r.name, "qty": 1} for r in frappe.get_doc("Sales Invoice", named).items]
		nexp = return_prepare(invoice=named, rows=nrws)["quote"]["refund_minor"]
		cases["credit note"] = P.return_kw(self.oe[P3A], named, nrws, [], nexp, mode="credit_note")
		for name, kw in cases.items():
			with self.subTest(case=name):
				self.parity(name, lambda legacy, kw=kw: self.run_return(lambda: submit_return(**kw), C1, legacy))


def return_kw_card(oe, inv, rws, exp):
	return P.return_kw(oe, inv, rws, [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], exp)


if __name__ == "__main__":
	unittest.main()
