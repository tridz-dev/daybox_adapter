# SPDX-License-Identifier: GPL-3.0-only
"""Script Report: every cashier and supervisor and whether they have a DayBox PIN, so an administrator sees who still needs one.
Nothing derived from a PIN is read (no hash, salt or length)."""

import frappe
from frappe import _
from frappe.utils import cint

from daybox_adapter.api import common, identity


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"fieldname": "user", "label": _("User"), "fieldtype": "Link", "options": "User", "width": 240},
		{"fieldname": "full_name", "label": _("Full Name"), "fieldtype": "Data", "width": 170},
		{"fieldname": "roles", "label": _("DayBox Roles"), "fieldtype": "Data", "width": 250},
		{"fieldname": "pin", "label": _("PIN"), "fieldtype": "Data", "width": 90},
		{"fieldname": "change_at_sign_in", "label": _("Change at Next Sign-in"), "fieldtype": "Data", "width": 180},
		{"fieldname": "set_on", "label": _("Set On"), "fieldtype": "Datetime", "width": 170},
		{"fieldname": "set_by", "label": _("Set By"), "fieldtype": "Data", "width": 200},
	]


def get_data(filters):
	roles = {}
	for r in frappe.get_all("Has Role", filters={"parenttype": "User", "role": ["in", [common.CASHIER, common.SUPERVISOR]]},
			fields=["parent", "role"]):
		roles.setdefault(r.parent, set()).add(r.role)
	for till in frappe.get_all("DayBox Terminal", pluck="till_user"):  # a till's own user is not a person
		roles.pop(till, None)
	roles.pop("Administrator", None)
	for u in frappe.get_all("Has Role", filters={"parenttype": "User", "role": "System Manager"}, pluck="parent"):
		roles.pop(u, None)  # a System Manager cannot work a till
	if not roles:
		return []
	cond = {"name": ["in", sorted(roles)]}
	if not cint(filters.get("include_disabled")):
		cond["enabled"] = 1
	users = frappe.get_all("User", filters=cond, fields=["name", "full_name"], order_by="full_name asc, name asc")
	pins = {p.user: p for p in frappe.get_all(identity.PIN_DT, filters={"user": ["in", sorted(roles)]},
		fields=["user", "set_on", "set_by"])}
	rows = []
	for u in users:
		p = pins.get(u.name)
		by = (p.set_by or "") if p else ""
		reset = by.startswith(identity.RESET_MARK)
		rows.append({"user": u.name, "full_name": u.full_name, "roles": ", ".join(sorted(roles[u.name])),
			"pin": _("Set") if p else _("Not set"), "change_at_sign_in": _("Yes") if reset else "",
			"set_on": p.set_on if p else None, "set_by": by.removeprefix(identity.RESET_MARK)})
	return rows
