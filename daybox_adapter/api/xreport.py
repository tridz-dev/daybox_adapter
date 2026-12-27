# SPDX-License-Identifier: GPL-3.0-only
"""X report: a read-only mid-shift summary of the caller's open shift. It never fences, closes or writes."""

import frappe
from frappe.utils import cint

from daybox_adapter.api import common, identity, limits
from daybox_adapter.api.errors import fail
from daybox_adapter.api.shift import OE, blind_rows, expected_figures, money_sides, sees_expected, shift_dict

MV = "DayBox Cash Movement"


def _card_batch(fig) -> list:
	from daybox_adapter.api import cardbatch

	return cardbatch.summary([i.name for i in fig["invoices"]])


def _cancelled_manual(oe_name) -> list:
	from daybox_adapter.api import cardbatch

	return cardbatch.cancelled_manual(oe_name)


def build(oe, show_expected: bool = True, is_sup: bool = True) -> dict:
	fig = expected_figures(oe)
	invoices = fig["invoices"]
	sales = [i for i in invoices if not i.is_return]
	modes = []
	for e in fig["expected"]:
		mode = e["mode_of_payment"]
		from daybox_adapter.api import cardbatch

		is_cash = cardbatch.is_cash(mode)
		modes.append({**e, "is_cash": is_cash, "class": cardbatch.mode_class(mode), "net_minor": e["sales_minor"] - e["returns_minor"] - e["change_given_minor"]})
	movements = {"pay_in": 0, "pay_out": 0, "drop": 0}
	counts = {"pay_in": 0, "pay_out": 0, "drop": 0}
	unposted = 0
	for m in frappe.get_all(MV, filters={"opening_entry": oe.name}, fields=["kind", "amount", "journal_entry"]):
		movements[m.kind] += common.to_minor(m.amount)
		counts[m.kind] += 1
		unposted += 0 if m.journal_entry else 1
	voids = frappe.get_all(identity.AUDIT_DT, filters={"event": "bill.void", "opening_entry": oe.name}, fields=["amount_minor"]) \
		if frappe.db.table_exists(identity.AUDIT_DT) else []
	# DESIGN_REVIEW fix 4: grand totals plus the rounding per side (money_sides), so the till shows what was paid
	sides = money_sides(invoices)
	out = {
		"meta": common.meta(), "shift": shift_dict(oe.name), "report": "X", "closes_shift": False,
		"payment_modes": modes,
		"sales": {**sides["sales"], "net_minor": sum(common.to_minor(i.net_total) for i in sales)},
		"returns": sides["returns"],
		"voids": {"count": len(voids), "total_minor": sum(int(v.amount_minor or 0) for v in voids)},
		"cash_movements": {"in_minor": movements["pay_in"], "out_minor": movements["pay_out"] + movements["drop"],
			"pay_in_minor": movements["pay_in"], "pay_out_minor": movements["pay_out"], "drop_minor": movements["drop"],
			"count": sum(counts.values()), "unposted_count": unposted},
		"expected_cash_minor": sum(m["expected_minor"] for m in modes if m["is_cash"]),
		"unconfirmed_attempts": fig["unconfirmed_attempts"],
		"unclaimed_approved": fig["unclaimed_approved"],
		"cancelled_manual_tenders": _cancelled_manual(oe.name),  # H3
		"card_batch": _card_batch(fig),  # OI-06: card tenders by entry mode, per mode (no batch total before close)
	}
	n, total = out["sales"]["count"], out["sales"]["total_minor"] + out["sales"]["rounding_minor"]
	out["avg_bill_minor"] = total // n if n else 0  # as paid (the receipts' figures)
	out["role_view"] = "supervisor" if is_sup else "cashier"
	# My shift (CASHIER_DASHBOARD_RECOMMENDATION.md 5): a tenant or store can turn the cashier's own figures off
	# (``cashier_sees_figures``, default on). The to-do lines (unconfirmed, unclaimed, drop advice) always stay.
	out["figures_shown"] = bool(is_sup) or bool(cint(limits.get("cashier_sees_figures", 1, oe.pos_profile)))
	warn = cint(limits.get("held_bills_warn_at", 0, oe.pos_profile) or 0)
	out["held_bills_warn_at"] = warn if warn > 0 else None
	# Drop advice is a yes/no only, and only when the tenant sets a limit: the cashier never learns the drawer amount.
	drop_limit = cint(limits.get("cash_drop_limit_minor", 0, oe.pos_profile) or 0)
	out["drop_limit_set"] = drop_limit > 0
	out["drop_advised"] = drop_limit > 0 and (out["expected_cash_minor"] or 0) > drop_limit
	if not out["figures_shown"]:
		out["payment_modes"] = []
		for k in ("sales", "returns", "voids", "cash_movements", "avg_bill_minor", "card_batch", "cancelled_manual_tenders"):
			out.pop(k)
	if not show_expected:
		# Blind count: the cashier's X report carries no expected drawer figure (shift.sees_expected).
		out["expected_cash_minor"] = None
		out["payment_modes"] = blind_rows(out["payment_modes"])
		out.pop("card_batch", None)  # blind count: the expected card total is not shown either
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def xreport(opening_entry: str | None = None):
	"""Mid-shift X report. Needs a session; the cashier of the shift or a supervisor. Read only: no lock, no fence, no write."""
	is_sup = common.require_cashier()
	name = common.open_shift_for_caller(opening_entry)
	if not name:
		fail("ShiftNotOpen", "No open shift", opening_entry=opening_entry)
	common.end_snapshot()
	oe = frappe.get_doc(OE, name)
	if oe.status != "Open" or oe.docstatus != 1:
		fail("ShiftNotOpen", f"{name} is not open", opening_entry=name)
	if oe.user != frappe.session.user and not is_sup:
		fail("PermissionDenied", "Only the cashier of the shift or a supervisor can read its figures")
	identity.guard_shift(oe, is_sup, "xreport")
	return build(oe, sees_expected(is_sup, oe.pos_profile), is_sup)
