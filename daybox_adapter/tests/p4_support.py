# SPDX-License-Identifier: GPL-3.0-only
"""Phase 4 fixtures: own POS Profiles ``DBX P4 Counter`` and ``DBX P4 Counter 2`` (copies of ``DBX P2 Counter``) with their own
naming series. The users are the phase 3 cashiers and supervisors (``p3_support``), so no new login is created; the profiles of
other lanes (DBX Adapter Counter, DBX E2E Counter, DBX Delivery Counter, DBX P3 Counter) are never touched.

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_phase4 -v
"""

import os

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, C2, S1, S2

# a later phase reruns the suites on its own profiles: DAYBOX_P4A / DAYBOX_P4B (and DAYBOX_P4A_SERIES / DAYBOX_P4B_SERIES)
P4A, P4B = os.environ.get("DAYBOX_P4A", "DBX P4 Counter"), os.environ.get("DAYBOX_P4B", "DBX P4 Counter 2")
SERIES = {P4A: os.environ.get("DAYBOX_P4A_SERIES", "ACC-SINV-P4A-.YYYY.-"), P4B: os.environ.get("DAYBOX_P4B_SERIES", "ACC-SINV-P4B-.YYYY.-")}
SOURCE = "DBX P2 Counter"
STOCK_ITEMS = P.STOCK_ITEMS
ITEM = P.ITEM

ENGINE_FIELD = {"POS Profile": [{
	"fieldname": "daybox_external_pricing_engine", "label": "DayBox External Pricing Engine", "fieldtype": "Select",
	"options": "daybox\nerpnext", "default": "daybox", "insert_after": "daybox_naming_series", "module": "DayBox Adapter", "no_copy": 1}]}

# test-only custom fields of a stand-in app: one fetched from the customer (fetch_from), one a hook writes
STUB_FIELDS = {"Sales Invoice": [
	{"fieldname": "dbx_p4_group", "label": "DBX P4 Group", "fieldtype": "Data", "fetch_from": "customer.customer_group", "read_only": 1,
	"insert_after": "customer_name"},
	{"fieldname": "dbx_p4_seen", "label": "DBX P4 Seen", "fieldtype": "Data", "insert_after": "dbx_p4_group"}]}


def ensure_p4():
	"""Idempotent. Commits."""
	frappe.set_user("Administrator")
	for u, roles in ((C1, ["DayBox Cashier"]), (C2, ["DayBox Cashier"]), (S1, ["DayBox Supervisor", "DayBox Cashier"]),
		(S2, ["DayBox Supervisor", "DayBox Cashier"])):
		if not frappe.db.exists("User", u):
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "roles": [{"role": r} for r in roles]})
			d.flags.ignore_permissions = True
			d.insert()
	ensure_engine_field()
	for name in (P4A, P4B):
		if not frappe.db.exists("POS Profile", name):
			p = frappe.copy_doc(frappe.get_doc("POS Profile", SOURCE))
			p.__newname = name
			p.set("applicable_for_users", [])
			p.flags.ignore_permissions = True
			p.insert()
		doc = frappe.get_doc("POS Profile", name)
		have = {r.user for r in doc.applicable_for_users}
		missing = [u for u in (C1, C2, S1, S2, *P.EARLIER_USERS) if u not in have and frappe.db.exists("User", u)]
		if missing:
			for u in missing:
				doc.append("applicable_for_users", {"user": u})
			doc.flags.ignore_permissions = True
			doc.flags.ignore_validate = True
			doc.save()
			frappe.clear_document_cache("POS Profile", name)
		frappe.db.sql("update `tabPOS Payment Method` set allow_in_returns=1 where parent=%s", (name,))
		S.ensure_series(name, SERIES[name])
	for code in STOCK_ITEMS:
		if (frappe.db.get_value("Bin", {"item_code": code, "warehouse": S.WH}, "actual_qty") or 0) < 150:
			S.set_stock(code, 400)
	frappe.db.commit()


def ensure_engine_field():
	if not frappe.db.exists("Custom Field", "POS Profile-daybox_external_pricing_engine"):
		create_custom_fields(ENGINE_FIELD)
		frappe.db.commit()
		frappe.clear_cache(doctype="POS Profile")


def add_stub_fields():
	"""The stand-in app's custom fields on Sales Invoice (one with ``fetch_from``). Removed again by ``drop_stub_fields``:
	while it exists, every sale on the site keeps link validation on (that is the point)."""
	frappe.set_user("Administrator")
	create_custom_fields(STUB_FIELDS)
	frappe.db.commit()
	frappe.clear_cache(doctype="Sales Invoice")


def drop_stub_fields():
	frappe.set_user("Administrator")
	frappe.db.rollback()
	for f in STUB_FIELDS["Sales Invoice"]:
		name = f"Sales Invoice-{f['fieldname']}"
		if frappe.db.exists("Custom Field", name):
			frappe.delete_doc("Custom Field", name, force=True, ignore_permissions=True)
	frappe.db.commit()
	frappe.clear_cache(doctype="Sales Invoice")


def set_engine(profile, value):
	"""Set the profile's external_pricing_engine, committed. Returns the old value."""
	old = frappe.db.get_value("POS Profile", profile, "daybox_external_pricing_engine")
	S.set_profile(profile, daybox_external_pricing_engine=value)
	frappe.clear_document_cache("POS Profile", profile)
	return old
