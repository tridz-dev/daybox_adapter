# SPDX-License-Identifier: GPL-3.0-only
"""Omni-channel returns (DayBox Return Policy, docs/research/parity/OMNI_RETURNS.md), on the real site.

Two stores of one company with their own warehouses: OMNI A (``Stores - DBX``) and OMNI B (``Omni B - DBX``). Cashier 2 sells on
A (till T-OA), cashier 1 takes returns on B (till T-OB). Covers every policy scope, who may accept and supervisor approval,
the window (global, item group, item) and the not-returnable flag, the returning store's stock and accounting, partial and
repeat returns across stores, two stores returning the same row at once, online orders (invoice that moved stock, invoice
delivered by a Delivery Note, not delivered, not invoiced) with the phone rule, and the company-wide look-up.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_omni_returns -v

The policy is a site-wide single: every test sets the fields it needs and the class puts the defaults back.
"""

import random
import unittest

import frappe
from frappe.utils import add_days, flt, nowdate

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, SUP, line, quote, sale, uid

PA, PB = "DBX OMNI A", "DBX OMNI B"
SERIES_A, SERIES_B = "ACC-SINV-OMA-.YYYY.-", "ACC-SINV-OMB-.YYYY.-"
WH_A, WH_B = S.WH, "Omni B - DBX"
TA, TB = "T-OA", "T-OB"
BR_N, BR_S = "DBX Omni North", "DBX Omni South"
UTM = "DBX Omni Web"
ROLE = "DayBox Returns"
ITEM = "DBX-0009"
DEFAULTS = {"scope": "Anywhere in the company", "stores": [], "rules": [], "window_days": 30, "window_from": "Invoice date",
	"online_returns": 0, "online_naming_series": "", "online_utm_sources": "", "online_require_phone": 1,
	"online_refund": "Credit note only", "phone_min_digits": 8}


def set_policy(**fields):
	who = frappe.session.user
	frappe.db.rollback()
	frappe.set_user("Administrator")
	doc = frappe.get_single("DayBox Return Policy")
	for k, v in {**DEFAULTS, **fields}.items():
		doc.set(k, v)
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	frappe.set_user(who)


def ensure_omni_fixtures():
	frappe.set_user("Administrator")
	if not frappe.db.exists("Warehouse", WH_B):
		w = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Omni B", "company": "DayBox Test Co", "parent_warehouse": "All Warehouses - DBX"})
		w.insert(ignore_permissions=True)
	for b in (BR_N, BR_S):
		if not frappe.db.exists("Branch", b):
			frappe.get_doc({"doctype": "Branch", "branch": b}).insert(ignore_permissions=True)
	if not frappe.db.exists("UTM Source", UTM):
		frappe.get_doc({"doctype": "UTM Source", "name": UTM}).insert(ignore_permissions=True)
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 0}).insert(ignore_permissions=True)
	src = S.PROFILE if frappe.db.exists("POS Profile", S.PROFILE) else "DBX Adapter Counter"
	for name, wh in ((PA, WH_A), (PB, WH_B)):
		if not frappe.db.exists("POS Profile", name):
			p = frappe.copy_doc(frappe.get_doc("POS Profile", src))
			p.__newname = name
			p.warehouse = wh
			p.set("applicable_for_users", [{"user": u} for u in (C1, C2, SUP) if frappe.db.exists("User", u)])
			p.flags.ignore_permissions = True
			p.insert()
		frappe.db.sql("update `tabPOS Payment Method` set allow_in_returns=1 where parent=%s", (name,))
	S.ensure_series(PA, SERIES_A)
	S.ensure_series(PB, SERIES_B)
	frappe.db.commit()


def bin_qty(item, wh):
	return flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": wh}, "actual_qty"))


class Omni(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		ensure_omni_fixtures()
		set_policy()
		for p in (PA, PB):
			S.close_stale(p)
		cls.oa = S.open_shift(C2, TA, PA)
		cls.ob = S.open_shift(C1, TB, PB)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		set_policy()
		frappe.set_user("Administrator")
		for p in (PA, PB):
			frappe.db.set_value("POS Profile", p, "daybox_branch", None)
		frappe.db.set_value("Item", ITEM, {"daybox_not_returnable": 0, "daybox_return_window_days": 0})
		frappe.db.set_value("Item Group", frappe.db.get_value("Item", ITEM, "item_group"), {"daybox_not_returnable": 0, "daybox_return_window_days": 0})
		frappe.db.commit()
		for oe in (cls.oa, cls.ob):
			S.close_shift(oe)
		frappe.db.commit()

	def setUp(self):
		set_policy()  # each test starts from the defaults and sets what it needs

	def as_(self, user):
		frappe.db.rollback()
		frappe.set_user(user)

	# ---- helpers ------------------------------------------------------------------------------------------------------

	def sell(self, qty=2, customer=None, item=ITEM):
		"""A cash sale on store A by cashier 2."""
		self.as_(C2)
		lines = [line(item, qty)]
		payable, _ = quote(lines, profile=PA, customer=customer)
		return self._submit(sale(uid(), self.oa, lines, [{"mode_of_payment": "Cash", "amount_minor": payable}], payable, terminal=TA,
			profile=PA, customer=customer))

	def _submit(self, kw):
		from daybox_adapter.api import submit_sale

		return submit_sale(**kw)

	def rows(self, invoice):
		frappe.db.rollback()
		return [r.name for r in frappe.get_doc("Sales Invoice", invoice).items]

	def prep(self, invoice, user=C1, oe=None, **kw):
		from daybox_adapter.api import return_prepare

		self.as_(user)
		return return_prepare(invoice=invoice, opening_entry=oe or self.ob, **kw)

	def quote_of(self, invoice, rows, user=C1, oe=None, **kw):
		return self.prep(invoice, user, oe, rows=rows, **kw)["quote"]["refund_minor"]

	def ret(self, invoice, rows, user=C1, oe=None, terminal=TB, mode="original_tender", refunds=None, expected=None, **kw):
		from daybox_adapter.api import submit_return

		oe = oe or self.ob
		if expected is None:
			expected = self.quote_of(invoice, rows, C1 if user == SUP else user, oe, **({"customer_mobile": kw["customer_mobile"]}
				if kw.get("customer_mobile") else {}))
		if refunds is None:
			refunds = [] if mode == "credit_note" else [{"mode_of_payment": "Cash", "amount_minor": expected}]
		self.as_(user)
		body = dict(request_id=uid(), terminal_id=terminal, opening_entry=oe, return_against=invoice, rows=rows, refunds=refunds,
			expected_refund_minor=expected, reason_code="damaged", refund_mode=mode, **kw)
		return submit_return(**body, payload_hash=S.wire_hash(body))

	def reason_of(self, exc):
		return exc.details.get("reason")

	# ---- online orders ------------------------------------------------------------------------------------------------

	def customer(self):
		digits = "9" + "".join(random.choice("0123456789") for _ in range(9))
		who = frappe.session.user
		frappe.set_user("Administrator")
		c = frappe.get_doc({"doctype": "Customer", "customer_name": f"DBX Omni {uid()[:8]}", "customer_group": "Individual",
			"customer_type": "Individual", "territory": "All Territories", "mobile_no": f"+91 {digits[:5]} {digits[5:]}"})
		c.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.set_user(who)
		return c.name, digits

	def online_invoice(self, customer, qty=2, update_stock=True, via_dn=False, item=ITEM, utm=UTM, paid=False):
		"""A web-shop invoice (not made by a till): with stock moved by the invoice, by a Delivery Note, or not at all."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		rate = flt(frappe.db.get_value("Item Price", {"item_code": item, "price_list": "Standard Selling"}, "price_list_rate")) or 100
		if via_dn:
			from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

			dn = frappe.get_doc({"doctype": "Delivery Note", "company": "DayBox Test Co", "customer": customer, "posting_date": nowdate(),
				"items": [{"item_code": item, "qty": qty, "rate": rate, "warehouse": WH_A}]})
			dn.insert(ignore_permissions=True)
			dn.submit()
			si = make_sales_invoice(dn.name)
		else:
			si = frappe.get_doc({"doctype": "Sales Invoice", "company": "DayBox Test Co", "customer": customer, "posting_date": nowdate(),
				"update_stock": 1 if update_stock else 0, "set_warehouse": WH_A,
				"items": [{"item_code": item, "qty": qty, "rate": rate, "warehouse": WH_A}]})
		si.utm_source = utm
		si.insert(ignore_permissions=True)
		si.submit()
		if paid:  # paid on the web: a Payment Entry against the invoice
			from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

			pe = get_payment_entry("Sales Invoice", si.name)
			pe.reference_no, pe.reference_date = "WEB-PAY", nowdate()
			pe.insert(ignore_permissions=True)
			pe.submit()
		frappe.db.commit()
		return si.name


class TestOmniStores(Omni):
	def test_default_policy_returns_a_bill_of_another_store_into_this_store(self):
		from daybox_adapter.api import return_lookup

		sold = self.sell(2)
		inv = sold["invoice"]
		self.as_(C1)
		found = return_lookup(term=inv, opening_entry=self.ob)["rows"]
		self.assertEqual(len(found), 1)
		self.assertEqual((found[0]["returnable"], found[0]["tier"], found[0]["pos_profile"], found[0]["terminal_id"]),
			(True, "other_store", PA, TA))
		p = self.prep(inv)
		self.assertTrue(p["returnable"])
		self.assertEqual((p["origin"]["pos_profile"], p["origin"]["tier"], p["origin"]["channel"]), (PA, "other_store", "pos"))
		self.assertEqual(p["origin"]["payable_minor"], sold["totals"]["payable_minor"])
		self.assertEqual(p["approvals_needed"], [])
		a0, b0 = bin_qty(ITEM, WH_A), bin_qty(ITEM, WH_B)
		out = self.ret(inv, [{"row": self.rows(inv)[0], "qty": 2}])
		self.assertEqual(out["refunded_minor"], sold["totals"]["payable_minor"])
		frappe.db.rollback()
		doc = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((doc.pos_profile, doc.return_against, doc.daybox_return_scope, doc.owner, doc.update_stock), (PB, inv, "other_store", C1, 1))
		self.assertTrue(doc.name.startswith("ACC-SINV-OMB-"), doc.name)  # the returning store's series
		self.assertEqual({i.warehouse for i in doc.items}, {WH_B})
		self.assertEqual((bin_qty(ITEM, WH_A), bin_qty(ITEM, WH_B)), (a0, b0 + 2))  # stock back where the customer brought it
		# valued at the original's outgoing rate (ERPNext's return-against valuation, not the receiving warehouse's)
		out_rate = frappe.db.sql("select abs(stock_value_difference/actual_qty) from `tabStock Ledger Entry` where voucher_no=%s and item_code=%s "
			"and is_cancelled=0", (inv, ITEM))[0][0]
		in_rate = frappe.db.sql("select incoming_rate, warehouse from `tabStock Ledger Entry` where voucher_no=%s and item_code=%s and is_cancelled=0",
			(doc.name, ITEM))[0]
		self.assertAlmostEqual(flt(in_rate[0]), flt(out_rate), 2)
		self.assertEqual(in_rate[1], WH_B)
		# the refund left B's drawer: the cash account of B's mode, in B's shift
		self.assertEqual([(r.mode_of_payment, flt(r.amount)) for r in doc.payments], [("Cash", -flt(sold["totals"]["payable_minor"]) / 100)])
		ev = frappe.db.get_value("DayBox Audit Event", {"event": "return.created", "request_id": doc.daybox_request_id}, "details")
		d = frappe.parse_json(ev)
		self.assertEqual((d["tier"], d["sold_at"], d["returned_at"], d["warehouse"], d["sold_on_till"]), ("other_store", PA, PB, WH_B, TA))
		self.assertEqual(self.prep(inv)["reason_not_returnable"], "fully_returned")

	def test_partial_and_repeat_returns_across_stores_never_exceed_what_was_sold(self):
		from daybox_adapter.api.errors import ReturnCapExceeded

		inv = self.sell(3)["invoice"]
		row = self.rows(inv)[0]
		self.ret(inv, [{"row": row, "qty": 1}], user=C2, oe=self.oa, terminal=TA)  # 1 at the store that sold it
		self.ret(inv, [{"row": row, "qty": 1}])  # 1 at store B
		with self.assertRaises(ReturnCapExceeded):
			self.ret(inv, [{"row": row, "qty": 2}], expected=1)
		p = self.prep(inv)
		self.assertEqual((p["rows"][0]["returned_qty"], p["rows"][0]["returnable_qty"]), (2, 1))
		with self.assertRaises(ReturnCapExceeded):
			self.ret(inv, [{"row": row, "qty": 2}], user=C2, oe=self.oa, terminal=TA, expected=1)
		self.ret(inv, [{"row": row, "qty": 1}], user=C2, oe=self.oa, terminal=TA)
		self.assertEqual(self.prep(inv)["reason_not_returnable"], "fully_returned")
		frappe.db.rollback()
		self.assertEqual(frappe.db.sql("select sum(abs(i.qty)) from `tabSales Invoice Item` i join `tabSales Invoice` p on p.name=i.parent "
			"where p.return_against=%s and p.docstatus=1", (inv,))[0][0], 3)

	def test_two_stores_returning_the_same_row_at_once_return_it_once(self):
		from daybox_adapter.api import submit_return

		inv = self.sell(1)["invoice"]
		row = self.rows(inv)[0]
		refund = self.quote_of(inv, [{"row": row, "qty": 1}])
		frappe.db.commit()
		results = {}

		def call(oe, terminal):
			def go():
				body = dict(request_id=uid(), terminal_id=terminal, opening_entry=oe, return_against=inv, rows=[{"row": row, "qty": 1}],
					refunds=[{"mode_of_payment": "Cash", "amount_minor": refund}], expected_refund_minor=refund, reason_code="damaged",
					refund_mode="original_tender")
				return submit_return(**body, payload_hash=S.wire_hash(body))
			return go

		ts = [S.in_ctx(C1, call(self.ob, TB), results, "b"), S.in_ctx(C2, call(self.oa, TA), results, "a")]
		for t in ts:
			t.join()
		oks = [k for k, (st, _) in results.items() if st == "ok"]
		errs = [type(v).__name__ for st, v in results.values() if st == "err"]
		self.assertEqual(len(oks), 1, results)
		self.assertEqual(errs, ["ReturnCapExceeded"], results)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sales Invoice", {"return_against": inv, "docstatus": 1}), 1)


class TestOmniPolicy(Omni):
	def test_each_scope_accepts_and_refuses_as_configured(self):
		from daybox_adapter.api.errors import ReturnNotAllowed

		inv = self.sell(1)["invoice"]
		row = [{"row": self.rows(inv)[0], "qty": 1}]
		cases = [
			({"scope": "Original store only"}, "scope_store", True),
			({"scope": "Original till only"}, "scope_till", True),
			({"scope": "Same branch"}, "scope_branch", True),  # no branch set: each store is its own branch
			({"scope": "Selected stores", "stores": [{"pos_profile": PA}]}, "scope_stores", True),
			({"scope": "Selected stores", "stores": [{"pos_profile": PA}, {"pos_profile": PB}]}, None, False),
			({"scope": "Anywhere in the company"}, None, False),
		]
		for fields, reason, _ in cases:
			set_policy(**fields)
			p = self.prep(inv)
			self.assertEqual((p["returnable"], p["reason_not_returnable"]), (reason is None, reason), fields)
			if reason:
				self.assertEqual((p["rows"], p["origin"]["pos_profile"], p["origin"]["posting_date"]), ([], PA, nowdate()))
				self.assertNotIn("customer_name", p["origin"])  # a refused bill shows only where and when
		set_policy(scope="Original store only")
		with self.assertRaises(ReturnNotAllowed) as cm:
			self.ret(inv, row, expected=1)
		self.assertEqual((self.reason_of(cm.exception), cm.exception.details["origin"]["pos_profile"]), ("scope_store", PA))
		# the original till: the same till takes it, another till of the same store does not
		set_policy(scope="Original till only")
		self.assertTrue(self.prep(inv, C2, self.oa, terminal_id=TA)["returnable"])
		self.assertEqual(self.prep(inv, C2, self.oa, terminal_id="T-OTHER")["reason_not_returnable"], "scope_till")
		# a branch: both stores in North
		set_policy(scope="Same branch")
		frappe.set_user("Administrator")
		frappe.db.set_value("POS Profile", PA, "daybox_branch", BR_N)
		frappe.db.set_value("POS Profile", PB, "daybox_branch", BR_N)
		frappe.db.commit()
		self.assertTrue(self.prep(inv)["returnable"])
		frappe.set_user("Administrator")
		frappe.db.set_value("POS Profile", PB, "daybox_branch", BR_S)
		frappe.db.commit()
		self.assertEqual(self.prep(inv)["reason_not_returnable"], "scope_branch")
		# selected stores by branch
		set_policy(scope="Selected stores", stores=[{"branch": BR_N}, {"branch": BR_S}])
		self.assertTrue(self.prep(inv)["returnable"])
		out = self.ret(inv, row)
		self.assertTrue(out["invoice"])

	def test_who_may_accept_and_supervisor_approval_per_place_of_purchase(self):
		from daybox_adapter.api.errors import SupervisorRequired

		inv = self.sell(2)["invoice"]
		row = self.rows(inv)[0]
		set_policy(rules=[{"applies_to": "Other store", "accept_role": ROLE, "approval": "Above refund threshold"}])
		self.assertEqual(self.prep(inv)["approvals_needed"], ["return_acceptor"])
		with self.assertRaises(SupervisorRequired) as cm:
			self.ret(inv, [{"row": row, "qty": 1}])
		self.assertEqual(cm.exception.details.get("approval_for"), "return_acceptor")
		# a supervisor on the cashier's shift approves (compat role approval in the suites)
		out = self.ret(inv, [{"row": row, "qty": 1}], user=SUP)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "daybox_approved_by"), SUP)
		# a cashier with the role accepts alone
		frappe.set_user("Administrator")
		u = frappe.get_doc("User", C1)
		u.add_roles(ROLE)
		try:
			self.assertEqual(self.prep(inv)["approvals_needed"], [])
			self.ret(inv, [{"row": row, "qty": 1}])
		finally:
			frappe.set_user("Administrator")
			frappe.get_doc("User", C1).remove_roles(ROLE)
			frappe.db.commit()
		# the same store, approval always
		inv2 = self.sell(1)["invoice"]
		set_policy(rules=[{"applies_to": "Same till", "approval": "Always"}])
		self.assertEqual(self.prep(inv2, C2, self.oa, terminal_id=TA)["approvals_needed"], ["return_policy"])
		with self.assertRaises(SupervisorRequired) as cm:
			self.ret(inv2, [{"row": self.rows(inv2)[0], "qty": 1}], user=C2, oe=self.oa, terminal=TA)
		self.assertEqual(cm.exception.details.get("approval_for"), "return_policy")
		self.assertEqual(self.prep(inv2)["approvals_needed"], [])  # store B: other store, no rule

	def test_window_item_group_item_overrides_and_not_returnable(self):
		from daybox_adapter.api.errors import ReturnNotAllowed

		inv = self.sell(1)["invoice"]
		row = [{"row": self.rows(inv)[0], "qty": 1}]
		frappe.set_user("Administrator")
		frappe.db.set_value("Sales Invoice", inv, "posting_date", add_days(nowdate(), -40), update_modified=False)
		frappe.db.commit()
		group = frappe.db.get_value("Item", ITEM, "item_group")
		p = self.prep(inv)
		self.assertEqual((p["reason_not_returnable"], p["rows"][0]["row_reason"], p["rows"][0]["window_days"]), ("window", "window", 30))
		with self.assertRaises(ReturnNotAllowed):
			self.ret(inv, row, expected=1)
		self.assertIn("window", self.prep(inv, window_override=True)["approvals_needed"])
		set_policy(window_days=60)
		self.assertTrue(self.prep(inv)["returnable"])
		set_policy(window_days=30)
		frappe.set_user("Administrator")
		frappe.db.set_value("Item Group", group, "daybox_return_window_days", 45)
		frappe.db.commit()
		p = self.prep(inv)
		self.assertEqual((p["returnable"], p["rows"][0]["window_days"]), (True, 45))
		frappe.set_user("Administrator")
		frappe.db.set_value("Item", ITEM, "daybox_return_window_days", 35)  # the item's own window wins over its group's
		frappe.db.commit()
		p = self.prep(inv)
		self.assertEqual((p["reason_not_returnable"], p["rows"][0]["window_days"]), ("window", 35))
		self.assertTrue(self.prep(inv, SUP)["returnable"])  # a supervisor may take a late return
		frappe.set_user("Administrator")
		frappe.db.set_value("Item", ITEM, {"daybox_return_window_days": 0, "daybox_not_returnable": 1})
		frappe.db.set_value("Item Group", group, "daybox_return_window_days", 0)
		frappe.db.commit()
		inv2 = self.sell(1)["invoice"]
		p = self.prep(inv2)
		self.assertEqual((p["reason_not_returnable"], p["rows"][0]["row_reason"], p["rows"][0]["returnable_qty"]), ("not_returnable", "not_returnable", 0))
		with self.assertRaises(ReturnNotAllowed) as cm:
			self.ret(inv2, [{"row": self.rows(inv2)[0], "qty": 1}], expected=1, user=SUP)
		self.assertEqual(self.reason_of(cm.exception), "not_returnable")
		frappe.set_user("Administrator")
		frappe.db.set_value("Item", ITEM, "daybox_not_returnable", 0)
		frappe.db.set_value("Item Group", group, "daybox_not_returnable", 1)  # a flag on the group counts for its items
		frappe.db.commit()
		self.assertEqual(self.prep(inv2)["reason_not_returnable"], "not_returnable")
		frappe.set_user("Administrator")
		frappe.db.set_value("Item Group", group, "daybox_not_returnable", 0)
		frappe.db.commit()

	def test_scope_and_company_rules_without_the_database(self):
		from daybox_adapter.api import omni

		frappe.local.daybox_cache = None
		p = frappe._dict({"scope": "company", "stores": {"profiles": set(), "branches": set()}})
		store = frappe._dict({"pos_profile": "B", "branch": None, "company": "Co 1"})
		bill = frappe._dict({"name": "X", "company": "Co 2", "is_created_using_pos": 1, "pos_profile": "A"})
		self.assertEqual(omni.scope_reason(bill, store, "T", p), "other_company")  # never across companies
		bill.company = "Co 1"
		self.assertIsNone(omni.scope_reason(bill, store, "T", p))
		self.assertEqual(omni.tier_of(bill, store, "T"), "other_store")
		self.assertEqual(omni.tier_of(frappe._dict(bill, pos_profile="B", daybox_terminal_id="T"), store, "T"), "same_till")
		self.assertEqual(omni.tier_of(frappe._dict(bill, is_created_using_pos=0), store, "T"), "online")
		self.assertTrue(omni._tail_eq("919876543210", "9876543210", 8))
		self.assertFalse(omni._tail_eq("43210", "9876543210", 8))
		self.assertEqual(omni._from_scan("https://x.example/app/sales-invoice/ACC-SINV-1"), "ACC-SINV-1")
		self.assertEqual(omni._from_scan("daybox://bill?invoice=ACC%2DSINV%2D2&x=1"), "ACC-SINV-2")

	def test_api_level_8(self):
		from daybox_adapter import API_LEVEL, CAPABILITIES

		self.assertGreaterEqual(API_LEVEL, 8)
		self.assertIn("omni_returns", CAPABILITIES)


class TestOmniOnline(Omni):
	def test_an_online_order_returns_at_a_till_with_the_customers_phone_as_a_credit_note(self):
		from daybox_adapter.api import return_lookup
		from daybox_adapter.api.errors import RefundTenderInvalid

		cust, digits = self.customer()
		inv = self.online_invoice(cust, 2)
		row = [{"row": self.rows(inv)[0], "qty": 1}]
		self.assertEqual(self.prep(inv)["reason_not_returnable"], "not_a_pos_sale")  # online returns are off by default
		set_policy(online_returns=1, online_utm_sources=UTM)
		self.assertEqual(self.prep(inv)["reason_not_returnable"], "phone_required")
		self.assertEqual(self.prep(inv, customer_mobile="9123456780")["reason_not_returnable"], "phone_mismatch")
		p = self.prep(inv, customer_mobile=digits)
		self.assertTrue(p["returnable"])
		self.assertEqual((p["origin"]["channel"], p["origin"]["tier"], p["refund_modes_allowed"]), ("online", "online", ["credit_note"]))
		self.as_(C1)
		by_phone = return_lookup(mobile=digits[-8:], opening_entry=self.ob)["rows"]
		self.assertEqual([(r["invoice"], r["returnable"], r["channel"]) for r in by_phone], [(inv, True, "online")])
		by_number = return_lookup(term=inv, opening_entry=self.ob)["rows"]
		self.assertEqual(by_number[0]["reason"], "phone_required")
		self.assertNotIn("customer_name", by_number[0])  # nothing about the customer before the phone matched
		self.assertEqual(self.prep(inv)["rows"], [])
		with self.assertRaises(RefundTenderInvalid) as cm:
			self.ret(inv, row, customer_mobile=digits)
		self.assertEqual(self.reason_of(cm.exception), "online_credit_note_only")
		b0 = bin_qty(ITEM, WH_B)
		due0 = flt(frappe.db.get_value("Sales Invoice", inv, "outstanding_amount"))
		out = self.ret(inv, row, mode="credit_note", customer_mobile="+91 " + digits)
		self.assertEqual(out["refund_mode"], "credit_note")
		# the order was not paid yet: the credit settles its balance, nothing is left to spend
		self.assertEqual((out["credit_note"]["balance_minor"], out["credit_note"]["applied_to"]), (0, inv))
		frappe.db.rollback()
		doc = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((doc.pos_profile, doc.daybox_return_scope, doc.update_stock, doc.customer), (PB, "online", 1, cust))
		self.assertEqual(bin_qty(ITEM, WH_B), b0 + 1)
		self.assertAlmostEqual(flt(frappe.db.get_value("Sales Invoice", inv, "outstanding_amount")), due0 + flt(doc.grand_total), 2)
		set_policy(online_returns=1, online_utm_sources=UTM, online_refund="Credit note or till tender with a supervisor")
		with self.assertRaises(RefundTenderInvalid) as cm:  # no money out for an order that was never paid
			self.ret(inv, row, user=SUP, mode="other_tender", customer_mobile=digits)
		self.assertEqual(self.reason_of(cm.exception), "online_unpaid")
		# a paid online order: a credit note the customer can spend, or (policy allowing) cash with a supervisor
		paid = self.online_invoice(cust, 2, paid=True)
		prow = [{"row": self.rows(paid)[0], "qty": 1}]
		self.assertEqual(self.prep(paid, customer_mobile=digits)["refund_modes_allowed"], ["credit_note", "other_tender"])
		cn = self.ret(paid, prow, mode="credit_note", customer_mobile=digits)
		self.assertGreater(cn["credit_note"]["balance_minor"], 0)
		out = self.ret(paid, prow, user=SUP, mode="other_tender", customer_mobile=digits)
		self.assertGreater(out["refunded_minor"], 0)

	def test_an_online_order_delivered_by_a_delivery_note_returns_its_stock_by_a_delivery_note_return(self):
		set_policy(online_returns=1, online_utm_sources=UTM, online_require_phone=0)
		cust, _ = self.customer()
		inv = self.online_invoice(cust, 2, via_dn=True)
		frappe.db.rollback()
		dn = frappe.get_doc("Sales Invoice", inv).items[0].delivery_note
		self.assertTrue(dn)
		a0, b0 = bin_qty(ITEM, WH_A), bin_qty(ITEM, WH_B)
		out = self.ret(inv, [{"row": self.rows(inv)[0], "qty": 2}], mode="credit_note")
		self.assertEqual(len(out["stock_returns"]), 1)
		frappe.db.rollback()
		cn = frappe.get_doc("Sales Invoice", out["invoice"])
		dnr = frappe.get_doc("Delivery Note", out["stock_returns"][0])
		self.assertEqual((cn.update_stock, cn.return_against), (0, inv))
		self.assertEqual((dnr.is_return, dnr.return_against, dnr.docstatus, {i.warehouse for i in dnr.items}), (1, dn, 1, {WH_B}))
		self.assertEqual(sum(flt(i.qty) for i in dnr.items), -2)
		self.assertEqual((bin_qty(ITEM, WH_A), bin_qty(ITEM, WH_B)), (a0, b0 + 2))

	def test_an_online_order_not_delivered_or_not_invoiced_is_refused_with_a_reason(self):
		from daybox_adapter.api import return_lookup
		from daybox_adapter.api.errors import ReturnNotAllowed

		set_policy(online_returns=1, online_utm_sources=UTM, online_require_phone=0)
		cust, _ = self.customer()
		inv = self.online_invoice(cust, 1, update_stock=False)
		with self.assertRaises(ReturnNotAllowed) as cm:
			self.ret(inv, [{"row": self.rows(inv)[0], "qty": 1}], mode="credit_note")
		self.assertEqual(self.reason_of(cm.exception), "online_not_delivered")
		frappe.set_user("Administrator")
		so = frappe.get_doc({"doctype": "Sales Order", "company": "DayBox Test Co", "customer": cust, "transaction_date": nowdate(),
			"delivery_date": nowdate(), "items": [{"item_code": ITEM, "qty": 1, "rate": 100, "warehouse": WH_A}]})
		so.insert(ignore_permissions=True)
		so.submit()
		frappe.db.commit()
		self.as_(C1)
		rows = return_lookup(term=so.name, opening_entry=self.ob)["rows"]
		self.assertEqual([(r["order"], r["reason"], r["returnable"]) for r in rows], [(so.name, "online_not_invoiced", False)])

	def test_phone_lookup_lists_till_and_online_purchases_across_stores(self):
		from daybox_adapter.api import return_lookup
		from daybox_adapter.api.errors import ValidationFailed

		set_policy(online_returns=1, online_utm_sources=UTM)
		cust, digits = self.customer()
		pos = self.sell(1, customer=cust)["invoice"]
		web = self.online_invoice(cust, 1)
		self.as_(C1)
		got = {r["invoice"]: r for r in return_lookup(mobile=digits, opening_entry=self.ob)["rows"]}
		self.assertEqual(set(got), {pos, web})
		self.assertEqual((got[pos]["channel"], got[pos]["pos_profile"], got[pos]["returnable"]), ("pos", PA, True))
		self.assertEqual((got[web]["channel"], got[web]["returnable"]), ("online", True))
		with self.assertRaises(ValidationFailed) as cm:
			return_lookup(mobile=digits[-5:], opening_entry=self.ob)
		self.assertEqual(self.reason_of(cm.exception), "phone_digits")
		set_policy(scope="Original store only", online_returns=1, online_utm_sources=UTM)
		got = {r["invoice"]: r for r in return_lookup(mobile=digits, opening_entry=self.ob)["rows"]}
		self.assertEqual((got[pos]["returnable"], got[pos]["reason"], got[pos]["pos_profile"]), (False, "scope_store", PA))
		self.assertNotIn("customer_name", got[pos])
		self.assertTrue(got[web]["returnable"])  # an online order is returnable at any store of its company


if __name__ == "__main__":
	unittest.main()
