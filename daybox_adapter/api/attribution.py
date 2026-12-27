# SPDX-License-Identifier: GPL-3.0-only
"""Who sold a bill and where it is booked: sales team (commission), sales partner, project and cost center.

The cart may carry ``sales_team`` ([{sales_person, allocated_percentage}]), ``sales_partner``, ``project`` and
``cost_center``. Each is optional and validated here against the POS Profile's company; ERPNext then computes the
contribution amounts, incentives and partner commission natively (SellingController.calculate_contribution and
calculate_commission). ``selling_options`` is the bootstrap block the till builds its pickers from."""

import frappe
from frappe.utils import flt

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail

MAX_TEAM = 10


def _text(v, field):
	if v is None or v == "":
		return None
	if not isinstance(v, str) or len(v) > 140:
		fail("ValidationFailed", f"{field} must be a name", reason=field)
	return v.strip() or None


def sales_team_rows(rows) -> list:
	"""``[{sales_person, allocated_percentage, commission_rate}]`` after the checks: known, enabled, not a group,
	no repeats, shares above zero adding up to 100 (one row without a share takes the whole bill)."""
	rows = common.parse(rows) or []
	if not isinstance(rows, list) or len(rows) > MAX_TEAM:
		fail("ValidationFailed", f"sales_team must be a list of at most {MAX_TEAM} rows", reason="sales_team")
	out, seen = [], set()
	for r in rows:
		if not isinstance(r, dict):
			fail("ValidationFailed", "sales_team rows are objects", reason="sales_team")
		name = _text(r.get("sales_person"), "sales_team")
		if not name:
			fail("ValidationFailed", "A sales team row has no sales_person", reason="sales_team")
		if name in seen:
			fail("ValidationFailed", f"{name} is in the sales team twice", reason="sales_team", sales_person=name)
		seen.add(name)
		sp = frappe.db.get_value("Sales Person", name, ["enabled", "is_group", "commission_rate"], as_dict=True)
		if not sp or not sp.enabled or sp.is_group:
			fail("ValidationFailed", f"Sales Person {name} not found or not usable", reason="sales_person", sales_person=name)
		pct = r.get("allocated_percentage")
		if pct is None and len(rows) == 1:
			pct = 100
		pct = flt(pct)
		if pct <= 0 or pct > 100:
			fail("ValidationFailed", "allocated_percentage must be above 0 and at most 100", reason="sales_team", sales_person=name)
		out.append({"sales_person": name, "allocated_percentage": pct, "commission_rate": flt(sp.commission_rate)})
	if out and abs(sum(r["allocated_percentage"] for r in out) - 100) > 0.001:
		fail("ValidationFailed", "Sales team shares must add up to 100 %", reason="sales_team")
	return out


def _check_company_link(doctype, name, company, field, extra=None):
	fields = ["company"] + list(extra or [])
	row = frappe.db.get_value(doctype, name, fields, as_dict=True)
	if not row or row.company != company:
		fail("ValidationFailed", f"{doctype} {name} is not valid for {company}", reason=field, **{field: name})
	return row


def check(cart, profile) -> dict:
	"""The validated attribution of ``cart`` (empty dict when it names none)."""
	out = {}
	team = sales_team_rows(cart.get("sales_team"))
	if team:
		out["sales_team"] = team
	partner = _text(cart.get("sales_partner"), "sales_partner")
	if partner:
		rate = frappe.db.get_value("Sales Partner", partner, "commission_rate")
		if rate is None:
			fail("ValidationFailed", f"Sales Partner {partner} not found", reason="sales_partner", sales_partner=partner)
		out["sales_partner"], out["commission_rate"] = partner, flt(rate)
	project = _text(cart.get("project"), "project")
	if project:
		p = _check_company_link("Project", project, profile.company, "project", ["status", "is_active"])
		if p.status in ("Completed", "Cancelled") or p.is_active == "No":
			fail("ValidationFailed", f"Project {project} is closed", reason="project", project=project)
		out["project"] = project
	cc = _text(cart.get("cost_center"), "cost_center")
	if cc:
		c = _check_company_link("Cost Center", cc, profile.company, "cost_center", ["is_group", "disabled"])
		if c.is_group or c.disabled:
			fail("ValidationFailed", f"Cost Center {cc} is a group or disabled", reason="cost_center", cost_center=cc)
		out["cost_center"] = cc
	return out


def apply(doc, profile, cart):
	"""Validate and set the attribution on the unsaved invoice (after set_missing_values, which would reset it)."""
	a = check(cart, profile)
	if "sales_team" in a:
		doc.set("sales_team", [])
		for r in a["sales_team"]:
			doc.append("sales_team", r)
	if "sales_partner" in a:
		doc.sales_partner, doc.commission_rate = a["sales_partner"], a["commission_rate"]
	if "project" in a:
		doc.project = a["project"]
	if "cost_center" in a:
		doc.cost_center = a["cost_center"]
	for row in doc.items:
		if "project" in a:
			row.project = a["project"]
		if "cost_center" in a:
			row.cost_center = a["cost_center"]
	return a


def _choices(doctype, filters, label_field, limit=500):
	fields = ["name"] + ([label_field] if label_field and label_field != "name" else [])
	rows = frappe.get_all(doctype, filters=filters, fields=fields, order_by="name", limit=limit)
	return [{"name": r.name, "label": (r.get(label_field) if label_field else None) or r.name} for r in rows]


def default_sales_person(user=None):
	"""The Sales Person of the user's Employee (Sales Person.employee -> Employee.user_id)."""
	user = user or frappe.session.user
	emp = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"}, "name") if frappe.db.table_exists("Employee") else None
	if not emp:
		return None
	return frappe.db.get_value("Sales Person", {"employee": emp, "enabled": 1, "is_group": 0}, "name")


def selling_options(profile) -> dict:
	"""``bootstrap.selling``: the pickers' lists and defaults for this profile's company."""
	company = profile.company
	with common.elevated():  # a cashier may not have read rights on these masters; the lists are names only
		return {
			"sales_persons": _choices("Sales Person", {"enabled": 1, "is_group": 0}, "sales_person_name"),
			"default_sales_person": default_sales_person(),
			"sales_partners": _choices("Sales Partner", {}, "partner_name"),
			"projects": _choices("Project", {"company": company, "status": ["not in", ["Completed", "Cancelled"]], "is_active": ["!=", "No"]}, "project_name"),
			"cost_centers": _choices("Cost Center", {"company": company, "is_group": 0, "disabled": 0}, "cost_center_name"),
			"default_cost_center": profile.cost_center,
			"loyalty_programs": _choices("Loyalty Program", {"company": company}, "loyalty_program_name"),
		}
