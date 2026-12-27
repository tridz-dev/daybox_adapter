# SPDX-License-Identifier: GPL-3.0-only
"""Script Report over ``DayBox Bill Send`` (the persisted manual/auto bill sends, api/bill.py): channel, recipient and
delivery status, filtered by date range (creation), channel, status, source and invoice. The desk's standard report menu
exports it to CSV/Excel (``frappe.desk.query_report.export_query``)."""

import frappe
from frappe import _
from frappe.utils import add_days, get_datetime, getdate

DT = "DayBox Bill Send"
MAX_ROWS = 20000


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"fieldname": "creation", "label": _("Sent At"), "fieldtype": "Datetime", "width": 170},
		{"fieldname": "send_id", "label": _("Send ID"), "fieldtype": "Data", "width": 200},
		{"fieldname": "request_id", "label": _("Request ID"), "fieldtype": "Data", "width": 200},
		{"fieldname": "invoice", "label": _("Invoice"), "fieldtype": "Link", "options": "Sales Invoice", "width": 160},
		{"fieldname": "channel", "label": _("Channel"), "fieldtype": "Data", "width": 100},
		{"fieldname": "recipient", "label": _("Recipient"), "fieldtype": "Data", "width": 200},
		{"fieldname": "source", "label": _("Source"), "fieldtype": "Data", "width": 90},
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 90},
		{"fieldname": "provider_ref", "label": _("Provider Ref"), "fieldtype": "Data", "width": 160},
		{"fieldname": "print_format", "label": _("Print Format"), "fieldtype": "Data", "width": 140},
		{"fieldname": "error", "label": _("Error"), "fieldtype": "Data", "width": 300},
	]


def get_data(filters):
	cond = []
	if filters.get("from_date"):
		cond.append([DT, "creation", ">=", get_datetime(getdate(filters["from_date"]))])
	if filters.get("to_date"):
		cond.append([DT, "creation", "<", get_datetime(add_days(getdate(filters["to_date"]), 1))])
	for key in ("channel", "status", "source", "invoice"):
		if filters.get(key):
			cond.append([DT, key, "=", filters[key]])
	return frappe.get_all(DT, filters=cond, order_by="creation desc", limit=MAX_ROWS,
		fields=["creation", "send_id", "request_id", "invoice", "channel", "recipient", "source", "status", "provider_ref", "print_format", "error"])
