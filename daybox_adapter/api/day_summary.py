# SPDX-License-Identifier: GPL-3.0-only
"""Day summary across shifts, tills and cashiers (DBX day report).

A store runs two shifts a day on several tills, each shift opened by a named cashier on a till's own POS Profile. This report
reads every shift whose period started on the day and answers the owner's morning question in one call: per shift who sold
what and how the drawer ended, per cashier and per payment mode the day's totals, and what is still open. Supervisor only:
it carries the expected drawer figures a blind-counting cashier must not see. Read only: no lock, no write."""

import frappe
from frappe.utils import add_days, flt, get_datetime, getdate, now_datetime, nowdate

from daybox_adapter.api import common, identity
from daybox_adapter.api.errors import fail
from daybox_adapter.api.shift import CE, OE, expected_figures, money_sides

MAX_SHIFTS = 200


def _day(date):
	if date in (None, ""):
		return getdate(nowdate())
	try:
		return getdate(date)
	except Exception:  # noqa: BLE001
		fail("ValidationFailed", "date must be YYYY-MM-DD", reason="date")


def _invoices(oe, end):
	from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_session_invoices

	return get_session_invoices(oe.period_start_date, end, oe.pos_profile, oe.user)


def _shift_row(oe, ce) -> dict:
	closed = bool(ce and ce.docstatus == 1)
	end = ce.period_end_date if closed else now_datetime()
	if closed:  # the closing entry lists what it closed (the live query no longer sees invoices a closing took)
		invoices = [frappe._dict(doctype="Sales Invoice", name=r.sales_invoice, is_return=r.is_return, grand_total=r.grand_total)
			for r in ce.sales_invoices]
	else:
		invoices = _invoices(oe, end)
	sides = money_sides(invoices)
	modes = []
	if closed:
		for r in ce.payment_reconciliation:
			modes.append({"mode_of_payment": r.mode_of_payment, "opening_minor": common.to_minor(r.opening_amount),
				"expected_minor": common.to_minor(r.expected_amount), "counted_minor": common.to_minor(r.closing_amount),
				"difference_minor": common.to_minor(r.difference)})
	else:
		for e in expected_figures(oe)["expected"]:
			modes.append({"mode_of_payment": e["mode_of_payment"], "opening_minor": e["opening_minor"],
				"expected_minor": e["expected_minor"], "counted_minor": None, "difference_minor": None})
	from daybox_adapter.api import cardbatch

	for m in modes:  # OI-96/97: the class of each mode from its ERPNext type (cardbatch, one classification)
		m["class"] = cardbatch.mode_class(m["mode_of_payment"])
	return {
		"opening_entry": oe.name, "closing_entry": ce.name if closed else None, "pos_profile": oe.pos_profile,
		"terminal_id": oe.get("daybox_terminal_id"), "cashier": oe.user,
		"status": "Closed" if closed else "Open", "opened_at": get_datetime(oe.period_start_date).isoformat(),
		"closed_at": get_datetime(ce.period_end_date).isoformat() if closed else None,
		"sales": sides["sales"], "returns": sides["returns"],
		"net_minor": (sides["sales"]["total_minor"] + sides["sales"]["rounding_minor"]
			- sides["returns"]["total_minor"] - sides["returns"]["rounding_minor"]),
		"rounding_minor": sides["sales"]["rounding_minor"] - sides["returns"]["rounding_minor"],  # L1: kept apart from the grand totals
		"payment_modes": modes, "total_difference_minor": sum(m["difference_minor"] or 0 for m in modes) if closed else None,
		"abs_difference_minor": sum(abs(m["difference_minor"] or 0) for m in modes) if closed else None,
		"unposted_movements": frappe.db.count("DayBox Cash Movement", {"opening_entry": oe.name, "journal_entry": ["is", "not set"]}),
	}


def _posting_date_view(day, profiles) -> dict:
	"""L1: the same day on the ledger's basis: submitted sales and returns of the profiles whose ``posting_date`` is ``day`` (what
	the General Ledger and Sales Register show), per payment mode, whatever shift they belong to. A shift that crosses midnight or
	an invoice posted at 00:05 lands on a different day here than in ``shifts``; ``shift_basis_difference_minor`` is that gap."""
	ph = ", ".join(["%s"] * len(profiles)) or "''"
	args = [str(day), *profiles]
	rows = frappe.db.sql(f"select si.is_return, si.grand_total, si.rounded_total from `tabSales Invoice` si where si.docstatus=1 "
		f"and si.posting_date=%s and si.pos_profile in ({ph})", args) if profiles else []
	pay = frappe.db.sql(f"select p.mode_of_payment, coalesce(sum(p.amount), 0) from `tabSales Invoice Payment` p join `tabSales Invoice` si "
		f"on si.name=p.parent where p.parenttype='Sales Invoice' and si.docstatus=1 and si.posting_date=%s and si.pos_profile in ({ph}) "
		f"group by p.mode_of_payment", args) if profiles else []
	out = {"sales_count": 0, "sales_minor": 0, "returns_count": 0, "returns_minor": 0, "rounding_minor": 0}
	sides = {False: [0, 0, 0], True: [0, 0, 0]}  # count, grand, rounding (magnitudes, as money_sides does)
	for is_ret, grand, rounded in rows:
		g = abs(common.to_minor(grand))
		x = sides[bool(is_ret)]
		x[0] += 1
		x[1] += g
		x[2] += (abs(common.to_minor(rounded)) if flt(rounded) else g) - g
	out["sales_count"], out["sales_minor"] = sides[False][0], sides[False][1]
	out["returns_count"], out["returns_minor"] = sides[True][0], sides[True][1]
	out["rounding_minor"] = sides[False][2] - sides[True][2]
	out["net_minor"] = out["sales_minor"] - out["returns_minor"]  # grand totals: the ledger's revenue incl. tax
	out["by_mode"] = [{"mode_of_payment": m, "paid_minor": common.to_minor(a)} for m, a in sorted(pay)]
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def day_summary(date: str | None = None, pos_profile: str | None = None):
	"""Every shift that started on ``date`` (default today), oldest first and numbered per till (shift 1 is the morning),
	with per-cashier, per-mode and day totals. Supervisor only."""
	is_sup = common.require_cashier()
	if not is_sup:
		fail("PermissionDenied", "Only a supervisor can read the day summary")
	common.end_snapshot()
	day = _day(date)
	# R5 M6: the business day only, [D 00:00, D+1 00:00). "between [D, D+1]" on this Datetime field reads as
	# D 00:00 .. D+1 23:59:59.999999, so every shift of the next day was read too (and counted against MAX_SHIFTS)
	filters = [["docstatus", "in", [1, 2]], ["period_start_date", ">=", f"{day} 00:00:00"],
		["period_start_date", "<", f"{add_days(day, 1)} 00:00:00"]]
	mine = identity.supervisor_profiles()  # a supervisor reads the profiles they are on (R2-03)
	if pos_profile:
		if pos_profile not in mine:
			fail("PermissionDenied", "You are not assigned to this POS Profile", reason="profile_scope")
		filters.append(["pos_profile", "=", pos_profile])
	else:
		filters.append(["pos_profile", "in", mine or [""]])
	names = frappe.get_all(OE, filters=filters, order_by="period_start_date asc", limit=MAX_SHIFTS, pluck="name")
	shifts, per_till = [], {}
	for n in names:
		oe = frappe.get_doc(OE, n)
		if oe.docstatus != 1 or get_datetime(oe.period_start_date).date() != day:
			continue  # a cancelled opening sold nothing
		ce_name = oe.get("pos_closing_entry")
		ce = frappe.get_doc(CE, ce_name) if ce_name and frappe.db.exists(CE, ce_name) else None
		row = _shift_row(oe, ce)
		key = row["terminal_id"] or row["pos_profile"]
		per_till[key] = per_till.get(key, 0) + 1
		row["shift_no"] = per_till[key]
		shifts.append(row)

	by_cashier, by_mode = {}, {}
	tot = {"sales_count": 0, "sales_minor": 0, "returns_count": 0, "returns_minor": 0, "net_minor": 0, "difference_minor": 0,
		"abs_difference_minor": 0, "rounding_minor": 0, "unposted_movements": 0}
	for s in shifts:
		c = by_cashier.setdefault(s["cashier"], {"cashier": s["cashier"], "shifts": 0, "sales_count": 0, "sales_minor": 0,
			"returns_minor": 0, "net_minor": 0})
		c["shifts"] += 1
		sm = s["sales"]["total_minor"] + s["sales"]["rounding_minor"]
		rm = s["returns"]["total_minor"] + s["returns"]["rounding_minor"]
		c["sales_count"] += s["sales"]["count"]
		c["sales_minor"] += sm
		c["returns_minor"] += rm
		c["net_minor"] += s["net_minor"]
		tot["sales_count"] += s["sales"]["count"]
		tot["sales_minor"] += sm
		tot["returns_count"] += s["returns"]["count"]
		tot["returns_minor"] += rm
		tot["net_minor"] += s["net_minor"]
		tot["difference_minor"] += s["total_difference_minor"] or 0  # signed: a +100 card and a -100 cash net to 0 here
		tot["abs_difference_minor"] += s["abs_difference_minor"] or 0
		tot["rounding_minor"] += s["rounding_minor"]
		tot["unposted_movements"] += s["unposted_movements"]
		for m in s["payment_modes"]:
			a = by_mode.setdefault(m["mode_of_payment"], {"mode_of_payment": m["mode_of_payment"], "class": m.get("class"), "expected_minor": 0, "counted_minor": 0,
				"difference_minor": 0, "abs_difference_minor": 0, "counted_shifts": 0, "expected_closed_minor": 0, "expected_open_minor": 0})
			a["expected_minor"] += m["expected_minor"]  # closed and open together (L2: split below)
			if m["counted_minor"] is not None:
				a["expected_closed_minor"] += m["expected_minor"]  # expected_closed - counted == -difference
				a["counted_minor"] += m["counted_minor"]
				a["difference_minor"] += m["difference_minor"] or 0
				a["abs_difference_minor"] += abs(m["difference_minor"] or 0)
				a["counted_shifts"] += 1
			else:
				a["expected_open_minor"] += m["expected_minor"]
	by_posting = _posting_date_view(day, [pos_profile] if pos_profile else mine)
	by_posting["shift_basis_difference_minor"] = (tot["sales_minor"] - tot["returns_minor"]) - (by_posting["net_minor"] + by_posting["rounding_minor"])
	return {"meta": common.meta(), "date": str(day), "pos_profile": pos_profile, "shifts": shifts, "by_posting_date": by_posting,
		"by_cashier": sorted(by_cashier.values(), key=lambda c: c["cashier"]),
		"by_mode": sorted(by_mode.values(), key=lambda m: m["mode_of_payment"]),
		"totals": tot, "basis": {"label": "payments", "note": "net is what customers paid (grand total plus rounding); rounding_minor is the "
			"rounding part. The ledger books grand total (round-off account holds the rounding), by invoice posting date",
			"ledger_net_minor": tot["net_minor"] - tot["rounding_minor"]}, "open_shifts": [s["opening_entry"] for s in shifts if s["status"] == "Open"],
		"all_closed": all(s["status"] == "Closed" for s in shifts)}
