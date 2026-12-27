# SPDX-License-Identifier: GPL-3.0-only
"""Parity 01: POS Profile and POS Settings fields honoured by DayBox (lane D).

POS Field custom invoice fields, POS Search Fields, print settings, allow_partial_payment, write_off_limit, the
user's default profile, and parity of profile-derived invoice fields with and without the skipped second
set_missing_values.

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_profile_settings -v
"""

import json

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, PROFILE, conf_override, line, quote, sale, uid
from daybox_adapter.tests.test_review_fixes import Base

ITEM = "DBX-0012"
TOKEN = "DBXSRCHTOKEN77"


class pos_settings:
	"""Set POS Settings child tables (invoice_fields, pos_search_fields) and restore them, committed."""

	def __init__(self, invoice_fields=None, search_fields=None, raw=False):
		self.inv, self.srch, self.raw = invoice_fields, search_fields, raw  # raw: skip native validation (bad rows)

	def __enter__(self):
		frappe.db.rollback()
		user = frappe.session.user
		frappe.set_user("Administrator")
		ps = frappe.get_doc("POS Settings")
		self.old = ([r.as_dict() for r in ps.invoice_fields], [r.as_dict() for r in ps.pos_search_fields])
		if self.inv is not None:
			ps.set("invoice_fields", self.inv)
		if self.srch is not None:
			ps.set("pos_search_fields", self.srch)
		ps.flags.ignore_permissions = True
		ps.flags.ignore_validate = self.raw
		ps.save()
		frappe.db.commit()
		frappe.set_user(user)

	def __exit__(self, *a):
		frappe.db.rollback()
		user = frappe.session.user
		frappe.set_user("Administrator")
		ps = frappe.get_doc("POS Settings")
		keep = ("fieldname", "label", "fieldtype", "options", "default_value", "reqd", "read_only", "field")
		ps.set("invoice_fields", [{k: r.get(k) for k in keep if k in r} for r in self.old[0]])
		ps.set("pos_search_fields", [{k: r.get(k) for k in keep if k in r} for r in self.old[1]])
		ps.flags.ignore_permissions = True
		ps.flags.ignore_validate = True
		ps.save()
		frappe.db.commit()
		frappe.set_user(user)


PO_FIELD = [{"fieldname": "po_no", "label": "Customer PO", "fieldtype": "Data", "reqd": 1}]


class TestProfileSettings(Base):
	def bootstrap(self):
		from daybox_adapter.api import bootstrap

		self.as_(C2)
		return bootstrap(terminal_id="T-9", pos_profile=PROFILE)

	def sell(self, customer=None, tenders=None, **extra):
		self.as_(C2)
		lines = [line(ITEM, 1)]
		payable, _ = quote(lines, customer=customer)
		kw = sale(uid(), self.oe, lines, tenders if tenders is not None else self.card(payable), payable, customer=customer)
		return S.rehash(kw, **extra) if extra else kw, payable

	# ---- POS Field ----

	def test_bootstrap_publishes_sales_screen_settings(self):
		old = S.set_profile(PROFILE, hide_images=1, hide_unavailable_items=1, auto_add_item_to_cart=1, set_grand_total_to_default_mop=0, print_receipt_on_order_complete=0,
			action_on_new_invoice="Save Changes and Load New Invoice")
		try:
			p = self.bootstrap()["profile"]
			self.assertEqual((p["hide_images"], p["hide_unavailable_items"], p["auto_add_item_to_cart"], p["set_grand_total_to_default_mop"],
				p["action_on_new_invoice"]), (True, True, True, False, "Save Changes and Load New Invoice"))
			S.set_profile(PROFILE, hide_images=0, action_on_new_invoice="")
			p = self.bootstrap()["profile"]
			self.assertEqual((p["hide_images"], p["action_on_new_invoice"]), (False, "Always Ask"))
			S.set_profile(PROFILE, print_receipt_on_order_complete=1)
			self.assertIs(self.bootstrap()["profile"]["print_receipt_on_order_complete"], True)
			S.set_profile(PROFILE, print_receipt_on_order_complete=0)
			self.assertIs(self.bootstrap()["profile"]["print_receipt_on_order_complete"], False)
		finally:
			S.set_profile(PROFILE, **old)

	def test_serial_autofill(self):
		from daybox_adapter.api.catalogue import serial_autofill
		from daybox_adapter.api.errors import ValidationFailed
		from daybox_adapter.tests.test_serial_batch import make_item, receive

		frappe.db.rollback()
		# everything below (item, serials, shift row, parked bill) stays in this test's transaction and is rolled back;
		# nothing may commit it (this Base has no tearDown)
		self.addCleanup(frappe.db.rollback)
		frappe.set_user("Administrator")
		p = S.profile_doc()
		# a fresh item and serials per run: a serial committed by an earlier run would stay Active in the warehouse
		code = make_item("DBX-PS-AUTO-" + uid()[:8], has_serial_no=1)
		sn = [f"{code}-{i}" for i in (1, 2, 3)]
		receive(code, p.warehouse, 3, p.company, serials=sn)
		frappe.set_user(C2)  # no rollback: the item and serials live in this test's transaction
		r = serial_autofill(item_code=code, qty=2, pos_profile=PROFILE)
		self.assertEqual((r["serial_nos"], r["available"]), (sn[:2], 3))
		r = serial_autofill(item_code=code, qty=5, exclude=sn[:1], pos_profile=PROFILE)
		self.assertEqual((r["serial_nos"], r["available"]), (sn[1:], 2))
		# a serial on a parked bill of a live shift is skipped (raw shift row, in this test's transaction)
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed' where user=%s and status='Open'", (C2,))  # one open shift per person (R2-07)
		frappe.db.sql("insert into `tabPOS Opening Entry` (name, status, docstatus, user, daybox_terminal_id, pos_profile, "
			"period_start_date) values ('DBX-AF-OE', 'Open', 1, %s, 'T-AF', %s, now())", (C2, PROFILE))
		d = frappe.new_doc("DayBox Parked Bill")
		d.update({"park_id": "PK-AF", "request_id": "PK-AF", "terminal_id": "T-AF", "opening_entry": "DBX-AF-OE", "status": "parked", "cashier": C2,
			"payload": json.dumps({"lines": [{"serial_nos": [sn[1]]}]}), "payload_hash": "h", "parked_at": frappe.utils.now_datetime()})
		d.flags.ignore_permissions = True
		d.insert()
		self.assertEqual(serial_autofill(item_code=code, qty=2, pos_profile=PROFILE)["serial_nos"], [sn[0], sn[2]])
		with self.assertRaises(ValidationFailed) as cm:
			serial_autofill(item_code=ITEM, qty=1, pos_profile=PROFILE)
		self.assertEqual(cm.exception.details["reason"], "not_serial")

	def test_submit_sale_remarks_lands_on_invoice(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		rid = uid()
		total = quote([line(ITEM)])[0]
		kw = S.rehash(sale(rid, self.oe, [line(ITEM)], self.card(total), total), remarks="rush order")
		self.submit(kw)
		self.assertEqual(frappe.db.get_value("Sales Invoice", {"daybox_request_id": rid}, "remarks"), "rush order")
		with self.assertRaises(ValidationFailed) as cm:
			self.submit(S.rehash(sale(uid(), self.oe, [line(ITEM)], self.card(10000), 10000), remarks="x" * 501))
		self.assertEqual(cm.exception.details["reason"], "remarks")

	def test_bootstrap_publishes_invoice_fields_and_search_fields(self):
		with pos_settings(PO_FIELD, [{"fieldname": "description", "field": "Description (description)"}]):
			b = self.bootstrap()
		ext = b["settings"]["invoice_fields"]
		self.assertEqual(b["settings"]["extensions"], [])
		# native POS Settings validation copies label, fieldtype and options from the Sales Invoice field
		self.assertEqual([(e["fieldname"], e["fieldtype"], e["reqd"], e["read_only"]) for e in ext], [("po_no", "Data", True, False)])
		self.assertTrue(ext[0]["label"])
		self.assertEqual(b["settings"]["search_fields"], [{"fieldname": "description", "label": "Description (description)"}])

	def test_unusable_invoice_field_rows_are_not_published(self):
		with pos_settings([{"fieldname": "items", "label": "Items", "fieldtype": "Table"},
			{"fieldname": "no_such_field_x", "label": "X", "fieldtype": "Data"}], [], raw=True):
			self.assertEqual(self.bootstrap()["settings"]["invoice_fields"], [])

	def test_money_stock_and_accounting_fields_are_never_cashier_settable(self):
		from daybox_adapter.api import posfields
		from daybox_adapter.api.errors import DayBoxError

		bad = [{"fieldname": f, "label": f, "fieldtype": t} for f, t in (("discount_amount", "Currency"),
			("additional_discount_percentage", "Float"), ("update_stock", "Check"), ("set_warehouse", "Link"), ("debit_to", "Link"),
			("is_return", "Check"), ("customer", "Link"))]
		with pos_settings(bad + PO_FIELD, [], raw=True):
			self.assertEqual([e["fieldname"] for e in self.bootstrap()["settings"]["invoice_fields"]], ["po_no"])
			for f in ("discount_amount", "update_stock", "debit_to", "is_return", "taxes", "payments", "items"):
				with self.subTest(field=f):
					kw, _ = self.sell(invoice_fields={"po_no": "x", f: 1})
					with self.assertRaises(DayBoxError) as cm:
						self.submit(kw)
					self.assertEqual(cm.exception.details.get("reason"), "invoice_field_unknown")
		self.assertTrue(posfields.cashier_settable(frappe._dict(fieldname="custom_table_no", is_custom_field=1)))
		self.assertFalse(posfields.cashier_settable(frappe._dict(fieldname="discount_amount", is_custom_field=0)))

	def test_invoice_field_is_written_to_the_invoice(self):
		with pos_settings(PO_FIELD):
			kw, _ = self.sell(invoice_fields={"po_no": "PO-4711"})
			out = self.submit(kw)
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "po_no"), "PO-4711")

	def test_required_unknown_and_read_only_invoice_fields_are_refused(self):
		from daybox_adapter.api.errors import DayBoxError

		with pos_settings(PO_FIELD + [{"fieldname": "remarks", "label": "Note", "fieldtype": "Small Text", "read_only": 1,
			"default_value": "fixed"}]):
			for fields, reason in (({}, "invoice_field_required"), ({"po_no": ""}, "invoice_field_required"),
				({"po_no": "x", "debit_to": "y"}, "invoice_field_unknown"),
				({"po_no": "x", "remarks": "other"}, "invoice_field_read_only")):
				with self.subTest(fields=fields):
					kw, _ = self.sell(invoice_fields=fields)
					with self.assertRaises(DayBoxError) as cm:
						self.submit(kw)
					self.assertEqual(cm.exception.details.get("reason"), reason)
			kw, _ = self.sell(invoice_fields={"po_no": "PO-1"})
			inv = self.submit(kw)["invoice"]
		self.assertEqual(frappe.db.get_value("Sales Invoice", inv, ["po_no", "remarks"]), ("PO-1", "fixed"))

	# ---- POS Search Fields ----

	def test_search_fields_reach_catalogue_and_lookup(self):
		from daybox_adapter.api import catalogue

		frappe.set_user("Administrator")
		old = frappe.db.get_value("Item", ITEM, "description")
		frappe.db.set_value("Item", ITEM, "description", f"marker {TOKEN}")
		frappe.db.commit()
		try:
			self.as_(C2)
			self.assertEqual(catalogue.lookup_item(term=TOKEN, kind="search", pos_profile=PROFILE)["hits"], [])
			with pos_settings(search_fields=[{"fieldname": "description", "field": "Description (description)"}]):
				self.as_(C2)
				hits = catalogue.lookup_item(term=TOKEN, kind="search", pos_profile=PROFILE)["hits"]
				self.assertEqual([h["item"]["item_code"] for h in hits], [ITEM])
				self.assertIn(TOKEN, hits[0]["item"]["search_fields"]["description"])
				rec = catalogue.build_item_records(frappe.db.sql(f"select {catalogue.ITEM_FIELDS} from `tabItem` where name=%s", ITEM, as_dict=True))
				self.assertIn(TOKEN, rec[0]["search_fields"]["description"])
		finally:
			frappe.db.rollback()
			frappe.set_user("Administrator")
			frappe.db.set_value("Item", ITEM, "description", old)
			frappe.db.commit()

	# ---- print settings ----

	def test_bill_preview_uses_profile_letter_head_and_bootstrap_publishes_print_settings(self):
		from daybox_adapter.api import bill
		from unittest import mock

		p = mock.patch.object(frappe.utils, "get_assets_json", lambda: {})  # no built assets outside gunicorn (as test_phase4)
		p.start()
		self.addCleanup(p.stop)

		frappe.set_user("Administrator")
		lh = "DBX PS Head"
		if not frappe.db.exists("Letter Head", lh):
			frappe.get_doc({"doctype": "Letter Head", "letter_head_name": lh, "source": "HTML",
				"content": "<div>DBX PS HEAD MARK</div>"}).insert(ignore_permissions=True)
		frappe.db.commit()
		old = S.set_profile(PROFILE, letter_head=lh)
		try:
			b = self.bootstrap()
			self.assertEqual(b["profile"]["letter_head"], lh)
			for k in ("select_print_heading", "tc_name", "print_format"):
				self.assertIn(k, b["profile"])
			kw, _ = self.sell()
			inv = self.submit(kw)["invoice"]
			self.assertEqual(frappe.db.get_value("Sales Invoice", inv, "letter_head"), lh)
			self.as_(C2)
			self.assertIn("DBX PS HEAD MARK", bill.bill_preview(invoice=inv)["html"])
			self.assertIn("DBX PS HEAD MARK", bill.bill_preview(cart={"pos_profile": PROFILE, "lines": [line(ITEM, 1)]})["html"])
		finally:
			S.set_profile(PROFILE, **old)

	# ---- allow_partial_payment and write_off_limit ----

	def test_profile_allow_partial_payment_drives_pay_later_and_site_config_overrides(self):
		from daybox_adapter.api.errors import TenderShort

		cust = S.new_customer("PSPL")
		old = S.set_profile(PROFILE, allow_partial_payment=1)
		try:
			with conf_override(daybox_pay_later=None):
				self.assertTrue(self.bootstrap()["settings"]["partial_payment_allowed"])
				kw, payable = self.sell(cust, tenders=[{"mode_of_payment": "Cash", "amount_minor": 1000}], pay_later=True)
				out = self.submit(kw)
				self.assertEqual(out["outstanding_minor"], payable - 1000)
			with conf_override(daybox_pay_later=0):  # the tenant override wins
				self.assertFalse(self.bootstrap()["settings"]["partial_payment_allowed"])
				kw, _ = self.sell(cust, tenders=[{"mode_of_payment": "Cash", "amount_minor": 1000}], pay_later=True)
				with self.assertRaises(TenderShort):
					self.submit(kw)
			S.set_profile(PROFILE, allow_partial_payment=0)
			with conf_override(daybox_pay_later=None):
				kw, _ = self.sell(cust, tenders=[{"mode_of_payment": "Cash", "amount_minor": 1000}], pay_later=True)
				with self.assertRaises(TenderShort) as cm:
					self.submit(kw)
				self.assertEqual(cm.exception.details["reason"], "pay_later_disabled")
		finally:
			S.set_profile(PROFILE, **old)

	def test_profile_write_off_limit_is_opt_in(self):
		from daybox_adapter.api import payment
		from daybox_adapter.api.errors import SupervisorRequired

		cust = S.new_customer("PSWO0")
		old = S.set_profile(PROFILE, write_off_limit=1)
		try:
			with conf_override(daybox_write_off_limit_minor=None, daybox_write_off_use_profile=None):
				self.assertEqual(payment.write_off_limit(S.profile_doc()), 0)  # default: the earlier rule, a supervisor for any write-off
				self.assertEqual(self.bootstrap()["settings"]["write_off_limit_minor"], 0)
				self.as_(C2)
				_, payable = self.sell(cust)
				kw, _ = self.sell(cust, tenders=self.card(payable - 50), write_off_minor=50)
				with self.assertRaises(SupervisorRequired):
					self.submit(kw)
		finally:
			S.set_profile(PROFILE, **old)

	def test_profile_write_off_limit_is_the_fallback(self):
		from daybox_adapter.api import payment
		from daybox_adapter.api.errors import SupervisorRequired

		cust = S.new_customer("PSWO")
		old = S.set_profile(PROFILE, write_off_limit=1)  # 1.00 = 100 minor
		try:
			with conf_override(daybox_write_off_limit_minor=None, daybox_write_off_use_profile=1):
				self.assertEqual(payment.write_off_limit(S.profile_doc()), 100)
				self.assertEqual(self.bootstrap()["settings"]["write_off_limit_minor"], 100)
				self.as_(C2)
				_, payable = self.sell(cust)
				kw, _ = self.sell(cust, tenders=self.card(payable - 50), write_off_minor=50)
				self.assertEqual(self.submit(kw)["outstanding_minor"], 0)
				kw, _ = self.sell(cust, tenders=self.card(payable - 150), write_off_minor=150)
				with self.assertRaises(SupervisorRequired):
					self.submit(kw)
			with conf_override(daybox_write_off_limit_minor=500):
				self.assertEqual(payment.write_off_limit(S.profile_doc()), 500)
		finally:
			S.set_profile(PROFILE, **old)

	# ---- default profile ----

	def test_default_profile_flag_picks_the_bootstrap_profile(self):
		from daybox_adapter.api import posfields

		frappe.set_user("Administrator")
		p = frappe.get_doc("POS Profile", PROFILE)
		rows = [r for r in p.applicable_for_users if r.user == C2]
		had = rows[0].default if rows else None
		if rows:
			frappe.db.set_value("POS Profile User", rows[0].name, "default", 1)
		else:
			p.append("applicable_for_users", {"user": C2, "default": 1})
			p.flags.ignore_validate = True
			p.save(ignore_permissions=True)
		frappe.db.commit()
		try:
			self.assertEqual(posfields.default_profile(C2), PROFILE)
			self.assertTrue(self.bootstrap()["profile"]["is_user_default"])
		finally:
			frappe.db.rollback()
			frappe.set_user("Administrator")
			if rows:
				frappe.db.set_value("POS Profile User", rows[0].name, "default", had)
			else:
				frappe.db.delete("POS Profile User", {"parent": PROFILE, "user": C2})
			frappe.db.commit()
			frappe.clear_document_cache("POS Profile", PROFILE)


PROFILE_DERIVED = ("letter_head", "tc_name", "terms", "select_print_heading", "utm_source", "utm_medium", "utm_campaign",
	"project", "debit_to", "write_off_account", "write_off_cost_center", "account_for_change_amount", "cost_center",
	"selling_price_list", "set_warehouse", "taxes_and_charges", "company_address", "currency", "naming_series")


class TestSmvParity(Base):
	"""An invoice built with the second set_missing_values skipped (``smv``) and with it run (legacy) carries the same
	profile-derived fields."""

	def run(self, legacy):
		from daybox_adapter.api import submit_sale

		frappe.db.rollback()
		if legacy:
			frappe.flags.daybox_legacy_smv = True
			frappe.flags.daybox_legacy_elevation = True
		real = frappe.db.commit
		frappe.db.commit = lambda *a, **k: None
		try:
			frappe.set_user(C2)
			lines = [line(ITEM, 1)]
			payable, _ = quote(lines)
			out = submit_sale(**sale(uid(), self.oe, lines, [{"mode_of_payment": "Card", "amount_minor": payable}], payable))
			d = frappe.get_doc("Sales Invoice", out["invoice"])
			return {k: d.get(k) or None for k in PROFILE_DERIVED} | {
				"income": [r.income_account for r in d.items], "item_cc": [r.cost_center for r in d.items],
				"pay_accounts": [(p.mode_of_payment, p.account) for p in d.payments]}
		finally:
			frappe.db.commit = real
			frappe.flags.pop("daybox_legacy_smv", None)
			frappe.flags.pop("daybox_legacy_elevation", None)
			frappe.db.rollback()

	def test_profile_derived_fields_match_with_and_without_the_skipped_set_missing_values(self):
		frappe.set_user("Administrator")
		lh = "DBX PS Head"
		if not frappe.db.exists("Letter Head", lh):
			frappe.get_doc({"doctype": "Letter Head", "letter_head_name": lh, "source": "HTML", "content": "<div>x</div>"}).insert(ignore_permissions=True)
		tc = "DBX PS Terms"
		if not frappe.db.exists("Terms and Conditions", tc):
			frappe.get_doc({"doctype": "Terms and Conditions", "title": tc, "terms": "<p>DBX terms</p>", "selling": 1}).insert(ignore_permissions=True)
		ph = "DBX PS Heading"
		if not frappe.db.exists("Print Heading", ph):
			frappe.get_doc({"doctype": "Print Heading", "print_heading": ph}).insert(ignore_permissions=True)
		for dt, name in (("UTM Source", "dbx-src"), ("UTM Medium", "dbx-med"), ("UTM Campaign", "dbx-camp")):
			if frappe.db.exists("DocType", dt) and not frappe.db.exists(dt, name):
				frappe.get_doc({"doctype": dt, "__newname": name, "name": name, "campaign_name": name, "slug": name}).insert(ignore_permissions=True, set_name=name)
		frappe.db.commit()
		fields = {"letter_head": lh, "tc_name": tc, "select_print_heading": ph}
		meta = frappe.get_meta("POS Profile")
		for f, v in (("utm_source", "dbx-src"), ("utm_medium", "dbx-med"), ("utm_campaign", "dbx-camp")):
			if meta.get_field(f):
				fields[f] = v
		old = S.set_profile(PROFILE, **fields)
		try:
			fast, slow = self.run(False), self.run(True)
			self.assertEqual(fast, slow)
			self.assertEqual((fast["letter_head"], fast["tc_name"], fast["select_print_heading"]), (lh, tc, ph))
			self.assertIn("DBX terms", fast["terms"] or "")
			for f in ("utm_source", "utm_medium", "utm_campaign"):
				if f in fields:
					self.assertEqual(fast[f], fields[f], f)
		finally:
			S.set_profile(PROFILE, **old)
