# SPDX-License-Identifier: GPL-3.0-only
"""Credit note as a tender (R1 section 7.4).

ERPNext's POS does not offer it. A credit note is a submitted return with a negative outstanding amount;
applying it to a later sale works through Payment Reconciliation (the credit note appears as a payment of
reference type Sales Invoice). The sale is inserted with the credit amount outstanding (the profile's
partial-payment check is lifted for this transaction only) and the allocation is posted in the same
transaction, so the invoice ends Paid or the whole sale rolls back. The sale never writes the POS Profile
(the partial-payment check is lifted on the document, review N6). Notes are always locked and applied in name
order, so two sales spending the same two notes cannot deadlock. Advances and unallocated Payment
Entries are never exposed as a tender (R1, R3: they double count on POS invoices).
"""

import frappe

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail

SI = "Sales Invoice"


def validate(doc, credit, profile):
	if doc.customer == profile.customer:
		fail("TenderInvalid", "A credit note needs a named customer", reason="credit_note_customer")
	credit.sort(key=lambda c: str(c["credit_note"]))  # one lock order for every till (review N6)
	seen = set()
	for c in credit:
		name = c["credit_note"]
		amount = c.get("amount_minor")
		if type(amount) is not int or amount <= 0:
			fail("TenderInvalid", "Credit amount must be a positive integer", credit_note=name, reason="credit_amount")
		if name in seen:  # one row per note: two rows would each pass the balance check and reconcile twice
			fail("TenderInvalid", "A credit note may appear only once", credit_note=name, reason="credit_note_duplicate")
		seen.add(name)
		if not isinstance(name, str) or not frappe.db.exists(SI, name):
			fail("TenderInvalid", "Credit note not found", credit_note=name)
		frappe.db.sql("select name from `tabSales Invoice` where name=%s for update", (name,))  # no double spend
		cn = frappe.db.get_value(SI, name, ["is_return", "docstatus", "customer", "company", "outstanding_amount", "return_against"], as_dict=True)
		if not cn.is_return or cn.docstatus != 1 or cn.customer != doc.customer or cn.company != doc.company:
			fail("TenderInvalid", "Not a credit note of this customer", credit_note=name)
		balance = -common.to_minor(cn.outstanding_amount)
		if balance <= 0:
			fail("TenderInvalid", "The credit note has no balance left", credit_note=name)
		if c["amount_minor"] > balance:
			fail("TenderInvalid", "Credit note balance is lower than the amount", credit_note=name, balance_minor=balance)


def apply_to_invoice(doc, credit, actor=None):
	"""Allocate each credit note to the new invoice with Payment Reconciliation (same transaction)."""
	total = 0
	for c in sorted(credit, key=lambda c: c["credit_note"]):
		pr = frappe.get_doc({"doctype": "Payment Reconciliation", "company": doc.company, "party_type": "Customer", "party": doc.customer,
			"receivable_payable_account": doc.debit_to})
		# Only this invoice and this note: the default limit of 50 documents on each side would otherwise hide
		# them for a customer with many open documents (review N6), and the scans are cheaper
		pr.invoice_name = doc.name
		pr.payment_name = c["credit_note"]
		with common.elevated():
			pr.get_unreconciled_entries()
			inv = [i for i in pr.get("invoices") if i.get("invoice_number") == doc.name]
			pay = [p for p in pr.get("payments") if p.get("reference_name") == c["credit_note"]]
			if not inv or not pay:
				fail("TenderInvalid", "Credit note could not be allocated", credit_note=c["credit_note"],
					reason="not_reconcilable")
			pr.allocate_entries({"invoices": [i.as_dict() for i in inv], "payments": [p.as_dict() for p in pay]})
			amount = common.to_money(c["amount_minor"])
			for row in pr.get("allocation"):
				row.allocated_amount = min(row.allocated_amount, amount)
			try:
				pr.reconcile()
			except frappe.ValidationError as e:
				if "Reconciliation Job" in str(e):  # Auto Reconcile is running for this customer: retry later
					frappe.db.rollback()
					fail("Unavailable", "An automatic reconciliation of this customer is running, retry the same request",
						reason="auto_reconcile")
				raise
		total += c["amount_minor"]
	if actor:  # the reconciliation's Journal Entry and its ledgers belong to the cashier (review D4)
		common.stamp_credit_rows(doc.name, actor)
		# the reconciliation writes outstanding_amount on the note(s) and the invoice as the session user (review R4-7)
		frappe.db.sql("update `tabSales Invoice` set modified_by=%s where name in %s", (actor, tuple({doc.name, *[c["credit_note"] for c in credit]})))
	frappe.db.set_value(SI, doc.name, "daybox_credit_applied", common.to_money(total), update_modified=False)
