# SPDX-License-Identifier: GPL-3.0-only
"""Omni-channel returns: the DayBox Return Policy (where, until when and by whom a till takes a return) and the
company-wide return look-up (docs/research/parity/OMNI_RETURNS.md).

A return is always taken against the original Sales Invoice (ERPNext's return-against flow), whichever store sold it:

* the policy's scope decides whether the store taking the return may accept a bill of the store that sold it; a bill of
  another company is never returned;
* the credit note is the returning store's document (its POS Profile, naming series, cost centre, shift and drawer) and the
  stock comes back into the returning store's warehouse; rates, taxes, discounts and the customer stay the original's;
* an online order (a Sales Invoice not made by a till that matches the policy's online series or UTM sources) is returned
  the same way when the customer's phone matches; one delivered by a Delivery Note returns its stock through a Delivery
  Note return (ERPNext refuses ``update_stock`` on a credit note against an invoice that did not move stock);
* quantities are capped per original row across every return of every store (the original invoice row is locked).
"""

import frappe
from frappe.utils import add_days, cint, flt, getdate, nowdate

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail

POLICY_DT = "DayBox Return Policy"
SI = "Sales Invoice"
DEFAULT_WINDOW = 30
DEFAULT_PHONE_DIGITS = 8
SCOPES = {"Anywhere in the company": "company", "Same branch": "branch", "Selected stores": "stores",
	"Original store only": "store", "Original till only": "till"}
TIERS = {"Same till": "same_till", "Same store": "same_store", "Other store": "other_store", "Online order": "online"}
# the scope refusal reason of each scope (the bill was bought outside it)
SCOPE_REASON = {"till": "scope_till", "store": "scope_store", "branch": "scope_branch", "stores": "scope_stores"}


# ---- the policy ---------------------------------------------------------------------------------------------------


def _installed() -> bool:
	return bool(common.cached(("return_policy_dt",), lambda: frappe.db.exists("DocType", POLICY_DT)))


def _lines(v) -> list:
	return [x.strip() for x in str(v or "").replace(",", "\n").splitlines() if x.strip()]


def policy() -> frappe._dict:
	"""The effective policy with its defaults (a site that never saved the doctype, or has not migrated, gets them):
	anywhere in the company, any cashier, a supervisor above the refund threshold, 30 days from the invoice date, no
	online orders."""
	return common.cached(("return_policy",), _load)


def _load() -> frappe._dict:
	doc = frappe.get_cached_doc(POLICY_DT) if _installed() else None

	def g(k, d=None):
		return doc.get(k) if doc is not None and doc.get(k) not in (None, "") else d

	rules = {}
	for r in (doc.get("rules") if doc is not None else None) or []:
		tier = TIERS.get(r.applies_to)
		if tier:
			rules[tier] = {"accept_role": r.accept_role or None, "approval": "always" if r.approval == "Always" else "threshold"}
	stores = {"profiles": set(), "branches": set()}
	for r in (doc.get("stores") if doc is not None else None) or []:
		if r.pos_profile:
			stores["profiles"].add(r.pos_profile)
		if r.branch:
			stores["branches"].add(r.branch)
	return frappe._dict({
		"scope": SCOPES.get(g("scope"), "company"), "stores": stores, "rules": rules,
		"window_days": cint(g("window_days", 0)) or cint(frappe.conf.get("daybox_return_window_days") or DEFAULT_WINDOW),
		"window_from": "delivery" if g("window_from") == "Delivery date" else "invoice",
		"online": bool(cint(g("online_returns", 0))), "online_series": _lines(g("online_naming_series")),
		"online_utm": {s.lower() for s in _lines(g("online_utm_sources"))},
		"online_phone": bool(cint(g("online_require_phone", 1))),
		"online_tender": g("online_refund") == "Credit note or till tender with a supervisor",
		"phone_digits": max(6, cint(g("phone_min_digits", 0)) or DEFAULT_PHONE_DIGITS),
	})


def summary() -> dict:
	"""The policy as the till and the docs show it (no store lists)."""
	p = policy()
	return {"scope": p.scope, "window_days": p.window_days, "window_from": p.window_from, "online_returns": p.online,
		"online_phone_required": p.online_phone, "online_refund": "credit_note_or_tender" if p.online_tender else "credit_note",
		"phone_min_digits": p.phone_digits,
		"rules": {t: dict(r) for t, r in p.rules.items()}}


# ---- stores -------------------------------------------------------------------------------------------------------


def _has_col(dt, col) -> bool:
	return bool(common.cached(("has_col", dt, col), lambda: frappe.db.has_column(dt, col)))


def store_of(profile_name) -> frappe._dict | None:
	"""``{pos_profile, branch, company, warehouse, label}`` of a POS Profile; a profile without a DayBox Branch is its own
	branch (``branch`` None)."""
	if not profile_name:
		return None

	def load():
		fields = ["name", "company", "warehouse", "cost_center"] + (["daybox_branch"] if _has_col("POS Profile", "daybox_branch") else [])
		r = frappe.db.get_value("POS Profile", profile_name, fields, as_dict=True)
		if not r:
			return None
		return frappe._dict({"pos_profile": r.name, "branch": r.get("daybox_branch") or None, "company": r.company,
			"warehouse": r.warehouse, "cost_center": r.cost_center, "label": r.name})

	return common.cached(("store_of", profile_name), load)


def _in_group(store, p) -> bool:
	return bool(store) and (store.pos_profile in p.stores["profiles"] or (store.branch and store.branch in p.stores["branches"]))


# ---- what a bill is -------------------------------------------------------------------------------------------------


def channel_of(orig, p=None) -> str | None:
	"""``pos`` (a till sale), ``online`` (an online order under the policy's rule) or None (any other invoice: a desk or
	wholesale bill, never returned at the till)."""
	if cint(orig.get("is_created_using_pos")):
		return "pos"
	p = p or policy()
	if not p.online:
		return None
	name = str(orig.get("name") or "")
	if any(name.startswith(s) for s in p.online_series):
		return "online"
	utm = {str(orig.get(f) or "").strip().lower() for f in ("utm_source", "utm_medium")} - {""}
	if utm & p.online_utm:
		return "online"
	return None


def tier_of(orig, store, terminal_id) -> str:
	"""Where the bill was bought, seen from the till taking the return: ``same_till``, ``same_store``, ``other_store`` or
	``online``."""
	if not cint(orig.get("is_created_using_pos")):
		return "online"
	if orig.get("pos_profile") != store.pos_profile:
		return "other_store"
	if terminal_id and orig.get("daybox_terminal_id") and orig.daybox_terminal_id == terminal_id:
		return "same_till"
	return "same_store"


def scope_reason(orig, store, terminal_id, p=None) -> str | None:
	"""Why the policy's scope refuses this bill at ``store`` (None: accepted). A bill of another company is never accepted."""
	p = p or policy()
	if orig.company != store.company:
		return "other_company"
	if not cint(orig.get("is_created_using_pos")):
		return None  # an online order: any store of its company (the online rule decides whether it is one)
	same_store = orig.get("pos_profile") == store.pos_profile
	if p.scope == "company":
		return None
	if p.scope == "till":
		ok = same_store and bool(terminal_id) and orig.get("daybox_terminal_id") == terminal_id
		# a bill with no till id (made before till ids, or by a desk POS) counts as its store's
		ok = ok or (same_store and not orig.get("daybox_terminal_id"))
	elif p.scope == "store":
		ok = same_store
	elif p.scope == "branch":
		sold = store_of(orig.get("pos_profile"))
		ok = same_store or bool(sold and sold.branch and sold.branch == store.branch)
	else:  # stores: both in the group
		ok = same_store or (_in_group(store, p) and _in_group(store_of(orig.get("pos_profile")), p))
	return None if ok else SCOPE_REASON[p.scope]


def rule_for(tier, p=None) -> dict:
	p = p or policy()
	return p.rules.get(tier) or {"accept_role": None, "approval": "threshold"}


def may_accept(user, tier, p=None) -> bool:
	"""May ``user`` accept a return of this tier on their own (the rule's role, or a supervisor)? Otherwise a supervisor
	approves it."""
	role = rule_for(tier, p)["accept_role"]
	if not role:
		return True
	roles = set(frappe.get_roles(user))
	return role in roles or common.SUPERVISOR in roles


def approvals_needed(user, tier, p=None) -> list:
	"""The policy's supervisor approvals for this return (besides the refund threshold and the window)."""
	out = []
	if not may_accept(user, tier, p):
		out.append("return_acceptor")
	if rule_for(tier, p)["approval"] == "always":
		out.append("return_policy")
	return out


# ---- phone ----------------------------------------------------------------------------------------------------------


def _tail_eq(a: str, b: str, need: int) -> bool:
	k = min(10, len(a), len(b))
	return k >= need and a[-k:] == b[-k:]


def phones_of(orig) -> list:
	out = []
	if orig.get("customer"):
		c = frappe.db.get_value("Customer", orig.customer, ["mobile_no"], as_dict=True) or {}
		out.append(c.get("mobile_no"))
	out.append(orig.get("contact_mobile"))
	return [d for d in (common.only_digits(x) for x in out) if d]


def phone_matches(orig, mobile, p=None) -> bool:
	p = p or policy()
	d = common.only_digits(mobile)
	return bool(d) and any(_tail_eq(d, x, p.phone_digits) for x in phones_of(orig))


# ---- window and returnable items ------------------------------------------------------------------------------------


def delivery_date(orig):
	"""The first Delivery Note date of a bill delivered by one (submitted, not a return), else None."""
	if cint(orig.get("update_stock")) or cint(orig.get("is_created_using_pos")):
		return None
	names = {r.delivery_note for r in orig.items if r.get("delivery_note")}
	names |= set(frappe.get_all("Delivery Note Item", filters={"against_sales_invoice": orig.name, "docstatus": 1}, pluck="parent"))
	if not names:
		return None
	rows = frappe.get_all("Delivery Note", filters={"name": ["in", list(names)], "docstatus": 1, "is_return": 0}, pluck="posting_date")
	return min(rows) if rows else None


def window_start(orig, p=None):
	p = p or policy()
	if p.window_from == "delivery":
		d = delivery_date(orig)
		if d:
			return getdate(d)
	return getdate(orig.posting_date)


def item_rules(codes) -> dict:
	"""``{item_code: {"not_returnable": bool, "window_days": int|None}}``: the item's own flag and window, else its item
	group's or the nearest ancestor group's window (a flag on any ancestor group counts)."""
	codes = sorted({c for c in codes if c})
	out = {c: {"not_returnable": False, "window_days": None} for c in codes}
	if not codes or not _has_col("Item", "daybox_not_returnable"):
		return out
	items = frappe.get_all("Item", filters={"name": ["in", codes]},
		fields=["name", "item_group", "daybox_not_returnable", "daybox_return_window_days"])
	group_has = _has_col("Item Group", "daybox_not_returnable")
	groups = {}
	for it in items:
		g = groups.get(it.item_group)
		if g is None and group_has and it.item_group:
			g = groups[it.item_group] = _group_rule(it.item_group)
		g = g or {"not_returnable": False, "window_days": None}
		out[it.name] = {"not_returnable": bool(cint(it.daybox_not_returnable)) or g["not_returnable"],
			"window_days": cint(it.daybox_return_window_days) or g["window_days"]}
	return out


def _group_rule(group) -> dict:
	lr = frappe.db.get_value("Item Group", group, ["lft", "rgt"], as_dict=True)
	if not lr:
		return {"not_returnable": False, "window_days": None}
	rows = frappe.db.sql("select daybox_not_returnable, daybox_return_window_days from `tabItem Group` where lft <= %s and rgt >= %s "
		"order by lft desc", (lr.lft, lr.rgt), as_dict=True)
	return {"not_returnable": any(cint(r.daybox_not_returnable) for r in rows),
		"window_days": next((cint(r.daybox_return_window_days) for r in rows if cint(r.daybox_return_window_days)), None)}


def row_rules(orig, p=None) -> dict:
	"""``{row_name: {"not_returnable", "window_days", "last_day", "late"}}`` for every row of ``orig``."""
	p = p or policy()
	start = window_start(orig, p)
	rules = item_rules([r.item_code for r in orig.items])
	today = getdate(nowdate())
	out = {}
	for r in orig.items:
		ir = rules.get(r.item_code) or {"not_returnable": False, "window_days": None}
		days = ir["window_days"] or p.window_days
		last = getdate(add_days(start, days))
		out[r.name] = {"not_returnable": ir["not_returnable"], "window_days": days, "last_day": str(last), "late": today > last}
	return out


# ---- origin and verdict ---------------------------------------------------------------------------------------------


def origin(orig, store=None, terminal_id=None, full=True) -> dict:
	"""Where and when the bill was bought, for the till ("Bought at Store B on 12 Dec, till T-2"). ``full`` adds what the
	return panel shows without reading the receipt (the receipt of another store's bill stays private)."""
	sold = store_of(orig.get("pos_profile"))
	out = {"invoice": orig.name, "channel": "pos" if cint(orig.get("is_created_using_pos")) else "online",
		"pos_profile": orig.get("pos_profile") or None, "branch": sold.branch if sold else None,
		"store": sold.label if sold else (orig.get("utm_source") or None), "terminal_id": orig.get("daybox_terminal_id") or None,
		"posting_date": str(orig.posting_date), "company": orig.company}
	if store is not None:
		out["tier"] = tier_of(orig, store, terminal_id)
	if full:
		pts = frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where invoice=%s and loyalty_points>0 "
			"and docstatus<2", (orig.name,))
		out.update({"customer": orig.customer, "customer_name": orig.customer_name,
			"payable_minor": common.to_minor(orig.rounded_total or orig.grand_total), "loyalty_points_earned": cint(pts[0][0]),
			"delivered_on": str(delivery_date(orig) or "") or None})
	return out


def bill_reason(orig, store, terminal_id, mobile=None, p=None) -> str | None:
	"""Why this bill cannot be returned at ``store`` at all (scope, channel, phone), before rows and windows; None: it can."""
	p = p or policy()
	if orig.docstatus != 1:
		return "not_a_pos_sale"
	if cint(orig.get("is_return")):
		return "is_a_return"
	if orig.company != store.company:
		return "other_company"
	ch = channel_of(orig, p)
	if ch is None:
		return "not_a_pos_sale"
	if cint(orig.get("is_consolidated")):
		return "consolidated"
	r = scope_reason(orig, store, terminal_id, p)
	if r:
		return r
	if ch == "online" and p.online_phone:
		if not common.only_digits(mobile):
			return "phone_required"
		if not phone_matches(orig, mobile, p):
			return "phone_mismatch"
	return None


def returning_store(opening_entry=None, pos_profile=None, orig=None):
	"""``(store, opening_entry doc or None)`` of the caller: the given or own open shift's profile, else ``pos_profile``,
	else (an older till asking without a shift) the bill's own store."""
	from daybox_adapter.api.shift import OE

	name = common.open_shift_for_caller(opening_entry, pos_profile)
	oe = frappe.get_doc(OE, name) if name and frappe.db.exists(OE, name) else None
	if oe is not None and oe.user != frappe.session.user and not common.is_supervisor():
		fail("PermissionDenied", "The shift belongs to another cashier")
	prof = (oe.pos_profile if oe is not None else None) or pos_profile or (orig.get("pos_profile") if orig is not None else None)
	if not prof:
		fail("ShiftNotOpen", "No open shift to take the return in", opening_entry=opening_entry)
	common.profile_for_user(prof)
	return store_of(prof), oe


# ---- look-up --------------------------------------------------------------------------------------------------------


def _from_scan(term: str) -> str:
	"""A scanned receipt code: a bare invoice number or request id, or a link that carries one (``.../Sales Invoice/<name>``,
	``?invoice=<name>``, ``?name=``)."""
	t = term.strip()
	for key in ("invoice=", "name=", "request_id="):
		if key in t:
			t = t.split(key, 1)[1].split("&", 1)[0]
			break
	else:
		if "/" in t:
			t = t.rstrip("/").rsplit("/", 1)[1]
	from urllib.parse import unquote

	return unquote(t).strip()


def invoices_for_term(term) -> tuple[list, list]:
	"""``(sales invoice names, orders without an invoice)`` an exact number names: a Sales Invoice by name or DayBox request id,
	or a Sales Order / Delivery Note by name (its invoices). Never a partial match across stores."""
	t = _from_scan(term)
	if not t or len(t) > 140:
		return [], []
	names = frappe.get_all(SI, filters={"name": t}, pluck="name") or frappe.get_all(SI, filters={"daybox_request_id": t}, pluck="name")
	if names:
		return names, []
	pending = []
	for dt, field in (("Sales Order", "sales_order"), ("Delivery Note", "delivery_note")):
		if frappe.db.exists(dt, t):
			got = frappe.db.sql_list(f"select distinct parent from `tabSales Invoice Item` where {field}=%s and docstatus=1", (t,))
			if dt == "Delivery Note":
				got += frappe.db.sql_list("select distinct against_sales_invoice from `tabDelivery Note Item` where parent=%s "
					"and ifnull(against_sales_invoice,'')!=''", (t,))
			got = [n for n in dict.fromkeys(got) if frappe.db.get_value(SI, n, "is_return") == 0]
			if got:
				return got, []
			pending.append({"doctype": dt, "name": t})
	return [], pending


def invoices_for_phone(mobile, company, since, p=None, limit=50) -> list:
	"""Submitted sales of ``company`` since ``since`` whose customer's mobile (or the bill's contact mobile) ends with the
	digits, newest first."""
	p = p or policy()
	d = common.only_digits(mobile)
	if len(d) < p.phone_digits:
		fail("ValidationFailed", f"A phone look-up needs at least {p.phone_digits} digits", reason="phone_digits",
			min_digits=p.phone_digits)
	tail = d[-10:]

	def norm(col):
		for ch in " -()+.":
			col = f"replace({col}, '{ch}', '')"
		return col

	return frappe.db.sql_list(
		f"select p.name from `tabSales Invoice` p left join `tabCustomer` c on c.name = p.customer where p.company=%s and p.docstatus=1 "
		f"and p.is_return=0 and p.posting_date >= %s and ({norm('c.mobile_no')} like %s or {norm('p.contact_mobile')} like %s) "
		f"order by p.posting_date desc, p.posting_time desc, p.name desc limit %s",
		(company, since, "%" + tail, "%" + tail, limit))


def lookup_row(orig, store, terminal_id, mobile, is_sup, p=None) -> dict:
	"""One look-up result: where and when, and whether this till may take its return (with the reason when not)."""
	from daybox_adapter.api import returns

	p = p or policy()
	reason = bill_reason(orig, store, terminal_id, mobile, p)
	if reason == "other_company":
		return {"invoice": orig.name, "returnable": False, "reason": reason}
	if reason in ("not_a_pos_sale", "is_a_return"):
		return {"invoice": orig.name, "returnable": False, "reason": reason, "posting_date": str(orig.posting_date)}
	# a refused bill shows only where and when; an online order shows its customer only once the phone matched
	row = origin(orig, store, terminal_id, full=reason not in (*SCOPE_REASON.values(), "phone_required", "phone_mismatch"))
	if reason is None:
		rr = row_rules(orig, p)
		done = returns.returned_qty_by_row(orig.name)
		open_rows = [r for r in orig.items if flt(r.qty) - flt(done.get(r.name, 0)) > 1e-9]
		if not open_rows:
			reason = "fully_returned"
		elif all(rr[r.name]["not_returnable"] for r in open_rows):
			reason = "not_returnable"
		elif not is_sup and all(rr[r.name]["late"] or rr[r.name]["not_returnable"] for r in open_rows):
			reason = "window"
		row["last_day"] = max((rr[r.name]["last_day"] for r in open_rows), default=None)
		row["returned_minor"] = returns.returned_refund_minor(orig.name)
		row["approvals"] = approvals_needed(frappe.session.user, row["tier"], p)
	row.update({"returnable": reason is None, "reason": reason})
	return row


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def return_lookup(term: str | None = None, mobile: str | None = None, opening_entry: str | None = None,
	terminal_id: str | None = None, pos_profile: str | None = None, limit: int = 20):
	"""API level 8: find a bill to return across every store and channel of the caller's company, by its number (a Sales
	Invoice, a DayBox request id, a Sales Order or Delivery Note number, or a scanned receipt code: exact only) or by the
	customer's phone (at least ``phone_min_digits`` digits, matching the end of the number; the purchases within the return
	window). Each row says where and when the bill was bought and whether this till may take its return, with the reason
	when not. ``mobile`` with ``term`` also verifies the phone of an online order."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	common.end_snapshot()
	p = policy()
	store, oe = returning_store(opening_entry, pos_profile)
	terminal_id = terminal_id or (oe.get("daybox_terminal_id") if oe is not None else None)
	limit = max(1, min(common.minor(limit, "limit", minimum=1), 50))
	names, pending = [], []
	if isinstance(term, str) and term.strip():
		names, pending = invoices_for_term(term)
	elif mobile:
		since = add_days(nowdate(), -max(p.window_days, *(_override_windows() or [0])))
		names = invoices_for_phone(mobile, store.company, since, p, limit=limit)
	else:
		fail("ValidationFailed", "term or mobile is required", reason="query")
	rows = []
	for n in names[:limit]:
		orig = frappe.get_doc(SI, n)
		row = lookup_row(orig, store, terminal_id, mobile, is_sup, p)
		if not term and row.get("reason") in ("other_company", "not_a_pos_sale"):
			continue  # a phone search lists only this company's till and online sales
		rows.append(row)
	for d in pending:  # an online order that is not invoiced yet: its money and stock are settled by the online team
		rows.append({"invoice": None, "order": d["name"], "order_doctype": d["doctype"], "returnable": False,
			"reason": "online_not_invoiced"})
	return {"meta": common.meta(), "rows": rows, "policy": summary(), "store": {"pos_profile": store.pos_profile,
		"branch": store.branch, "company": store.company}}


def _override_windows() -> list:
	"""The longest item and item group windows (a phone search must reach back that far)."""
	if not _has_col("Item", "daybox_return_window_days"):
		return []
	return common.cached(("override_windows",), lambda: [cint(x) for x in (
		frappe.db.sql_list("select max(daybox_return_window_days) from `tabItem`")
		+ frappe.db.sql_list("select max(daybox_return_window_days) from `tabItem Group`")) if x])


# ---- the return document in the returning store --------------------------------------------------------------------


def relocate(ret, orig, store, stock_on_return: bool):
	"""Make the unsaved return the returning store's document: its POS Profile, naming series (another store's bill), cost
	centre and warehouse (the stock comes back where the customer brought it). Rates, taxes, discounts and the customer
	stay the original's."""
	profile = frappe.get_cached_doc("POS Profile", store.pos_profile)
	moved = orig.get("pos_profile") != store.pos_profile
	ret.pos_profile = store.pos_profile
	ret.is_pos = 1
	if moved:
		series = profile.get("daybox_naming_series")
		if series:
			ret.naming_series = series
		if profile.get("cost_center"):
			ret.cost_center = profile.cost_center
			for it in ret.items:
				it.cost_center = profile.cost_center
	if stock_on_return and profile.warehouse:
		ret.set_warehouse = profile.warehouse
		for it in ret.items:
			it.warehouse = profile.warehouse


def stock_rows_via_dn(orig, want) -> dict:
	"""For an invoice that did not move stock (delivered by a Delivery Note): ``{si_row: (dn, dn_row)}`` of the stock rows
	asked for. A stock row with no submitted delivery is refused (``online_not_delivered``)."""
	out = {}
	for r in orig.items:
		if r.name not in want or not frappe.get_cached_value("Item", r.item_code, "is_stock_item"):
			continue
		dn_row = r.get("dn_detail")
		dn = r.get("delivery_note")
		if not dn_row:
			got = frappe.db.get_value("Delivery Note Item", {"si_detail": r.name, "docstatus": 1}, ["name", "parent"], as_dict=True)
			if got:
				dn_row, dn = got.name, got.parent
		if not dn_row or frappe.db.get_value("Delivery Note", dn, "docstatus") != 1:
			fail("ReturnNotAllowed", "This online order has not been delivered; it is returned by the online team",
				reason="online_not_delivered", invoice=orig.name, row=r.name)
		out[r.name] = (dn, dn_row)
	return out


def make_dn_returns(orig, want, via, store, actor) -> list:
	"""Delivery Note returns (stock back into the returning store's warehouse, valued at the delivery's own rate) for the
	stock rows of an invoice delivered by Delivery Notes. Inserted and submitted in the caller's transaction."""
	from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return as make_dn_return

	profile = frappe.get_cached_doc("POS Profile", store.pos_profile)
	si_rows = {r.name: r for r in orig.items}
	by_dn = {}
	for si_row, (dn, dn_row) in via.items():
		by_dn.setdefault(dn, {})[dn_row] = si_row
	out = []
	for dn, rows in sorted(by_dn.items()):
		with common.elevated():
			doc = make_dn_return(dn)
		for it in list(doc.items):
			si_row = rows.get(it.get("dn_detail"))
			if not si_row:
				doc.remove(it)
				continue
			src = si_rows[si_row]
			dn_cf = flt(it.conversion_factor) or 1
			it.qty = -flt(want[si_row]) * (flt(src.conversion_factor) or 1) / dn_cf
			it.warehouse = profile.warehouse
			if profile.get("cost_center"):
				it.cost_center = profile.cost_center
		doc.set_warehouse = profile.warehouse
		doc.remarks = f"Return of {orig.name} at {store.pos_profile} (DayBox)"
		doc.calculate_taxes_and_totals()
		common.stamp(doc, actor)
		doc.flags.ignore_permissions = True
		with common.elevated():
			doc.insert()
			doc.submit()
		common.stamp_ledgers("Delivery Note", doc.name, actor)
		out.append(doc.name)
	return out
