# SPDX-License-Identifier: GPL-3.0-only
"""A stand-in custom app for the hook-compatibility corpus (review D1 to D3).

Its handlers are registered on Sales Invoice by ``test_phase4`` (``frappe.get_doc_hooks`` patched), the way an app's
``doc_events`` would be. What they do is what real apps do:

* ``validate``: writes a custom field of its own, and re-prices the invoice when ``MODE["reprice"]`` is set (Disco does)
* ``before_submit``: records the call
* ``before_submit`` (``MODE["late"]``): takes an amount off the bill after the adapter's before_submit check
* ``after_insert`` and ``on_update``: record the call
* ``validate`` (``MODE["free_row"]``): appends a free item row at rate 0 (the total does not move)
* ``validate`` (``MODE["enqueue"]``): enqueues a job, ``after_commit`` or plain
* ``on_submit``: inserts a document without ``ignore_permissions`` (a Brand) and enqueues a job after the commit
"""

import frappe
from frappe.utils import flt

CALLS: list = []
MODE = {"reprice": 0, "late": 0, "free_row": 0, "enqueue": None}

BASE = "daybox_adapter.tests.stub_hooks."
VALIDATE, REPRICE, BEFORE_SUBMIT, ON_SUBMIT = BASE + "validate", BASE + "reprice", BASE + "before_submit", BASE + "on_submit"
REPRICE_LATE, AFTER_INSERT, ON_UPDATE, FREE_ROW, ENQUEUE = (BASE + "reprice_late", BASE + "after_insert", BASE + "on_update",
	BASE + "free_row", BASE + "enqueue_job")
HOOKS = {"validate": [VALIDATE, REPRICE, FREE_ROW, ENQUEUE], "before_submit": [BEFORE_SUBMIT, REPRICE_LATE], "after_insert": [AFTER_INSERT],
	"on_update": [ON_UPDATE], "on_submit": [ON_SUBMIT]}
JOBS: list = []  # what the enqueue stub saw: (mode, doc name, length of after_commit at that moment)


def reset(reprice=0, late=0, free_row=0, enqueue=None):
	CALLS.clear()
	JOBS.clear()
	MODE.update({"reprice": reprice, "late": late, "free_row": free_row, "enqueue": enqueue})


def reprice_late(doc, method=None):
	CALLS.append(("reprice_late", doc.get("name")))
	if MODE["late"]:
		doc.discount_amount = flt(doc.discount_amount) + MODE["late"]
		doc.calculate_taxes_and_totals()


def after_insert(doc, method=None):
	CALLS.append(("after_insert", doc.get("name")))


def on_update(doc, method=None):
	CALLS.append(("on_update", doc.get("name")))


def free_row(doc, method=None):
	"""Append a free copy of the first row at rate 0, as a free-item rule would: no total moves."""
	if MODE["free_row"] and not any(r.get("is_free_item") for r in doc.items):
		CALLS.append(("free_row", doc.get("name")))
		first = doc.items[0].as_dict()
		for k in ("name", "idx", "parent", "parentfield", "parenttype", "creation", "modified", "owner", "modified_by", "doctype"):
			first.pop(k, None)
		first.update({"is_free_item": 1, "rate": 0, "price_list_rate": 0, "discount_percentage": 0, "discount_amount": 0, "qty": first.get("qty")})
		doc.append("items", first)


def enqueue_job(doc, method=None):
	"""A job from ``validate``: ``MODE['enqueue']`` is ``after_commit`` or ``plain``."""
	mode = MODE["enqueue"]
	if mode:
		CALLS.append(("enqueue", doc.get("name")))
		frappe.enqueue(BASE + "noop", enqueue_after_commit=(mode == "after_commit"), invoice=doc.get("name"))
		JOBS.append((mode, doc.get("name"), len(frappe.db.after_commit)))  # after_commit holds the job at this moment


def validate(doc, method=None):
	CALLS.append(("validate", doc.get("name")))
	if doc.meta.has_field("dbx_p4_seen"):
		doc.dbx_p4_seen = "validated"


def reprice(doc, method=None):
	"""Take ``MODE['reprice']`` off the bill, as an engine that prices on validate would."""
	CALLS.append(("reprice", doc.get("name")))
	if MODE["reprice"]:
		doc.discount_amount = flt(doc.discount_amount) + MODE["reprice"]
		doc.calculate_taxes_and_totals()


def before_submit(doc, method=None):
	CALLS.append(("before_submit", doc.get("name")))


def on_submit(doc, method=None):
	CALLS.append(("on_submit", doc.get("name")))
	# no ignore_permissions: this raises for a user without Brand rights (the cashier) unless the insert runs elevated
	frappe.get_doc({"doctype": "Brand", "brand": f"DBX P4 {doc.name}"}).insert()
	frappe.enqueue(BASE + "noop", enqueue_after_commit=True, invoice=doc.name)


def noop(invoice=None):
	return invoice
