# SPDX-License-Identifier: GPL-3.0-only
"""Script Report over ``DayBox Audit Event``: who voided, overrode, approved or failed a PIN, filtered by date range, user,
event type and POS profile. The desk's standard report menu exports it to CSV/Excel (``frappe.desk.query_report.export_query``)."""

import frappe
from frappe import _
from frappe.utils import add_days, get_datetime, getdate

DT = "DayBox Audit Event"
MAX_ROWS = 20000


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"fieldname": "occurred_at", "label": _("Occurred At"), "fieldtype": "Datetime", "width": 170},
		{"fieldname": "event", "label": _("Event"), "fieldtype": "Data", "width": 170},
		{"fieldname": "user", "label": _("User"), "fieldtype": "Data", "width": 170},
		{"fieldname": "approver", "label": _("Approver"), "fieldtype": "Data", "width": 170},
		{"fieldname": "pos_profile", "label": _("POS Profile"), "fieldtype": "Link", "options": "POS Profile", "width": 150},
		{"fieldname": "terminal_id", "label": _("Terminal"), "fieldtype": "Data", "width": 130},
		{"fieldname": "opening_entry", "label": _("Opening Entry"), "fieldtype": "Data", "width": 150},
		{"fieldname": "request_id", "label": _("Request ID"), "fieldtype": "Data", "width": 200},
		{"fieldname": "amount_minor", "label": _("Amount (minor)"), "fieldtype": "Int", "width": 120},
		{"fieldname": "details", "label": _("Details"), "fieldtype": "Data", "width": 360},
	]


def get_data(filters):
	cond = []
	if filters.get("from_date"):
		cond.append([DT, "occurred_at", ">=", get_datetime(getdate(filters["from_date"]))])
	if filters.get("to_date"):  # the whole of the last day: strictly before the next midnight
		cond.append([DT, "occurred_at", "<", get_datetime(add_days(getdate(filters["to_date"]), 1))])
	for key in ("user", "pos_profile", "terminal_id"):
		if filters.get(key):
			cond.append([DT, key, "=", filters[key]])
	if filters.get("event"):
		cond.append([DT, "event", "like", f"%{filters['event']}%"])
	rows = frappe.get_all(DT, filters=cond, order_by="occurred_at desc, creation desc", limit=MAX_ROWS,
		fields=["occurred_at", "event", "user", "approver", "pos_profile", "terminal_id", "opening_entry", "request_id", "amount_minor", "details"])
	return rows
