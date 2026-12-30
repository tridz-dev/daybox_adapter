# SPDX-License-Identifier: GPL-3.0-only
"""DBX-22 recent_sales, DBX-23 return_prepare, DBX-24 submit_return (doc 22 section 4.6, R1, R3).

ERPNext enforces return caps only in the browser (R3): an item that is not on the original, any rate
and any customer were accepted. Here the return is always built from the original by the native mapper
(rates, taxes, discounts, customer come from the original) and the caps, the refund tenders and the
reason are enforced server-side.
"""

import contextlib
import re

import frappe
from frappe.exceptions import UniqueValidationError
from frappe.utils import add_days, cint, flt, getdate, nowdate

from daybox_adapter.api import common, identity, limits, omni
from daybox_adapter.api.errors import DayBoxError, fail
from daybox_adapter.api.sale import may_read_invoice, _replay, map_native, receipt_dict, sale_result, totals_dict
from daybox_adapter.api.shift import OE, _clear_unique_message, _is_request_id_collision, _lock_opening

SI = "Sales Invoice"


# ---- reading ----------------------------------------------------------------------------------


def window_days() -> int:
	"""The return window in days: the DayBox Return Policy's, else site config ``daybox_return_window_days``, else 30."""
	return omni.policy().window_days


def _payable_minor(doc) -> int:
	return common.to_minor(doc.rounded_total or doc.grand_total)


def returned_qty_by_row(original: str) -> dict:
	rows = frappe.db.sql(
		"select i.sales_invoice_item, sum(abs(i.qty)) q from `tabSales Invoice Item` i join `tabSales Invoice` p on p.name=i.parent "
		"where p.return_against=%s and p.docstatus=1 and p.is_return=1 group by i.sales_invoice_item", (original,))
	return {r[0]: flt(r[1]) for r in rows}


def returned_refund_minor(original: str) -> int:
	row = frappe.db.sql("select coalesce(sum(abs(coalesce(nullif(rounded_total,0), grand_total))),0) from `tabSales Invoice` "
		"where return_against=%s and docstatus=1 and is_return=1", (original,))
	return common.to_minor(row[0][0])


def original_tenders(orig, profile=None) -> list:
	"""Net-of-change amounts paid by mode, less what earlier returns already refunded to that mode. ``allow_refund`` is
	the returning store's (``profile``, default the bill's own): the money leaves that store's drawer."""
	change = flt(orig.change_amount)
	paid, change_left = {}, change
	rows = sorted(orig.payments, key=lambda r: (r.type != "Cash",))  # change comes out of cash first
	for r in rows:
		net = flt(r.amount)
		if change_left and r.type == "Cash":
			cut = min(net, change_left)
			net -= cut
			change_left -= cut
		paid[r.mode_of_payment] = paid.get(r.mode_of_payment, 0) + common.to_minor(net)
	refunded = {}
	for r in frappe.db.sql(
		"select pm.mode_of_payment, sum(abs(pm.amount)) from `tabSales Invoice Payment` pm join `tabSales Invoice` p on p.name=pm.parent "
		"where p.return_against=%s and p.docstatus=1 and p.is_return=1 group by pm.mode_of_payment", (orig.name,)):
		refunded[r[0]] = common.to_minor(r[1])
	prof = profile or (frappe.get_cached_doc("POS Profile", orig.pos_profile) if orig.get("pos_profile") else None)
	profile_modes = {p.mode_of_payment: p for p in prof.get("payments")} if prof is not None else {}
	out = [{"mode_of_payment": m, "net_of_change_minor": v, "refunded_minor": refunded.get(m, 0),
		"remaining_minor": max(0, v - refunded.get(m, 0)),
		"allow_refund": bool(m in profile_modes and cint(profile_modes[m].allow_in_returns))} for m, v in paid.items()]
	pp = points_paid(orig)
	if pp:  # informational: ERPNext gives the redeemed points back on the first return; never a refund tender
		gone = pp["returned"]
		out.append({"mode_of_payment": LOYALTY_MODE, "kind": "loyalty_points", "net_of_change_minor": pp["amount_minor"],
			"refunded_minor": pp["amount_minor"] if gone else 0, "remaining_minor": 0 if gone else pp["amount_minor"], "allow_refund": False,
			"points": pp["points"], "restored_points": pp["points"] if gone else 0, "remaining_points": 0 if gone else pp["points"]})
	return out


def _split(orig, refund_minor) -> dict:
	"""The refund of a return split into the points share and the money share, in integer minor units (points + money ==
	refund). ERPNext gives every redeemed point of the bill back on its first return (``SI.delete_loyalty_point_entry``),
	so the points share of the first return is ``min(loyalty_amount, refund)`` and 0 on later ones. The money tenders
	cover only the money share; the points share stays on the return as the customer's credit (native negative
	outstanding, LOYALTY_NATIVE_CHECK.md section 3, fallback: a write-off to the redemption account leaves the original
	``Partly Paid``)."""
	amt, pts = points_share(orig, refund_minor)
	return {"points_minor": amt, "points": pts, "money_minor": refund_minor - amt}


def loyalty_blocks_return(orig) -> list:
	"""Invoices that redeemed points earned on ``orig`` (native refuses the return then, R1 4.5)."""
	rows = frappe.db.sql(
		"select distinct r.invoice from `tabLoyalty Point Entry` r join `tabLoyalty Point Entry` e on r.redeem_against = e.name "
		"where e.invoice=%s and e.invoice_type='Sales Invoice' and r.docstatus < 2 and r.loyalty_points < 0 "
		"and r.invoice not in (select name from `tabSales Invoice` where return_against=%s)", (orig.name, orig.name))
	return [r[0] for r in rows]


LOYALTY_MODE = "Loyalty Points"  # the original tender (informational on a return) of the share of a bill paid with redeemed points


def _returns_of(orig_name) -> list:
	return frappe.get_all(SI, filters={"return_against": orig_name, "docstatus": 1, "is_return": 1}, pluck="name",
		order_by="creation asc, name asc")


def points_paid(orig) -> dict | None:
	"""The redeemed-points share of ``orig`` and whether a return already gave it back (the first submitted return does,
	natively), or None when no points paid it."""
	if not (cint(orig.get("redeem_loyalty_points")) and cint(orig.get("loyalty_points")) > 0 and flt(orig.get("loyalty_amount")) > 0):
		return None
	return {"program": orig.loyalty_program, "points": cint(orig.loyalty_points), "amount_minor": common.to_minor(orig.loyalty_amount),
		"returned": bool(_returns_of(orig.name))}


def points_share(orig, refund_minor: int) -> tuple[int, int]:
	"""(money value, points) of the next return's points share: all the redeemed points on the first return, the value
	capped at the return's own value; (0, 0) once a return exists."""
	pp = points_paid(orig)
	if not pp or pp["returned"] or refund_minor <= 0:
		return 0, 0
	return min(pp["amount_minor"], refund_minor), pp["points"]


def loyalty_return_reconcile() -> bool:
	"""Site config ``daybox_loyalty_return_reconcile`` (ASSUMED DEFAULT 0, OWNER_DECISIONS.md): 0 keeps ERPNext's desk behaviour
	(the redeemed points come back and the points share stays on the return as the customer's credit, so the share is
	given twice); 1 clears that credit with ERPNext's own tools, see ``_reconcile_points_share``."""
	return bool(cint(frappe.conf.get("daybox_loyalty_return_reconcile", 0)))


def _write_off_points_share(ret, orig, share_minor, profile):
	"""Book the points share of the return as a write-off to the programme's redemption account (the mirror of the sale's
	redemption: Dr Debtors / Cr redemption expense). ERPNext posts the write-off's Debtors line against the original
	(``make_write_off_gl_entry``), so the original reopens with +share due and the return holds -share in the Payment
	Ledger; ``_reconcile_points_share`` then allocates one against the other."""
	lp = frappe.get_cached_doc("Loyalty Program", orig.loyalty_program)
	if not lp.expense_account:
		fail("ValidationFailed", f"Loyalty Program {lp.name} has no expense account to clear the points share against",
			reason="loyalty_reconcile", program=lp.name)
	share = common.to_money(share_minor)
	ret.write_off_amount = -share
	ret.base_write_off_amount = -share
	ret.write_off_account = lp.expense_account
	ret.write_off_cost_center = lp.cost_center or profile.get("write_off_cost_center") or profile.cost_center
	ret.calculate_taxes_and_totals()


def _reconcile_points_share(ret, orig, share_minor) -> str:
	"""ERPNext's own Payment Reconciliation of the return's points-share credit against the original's reopened +share
	(rolled-back proof in LOYALTY_NATIVE_CHECK.md section 5). The return's ``outstanding_amount`` field says 0 while its
	Payment Ledger says -share (the write-off line went against the original), so the field is first brought in line
	with the ledger by ERPNext's ``update_voucher_outstanding``; the reconciliation then posts its usual "Credit Note"
	Journal Entry (Debtors against Debtors). Both bills end with the share settled: the original back to what it owed
	before (0 for a paid bill), the return with no unallocated credit from the points. Returns the Journal Entry name."""
	from erpnext.accounts.utils import update_voucher_outstanding

	with common.elevated():
		update_voucher_outstanding(SI, ret.name, ret.debit_to, "Customer", ret.customer)
		before = flt(frappe.db.get_value(SI, orig.name, "outstanding_amount"))
		pr = frappe.get_doc({"doctype": "Payment Reconciliation", "company": ret.company, "party_type": "Customer",
			"party": ret.customer, "receivable_payable_account": ret.debit_to, "payment_name": ret.name, "invoice_name": orig.name})
		pr.get_unreconciled_entries()
		pays = [p.as_dict() for p in pr.payments if p.reference_type == SI and p.reference_name == ret.name]
		invs = [i.as_dict() for i in pr.invoices if i.invoice_type == SI and i.invoice_number == orig.name]
		if not (pays and invs):
			fail("ValidationFailed", "ERPNext's Payment Reconciliation does not list the points share of this return",
				reason="loyalty_reconcile", invoice=ret.name, original=orig.name)
		pr.allocate_entries(frappe._dict({"payments": pays, "invoices": invs}))
		alloc = [a for a in pr.allocation if a.reference_name == ret.name and a.invoice_number == orig.name]
		if len(alloc) != 1 or common.to_minor(alloc[0].allocated_amount) != share_minor:
			fail("ValidationFailed", "The points share could not be allocated against the original", reason="loyalty_reconcile",
				allocated=[common.to_minor(a.allocated_amount) for a in alloc], points_minor=share_minor)
		pr.set("allocation", alloc)
		pr.validate_allocation()
		pr.reconcile_allocations()  # ``reconcile`` without its "Successfully Reconciled" message
		je = frappe.db.sql("""select a.parent from `tabJournal Entry Account` a join `tabJournal Entry` j on j.name = a.parent
			where a.reference_type=%s and a.reference_name=%s and j.voucher_type='Credit Note' and j.docstatus=1
			order by j.creation desc limit 1""", (SI, ret.name))
	after = flt(frappe.db.get_value(SI, orig.name, "outstanding_amount"))
	if not je or common.to_minor(before - after) != share_minor:
		fail("ValidationFailed", "The points share was not settled against the original", reason="loyalty_reconcile",
			before_minor=common.to_minor(before), after_minor=common.to_minor(after), points_minor=share_minor)
	return je[0][0]


def points_of_return(ret) -> dict:
	"""What the submitted return ``ret`` gave back on points: the first return of a points-paid bill gives back all its
	redeemed points (``{points_restored, points_minor}``, the value capped at the return's value); others give nothing."""
	orig = frappe.db.get_value(SI, ret.return_against, ["name", "redeem_loyalty_points", "loyalty_points", "loyalty_amount",
		"loyalty_program"], as_dict=True) if ret.get("return_against") else None
	if not orig or not points_paid(orig):
		return {}
	rets = _returns_of(orig.name)
	if not rets or rets[0] != ret.name:
		return {"points_restored": 0, "points_minor": 0}
	return {"points_restored": cint(orig.loyalty_points),
		"points_minor": min(common.to_minor(orig.loyalty_amount), abs(_payable_minor(ret)))}


def guard_points_return_cancel(doc, method=None):
	"""``before_cancel`` of Sales Invoice: cancelling the return of a points-paid bill runs ERPNext's delete-and-re-earn
	again, which never writes the redemption back: the points stay with the customer while the bill stays paid by points
	(LOYALTY_NATIVE_CHECK.md 1(e).3). Refused unless the user is a supervisor; a supervisor's cancel is audited."""
	if not cint(doc.get("is_return")) or not doc.get("return_against"):
		return
	orig = frappe.db.get_value(SI, doc.return_against, ["name", "redeem_loyalty_points", "loyalty_points", "loyalty_amount",
		"loyalty_program"], as_dict=True)
	if not orig or not points_paid(orig):
		return
	if not common.is_supervisor():
		frappe.throw(f"{doc.name} returns a bill paid with loyalty points; only a supervisor may cancel it "
			"(ERPNext would keep the points with the customer while the bill stays paid by points)",
			title="Points bill return")
	identity.audit("return.cancel_points_bill", approver=frappe.session.user, amount_minor=abs(_payable_minor(doc)),
		details={"invoice": doc.name, "original": orig.name, "reason_code": POINTS_CANCEL_REASON, "points": cint(orig.loyalty_points)})


POINTS_CANCEL_REASON = "points_bill_return"  # the reason a return of a points-paid bill cannot be cancelled at the till


def not_returnable_reason(orig, is_sup, store=None, terminal_id=None, mobile=None, rules=None):
	"""Why ``orig`` cannot be returned at ``store`` (default: its own store), or None. The DayBox Return Policy decides the
	scope, the channel (a till sale, or an online order with the customer's phone) and the window; ``window`` when every row
	still open is past its window (a supervisor, ``is_sup``, may approve that), ``not_returnable`` when every open row is an
	item flagged not returnable."""
	store = store or omni.store_of(orig.get("pos_profile"))
	if store is None:
		return "not_a_pos_sale"
	reason = omni.bill_reason(orig, store, terminal_id, mobile)
	if reason:
		return reason
	rules = rules if rules is not None else omni.row_rules(orig)
	done = returned_qty_by_row(orig.name)
	open_rows = [r for r in orig.items if flt(r.qty) - flt(done.get(r.name, 0)) > 1e-9] or list(orig.items)
	if all(rules[r.name]["not_returnable"] for r in open_rows):
		return "not_returnable"
	if not is_sup and all(rules[r.name]["late"] or rules[r.name]["not_returnable"] for r in open_rows):
		return "window"
	if loyalty_blocks_return(orig):
		return "loyalty_points_redeemed"
	return None


def walk_in(orig, profile) -> bool:
	"""Is the bill's customer a walk-in customer (the selling store's or the returning store's default)? A credit note
	needs a named customer."""
	own = frappe.db.get_value("POS Profile", orig.pos_profile, "customer") if orig.get("pos_profile") else None
	return orig.customer in {c for c in (own, profile.customer) if c}


def refund_policy(profile) -> dict:
	reasons = _reasons()
	return {
		"allowed_modes": [p.mode_of_payment for p in profile.get("payments") if cint(p.allow_in_returns)],
		"cash_only_over_minor": None,
		"supervisor_required_over_minor": limits.threshold("return_supervisor_over_minor", profile),  # None = never
		"window_days": window_days(), "reason_required": True, "reasons": reasons,
		"refund_modes": ["original_tender", "other_tender", "credit_note"], "credit_note_allowed": True,
	}


def _reasons():
	from daybox_adapter.api.session import return_reasons

	return return_reasons()


def _get_original(invoice):
	if not isinstance(invoice, str) or not frappe.db.exists(SI, invoice):
		fail("ItemNotFound", "Invoice not found", invoice=invoice)
	orig = frappe.get_doc(SI, invoice)
	if orig.get("pos_profile") and orig.company != frappe.db.get_value("POS Profile", orig.pos_profile, "company"):
		fail("ReturnNotAllowed", "Invoice company differs from its POS Profile", invoice=invoice)
	return orig


def build_return(orig, rows_req, refund_mode="original_tender", store=None):
	"""Unsaved return invoice for the requested rows (original row name -> qty), from the native mapper.

	Rates, taxes, customer and the bill discount come from the original. A bill discount given as a fixed
	amount is scaled to the returned share of the goods; a percentage scales by itself. With ``store`` the return is that
	store's document (``omni.relocate``): its profile, series, cost centre and warehouse."""
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

	with common.elevated():
		ret = make_sales_return(orig.name)
	keep = []
	pre_total_orig = sum(flt(i.amount) for i in orig.items)
	for it in list(ret.items):
		q = rows_req.get(it.sales_invoice_item)
		if q is None:
			ret.remove(it)
			continue
		it.qty = -flt(q)
		keep.append(it)
	ret.set("payments", [])
	if not flt(orig.additional_discount_percentage) and flt(orig.discount_amount):
		share = sum(abs(flt(i.rate) * flt(i.qty)) for i in keep) / (pre_total_orig or 1)
		ret.discount_amount = -flt(orig.discount_amount) * share
	if store is not None:
		omni.relocate(ret, orig, store, stock_on_return=bool(cint(orig.update_stock)))
	ret.calculate_taxes_and_totals()
	return ret


# ---- recent_sales -----------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def recent_sales(opening_entry: str | None = None, scope: str = "shift", term: str | None = None, number: str | None = None,
	customer: str | None = None, mobile: str | None = None, date_from: str | None = None, date_to: str | None = None,
	amount_min_minor=None, amount_max_minor=None, status: str = "any", include_returns: bool = False, limit: int = 20,
	cursor: str | None = None, pos_profile: str | None = None):
	"""Own indexed query (the native past-order list has 7 columns and scans, R3). Keyset paging on
	(posting_date, posting_time, name) descending. A cashier sees their own sales; a supervisor those of
	every cashier of the profile."""
	is_sup = common.require_cashier()
	if scope not in ("shift", "profile"):
		fail("ValidationFailed", "scope must be shift or profile", reason="scope")
	if status not in ("any", "draft", "paid", "partly_paid", "return", "credit_note_issued", "consolidated"):
		fail("ValidationFailed", "unknown status", reason="status")
	limit = max(1, min(common.minor(limit, "limit", minimum=1), 100))
	# a draft is a saved, unsubmitted invoice (a native POS hold or a desk draft); every other state is submitted
	where, vals = ["p.docstatus = %s" % (0 if status == "draft" else 1), "p.is_pos = 1", "p.is_created_using_pos = 1"], []
	oe = None
	if scope == "shift":
		name = common.open_shift_for_caller(opening_entry, pos_profile)
		if not name:
			fail("ShiftNotOpen", "No open shift", opening_entry=opening_entry)
		oe = frappe.get_doc(OE, name)
		if oe.user != frappe.session.user and not is_sup:
			fail("PermissionDenied", "The shift belongs to another cashier")
		common.profile_for_user(oe.pos_profile)
		where += ["p.pos_profile = %s", "p.owner = %s", "p.creation >= %s"]
		vals += [oe.pos_profile, oe.user, oe.period_start_date]
		profile_name = oe.pos_profile
	else:
		profile_name = pos_profile or frappe.db.get_value(OE, {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "pos_profile")
		common.profile_for_user(profile_name)
		where.append("p.pos_profile = %s")
		vals.append(profile_name)
		if not is_sup:
			where.append("p.owner = %s")
			vals.append(frappe.session.user)
	if not include_returns and status != "return":
		where.append("p.is_return = 0")
	if status == "return":
		where.append("p.is_return = 1")
	elif status == "paid":
		where += ["p.is_return = 0", "p.outstanding_amount = 0", "p.status != 'Credit Note Issued'"]
	elif status == "partly_paid":  # pay later: something paid, the rest outstanding
		where += ["p.is_return = 0", "p.outstanding_amount > 0"]
	elif status == "consolidated":  # taken into a POS Closing Entry
		where.append("(p.is_consolidated = 1 or coalesce(p.pos_closing_entry, '') != '')")
	elif status == "credit_note_issued":
		where.append("(p.status = 'Credit Note Issued' or exists (select 1 from `tabSales Invoice` r where r.return_against = p.name "
			"and r.docstatus = 1 and (r.daybox_refund_mode = 'credit_note' or r.outstanding_amount < 0)))")
	if number:
		where.append("p.name like %s")
		vals.append("%" + number.replace("%", "") + "%")
	if term:
		t = "%" + term.replace("%", "").replace("_", "\\_") + "%"
		where.append("(p.name like %s or p.customer like %s or p.customer_name like %s or p.daybox_request_id like %s)")
		vals += [t, t, t, t]
	if customer:
		where.append("p.customer = %s")
		vals.append(customer)
	if mobile:
		digits = common.only_digits(mobile)
		stripped = "c.mobile_no"
		for ch in " -()+.":
			stripped = f"replace({stripped}, '{ch}', '')"
		where.append(f"{stripped} like %s")
		vals.append("%" + digits + "%")
	if date_from:
		where.append("p.posting_date >= %s")
		vals.append(getdate(date_from))
	if date_to:
		where.append("p.posting_date <= %s")
		vals.append(getdate(date_to))
	amount = "abs(coalesce(nullif(p.rounded_total, 0), p.grand_total))"
	if amount_min_minor is not None:
		where.append(f"{amount} >= %s")
		vals.append(common.to_money(common.minor(amount_min_minor, "amount_min_minor")))
	if amount_max_minor is not None:
		where.append(f"{amount} <= %s")
		vals.append(common.to_money(common.minor(amount_max_minor, "amount_max_minor")))
	if cursor:
		try:
			import json

			cd, ct, cn = json.loads(cursor)
		except Exception:  # noqa: BLE001
			fail("ValidationFailed", "Malformed cursor", reason="cursor")
		where.append("(p.posting_date < %s or (p.posting_date = %s and (p.posting_time < %s or (p.posting_time = %s and p.name < %s))))")
		vals += [cd, cd, ct, ct, cn]
	common.end_snapshot()
	rows = frappe.db.sql(
		f"select p.name, p.daybox_request_id, p.posting_date, p.posting_time, p.customer, p.customer_name, c.mobile_no, p.rounded_total, "
		f"p.grand_total, p.status, p.is_return, p.return_against, p.owner, p.daybox_cashier, p.outstanding_amount, p.is_consolidated, p.docstatus "
		f"from `tabSales Invoice` p left join `tabCustomer` c on c.name = p.customer where {' and '.join(where)} "
		f"order by p.posting_date desc, p.posting_time desc, p.name desc limit %s", (*vals, limit + 1), as_dict=True)
	more = len(rows) > limit
	rows = rows[:limit]
	names = [r.name for r in rows]
	returned, issued, points = {}, set(), {}
	if names:
		ph = ",".join(["%s"] * len(names))
		for r in frappe.db.sql(f"select return_against, sum(abs(coalesce(nullif(rounded_total,0), grand_total))) s, "
			f"max(daybox_refund_mode = 'credit_note' or outstanding_amount < 0) cn from `tabSales Invoice` where return_against in ({ph}) and docstatus = 1 and is_return = 1 "
			f"group by return_against", tuple(names)):
			returned[r[0]] = flt(r[1])
			if r[2]:
				issued.add(r[0])
		for r in frappe.db.sql(f"select invoice, sum(loyalty_points) from `tabLoyalty Point Entry` where invoice in ({ph}) and loyalty_points > 0 "
			f"and docstatus < 2 group by invoice", tuple(names)):
			points[r[0]] = cint(r[1])
	cutoff = getdate(add_days(nowdate(), -window_days()))
	sales = []
	for r in rows:
		payable = common.to_minor(abs(flt(r.rounded_total) or flt(r.grand_total)))
		ret_done = common.to_minor(returned.get(r.name, 0))
		sales.append({
			"invoice": r.name, "request_id": r.daybox_request_id,
			"posting_datetime": common.iso(f"{r.posting_date} {r.posting_time}"), "customer": r.customer,
			"payable_minor": payable, "status": r.status, "is_return": bool(r.is_return),
			"returnable": bool(not r.is_return and not r.is_consolidated and (is_sup or getdate(r.posting_date) >= cutoff) and ret_done < payable),
			"customer_name": r.customer_name, "mobile_no": r.mobile_no, "return_against": r.return_against,
			"credit_note_issued": bool(r.name in issued or r.status == "Credit Note Issued"), "loyalty_points_earned": points.get(r.name, 0),
			"grand_total_minor": common.to_minor(abs(flt(r.grand_total))), "cashier": r.daybox_cashier or r.owner,
		})
	nxt = None
	if more and rows:
		import json

		last = rows[-1]
		nxt = json.dumps([str(last.posting_date), str(last.posting_time), last.name])
	return {"meta": common.meta(), "sales": sales, "has_more": more, "next_cursor": nxt}


# ---- return_prepare ---------------------------------------------------------------------------


def _row_figures(orig, row, returned, rule=None, window_ok=True):
	sold = flt(row.qty)
	done = flt(returned.get(row.name, 0))
	blocked = None
	if rule and rule["not_returnable"]:
		blocked = "not_returnable"
	elif rule and rule["late"] and not window_ok:
		blocked = "window"
	net_total = flt(orig.net_total) or 1
	tax_total = sum(flt(t.tax_amount_after_discount_amount) for t in orig.taxes)
	line_net = flt(row.net_amount)
	line_tax = tax_total * line_net / net_total
	out = {
		"row": row.name, "line_ref": row.get("daybox_line_ref") or None, "item_code": row.item_code, "item_name": row.item_name,
		"sold_qty": sold, "returned_qty": done,
		"returnable_qty": 0.0 if blocked else max(0.0, sold - done), "uom": row.uom, "net_rate_minor": common.to_minor(row.net_rate),
		"refundable_per_unit_minor": common.to_minor((line_net + line_tax) / sold) if sold else 0,
		"line_net_minor": common.to_minor(line_net), "line_tax_minor": common.to_minor(line_tax),
	}
	if rule:  # API level 8: why a row cannot be returned, and its last day
		out.update({"row_reason": blocked, "last_day": rule["last_day"], "window_days": rule["window_days"]})
	return out


def _line_ref_sale(rows) -> str | None:
	"""The sale request id that every ``line_ref`` of ``rows`` names (``<request_id>:<n>``), else None."""
	ids = {r["line_ref"].rsplit(":", 1)[0] for r in rows or [] if isinstance(r, dict) and isinstance(r.get("line_ref"), str)
		and ":" in r["line_ref"]}
	return ids.pop() if len(ids) == 1 else None


def resolve_original(return_against, rows):
	"""The invoice a return is against. Rows that carry ``line_ref`` name the sale by its request id, which a restore does not
	change: the re-created sale gets a new invoice name when the series counter went back (docs/BACKUP_RESTORE.md 6), and the
	old name can then belong to another sale. The request id wins; without line refs ``return_against`` is used as sent."""
	sale_rid = _line_ref_sale(rows if isinstance(rows, list) else [])
	if sale_rid:
		name = frappe.db.get_value(SI, {"daybox_request_id": sale_rid, "is_return": 0, "docstatus": 1}, "name")
		if name:
			return name
	return return_against


def _row_of(r, by_name, by_ref):
	"""The original row a return row names. ``line_ref`` first (stable across a re-created sale); the row name only when the
	request has no line_ref or the original has none (a sale from before line refs). A line_ref the original does not have
	is never matched by name: it names another sale."""
	ref = r.get("line_ref")
	if isinstance(ref, str) and ref:
		if ref in by_ref:
			return by_ref[ref]
		if by_ref:
			return None
	return by_name.get(r.get("row")) if isinstance(r.get("row"), str) else None


def _check_return_rows(orig, rows, returned):
	"""rows: [{line_ref?, row, qty}] -> {row_name: qty}, with the qty cap per original row (see ``_row_of``). An
	``item_code`` sent with a row must be that row's item."""
	if not isinstance(rows, list) or not rows:
		fail("ValidationFailed", "rows must be a non-empty list of {row, qty}", reason="rows")
	by_name = {r.name: r for r in orig.items}
	by_ref = {r.get("daybox_line_ref"): r for r in orig.items if r.get("daybox_line_ref")}
	want = {}
	for r in rows:
		it = _row_of(r, by_name, by_ref) if isinstance(r, dict) else None
		if it is None or (r.get("item_code") not in (None, "") and r.get("item_code") != it.item_code):
			fail("ReturnNotAllowed", "A return row must be a row of the original invoice", reason="row_not_on_original",
				row=r.get("row") if isinstance(r, dict) else None, line_ref=r.get("line_ref") if isinstance(r, dict) else None)
		if it.name in want:
			fail("ValidationFailed", "duplicate row", reason="rows", row=it.name)
		q = common.number(r.get("qty"), "qty", minimum=0, exclusive_min=True)
		want[it.name] = q
	for name, q in want.items():
		left = flt(by_name[name].qty) - flt(returned.get(name, 0))
		if q > left + 1e-9:
			fail("ReturnCapExceeded", "Return quantity is above what is left on the original row", reason="qty", row=name,
				requested_qty=q, returnable_qty=left)
	return want


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def return_prepare(invoice: str, term: str | None = None, rows=None, opening_entry: str | None = None, terminal_id: str | None = None,
	customer_mobile: str | None = None, window_override: bool = False):
	"""What can be returned from ``invoice`` and under which refund policy. With ``rows`` (optional,
	[{row, qty}]) it also quotes the exact refund the server will compute.

	The DayBox Return Policy decides whether this till (``opening_entry``/``terminal_id``, default the caller's open shift)
	may take the return of a bill of any store or channel of its company (``origin`` says where and when it was bought,
	``reason_not_returnable`` why not). A bill refused by the scope shows only where and when. ``customer_mobile``: the
	phone the customer gave (required for an online order). ``window_override``: the rows past their window as a supervisor
	would see them (``approvals_needed`` then lists ``window``)."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	common.end_snapshot()
	orig = _get_original(invoice)
	store, oe = omni.returning_store(opening_entry, None, orig)
	terminal_id = terminal_id or (oe.get("daybox_terminal_id") if oe is not None else None)
	profile = frappe.get_cached_doc("POS Profile", store.pos_profile)
	rules = omni.row_rules(orig)
	window_ok = is_sup or bool(window_override)
	reason = not_returnable_reason(orig, window_ok, store, terminal_id, customer_mobile, rules)
	if reason in ("other_company", "not_a_pos_sale", "is_a_return", "phone_required", "phone_mismatch") or reason in omni.SCOPE_REASON.values():
		out = {"meta": common.meta(), "invoice": orig.name, "returnable": False, "reason_not_returnable": reason, "rows": [],
			"original_tenders": [], "refund_policy": refund_policy(profile)}
		if reason != "other_company":
			out["origin"] = omni.origin(orig, store, terminal_id, full=False)
		return out
	returned = returned_qty_by_row(orig.name)
	items = [_row_figures(orig, r, returned, rules[r.name], window_ok) for r in orig.items]
	payable = _payable_minor(orig)
	refunded = returned_refund_minor(orig.name)
	tenders = original_tenders(orig, profile)
	if not reason and all(r["sold_qty"] - r["returned_qty"] <= 1e-9 for r in items):
		reason = "fully_returned"
	org = omni.origin(orig, store, terminal_id)
	approvals = omni.approvals_needed(frappe.session.user, org["tier"])
	if not is_sup and window_override and any(rules[r.name]["late"] for r in orig.items):
		approvals.append("window")
	out = {
		"meta": common.meta(), "invoice": orig.name, "returnable": reason is None, "reason_not_returnable": reason,
		"rows": items, "original_tenders": tenders, "refund_policy": refund_policy(profile),
		"payable_minor": payable, "refunded_minor": refunded, "remaining_refund_minor": max(0, payable - refunded),
		"customer": orig.customer, "loyalty_points_to_reverse": org["loyalty_points_earned"], "blocked_by_invoices": loyalty_blocks_return(orig),
		"origin": org, "approvals_needed": approvals, "refund_modes_allowed": _modes_for(orig, profile),
	}
	pp = points_paid(orig)
	if pp:  # the till says: "Points redeemed on this bill: N (Rs X) are returned to the customer by ERPNext"
		out["points_redeemed"] = {"points": pp["points"], "amount_minor": pp["amount_minor"], "returned": pp["returned"]}
	if rows and reason is None:
		want = _check_return_rows(orig, common.parse(rows), returned)
		_check_rows_allowed(want, rules, window_ok)
		ret = build_return(orig, want, store=store)
		refund_minor, _ = settle_last_return(orig, ret, want, returned)
		out["quote"] = {"refund_minor": refund_minor, "totals": totals_dict(ret), **_split(orig, refund_minor)}
	return out


def _modes_for(orig, profile) -> list:
	"""The refund modes this till may offer for the bill (API level 8): an online order is refunded as a credit note (and a
	till tender with a supervisor when the policy allows it); a till bill as before."""
	if omni.channel_of(orig) == "online":
		return ["credit_note", "other_tender"] if omni.policy().online_tender else ["credit_note"]
	return ["original_tender", "other_tender", "credit_note"]


def _check_rows_allowed(want, rules, window_ok) -> list:
	"""Refuse a row of an item that is not returnable; return the rows past their window (``window_ok``: a supervisor
	approved, so none are refused)."""
	late = []
	for name in want:
		if rules[name]["not_returnable"]:
			fail("ReturnNotAllowed", "This item cannot be returned", reason="not_returnable", row=name)
		if rules[name]["late"]:
			late.append(name)
	return late


# ---- submit_return ----------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def submit_return(request_id: str, payload_hash: str, terminal_id: str, opening_entry: str, return_against: str, rows=None,
	refunds=None, expected_refund_minor: int | None = None, reason_code: str | None = None, remarks: str | None = None,
	supervisor_token: str | None = None, refund_mode: str = "original_tender", customer_mobile: str | None = None):
	"""A return against ``return_against`` taken in the shift ``opening_entry``: from any store or channel of the company the
	DayBox Return Policy accepts (API level 8; ``customer_mobile`` is the phone the customer gave, required for an online
	order). The credit note is this store's document and the stock comes back into this store's warehouse."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	server_hash = common.request_hash()  # the wire hash (doc 22 section 1.1), taken before the amounts are normalised
	rows, refunds = common.parse(rows), common.parse(refunds) or []
	if not isinstance(refunds, list):
		fail("ValidationFailed", "refunds must be a list", reason="malformed")
	refunds = [dict(r) if isinstance(r, dict) else r for r in refunds]  # normalised below; never in the caller's own rows
	if refund_mode not in ("original_tender", "other_tender", "credit_note"):
		fail("ValidationFailed", "unknown refund_mode", reason="refund_mode")
	if expected_refund_minor is None:
		fail("ValidationFailed", "expected_refund_minor is required", reason="expected_refund_minor")
	expected = common.minor(expected_refund_minor, "expected_refund_minor", minimum=0)
	if not isinstance(rows, list):
		fail("ValidationFailed", "rows must be a list", reason="rows")
	for r in refunds:
		if not isinstance(r, dict):
			fail("ValidationFailed", "refund must be an object", reason="malformed")
		r["amount_minor"] = common.minor(r.get("amount_minor"), "amount_minor", minimum=1)
		if not r.get("mode_of_payment") and r.get("mode"):  # DBX-24: ``mode`` is the row's key, ``mode_of_payment`` its earlier spelling
			r["mode_of_payment"] = r["mode"]
	if common.strip_hash_prefix(payload_hash) != server_hash:
		fail("ValidationFailed", "payload_hash does not match the request", reason="payload_hash_mismatch",
			server_payload_hash=f"sha256:{server_hash}")
	with common.request_lock(request_id) as _:
		common.begin_read_committed()
		existing = frappe.db.get_value(SI, {"daybox_request_id": request_id}, "name")
		if existing:
			return _return_replay(existing, server_hash, request_id, refund_mode)
		oe = _lock_opening(opening_entry, exclusive=False)
		if oe.status != "Open" or oe.docstatus != 1:
			fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
		if oe.daybox_state == "Closing":
			fail("ShiftClosing", "The shift is being closed", opening_entry=opening_entry)
		if (oe.daybox_terminal_id or terminal_id) != terminal_id:
			fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
		# A supervisor on another cashier's shift is a second person: the return is stamped to the shift's cashier
		# and the supervisor is the approver (review N2, H4). On their own shift a supervisor approves nothing.
		approver = common.approval(oe.user, is_sup)
		if oe.user != frappe.session.user and not approver:
			fail("PermissionDenied", "The shift belongs to another cashier")
		appr = identity.Approval(supervisor_token, "return_approval", request_id, terminal_id, opening_entry, oe.user, is_sup=is_sup,
			role_user=approver, amount_minor=expected if isinstance(expected, int) else None)
		actor = oe.user
		if getdate(oe.period_start_date) != getdate():
			fail("ShiftStale", "The shift was opened on an earlier day; close it and open a new one", opening_entry=opening_entry)
		profile = common.profile_for_user(oe.pos_profile)
		if not isinstance(return_against, str) or not return_against:
			fail("ItemNotFound", "Invoice not found", invoice=return_against)
		return_against = resolve_original(return_against, rows)
		# Serialise returns of one original (review N3). Under READ COMMITTED the quantities are read after this lock,
		# so two returns of the same row cannot both pass the cap, stock item or not (a non-stock item has no Bin row to
		# lock). Lock order: shift (S) -> original invoice (X) -> payment attempts -> Bin rows -> series.
		frappe.db.sql("select name from `tabSales Invoice` where name=%s for update", (return_against,))
		attempts = _lock_refund_attempts(refunds)
		orig = _get_original(return_against)
		store = omni.store_of(oe.pos_profile)
		rules = omni.row_rules(orig)
		reason = not_returnable_reason(orig, bool(approver), store, terminal_id, customer_mobile, rules)
		if reason == "window" and (supervisor_token or not (identity.role_approval_compat() and not is_sup)):
			approver = appr.need("This invoice is outside the return window", approval_for="window", invoice=orig.name)
			reason = not_returnable_reason(orig, True, store, terminal_id, customer_mobile, rules)
		if reason:
			extra = {} if reason == "other_company" else {"origin": omni.origin(orig, store, terminal_id, full=False)}
			fail("ReturnNotAllowed", f"This invoice cannot be returned ({reason})", reason=reason, invoice=orig.name, **extra)
		# Authorised, locked and returnable: from here on the request is remembered (review D11). A refusal below rolls back
		# and then records the attempt on its own; a success records it inside the return's own transaction (no commit of
		# its own: that would release the shift and invoice locks and commit a caller's pending work).
		try:
			return _submit_return_body(request_id, server_hash, terminal_id, return_against, rows, refunds, expected, reason_code, remarks,
				refund_mode, is_sup, oe, approver, actor, profile, orig, attempts, appr, store, rules)
		except Exception:  # noqa: BLE001  a refusal of any kind after the authorisation is remembered (review R4-8)
			_record_attempt_after_refusal(request_id, return_against, rows)
			raise


def _submit_return_body(request_id, server_hash, terminal_id, return_against, rows, refunds, expected, reason_code, remarks,
	refund_mode, is_sup, oe, approver, actor, profile, orig, attempts, appr, store, rules):
	_check_reason(reason_code, remarks)
	returned = returned_qty_by_row(orig.name)
	want = _check_return_rows(orig, rows, returned)
	late = _check_rows_allowed(want, rules, True)
	if late and not approver:  # a row past its own (item or item group) window: a supervisor approves it
		approver = appr.need("An item is outside its return window", approval_for="window", invoice=orig.name, rows=late)
	tier = omni.tier_of(orig, store, terminal_id)
	for need in omni.approvals_needed(actor, tier):
		if not approver:
			approver = appr.need("The return policy needs a supervisor for this return", approval_for=need, tier=tier)
	online = omni.channel_of(orig) == "online"
	if online and refund_mode != "credit_note" and (not omni.policy().online_tender or refund_mode == "original_tender"):
		fail("RefundTenderInvalid", "An online order is refunded as a credit note", reason="online_credit_note_only",
			refund_modes=_modes_for(orig, profile))
	# an online order not paid yet (cash on delivery, pay later): the credit note settles its own balance, never money out
	settles_original = online and common.to_minor(orig.outstanding_amount) > 0
	if settles_original and refund_mode != "credit_note":
		fail("RefundTenderInvalid", "An unpaid online order is settled by a credit note against its balance", reason="online_unpaid",
			outstanding_minor=common.to_minor(orig.outstanding_amount))
	via_dn = omni.stock_rows_via_dn(orig, want) if not cint(orig.update_stock) else {}
	_lock_bins_for(want, orig, profile)
	ret = build_return(orig, want, refund_mode, store=store)
	refund_minor, slack = settle_last_return(orig, ret, want, returned)
	split = _split(orig, refund_minor)
	payable = _payable_minor(orig)
	done = returned_refund_minor(orig.name)
	if done + refund_minor > payable + slack:
		fail("ReturnCapExceeded", "Refunds would exceed what the original charged", reason="value",
			payable_minor=payable, refunded_minor=done, this_refund_minor=refund_minor)
	if refund_minor != expected:
		fail("TotalsMismatch", "Server refund differs from the client's", expected_minor=expected, refund_minor=refund_minor,
			totals=totals_dict(ret))
	threshold = limits.threshold("return_supervisor_over_minor", profile)  # P0-7: unset is a small amount, not "never"
	if threshold is not None and refund_minor > threshold and not approver:
		approver = appr.need("This refund needs a supervisor", threshold_minor=threshold, refund_minor=refund_minor, approval_for="threshold")
	cn_minor = _apply_refunds(ret, orig, refunds, refund_mode, refund_minor, profile, appr, is_sup, attempts, split["points_minor"])
	approver = appr.approver or approver
	ret.update({
		"daybox_request_id": request_id, "daybox_payload_hash": server_hash, "daybox_terminal_id": terminal_id,
		"daybox_cashier": oe.user,
		"daybox_return_reason": reason_code, "daybox_refund_mode": refund_mode, "remarks": remarks,
		"pos_profile": oe.pos_profile, "is_created_using_pos": 1, "posting_date": nowdate(), "set_posting_time": 0,
		"update_stock": 1 if cint(orig.update_stock) else 0,  # an invoice delivered by a Delivery Note returns its stock by a DN return
	})
	if omni._has_col(SI, "daybox_return_scope"):
		ret.daybox_return_scope = tier
	if settles_original:  # ERPNext's own flag: the credit goes against the original's outstanding, not onto the return
		ret.update_outstanding_for_self = 0
	if approver:
		ret.daybox_approved_by = approver
	common.clear_native_loyalty(ret)  # under the native provider ERPNext's own return hook gives the redeemed points back
	common.stamp(ret, actor)
	_record_attempt(request_id, return_against, [{"row": k, "qty": v} for k, v in want.items()])  # resolved row names
	rows_sig = common.row_signature(ret)
	pts_minor = split["points_minor"]
	reconcile = bool(pts_minor) and loyalty_return_reconcile()
	if reconcile:
		_write_off_points_share(ret, orig, pts_minor, profile)
	common.install_guard(ret, lambda d, stage: _check_return_total(d, refund_minor, refund_mode, stage, rows_sig, cn_minor))
	try:
		common.insert_submitted(ret, actor)
		if common.legacy("reload"):
			ret.reload()
	except UniqueValidationError as e:
		if not _is_request_id_collision(e):
			raise
		_clear_unique_message()
		frappe.db.rollback()
		existing = frappe.db.get_value(SI, {"daybox_request_id": request_id}, "name")
		if not existing:
			raise
		return _return_replay(existing, server_hash, request_id, refund_mode)
	except DayBoxError:
		raise
	except frappe.ValidationError as e:
		_map_return_native(e)
	_check_return_total(ret, refund_minor, refund_mode, "post_submit", rows_sig, cn_minor)
	dn_returns = omni.make_dn_returns(orig, want, via_dn, store, actor) if via_dn else []
	reconciled_by = _reconcile_points_share(ret, orig, pts_minor) if reconcile else None
	if reconciled_by:
		ret.reload()
	if attempts:
		from daybox_adapter.api import payment

		payment.mark_refunded(attempts, refunds, ret.name)
	identity.audit("return.created", user=actor, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=oe.name,
		request_id=request_id, approver=approver, amount_minor=refund_minor,
		details={"invoice": ret.name, "original": return_against, "reason_code": reason_code, "refund_mode": refund_mode,
			"credit_note_minor": cn_minor - (pts_minor if reconciled_by else 0), "same_cashier": orig.owner == actor,
				"tier": tier, "sold_at": orig.get("pos_profile") or None, "sold_on_till": orig.get("daybox_terminal_id") or None,
				"channel": "online" if online else "pos", "returned_at": oe.pos_profile, "warehouse": profile.warehouse,
				"stock_returns": dn_returns, "late_rows_approved": late,
			"points_minor": pts_minor, "points_restored": split["points"], "points_share_reconciled_by": reconciled_by})
	result = _return_result(ret, False)
	if dn_returns:
		result["stock_returns"] = dn_returns
	card_refunds = [(r["_card_refund_of"], r["amount_minor"]) for r in refunds if r.get("_card_refund_of")]
	if reconciled_by and result.get("loyalty") is not None:
		result["loyalty"]["points_share_reconciled_by"] = reconciled_by  # the share is settled, not left as credit
	frappe.db.commit()
	if card_refunds:
		from daybox_adapter.api import cardterm

		result["card_refunds"] = cardterm.start_refunds(ret.name, oe.name, card_refunds)
	return result


def _map_return_native(e):
	msg = common.plain(e)
	if "Loyalty Points earned has been redeemed" in msg:
		fail("ReturnNotAllowed", msg, reason="loyalty_points_redeemed", native_exc=type(e).__name__)
	map_native(e)


def _lock_refund_attempts(refunds) -> dict:
	"""Lock (sorted) the payment attempts the refund rows name and return {attempt_id: row}. Locked before the Bin
	rows: a sale takes the attempt before the Bin rows too (review N5)."""
	out = {}
	for aid in sorted({r.get("attempt_id") for r in refunds if r.get("attempt_id")}):
		if not isinstance(aid, str) or not frappe.db.sql("select name from `tabDayBox Payment Attempt` where name=%s for update", (aid,)):
			fail("RefundTenderInvalid", "Payment attempt not found", reason="attempt", attempt_id=aid)
		out[aid] = frappe.get_doc("DayBox Payment Attempt", aid)
	return out


def settle_last_return(orig, ret, want, returned):
	"""(refund_minor, slack) of the return document ``ret`` for the rows ``want``. When the rows complete the original
	and the document is a little away from what is left to refund, the remainder is put into the document itself, so
	the refund tenders, the credit note and the return total all agree (review N8). One unit of rounding is a minor
	unit, or a whole currency unit when the site rounds the grand total (each partial return rounds its own total, so
	the parts of a sale can add up to a little less than it). ``slack`` is what the cap may exceed when the document
	could not take the remainder."""
	refund_minor = abs(_payable_minor(ret))
	payable, done = _payable_minor(orig), returned_refund_minor(orig.name)
	completes = all(abs(flt(want.get(r.name, 0)) + flt(returned.get(r.name, 0)) - flt(r.qty)) < 1e-9 for r in orig.items)
	unit = 10 ** common.precision() if flt(ret.rounded_total) else 1
	tol = unit * (frappe.db.count(SI, {"return_against": orig.name, "docstatus": 1, "is_return": 1}) + 1)
	if completes and (payable - done) > 0 and 0 < abs((payable - done) - refund_minor) <= tol:
		if _settle_remainder(ret, payable - done):
			return payable - done, 0
		return refund_minor, unit
	return refund_minor, 0


def _settle_remainder(ret, remainder_minor) -> bool:
	"""Make the return document's total the remainder of the original (one unit away from what the native mapper
	computed) by moving the bill discount, then recompute. True when the document now equals the remainder;
	otherwise the discount is put back and False is returned."""
	delta = common.to_money(remainder_minor) - abs(flt(ret.rounded_total) or flt(ret.grand_total))
	old = (flt(ret.discount_amount), flt(ret.additional_discount_percentage))
	ret.additional_discount_percentage = 0
	ret.discount_amount = flt(ret.discount_amount) + delta
	ret.calculate_taxes_and_totals()
	if abs(_payable_minor(ret)) == remainder_minor:
		return True
	ret.discount_amount, ret.additional_discount_percentage = old
	ret.calculate_taxes_and_totals()
	return False


def _lock_bins_for(want, orig, profile):
	for code in sorted({i.item_code for i in orig.items if i.name in want}):
		frappe.db.sql("select name from `tabBin` where item_code=%s and warehouse=%s for update", (code, profile.warehouse))


def _check_reason(reason_code, remarks):
	reasons = {r["code"]: r for r in _reasons()}
	if reason_code not in reasons:
		fail("ValidationFailed", "reason_code must be one of the configured return reasons", reason="reason_code",
			allowed=sorted(reasons))
	if reasons[reason_code].get("requires_note") and not (remarks and str(remarks).strip()):
		fail("ValidationFailed", "This reason needs a note in remarks", reason="remarks")


CREDIT_NOTE_MODE = "credit_note"  # the ``mode`` of a refund row that is not paid out but left on the customer's account (DBX-24)


def _apply_refunds(ret, orig, refunds, refund_mode, refund_minor, profile, appr, is_sup, attempts=None, points_minor=0):
	"""Payment rows (negative) of the return, enforcing the refund tender rules (doc 22 4.6). Returns the part of the
	refund that stays as a credit note (0 for a plain refund, ``refund_minor`` for ``refund_mode=credit_note``).

	``refunds`` is a list of rows ``{mode, amount_minor, reference_no?, attempt_id?}`` (``mode_of_payment`` is accepted as
	the older spelling of ``mode``) whose sum is the refund. ``mode`` is a Mode of Payment of the profile, or
	``credit_note`` for the part left as a credit note (one row, a named customer). Mixed returns (cash plus credit
	note) are validated row by row against the original tenders and the profile. A branch that needs a supervisor asks
	``appr`` (a supervisor token, or the compat role approver).

	A bill paid partly with points: ERPNext gives the redeemed points back itself (native return hook). ``points_minor`` (the
	server's share, ``points_share``) is not paid out: the money rows cover only the rest and the share stays on the return as
	the customer's credit, which this function counts in what it returns. The client never names a ``Loyalty Points`` row."""
	if any(r.get("mode_of_payment") == LOYALTY_MODE for r in refunds):
		fail("RefundTenderInvalid", "Redeemed points are returned by ERPNext; refund only the money share", reason="points_row",
			points_minor=points_minor)
	if refund_mode == "credit_note":
		if refunds:
			fail("RefundTenderInvalid", "A credit note return has no refund tenders", reason="credit_note_refunds")
		if walk_in(orig, profile):
			fail("ReturnNotAllowed", "A credit note needs a named customer, not the walk-in customer", reason="credit_note_customer")
		ret.set("payments", [])
		ret.paid_amount = 0
		ret.calculate_taxes_and_totals()
		return refund_minor
	if sum(r["amount_minor"] for r in refunds) != refund_minor - points_minor:
		fail("RefundTenderInvalid", "Refund tenders must add up to the refund less the redeemed points share", reason="sum",
			refund_minor=refund_minor, points_minor=points_minor, tenders_minor=sum(r["amount_minor"] for r in refunds))
	cn_rows = [r for r in refunds if r.get("mode_of_payment") == CREDIT_NOTE_MODE]
	pay_rows = [r for r in refunds if r.get("mode_of_payment") != CREDIT_NOTE_MODE]
	if len(cn_rows) > 1:
		fail("RefundTenderInvalid", "At most one credit note row", reason="credit_note_rows")
	if cn_rows and walk_in(orig, profile):
		fail("ReturnNotAllowed", "A credit note needs a named customer, not the walk-in customer", reason="credit_note_customer")
	for r in cn_rows:
		if r.get("attempt_id") or r.get("reference_no"):
			fail("RefundTenderInvalid", "A credit note row carries no reference or attempt", reason="credit_note_row")
	if refund_mode == "other_tender":
		appr.need("Refunding to another tender needs a supervisor", approval_for="other_tender")
	originals = {t["mode_of_payment"]: t for t in original_tenders(orig, profile)}
	profile_modes = {p.mode_of_payment: p for p in profile.get("payments")}
	seen = set()
	for r in pay_rows:
		mode = r.get("mode_of_payment")
		if mode in seen or mode not in profile_modes:
			fail("RefundTenderInvalid", f"Invalid refund mode {mode}", mode=mode)
		seen.add(mode)
		mop = frappe.get_cached_doc("Mode of Payment", mode)
		if refund_mode == "original_tender":
			t = originals.get(mode)
			if not t:
				fail("RefundTenderInvalid", "The sale was not paid with this mode; refund to another tender needs a supervisor",
					reason="not_original", mode=mode)
			if r["amount_minor"] > t["remaining_minor"]:
				fail("RefundTenderInvalid", "Refund above what this mode paid, net of change and earlier refunds", reason="exceeds_paid",
					mode=mode, remaining_minor=t["remaining_minor"])
		if not cint(profile_modes[mode].allow_in_returns):
			appr.need("This mode is not allowed in returns", approval_for="allow_in_returns", mode=mode)
		att = None
		if r.get("attempt_id"):
			att = (attempts or {}).get(r["attempt_id"])
			if not att or att.state != "applied" or att.invoice != orig.name or att.mode_of_payment != mode:
				fail("RefundTenderInvalid", "The payment attempt is not an applied attempt of this sale in this mode",
					reason="attempt", attempt_id=r["attempt_id"])
		if mop.type != "Cash" and not (r.get("reference_no") or r.get("attempt_id")):
			# a connected card sale is refunded through its provider after the return is saved (cardterm.start_refunds)
			from daybox_adapter.api import cardterm

			linked = cardterm.refundable_attempt(orig.name, mode, r["amount_minor"], profile.name)
			if linked:
				att = frappe.get_doc("DayBox Payment Attempt", linked)
				r["_card_refund_of"] = linked
		if mop.type != "Cash" and not (r.get("reference_no") or r.get("attempt_id") or r.get("_card_refund_of")):
			fail("RefundTenderInvalid", "A non-cash refund needs reference_no or attempt_id", reason="reference_required", mode=mode)
		from daybox_adapter.api import cardbatch
		account = frappe.db.get_value("Mode of Payment Account", {"parent": mode, "company": ret.company}, "default_account")
		if not account:
			fail("ModeNotMapped", f"Mode of Payment {mode} has no account", mode=mode)
		row = {"mode_of_payment": mode, "account": account, "type": mop.type, "amount": -common.to_money(r["amount_minor"]), "reference_no": None}
		cardbatch.refund_row_fields(row, mop.type, r, att)  # M1: checked reference, entry mode of the refund
		ret.append("payments", row)
	if not pay_rows:
		ret.set("payments", [])
		ret.paid_amount = 0
	ret.calculate_taxes_and_totals()
	return sum(r["amount_minor"] for r in cn_rows) + points_minor


def _return_result(ret, replayed):
	base = sale_result(ret, replayed)
	out = {
		"meta": base["meta"], "invoice": ret.name, "return_against": ret.return_against, "request_id": ret.daybox_request_id,
		"replayed": replayed, "totals": base["totals"], "refunded_minor": abs(common.to_minor(ret.paid_amount)),
		"receipt": base["receipt"], "refund_mode": ret.get("daybox_refund_mode") or "original_tender",
		"reason_code": ret.get("daybox_return_reason"),
	}
	if out["refund_mode"] == "credit_note" and ret.get("return_against") and not cint(ret.get("update_outstanding_for_self", 1)):
		# an unpaid online order's return: the credit reduced what the order still owes; no balance is left to spend
		out["credit_note"] = {"invoice": ret.name, "balance_minor": 0, "applied_to": ret.return_against,
			"applied_minor": abs(common.to_minor(ret.grand_total if not flt(ret.rounded_total) else ret.rounded_total))}
		out["refunded_minor"] = 0
	elif out["refund_mode"] == "credit_note":
		out["credit_note"] = {"invoice": ret.name, "balance_minor": -common.to_minor(ret.outstanding_amount)}
		out["refunded_minor"] = 0
	elif common.to_minor(ret.outstanding_amount) < 0:  # a mixed refund: cash (or another mode) paid out, the rest left as a credit note
		out["credit_note"] = {"invoice": ret.name, "balance_minor": -common.to_minor(ret.outstanding_amount)}
	prog = ret.get("loyalty_program") if common.loyalty_provider() == "erpnext_native" else None
	booked = points_of_return(ret) if prog else {}
	if prog:
		bal = frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where customer=%s and loyalty_program=%s "
			"and docstatus<2 and (expiry_date is null or expiry_date >= %s)", (ret.customer, prog, nowdate()))
		out["loyalty"] = {"program": prog, "balance_points": cint(bal[0][0]), **booked}
	return out


def _check_return_total(ret, refund_minor, refund_mode, stage, rows_sig, cn_minor=0):
	"""The return must still be worth what the client was quoted, with the rows it was built from. Another app's hook that
	re-prices a return (Disco does) or adds a row would leave a document that does not match ``refunded_minor``: refuse it
	before the submit hooks run and roll back (review D2, R4-1)."""
	total = abs(_payable_minor(ret))
	paid_want = refund_minor - (cn_minor if refund_mode != "credit_note" else 0)
	paid = abs(common.to_minor(ret.get("paid_amount"))) if refund_mode != "credit_note" and stage == "post_submit" else paid_want
	rows_changed = common.row_signature(ret) != rows_sig
	if total == refund_minor and paid == paid_want and not rows_changed:
		return
	frappe.db.rollback()
	reason = "return_changed_on_submit" if (total != refund_minor or paid != paid_want) else "hook_changed_rows"
	fail("TotalsMismatch", "A hook of another app changed the total or the rows of the return; the return was rolled back",
		reason=reason, expected_refund_minor=refund_minor, total_minor=total, paid_minor=paid, stage=stage,
		**common.hook_names(ret))


def _attempt_table() -> bool:
	"""False on a site that has not run migrate since ``DayBox Return Attempt`` was added (review D10)."""
	return bool(common.cached(("return_attempt_table",), lambda: frappe.db.table_exists("DayBox Return Attempt")))


def _record_attempt_after_refusal(request_id, return_against, rows):
	"""A refusal after authorisation (a cap, a row, a total): the request rolled back, the attempt survives on its own."""
	frappe.db.rollback()
	_record_attempt(request_id, return_against, rows, strict=False)
	if _attempt_table():
		frappe.db.commit()


def _record_attempt(request_id, return_against, rows, strict=True):
	"""Remember what a keyed return asked for, so ``find_sale`` can answer ``committed_elsewhere`` (ADAPTER_REQUESTS 1). First
	attempt wins. No commit here: the caller's transaction owns it. The write runs in a savepoint: a failure takes back only
	its own rows and leaves the caller's transaction alive. A lock wait timeout or a deadlock has already rolled the whole
	transaction back (MariaDB), so with ``strict`` it is re-raised (retryable) instead of letting the return go on on a dead
	transaction; the refusal path calls it with ``strict=False`` right after its own rollback (review R4-9)."""
	if not _attempt_table() or not isinstance(return_against, str) or not return_against or not isinstance(rows, list):
		return
	import json

	slim = [{"row": r.get("row"), "qty": r.get("qty"), **({"line_ref": r["line_ref"]} if r.get("line_ref") else {})}
		for r in rows if isinstance(r, dict)]
	if frappe.db.exists("DayBox Return Attempt", request_id):
		return
	save_point = "daybox_return_attempt"
	frappe.db.savepoint(save_point)
	try:
		d = frappe.get_doc({"doctype": "DayBox Return Attempt", "request_id": request_id, "return_against": return_against[:140],
			"rows": json.dumps(slim), "attempted_by": frappe.session.user})
		d.flags.ignore_permissions = True
		d.flags.ignore_links = True
		d.insert(ignore_permissions=True)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		if strict:
			raise
	except Exception:  # noqa: BLE001  best effort: the signal is an aid, never a reason to refuse a return
		try:
			frappe.db.rollback(save_point=save_point)
		except Exception:  # noqa: BLE001
			pass


def committed_elsewhere(request_id):
	"""``find_sale`` for a return key with no return of its own: the rows it named are already fully returned
	by another request. Returns that other return's result (its own request_id) or None."""
	import json

	if not _attempt_table():
		return None
	att = frappe.db.get_value("DayBox Return Attempt", request_id, ["return_against", "rows", "attempted_by"], as_dict=True)
	if not att or (att.attempted_by != frappe.session.user and not common.is_supervisor()):
		return None
	try:
		asked = json.loads(att.rows or "[]")
		refs = dict(frappe.db.sql("select daybox_line_ref, name from `tabSales Invoice Item` where parent=%s and daybox_line_ref in %s",
			(att.return_against, tuple(r["line_ref"] for r in asked if r.get("line_ref")) or ("",)))) if any(r.get("line_ref") for r in asked) else {}
		want = {refs.get(r.get("line_ref")) or r["row"]: flt(r["qty"]) for r in asked if r.get("row") or refs.get(r.get("line_ref"))}
	except (ValueError, KeyError, TypeError):
		return None
	if not want:
		return None
	done = returned_qty_by_row(att.return_against)
	sold = {r[0]: flt(r[1]) for r in frappe.db.sql("select name, qty from `tabSales Invoice Item` where parent=%s", (att.return_against,))}
	# fully returned: every named row has nothing left to return (a partial return by another request is not enough)
	if any(row not in sold or done.get(row, 0) + 1e-9 < sold[row] for row in want):
		return None
	names = frappe.db.sql("select distinct p.name from `tabSales Invoice` p join `tabSales Invoice Item` i on i.parent=p.name "
		"where p.return_against=%s and p.docstatus=1 and p.is_return=1 and p.daybox_request_id is not null and p.daybox_request_id<>%s "
		"and i.sales_invoice_item in %s order by p.creation desc", (att.return_against, request_id, tuple(want)))
	for (n,) in names:
		doc = frappe.get_doc(SI, n)
		if may_read_invoice(doc):
			return _return_result(doc, True)
	return None


def _return_replay(name, payload_hash, request_id, refund_mode=None):
	doc = frappe.get_doc(SI, name)
	if refund_mode and (doc.get("daybox_refund_mode") or "original_tender") != refund_mode:
		fail("IdempotencyKeyReused", "request_id was used with another refund_mode", request_id=request_id, invoice=name)
	if doc.owner != frappe.session.user and not common.is_supervisor():
		fail("IdempotencyKeyReused", "request_id belongs to another cashier", request_id=request_id)
	if doc.get("daybox_payload_hash") != payload_hash:
		fail("IdempotencyKeyReused", "request_id was used for a different payload", request_id=request_id, invoice=name)
	return _return_result(doc, True)


# ---- exchange: a return and a new sale in one all-or-nothing call (W6) -----------------------------------------------


def _unwrapped(fn):
	while hasattr(fn, "__wrapped__"):
		fn = fn.__wrapped__
	return fn


def exchange_ids(request_id: str) -> tuple[str, str]:
	"""The request ids of the two documents of an exchange: uuid5(request_id, "return") and uuid5(request_id, "sale")."""
	import uuid

	ns = uuid.UUID(request_id)
	return str(uuid.uuid5(ns, "return")), str(uuid.uuid5(ns, "sale"))


_TXN_CONTROL = re.compile(r"^\s*(commit|rollback(?!\s+(work\s+)?to\s)|start\s+transaction|begin\b|set\s+transaction)", re.I)


class ExchangeTransactionBroken(RuntimeError):
	"""A part of an exchange tried to end the transaction (a real COMMIT, a full ROLLBACK or a new transaction)."""


@contextlib.contextmanager
def _exchange_txn():
	"""Run the two parts of an exchange in one transaction. A savepoint opens it. The parts' own ``db.commit()`` calls are
	counted and swallowed (only the exchange commits), a bare ``db.rollback()`` is swallowed too (a savepoint rollback still
	works), and any raw SQL that would end or restart the transaction raises ``ExchangeTransactionBroken``, so a commit that
	slipped in can never leave half an exchange behind. On any failure everything back to the savepoint is undone and then
	the transaction is rolled back for real (no return invoice, no spent supervisor token, no audit row remains)."""
	db = frappe.local.db
	cls = type(db)
	real_sql = db.sql

	def guarded_sql(query, *a, **k):
		if isinstance(query, str) and _TXN_CONTROL.match(query):
			raise ExchangeTransactionBroken(f"transaction control inside an exchange: {query.strip()[:40]}")
		return real_sql(query, *a, **k)

	db.sql = guarded_sql
	db.commit = lambda *a, **k: None  # the two parts run inside this transaction: only the exchange commits
	db.rollback = lambda *a, **k: cls.rollback(db, *a, **k) if (a or k) else None
	prev_rr = frappe.flags.get("daybox_isolation_rr")
	frappe.flags.daybox_isolation_rr = True  # begin_read_committed must not drop the part already done
	ok = False
	try:
		db.savepoint("daybox_exchange")
		yield
		ok = True
	finally:
		for a in ("sql", "commit", "rollback"):
			db.__dict__.pop(a, None)
		frappe.flags.daybox_isolation_rr = prev_rr
		if not ok:
			try:
				cls.rollback(db, save_point="daybox_exchange")
			finally:
				frappe.db.rollback()


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def exchange_submit(request_id: str, payload_hash: str, terminal_id: str, opening_entry: str, return_part=None, sale_part=None):
	"""One call, one transaction: a return against an original invoice and a new sale, linked by the request id
	(``uuid5(request_id, "return")`` and ``uuid5(request_id, "sale")`` are the two invoices' own ``daybox_request_id``). Both
	commit or neither does; a replay returns both. ``return_part`` takes the arguments of ``submit_return`` (``return_against``,
	``rows``, ``refunds``, ``expected_refund_minor``, ``refund_mode``, ``reason_code``, ``remarks``, ``supervisor_token``),
	``sale_part`` those of ``submit_sale`` (``cart``, ``tenders``, ``expected_total_minor``, ``allow_total_drift_minor``,
	``customer``, ``note``, ``effects``, ``ext_refs``, ``hold_ids``, ``pay_later``, ``write_off_minor``, ``supervisor_token``).
	The difference is settled by the two parts' tenders: gross (refund tenders out, sale tenders in) or net, when the return is a
	``credit_note`` and a sale tender is ``{"credit_note": "@return", "amount_minor": n}`` (the new invoice then takes the
	credit note of the return; any leftover stays as the customer's credit). The payload hash covers the whole body."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	rp, sp = common.parse(return_part), common.parse(sale_part)
	if not isinstance(rp, dict) or not isinstance(sp, dict):
		fail("ValidationFailed", "return_part and sale_part are required objects", reason="malformed")
	server_hash = common.request_hash()
	if common.strip_hash_prefix(payload_hash) != server_hash:
		fail("ValidationFailed", "payload_hash does not match the request", reason="payload_hash_mismatch",
			server_payload_hash=f"sha256:{server_hash}")
	rid_r, rid_s = exchange_ids(request_id)
	from daybox_adapter.api import sale as sale_mod

	with common.request_lock(request_id):
		common.begin_read_committed()
		er = frappe.db.get_value(SI, {"daybox_request_id": rid_r}, "name")
		es = frappe.db.get_value(SI, {"daybox_request_id": rid_s}, "name")
		if er and es:
			ret, new = frappe.get_doc(SI, er), frappe.get_doc(SI, es)
			if ret.get("daybox_payload_hash") != server_hash or new.get("daybox_payload_hash") != server_hash:
				fail("IdempotencyKeyReused", "request_id was used for a different payload", request_id=request_id)
			if not may_read_invoice(ret) or not may_read_invoice(new):
				fail("IdempotencyKeyReused", "request_id belongs to another cashier", request_id=request_id)
			return _exchange_result(request_id, _return_result(ret, True), sale_result(new, True), True)
		if er or es:  # the two commit together, so this is a request id used outside an exchange
			fail("IdempotencyKeyReused", "request_id collides with a single document", request_id=request_id)
		orig_name = resolve_original(rp.get("return_against"), common.parse(rp.get("rows")))
		cart = common.parse(sp.get("cart"))
		new_customer = sp.get("customer") or (cart.get("customer") if isinstance(cart, dict) else None)
		if not new_customer and isinstance(orig_name, str) and frappe.db.exists(SI, orig_name):
			c = frappe.db.get_value(SI, orig_name, ["customer", "pos_profile"], as_dict=True)
			prof = frappe.db.get_value("POS Profile", c.pos_profile, "customer") if c.pos_profile else None
			new_customer = c.customer if c.customer != prof else None
		ok = False
		with _exchange_txn():
			ret_res = _unwrapped(submit_return)(
				request_id=rid_r, payload_hash=server_hash, terminal_id=terminal_id, opening_entry=opening_entry,
				return_against=orig_name, rows=rp.get("rows"), refunds=rp.get("refunds"),
				expected_refund_minor=rp.get("expected_refund_minor"), reason_code=rp.get("reason_code"), remarks=rp.get("remarks"),
				supervisor_token=rp.get("supervisor_token"), refund_mode=rp.get("refund_mode") or "original_tender",
				customer_mobile=rp.get("customer_mobile"))
			tenders = common.parse(sp.get("tenders")) or []
			tenders = [dict(t, credit_note=ret_res["invoice"]) if isinstance(t, dict) and t.get("credit_note") == "@return" else t
				for t in tenders] if isinstance(tenders, list) else tenders
			pts_share = (ret_res.get("loyalty") or {}).get("points_minor") or 0
			from_return = sum(common.minor(t.get("amount_minor"), "amount_minor", minimum=0) for t in tenders
				if isinstance(t, dict) and t.get("credit_note") == ret_res["invoice"]) if isinstance(tenders, list) else 0
			if pts_share and from_return > abs(ret_res["totals"]["payable_minor"]) - pts_share:
				fail("RefundTenderInvalid", "An exchange settles only the money share of a bill paid with points", reason="points_share",
					points_minor=pts_share, credit_minor=from_return)
			sale_res = _unwrapped(sale_mod.submit_sale)(
				request_id=rid_s, payload_hash=server_hash, terminal_id=terminal_id, opening_entry=opening_entry,
				cart=sp.get("cart"), tenders=tenders, expected_total_minor=sp.get("expected_total_minor"),
				allow_total_drift_minor=sp.get("allow_total_drift_minor") or 0, customer=new_customer, hold_ids=sp.get("hold_ids"),
				note=sp.get("note"), effects=sp.get("effects"), ext_refs=sp.get("ext_refs"),
				supervisor_token=sp.get("supervisor_token"), pay_later=bool(sp.get("pay_later")),
				write_off_minor=sp.get("write_off_minor") or 0)
			if sale_res.get("replayed") or ret_res.get("replayed"):
				fail("IdempotencyKeyReused", "request_id collides with a single document", request_id=request_id)
			identity.audit("exchange.created", user=frappe.db.get_value(OE, opening_entry, "user"), terminal_id=terminal_id,
				opening_entry=opening_entry, request_id=request_id,
				details={"return": ret_res["invoice"], "sale": sale_res["invoice"], "original": orig_name})
			out = _exchange_result(request_id, ret_res, sale_res, False)
		frappe.db.commit()
		return out


def _exchange_result(request_id, ret_res, sale_res, replayed):
	refund = ret_res["totals"].get("payable_minor") if isinstance(ret_res.get("totals"), dict) else None
	paid = sale_res.get("paid_minor", 0) - sale_res.get("change_minor", 0)
	credit_applied = 0
	if frappe.db.exists(SI, sale_res["invoice"]):
		credit_applied = common.to_minor(frappe.db.get_value(SI, sale_res["invoice"], "daybox_credit_applied") or 0)
	return {"meta": common.meta(), "request_id": request_id, "replayed": replayed, "return": ret_res, "sale": sale_res,
		"settlement": {"refunded_minor": ret_res.get("refunded_minor", 0), "return_value_minor": refund,
			"paid_in_minor": max(0, paid - credit_applied), "credit_applied_minor": credit_applied,
			"credit_left_minor": (ret_res.get("credit_note") or {}).get("balance_minor", 0) - credit_applied
			if ret_res.get("credit_note") else 0}}


# ---- cancel and amend rules (W6) ------------------------------------------------------------------------------------


def _cancel_blockers(si, oe):
	"""Why ``si`` cannot be cancelled (a list of reason codes); empty = it may be, with a supervisor, in the open shift ``oe``.
	Anything that has left the shift (closed shift, a card payment, a later payment, a return, a credit note) goes through a return."""
	why = []
	if oe.status != "Open" or oe.docstatus != 1 or oe.daybox_state == "Closing":
		why.append("shift_closed")
	if si.docstatus != 1 or si.is_return:
		why.append("not_cancellable")
	if si.is_return and si.return_against and points_paid(frappe.get_doc(SI, si.return_against)):
		why.append(POINTS_CANCEL_REASON)
	if si.pos_profile != oe.pos_profile or si.owner != oe.user:
		why.append("other_shift")
	elif si.name not in {i.name for i in _shift_invoices(oe)}:
		why.append("other_shift")
	if frappe.db.count(SI, {"return_against": si.name, "docstatus": 1}):
		why.append("has_return")
	if frappe.db.exists("Payment Entry Reference", {"reference_doctype": SI, "reference_name": si.name, "docstatus": 1}):
		why.append("has_payment")
	if flt(si.get("daybox_credit_applied")):
		why.append("credit_applied")
	if frappe.db.exists("DayBox Payment Attempt", {"invoice": si.name, "state": ["in", ["applied", "refunded"]]}):
		why.append("card_payment")
	return why


def _shift_invoices(oe):
	from daybox_adapter.api.shift import _session_invoices

	return _session_invoices(oe)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def invoice_amend_check(invoice: str, opening_entry: str):
	"""Read-only: may ``invoice`` be cancelled (and then replaced by a new sale, the amend) in ``opening_entry``?
	``{can_cancel, can_amend, reasons, use_return}``. Amend never reaches a closed shift."""
	common.require_cashier()
	if not frappe.db.exists(SI, invoice or ""):
		fail("ItemNotFound", "Invoice not found", invoice=invoice)
	oe = frappe.get_doc(OE, opening_entry)
	si = frappe.get_doc(SI, invoice)
	if oe.user != frappe.session.user and not common.is_supervisor():
		fail("PermissionDenied", "The shift belongs to another cashier")
	why = _cancel_blockers(si, oe)
	from daybox_adapter.api import cardbatch

	return {"meta": common.meta(), "invoice": invoice, "can_cancel": not why, "can_amend": not why, "reasons": why,
		"use_return": bool(why) and si.docstatus == 1 and not si.is_return,
		"manual_tenders": cardbatch.invoice_manual_tenders(si) if si.docstatus == 1 else []}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def invoice_cancel(request_id: str, terminal_id: str, opening_entry: str, invoice: str, reason_code: str, remarks: str | None = None,
	supervisor_token: str | None = None):
	"""Cancel a submitted POS invoice: only inside the still open shift that made it, with a supervisor (token of action
	``invoice_cancel``, amount = the invoice payable, bound to ``request_id``), an audit event ``invoice.cancel`` and a reason.
	After the shift closed, or once money or goods moved on (a return, a later payment, a credit note, a card payment) it is
	refused with ``ReturnNotAllowed`` ``reason`` ``shift_closed``/... and ``use_return: true``. Idempotent by ``request_id``."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	if not isinstance(reason_code, str) or not reason_code.strip() or len(reason_code) > 140:
		fail("ValidationFailed", "reason_code is required", reason="reason_code")
	if remarks is not None and (not isinstance(remarks, str) or len(remarks) > 500):
		fail("ValidationFailed", "remarks must be a string of at most 500 characters", reason="remarks")
	with common.request_lock(request_id):
		common.begin_read_committed()
		prior = frappe.db.get_value(identity.AUDIT_DT, {"event": "invoice.cancel", "request_id": request_id},
			["details", "approver", "opening_entry"], as_dict=True)
		if prior:
			d = frappe.parse_json(prior.details or "{}")
			if d.get("invoice") != invoice or prior.opening_entry != opening_entry:
				fail("IdempotencyKeyReused", "request_id was used for another cancellation", request_id=request_id)
			# the replay shows what the original showed: only to the shift's owner (or a supervisor on that terminal's shift)
			oe = _lock_opening(opening_entry, exclusive=False)
			if (oe.daybox_terminal_id or terminal_id) != terminal_id:
				fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
			if oe.user != frappe.session.user and not common.approval(oe.user, is_sup):
				fail("PermissionDenied", "The shift belongs to another cashier")
			return {"meta": common.meta(), "invoice": invoice, "cancelled": True, "replayed": True, "approved_by": prior.approver}
		oe = _lock_opening(opening_entry, exclusive=True)  # the cancel changes the shift's figures: a close waits for it
		if (oe.daybox_terminal_id or terminal_id) != terminal_id:
			fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
		role_user = common.approval(oe.user, is_sup)
		if oe.user != frappe.session.user and not role_user:
			fail("PermissionDenied", "The shift belongs to another cashier")
		if not isinstance(invoice, str) or not frappe.db.sql("select name from `tabSales Invoice` where name=%s for update", (invoice,)):
			fail("ItemNotFound", "Invoice not found", invoice=invoice)
		si = frappe.get_doc(SI, invoice)
		why = _cancel_blockers(si, oe)
		if why:
			fail("ReturnNotAllowed", "This invoice can no longer be cancelled; take a return", reason=why[0], reasons=why, invoice=invoice,
				use_return=True)
		payable = _payable_minor(si)
		from daybox_adapter.api import cardbatch

		manual = cardbatch.invoice_manual_tenders(si)  # H3: a manual card or UPI charge stays on the terminal; the supervisor sees it
		approver = identity.Approval(supervisor_token, "invoice_cancel", request_id, terminal_id, opening_entry, oe.user, is_sup=is_sup,
			role_user=role_user, amount_minor=payable).need("Cancelling an invoice needs a supervisor", approval_for="invoice_cancel",
			amount_minor=payable, **({"manual_tenders": manual, "note": "void on terminal"} if manual else {}))
		with common.elevated():
			si.flags.ignore_permissions = True
			si.cancel()
		identity.audit("invoice.cancel", user=oe.user, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
			request_id=request_id, approver=approver, amount_minor=payable,
			details={"invoice": invoice, "reason_code": reason_code, "remarks": remarks,
				**({"manual_tenders": manual, "note": "void on terminal"} if manual else {})})
		frappe.db.commit()
		return {"meta": common.meta(), "invoice": invoice, "cancelled": True, "replayed": False, "approved_by": approver,
			"docstatus": 2}
