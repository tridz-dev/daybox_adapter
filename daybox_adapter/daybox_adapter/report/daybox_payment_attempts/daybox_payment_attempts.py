# SPDX-License-Identifier: GPL-3.0-only
"""Script Report over ``DayBox Payment Attempt``: every card/UPI/terminal attempt with its state, filtered by date range
(creation), POS profile (through the attempt's opening entry), mode of payment, state and invoice. The desk's standard report
menu exports it to CSV/Excel (``frappe.desk.query_report.export_query``)."""

import frappe
from frappe import _
from frappe.utils import add_days, get_datetime, getdate

DT = "DayBox Payment Attempt"
MAX_ROWS = 20000


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"fieldname": "creation", "label": _("Created"), "fieldtype": "Datetime", "width": 170},
		{"fieldname": "attempt_id", "label": _("Attempt ID"), "fieldtype": "Data", "width": 200},
		{"fieldname": "request_id", "label": _("Request ID"), "fieldtype": "Data", "width": 200},
		{"fieldname": "opening_entry", "label": _("Opening Entry"), "fieldtype": "Link", "options": "POS Opening Entry", "width": 150},
		{"fieldname": "mode_of_payment", "label": _("Mode of Payment"), "fieldtype": "Link", "options": "Mode of Payment", "width": 140},
		{"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "state", "label": _("State"), "fieldtype": "Data", "width": 120},
		{"fieldname": "terminal_ref", "label": _("Terminal"), "fieldtype": "Data", "width": 130},
		{"fieldname": "approval_code", "label": _("Approval Code"), "fieldtype": "Data", "width": 130},
		{"fieldname": "invoice", "label": _("Invoice"), "fieldtype": "Link", "options": "Sales Invoice", "width": 160},
		{"fieldname": "resolution", "label": _("Resolution"), "fieldtype": "Data", "width": 130},
		{"fieldname": "resolved_by", "label": _("Resolved By"), "fieldtype": "Data", "width": 150},
		{"fieldname": "note", "label": _("Note"), "fieldtype": "Data", "width": 260},
	]


def get_data(filters):
	cond = []
	if filters.get("from_date"):
		cond.append([DT, "creation", ">=", get_datetime(getdate(filters["from_date"]))])
	if filters.get("to_date"):  # the whole of the last day: strictly before the next midnight
		cond.append([DT, "creation", "<", get_datetime(add_days(getdate(filters["to_date"]), 1))])
	for key in ("mode_of_payment", "state", "invoice", "opening_entry"):
		if filters.get(key):
			cond.append([DT, key, "=", filters[key]])
	if filters.get("pos_profile"):
		cond.append([DT, "opening_entry", "in", frappe.get_all("POS Opening Entry", {"pos_profile": filters["pos_profile"]}, pluck="name") or ["__no_opening_entry__"]])
	return frappe.get_all(DT, filters=cond, order_by="creation desc", limit=MAX_ROWS,
		fields=["creation", "attempt_id", "request_id", "opening_entry", "mode_of_payment", "amount", "state", "terminal_ref",
			"approval_code", "invoice", "resolution", "resolved_by", "note"])
