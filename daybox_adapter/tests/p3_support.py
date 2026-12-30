# SPDX-License-Identifier: GPL-3.0-only
"""Phase 3 fixtures: own users and own POS Profiles, so the suites never touch the profiles or users of other lanes
(DBX Adapter Counter, DBX E2E Counter, DBX Delivery Counter and their cashiers).

Profiles ``DBX P3 Counter`` and ``DBX P3 Counter 2`` are copies of ``DBX P2 Counter`` (same warehouse, price list,
taxes, payment modes) with their own naming series and only the phase 3 users assigned. Users: two cashiers and two
supervisors. Plain ``unittest`` on the supertester site (see ``test_adapter.py``)."""

import threading

import frappe

from daybox_adapter.api import common
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import uid

import os  # noqa: E402

# A later phase reruns these suites on its own profiles: DAYBOX_P3A / DAYBOX_P3B name them (and DAYBOX_P3A_SERIES /
# DAYBOX_P3B_SERIES their Sales Invoice series), so the phase 3 profiles stay untouched.
P3A = os.environ.get("DAYBOX_P3A", "DBX P3 Counter")
P3B = os.environ.get("DAYBOX_P3B", "DBX P3 Counter 2")
C1, C2 = "daybox.p3c1@dbxr.test", "daybox.p3c2@dbxr.test"
S1, S2 = "daybox.p3s1@dbxr.test", "daybox.p3s2@dbxr.test"
SERIES = {P3A: os.environ.get("DAYBOX_P3A_SERIES", "ACC-SINV-P3A-.YYYY.-"), P3B: os.environ.get("DAYBOX_P3B_SERIES", "ACC-SINV-P3B-.YYYY.-")}
NS = "DBX-P3NS"  # a non-stock item
ITEM = "DBX-0011"  # stock item, 100.00 with tax and rounding
STOCK_ITEMS = ("DBX-0002", "DBX-0003", "DBX-0004", "DBX-0005", "DBX-0006", "DBX-0007", "DBX-0009", "DBX-0011", "DBX-0012")
SOURCE = "DBX P2 Counter"
EARLIER_USERS = ("daybox.cashier1@dbxr.test", "daybox.cashier2@dbxr.test", "daybox.supervisor@dbxr.test", "daybox.cashier3@dbxr.test")


def ensure_p3():
	"""Idempotent. Commits."""
	frappe.set_user("Administrator")
	for u, roles in ((C1, ["DayBox Cashier"]), (C2, ["DayBox Cashier"]), (S1, ["DayBox Supervisor", "DayBox Cashier"]),
		(S2, ["DayBox Supervisor", "DayBox Cashier"])):
		if not frappe.db.exists("User", u):
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "roles": [{"role": r} for r in roles]})
			d.flags.ignore_permissions = True
			d.insert()
	for name in (P3A, P3B):
		if not frappe.db.exists("POS Profile", name):
			p = frappe.copy_doc(frappe.get_doc("POS Profile", SOURCE))
			p.__newname = name
			p.set("applicable_for_users", [])
			p.flags.ignore_permissions = True
			p.insert()
		doc = frappe.get_doc("POS Profile", name)
		have = {r.user for r in doc.applicable_for_users}
		# the phase 3 users, and the users of the earlier suites (so those run on these profiles as well)
		missing = [u for u in (C1, C2, S1, S2, *EARLIER_USERS) if u not in have and frappe.db.exists("User", u)]
		if missing:
			for u in missing:
				doc.append("applicable_for_users", {"user": u})
			doc.flags.ignore_permissions = True
			doc.flags.ignore_validate = True
			doc.save()
			frappe.clear_document_cache("POS Profile", name)
		frappe.db.sql("update `tabPOS Payment Method` set allow_in_returns=1 where parent=%s", (name,))
		S.ensure_series(name, SERIES[name])
	if not frappe.db.exists("Item", NS):
		it = frappe.new_doc("Item")
		it.update({"item_code": NS, "item_name": "DBX P3 service", "item_group": "Grocery", "stock_uom": "Nos", "is_stock_item": 0,
			"is_sales_item": 1})
		it.flags.ignore_permissions = True
		it.insert()
		ip = frappe.new_doc("Item Price")
		ip.update({"item_code": NS, "price_list": "Standard Selling", "price_list_rate": 50, "selling": 1})
		ip.insert()
	for code in STOCK_ITEMS:
		if (frappe.db.get_value("Bin", {"item_code": code, "warehouse": S.WH}, "actual_qty") or 0) < 150:
			S.set_stock(code, 400)
	frappe.db.commit()


def new_loyal(prefix="P3 Loyal"):
	"""A fresh customer in the DBX Loyalty programme with 100 points."""
	name = S.new_customer(prefix, "DBX Loyalty")
	frappe.set_user("Administrator")
	e = frappe.new_doc("Loyalty Point Entry")
	e.update({"loyalty_program": "DBX Loyalty", "customer": name, "invoice_type": "Sales Invoice", "invoice": "TEST-SEED",
		"loyalty_points": 100, "purchase_amount": 1000, "expiry_date": frappe.utils.add_days(frappe.utils.nowdate(), 300),
		"posting_date": frappe.utils.nowdate(), "company": "DayBox Test Co", "loyalty_program_tier": "Base"})
	e.flags.ignore_permissions = True
	e.flags.ignore_links = True
	e.insert()
	frappe.db.commit()
	return name


def close_shift(oe):
	"""Close a shift the way a supervisor does: counts equal to the expectation (never below zero: a drawer that paid
	out refunds can expect less than nothing), with a variance reason; a supervisor's own shift is closed by the other one."""
	from daybox_adapter.api import shift_close, shift_close_prepare

	frappe.db.rollback()
	if frappe.db.get_value("POS Opening Entry", oe, "status") != "Open":
		return None
	closer = S2 if frappe.db.get_value("POS Opening Entry", oe, "user") == S1 else S1
	S.resolve_test_attempts(oe, closer)
	frappe.set_user(closer)
	prep = shift_close_prepare(opening_entry=oe)
	counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"])} for e in prep["expected"]]
	return shift_close(opening_entry=oe, request_id=uid(), counts=counts, variance_reason="p3 test cleanup")


def close_all(profile):
	frappe.db.rollback()
	for oe in frappe.db.get_all("POS Opening Entry", filters={"pos_profile": profile, "status": "Open", "docstatus": 1}, pluck="name"):
		close_shift(oe)
	frappe.db.commit()


def wire_hash(kw: dict) -> str:
	"""The wire hash of a request given as the keyword arguments of the call (doc 22 section 1.1)."""
	return "sha256:" + common.wire_payload_hash({k: v for k, v in kw.items() if k not in ("request_id", "payload_hash")})


def sale_kw(rid, oe, lines, tenders, expected, profile, customer=None, **cart_extra):
	return S.sale(rid, oe, lines, tenders, expected, profile=profile, customer=customer, **cart_extra)


def return_kw(oe, invoice, rows, refunds, expected, reason="damaged", mode="original_tender", remarks=None, rid=None, terminal="T-9"):
	kw = dict(request_id=rid or uid(), terminal_id=terminal, opening_entry=oe, return_against=invoice, rows=rows, refunds=refunds,
		expected_refund_minor=expected, reason_code=reason, refund_mode=mode)
	if remarks is not None:
		kw["remarks"] = remarks
	kw["payload_hash"] = wire_hash(kw)
	return kw


def run_together(fns):
	"""Run each ``(user, fn)`` in its own thread and frappe connection, released together by a barrier.
	Returns a list of ('ok', value) or ('err', exception)."""
	barrier = threading.Barrier(len(fns))
	results, threads = {}, []
	for i, (user, fn) in enumerate(fns):
		def wrapped(fn=fn):
			barrier.wait(timeout=20)
			return fn()

		threads.append(S.in_ctx(user, wrapped, results, i))
	for t in threads:
		t.join(timeout=120)
	return [results[i] for i in range(len(fns))]


def code_of(result):
	"""'ok' or the DayBox error class name of a run_together result."""
	return "ok" if result[0] == "ok" else type(result[1]).__name__
