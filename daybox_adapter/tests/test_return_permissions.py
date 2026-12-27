# SPDX-License-Identifier: GPL-3.0-only
"""Decision 6 (no return without invoice), UF35 and DEVIATIONS 27: a cashier cannot create an unlinked native return (OI-34).

  (a) the adapter's return endpoints refuse a missing or unusable ``return_against`` with a typed error
  (b) the native API as the till's cashier (``frappe.client.insert``, ``frappe.get_doc(...).insert()``, editing an existing invoice into
      a return) is refused: the DayBox Cashier role has no Sales Invoice permission at all, so an unlinked return, a return against a
      non-existent invoice, against another customer's invoice and against a draft never reaches validation
  (c) a return with a valid ``return_against`` still works through the adapter

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_return_permissions -v

Part (b) works inside one transaction that is rolled back; part (c) commits one sale and one return like the other return suites.
"""

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, line, quote, uid
from daybox_adapter.tests.test_returns import Ret

UNLINKED = "select count(*) from `tabSales Invoice` where is_return=1 and ifnull(return_against,'')=''"


def native_return(customer="DBX T Plain", return_against=None, qty=-1, **extra):
	doc = {"doctype": "Sales Invoice", "company": "DayBox Test Co", "customer": customer, "is_return": 1, "posting_date": frappe.utils.nowdate(),
		"update_stock": 1, "items": [{"item_code": "DBX-0009", "qty": qty, "rate": 10, "warehouse": S.WH}], **extra}
	if return_against is not None:
		doc["return_against"] = return_against
	return doc


class TestReturnPermissions(Ret):
	def unlinked(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		return frappe.db.sql(UNLINKED)[0][0]

	def refused(self, fn):
		"""The native call raised a permission or validation error, whichever layer caught it."""
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)) as cm:
			fn()
		frappe.db.rollback()
		return cm.exception

	# ---- (a) adapter endpoints ------------------------------------------------------------------------------------

	def test_a_adapter_refuses_a_return_without_a_usable_invoice(self):
		from daybox_adapter.api import return_prepare
		from daybox_adapter.api.errors import DayBoxError, ItemNotFound, ReturnNotAllowed

		before = self.unlinked()
		sold = self.sell([line("DBX-0009", 1)])
		rows = self.row_names(sold["invoice"])
		refund = sold["totals"]["payable_minor"]
		R = [{"row": rows[0], "qty": 1}]
		F = [{"mode_of_payment": "Card", "amount_minor": refund, "reference_no": "REFP01"}]
		for bad in ("", None, "NO-SUCH-INVOICE", 12345):  # missing, empty, not an invoice, not a name
			with self.assertRaises(ItemNotFound, msg=repr(bad)):
				self.ret(bad, R, F, refund)
			self.as_(C2)
			with self.assertRaises(ItemNotFound, msg=repr(bad)):
				return_prepare(invoice=bad)
		# an invoice that is itself a return is not a valid original
		first = self.ret(sold["invoice"], R, F, refund)
		with self.assertRaises(ReturnNotAllowed) as cm:
			self.ret(first["invoice"], R, F, refund)
		self.assertEqual(cm.exception.details["reason"], "is_a_return")
		# omitting return_against altogether is a TypeError of the endpoint, never an unlinked return
		from daybox_adapter.api import submit_return

		self.as_(C2)
		kw = dict(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, rows=R, refunds=F, expected_refund_minor=refund, reason_code="damaged")
		with self.assertRaises((TypeError, DayBoxError)):
			submit_return(**kw, payload_hash=S.wire_hash(kw))
		self.assertEqual(self.unlinked(), before)

	def test_a_exchange_needs_a_return_against_too(self):
		from daybox_adapter.api.errors import DayBoxError
		from daybox_adapter.api.returns import exchange_submit
		from daybox_adapter.tests.test_exchange import TestExchange

		before = self.unlinked()
		sold = self.sell([line("DBX-0007", 1)])
		kw, _, _ = TestExchange.parts(self, sold, [line("DBX-0012", 1)])
		bad_rp = {k: v for k, v in kw["return_part"].items() if k != "return_against"}
		bad = {**kw, "request_id": uid(), "return_part": bad_rp}
		self.as_(C2)
		with self.assertRaises(DayBoxError) as cm:
			exchange_submit(**{**bad, "payload_hash": S.wire_hash(bad)})
		self.assertIn(cm.exception.code if hasattr(cm.exception, "code") else type(cm.exception).__name__, ("ItemNotFound", "ValidationFailed", "ItemNotFound"))
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sales Invoice", {"daybox_request_id": bad["request_id"]}), 0)
		self.assertEqual(self.unlinked(), before)

	# ---- (b) native API as the cashier ----------------------------------------------------------------------------

	def test_b_cashier_has_no_sales_invoice_permission(self):
		frappe.db.rollback()
		for ptype in ("create", "write", "submit", "cancel", "delete"):
			self.assertFalse(frappe.has_permission("Sales Invoice", ptype, user=C2), ptype)
		self.assertNotIn("System Manager", frappe.get_roles(C2))

	def test_b_native_unlinked_return_is_refused_for_the_cashier(self):
		from frappe.client import insert

		before = self.unlinked()
		self.as_(C2)
		self.refused(lambda: insert(native_return()))  # frappe.client.insert, what /api/resource and /api/method/frappe.client.insert call
		self.refused(lambda: frappe.get_doc(native_return()).insert())
		self.refused(lambda: frappe.get_doc(native_return(return_against="")).insert())
		self.refused(lambda: frappe.get_doc(native_return(return_against=None, qty=-3, base_grand_total=-30)).insert())
		self.assertEqual(self.unlinked(), before)

	def test_b_native_return_against_a_bad_invoice_is_refused_for_the_cashier(self):
		from frappe.client import insert

		before = self.unlinked()
		sold = self.sell([line("DBX-0009", 1)], customer="DBX T Loyal")
		frappe.db.rollback()
		frappe.set_user("Administrator")
		draft = frappe.get_doc({**native_return(return_against=None), "is_return": 0, "return_against": None, "items": [
			{"item_code": "DBX-0009", "qty": 1, "rate": 10, "warehouse": S.WH}]}).insert(ignore_permissions=True)  # uncommitted draft, rolled back below
		self.assertEqual(draft.docstatus, 0)
		cases = {"non-existent": native_return(return_against="ACC-SINV-NOPE-0001"),
			"other customer": native_return(customer="DBX T Plain", return_against=sold["invoice"]),  # sold to DBX T Loyal
			"draft": native_return(return_against=draft.name)}
		frappe.set_user(C2)
		for label, doc in cases.items():
			self.refused(lambda doc=doc: insert(doc))
			self.refused(lambda doc=doc: frappe.get_doc(doc).insert())
		# even with the right customer the native API stays closed to the cashier
		self.refused(lambda: insert(native_return(customer="DBX T Loyal", return_against=sold["invoice"])))
		self.assertEqual(self.unlinked(), before)
		self.assertFalse(frappe.db.exists("Sales Invoice", {"is_return": 1, "return_against": ["in", [sold["invoice"], draft.name]], "owner": C2, "docstatus": ["<", 2]}))

	def test_b_cashier_cannot_turn_an_existing_invoice_into_a_return(self):
		from frappe.client import set_value, submit

		sold = self.sell([line("DBX-0009", 1)])
		before = self.unlinked()
		self.as_(C2)
		self.refused(lambda: set_value("Sales Invoice", sold["invoice"], "is_return", 1))
		self.refused(lambda: set_value("Sales Invoice", sold["invoice"], "return_against", None))
		self.refused(lambda: submit(frappe.as_json(native_return())))
		self.assertEqual(self.unlinked(), before)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", sold["invoice"], "is_return"), 0)

	# ---- (c) the linked return still works ------------------------------------------------------------------------

	def test_c_return_with_a_valid_return_against_succeeds_through_the_adapter(self):
		before = self.unlinked()
		sold = self.sell([line("DBX-0012", 1)])
		rows = self.row_names(sold["invoice"])
		refund = sold["totals"]["payable_minor"]
		out = self.ret(sold["invoice"], [{"row": rows[0], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": refund, "reference_no": "REFP02"}], refund)
		self.assertEqual(out["refunded_minor"], refund)
		frappe.db.rollback()
		inv = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((inv.is_return, inv.return_against, inv.docstatus, inv.owner), (1, sold["invoice"], 1, C2))
		self.assertEqual(self.unlinked(), before)
