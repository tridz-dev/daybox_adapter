# SPDX-License-Identifier: GPL-3.0-only
"""Read-only lookups: stock of one item in the company's other warehouses, and a shift's item-wise and hourly sales.

Parity 04 rows "Inter-store stock lookup" and "Item-wise sales, hourly sales in till". Nothing here writes or locks.
Reached as ``daybox_adapter.api.lookup.<name>`` (the same module-path form ``xreport.xreport`` uses).
"""

import frappe
from frappe.utils import cint, flt

from daybox_adapter.api import common, limits
from daybox_adapter.api.errors import fail
from daybox_adapter.api.shift import OE, _session_invoices

MAX_WAREHOUSES = 20


def _caller_profile(pos_profile):
	if not pos_profile:
		pos_profile = frappe.db.get_value("POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1},
			"pos_profile", order_by="period_start_date desc")
	return common.profile_for_user(pos_profile)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def stock_elsewhere(item_code: str, pos_profile: str | None = None):
	"""Stock of ``item_code`` in the other warehouses of the profile's company: every non-group, enabled warehouse of the
	company except the profile's own, with a positive actual quantity, largest first, at most 20. Each row names the POS
	Profiles that sell from that warehouse (empty for a back store). Advisory, like ``stock_availability``."""
	common.require_cashier()
	if not item_code:
		fail("ValidationFailed", "item_code is required", reason="item_code")
	profile = _caller_profile(pos_profile)
	if not frappe.db.exists("Item", item_code):
		fail("ItemNotFound", f"Item {item_code} not found", item_code=item_code)
	rows = frappe.db.sql(
		"select b.warehouse, b.actual_qty from `tabBin` b join `tabWarehouse` w on w.name = b.warehouse "
		"where b.item_code = %s and b.actual_qty > 0 and w.company = %s and w.is_group = 0 and w.disabled = 0 and w.name != %s "
		"order by b.actual_qty desc, b.warehouse limit %s", (item_code, profile.company, profile.warehouse, MAX_WAREHOUSES), as_dict=True)
	owners = {}
	if rows:
		for r in frappe.get_all("POS Profile", filters={"warehouse": ["in", [x.warehouse for x in rows]], "disabled": 0}, fields=["name", "warehouse"]):
			owners.setdefault(r.warehouse, []).append(r.name)
	return {"meta": common.meta(), "item_code": item_code, "own_warehouse": profile.warehouse, "advisory": True,
		"rows": [{"warehouse": r.warehouse, "actual_qty": flt(r.actual_qty), "pos_profiles": sorted(owners.get(r.warehouse, []))} for r in rows]}


def _shift_invoices(opening_entry, is_sup: bool):
	"""The shift's submitted invoices by the xreport rule (``_session_invoices``: same cashier, profile, period, not yet closed).
	The caller already passed ``require_cashier``; a cashier reads only their own shift, and only while the tenant lets
	cashiers see their figures (``cashier_sees_figures``, as My shift); a supervisor reads any open shift."""
	name = common.open_shift_for_caller(opening_entry)
	if not name:
		fail("ShiftNotOpen", "No open shift", opening_entry=opening_entry)
	common.end_snapshot()
	oe = frappe.get_doc(OE, name)
	if oe.status != "Open" or oe.docstatus != 1:
		fail("ShiftNotOpen", f"{name} is not open", opening_entry=name)
	if oe.user != frappe.session.user and not is_sup:
		fail("PermissionDenied", "Only the cashier of the shift or a supervisor can read its figures")
	if not is_sup and not cint(limits.get("cashier_sees_figures", 1, oe.pos_profile)):
		fail("PermissionDenied", "Shift figures are turned off for cashiers here", reason="cashier_figures_off")
	return oe, _session_invoices(oe)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_item_sales(opening_entry: str | None = None):
	"""Item-wise sales of the shift, net of returns: a return invoice carries negative qty and amount, so summing the
	shift's sales and return lines gives the net. ``amount_minor`` is the line's net amount (after discounts, before tax)."""
	is_sup = common.require_cashier()
	oe, invoices = _shift_invoices(opening_entry, is_sup)
	items = {}
	if invoices:
		names = [i.name for i in invoices]
		ph = ",".join(["%s"] * len(names))
		for r in frappe.db.sql(
			f"select item_code, max(item_name) item_name, sum(qty) qty, sum(net_amount) amt from `tabSales Invoice Item` "
			f"where parent in ({ph}) group by item_code", tuple(names), as_dict=True):
			items[r.item_code] = r
	rows = sorted(({"item_code": c, "item_name": r.item_name, "qty": flt(r.qty), "amount_minor": common.to_minor(r.amt)} for c, r in items.items()),
		key=lambda x: (-x["amount_minor"], x["item_code"]))
	return {"meta": common.meta(), "opening_entry": oe.name, "net_of_returns": True, "rows": rows,
		"total_qty": sum(r["qty"] for r in rows), "total_minor": sum(r["amount_minor"] for r in rows)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_hourly_sales(opening_entry: str | None = None):
	"""Per-hour bill count and total of the shift. ``count`` and ``returns_count`` are the sale and return invoices posted in
	the hour; ``total_minor`` is the sum of what was paid (rounded total, else grand total), so it is net of returns (a return invoice is negative)."""
	is_sup = common.require_cashier()
	oe, invoices = _shift_invoices(opening_entry, is_sup)
	paid = {}  # what the customer paid (rounded total when the tenant rounds), signed: a return invoice is negative
	if invoices:
		ph = ",".join(["%s"] * len(invoices))
		paid = dict(frappe.db.sql(f"select name, coalesce(nullif(rounded_total, 0), grand_total) from `tabSales Invoice` where name in ({ph})",
			tuple(i.name for i in invoices)))
	hours = {}
	for i in invoices:
		h = hours.setdefault(i.timestamp.hour, {"hour": i.timestamp.hour, "count": 0, "returns_count": 0, "total_minor": 0})
		h["returns_count" if i.is_return else "count"] += 1
		h["total_minor"] += common.to_minor(paid.get(i.name, i.grand_total))
	rows = [{**hours[k], "label": f"{k:02d}:00"} for k in sorted(hours)]
	return {"meta": common.meta(), "opening_entry": oe.name, "net_of_returns": True, "rows": rows,
		"count": sum(r["count"] for r in rows), "total_minor": sum(r["total_minor"] for r in rows)}
