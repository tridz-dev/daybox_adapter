# SPDX-License-Identifier: GPL-3.0-only
"""Pay later, partial payment, later payment and write-off (W6).

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_paylater
"""

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, conf_override, line, quote, uid
from daybox_adapter.tests.test_returns import Ret


class TestPayLater(Ret):
	def short_sale(self, customer, pay, lines=None, **extra):
		from daybox_adapter.api import submit_sale

		lines = lines or [line("DBX-0012", 1)]
		self.as_(C2)
		payable, _ = quote(lines, customer=customer)
		tenders = [{"mode_of_payment": "Cash", "amount_minor": pay}] if pay else []
		kw = S.rehash(S.sale(uid(), self.oe, lines, tenders, payable, customer=customer), **extra)
		return kw, payable, submit_sale

	def test_disabled_by_default_and_needs_a_named_customer(self):
		from daybox_adapter.api.errors import TenderShort

		cust = S.new_customer("W6P")
		with conf_override(daybox_pay_later=0):  # the site may have it on: the default is what is tested here
			kw, payable, fn = self.short_sale(cust, 1000, pay_later=True)
			with self.assertRaises(TenderShort) as cm:
				fn(**kw)
		self.assertEqual(cm.exception.details["reason"], "pay_later_disabled")
		with conf_override(daybox_pay_later=1):
			kw, _, fn = self.short_sale(None, 1000, pay_later=True)
			with self.assertRaises(TenderShort) as cm:
				fn(**kw)
			self.assertEqual(cm.exception.details["reason"], "pay_later_customer")
			kw, _, fn = self.short_sale(cust, 1000)  # no pay_later flag: still a short tender
			with self.assertRaises(TenderShort):
				fn(**kw)

	def test_partial_payment_then_later_payments_settle_it(self):
		from daybox_adapter.api.payment import invoice_payment
		from daybox_adapter.api.errors import TenderInvalid

		cust = S.new_customer("W6Q")
		with conf_override(daybox_pay_later=1):
			kw, payable, fn = self.short_sale(cust, 1000, pay_later=True)
			out = fn(**kw)
		self.assertEqual((out["paid_minor"], out["outstanding_minor"]), (1000, payable - 1000))
		inv = out["invoice"]
		self.as_(C2)
		before = {e["mode_of_payment"]: e["expected_minor"] for e in S.expected_rows(self.oe)}
		p = invoice_payment(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash", amount_minor=1500)
		self.assertEqual(p["outstanding_minor"], payable - 2500)
		self.assertTrue(frappe.db.exists("Payment Entry", p["payment_entry"]))
		after = {e["mode_of_payment"]: e["expected_minor"] for e in S.expected_rows(self.oe)}
		self.assertEqual(after["Cash"] - before["Cash"], 1500)  # the cash is in the shift's expected cash
		rid = uid()
		a = invoice_payment(request_id=rid, terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash", amount_minor=500)
		b = invoice_payment(request_id=rid, terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash", amount_minor=500)
		self.assertEqual((b["replayed"], b["payment_entry"]), (True, a["payment_entry"]))
		with self.assertRaises(TenderInvalid):
			invoice_payment(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash", amount_minor=payable)
		last = invoice_payment(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash",
			amount_minor=payable - 3000)
		self.assertEqual(last["outstanding_minor"], 0)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", inv, "status"), "Paid")

	def test_nothing_paid_now_leaves_the_whole_bill_outstanding(self):
		cust = S.new_customer("W6Z")
		with conf_override(daybox_pay_later=1):
			kw, payable, fn = self.short_sale(cust, 0, pay_later=True)
			out = fn(**kw)
		self.assertEqual((out["paid_minor"], out["outstanding_minor"]), (0, payable))

	def test_credit_limit_is_checked(self):
		from daybox_adapter.api.errors import TenderInvalid

		cust = S.new_customer("W6L")
		frappe.set_user("Administrator")
		c = frappe.get_doc("Customer", cust)
		c.append("credit_limits", {"company": frappe.db.get_value("POS Profile", S.PROFILE, "company"), "credit_limit": 10})
		c.save(ignore_permissions=True)
		frappe.db.commit()
		with conf_override(daybox_pay_later=1):
			kw, _, fn = self.short_sale(cust, 1000, pay_later=True)
			with self.assertRaises(TenderInvalid) as cm:
				fn(**kw)
		self.assertEqual(cm.exception.details["reason"], "credit_limit")

	def test_write_off_within_the_limit_on_the_sale_and_at_payment(self):
		from daybox_adapter.api.payment import invoice_payment
		from daybox_adapter.api.errors import SupervisorRequired

		cust = S.new_customer("W6W")
		lines = [line("DBX-0012", 1)]
		with conf_override(daybox_write_off_limit_minor=100):
			self.as_(C2)
			payable, _ = quote(lines, customer=cust)
			kw, _, fn = self.short_sale(cust, payable - 50, write_off_minor=50)
			out = fn(**kw)
			self.assertEqual((out["outstanding_minor"], out["paid_minor"]), (0, payable - 50))
			kw, _, fn = self.short_sale(cust, payable - 150, write_off_minor=150)
			with self.assertRaises(SupervisorRequired):
				fn(**kw)
		with conf_override(daybox_pay_later=1, daybox_write_off_limit_minor=100):
			kw, payable, fn = self.short_sale(cust, 1000, pay_later=True)
			inv = fn(**kw)["invoice"]
			self.as_(C2)
			p = invoice_payment(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash",
				amount_minor=payable - 1000 - 30, write_off_minor=30)
			self.assertEqual(p["outstanding_minor"], 0)
			kw, payable, fn = self.short_sale(cust, 1000, pay_later=True)
			inv = fn(**kw)["invoice"]
			self.as_(C2)
			with self.assertRaises(SupervisorRequired):
				invoice_payment(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash",
					amount_minor=payable - 1000 - 500, write_off_minor=500)

	def test_credit_limit_check_locks_the_customer_row_before_reading_outstanding(self):
		from unittest import mock

		from daybox_adapter.api import payment

		cust = S.new_customer("W6K")
		calls = []
		real_get = frappe.db.get_value

		def spy_get(doctype, *a, **k):
			if doctype == "Customer" and k.get("for_update"):
				calls.append("lock")
			return real_get(doctype, *a, **k)

		def spy_owed(*a, **k):
			calls.append("read")
			return 0

		doc = mock.Mock(customer=cust, company=frappe.db.get_value("POS Profile", S.PROFILE, "company"))
		profile = mock.Mock(customer="walk-in")
		with conf_override(daybox_pay_later=1), mock.patch("erpnext.selling.doctype.customer.customer.get_credit_limit", return_value=100000), \
			mock.patch("erpnext.selling.doctype.customer.customer.get_customer_outstanding", spy_owed), mock.patch.object(frappe.db, "get_value", spy_get):
			payment.check_pay_later(doc, profile, 1000)
		self.assertEqual(calls, ["lock", "read"])

	def test_payment_replay_compares_mode_reference_and_caller_and_checks_the_shift(self):
		from daybox_adapter.api.errors import IdempotencyKeyReused
		from daybox_adapter.api.payment import invoice_payment

		cust = S.new_customer("W6Y")
		with conf_override(daybox_pay_later=1):
			kw, payable, fn = self.short_sale(cust, 1000, pay_later=True)
			inv = fn(**kw)["invoice"]
		self.as_(C2)
		rid = uid()
		args = dict(request_id=rid, terminal_id="T-9", opening_entry=self.oe, invoice=inv, mode_of_payment="Cash", amount_minor=500, reference_no="R1")
		self.assertFalse(invoice_payment(**args)["replayed"])
		self.assertTrue(invoice_payment(**args)["replayed"])
		with self.assertRaises(IdempotencyKeyReused):
			invoice_payment(**{**args, "reference_no": "R2"})
		with self.assertRaises(IdempotencyKeyReused):
			invoice_payment(**{**args, "mode_of_payment": "Card"})
		self.as_(C1)  # another cashier replaying this key gets nothing of the first result
		with self.assertRaises(IdempotencyKeyReused):
			invoice_payment(**args)
