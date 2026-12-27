# SPDX-License-Identifier: GPL-3.0-only
"""DBX-14 price_preview, DBX-28 coupon_check.

The preview runs the same build as ``submit_sale`` (server prices, pricing rules, taxes, coupon, loyalty
redemption) on an unsaved invoice, so a client that sends the preview's payable as
``expected_total_minor`` gets no TotalsMismatch. Coupon and loyalty effects come back as AppliedEffect.
"""

import frappe
from frappe.utils import cint, flt, getdate

from daybox_adapter.api import cartbuild, common, identity
from daybox_adapter.api.errors import DayBoxError, fail
from daybox_adapter.api.sale import map_native, totals_dict


def _profile(pos_profile):
	if not pos_profile:
		pos_profile = frappe.db.get_value("POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "pos_profile")
	return common.profile_for_user(pos_profile)


def preview_result(doc, cart) -> dict:
	offers, lines = [], []
	for r in doc.items:
		rules = cartbuild._row_rules(r)
		lines.append({
			"line_id": None, "item_code": r.item_code, "qty": flt(r.qty), "uom": r.uom, "conversion_factor": flt(r.conversion_factor),
			"price_list_rate_minor": common.to_minor(r.price_list_rate), "rate_minor": common.to_minor(r.rate),
			"discount_pct": flt(r.discount_percentage), "discount_amount_minor": common.to_minor(r.discount_amount),
			"amount_minor": common.to_minor(r.amount), "net_rate_minor": common.to_minor(r.net_rate),
			"net_amount_minor": common.to_minor(r.net_amount), "item_tax_template": r.item_tax_template or None,
			"pricing_rules": rules, "is_free_item": bool(r.get("is_free_item")), "warnings": [],
		})
		saving = common.to_minor(flt(r.price_list_rate) * flt(r.qty) - flt(r.amount)) if not r.get("is_free_item") else common.to_minor(flt(r.price_list_rate) * flt(r.qty))
		for rule in rules:
			source = "coupon" if doc.get("coupon_code") and frappe.db.get_value("Coupon Code", doc.coupon_code, "pricing_rule") == rule else "pricing_rule"
			offers.append({"pricing_rule": rule, "source": source,
				"kind": "free_item" if r.get("is_free_item") else ("discount_percentage" if flt(r.discount_percentage) else "discount_amount"),
				"saving_minor": saving, "free_item_code": r.item_code if r.get("is_free_item") else None,
				"free_qty": flt(r.qty) if r.get("is_free_item") else None})
			saving = 0  # a row's saving is reported once even when several rules matched
	# attach the cart's line ids to the non-free rows
	ids = [ln.get("line_id") for ln in cart.get("lines") or []]
	for ln, lid in zip([x for x in lines if not x["is_free_item"]], ids, strict=False):
		ln["line_id"] = lid
	if doc.discount_amount and not any(o["kind"] == "bill_discount" for o in offers):
		for row in (doc.get("pricing_rules") or []) if isinstance(doc.get("pricing_rules"), list) else []:
			# the child table holds Pricing Rule Detail rows; the schema wants the rule's name (ADAPTER_REQUESTS 2)
			rule = row if isinstance(row, str) else (row.get("pricing_rule") if hasattr(row, "get") else str(row))
			offers.append({"pricing_rule": rule, "source": "pricing_rule", "kind": "bill_discount",
				"saving_minor": common.to_minor(doc.discount_amount)})
	effects = cartbuild.server_effects(doc)
	totals = totals_dict(doc)
	totals["offers_total_minor"] = sum(o["saving_minor"] for o in offers)
	loyalty = None
	if doc.get("loyalty_program") or cint(doc.get("redeem_loyalty_points")):
		loyalty = {"program": doc.get("loyalty_program") or None,
			"points_redeemed": cint(doc.loyalty_points) if cint(doc.get("redeem_loyalty_points")) else 0,
			"loyalty_amount_minor": totals["loyalty_amount_minor"], "points_earned": None, "balance_points": None,
			"conversion_factor": None}
		if doc.get("loyalty_program") and common.loyalty_provider() == "erpnext_native" and doc.customer:
			from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_program_details_with_points

			try:
				with common.elevated():
					det = get_loyalty_program_details_with_points(doc.customer, doc.loyalty_program, company=doc.company, silent=True)
				loyalty["balance_points"] = cint(det.get("loyalty_points"))
				loyalty["conversion_factor"] = flt(det.get("conversion_factor"))
			except Exception:  # noqa: BLE001
				pass
	return {
		"meta": common.meta(), "lines": lines,
		"taxes": [{"account_head": t.account_head, "rate": flt(t.rate),
			"tax_amount_minor": common.to_minor(t.tax_amount_after_discount_amount), "total_minor": common.to_minor(t.total),
			"included_in_print_rate": bool(t.included_in_print_rate)} for t in doc.taxes],
		"totals": totals,
		"free_items": [x for x in lines if x["is_free_item"]],
		"extensions": {"provider": common.loyalty_provider(), "available": True, "effects": effects, "offers": [], "warnings": []},
		"engine": {"rounding_method": frappe.db.get_single_value("System Settings", "rounding_method") or "Banker's Rounding (legacy)",
			"round_row_wise_tax": bool(cint(frappe.db.get_single_value("Accounts Settings", "round_row_wise_tax"))),
			"smallest_currency_fraction_minor": 0, "passes": 1},
		"price_state_version": common.config_version(),
		"offers": offers,
		"coupon": {"coupon_code": doc.get("coupon_code"), "pricing_rule": frappe.db.get_value("Coupon Code", doc.coupon_code, "pricing_rule")
			if doc.get("coupon_code") else None, "applied": any(e["ref_id"].startswith("coupon:") and e["amount_minor"] > 0 for e in effects)} if doc.get("coupon_code") else None,
		"loyalty": loyalty,
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def price_preview(lines=None, pos_profile: str | None = None, customer: str | None = None, posting_date: str | None = None,
	additional_discount_pct=None, additional_discount_amount_minor=None, apply_discount_on: str | None = None,
	extensions=None, supervisor_token: str | None = None, coupon_code: str | None = None,
	redeem_loyalty_points: bool = False, loyalty_points=None, sales_team=None, sales_partner: str | None = None,
	project: str | None = None, cost_center: str | None = None):
	"""Server-authoritative cart: prices, pricing rules, free items, taxes, rounding, coupon, loyalty. The bill's sales
	team, partner, project and cost center are checked as submit_sale checks them."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	lines = common.parse(lines)
	profile = _profile(pos_profile)
	cart = {"lines": lines, "customer": customer, "additional_discount_pct": additional_discount_pct,
		"additional_discount_amount_minor": additional_discount_amount_minor, "apply_discount_on": apply_discount_on,
		"coupon_code": coupon_code, "redeem_loyalty_points": bool(redeem_loyalty_points), "loyalty_points": loyalty_points,
		"sales_team": sales_team, "sales_partner": sales_partner, "project": project, "cost_center": cost_center}
	try:
		powered = bool(identity.peek_approval(supervisor_token, "sale_override")) or (is_sup and identity.role_approval_compat())
		doc = cartbuild.build_invoice(cart, profile, {"customer": customer}, powered, for_preview=True)
	except DayBoxError:
		raise
	except frappe.ValidationError as e:
		map_native(e)
	frappe.db.rollback()  # nothing to keep; also drops the Customer row lock of a redemption check
	return preview_result(doc, cart)


def _coupon_fail(reason, message, **d):
	fail("ValidationFailed", message, reason=reason, **d)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def coupon_check(coupon_code: str, customer: str, pos_profile: str | None = None):
	"""Validate a coupon before it is applied (R1 section 5.1): found by name or printed code, validity
	window, use count, gift-card customer, linked pricing rule enabled and coupon based. Does not apply it."""
	common.require_cashier()
	if not isinstance(coupon_code, str) or not coupon_code.strip():
		fail("ValidationFailed", "coupon_code is required", reason="coupon_code")
	profile = _profile(pos_profile)
	common.profile_customer(profile, customer)
	name = cartbuild.resolve_coupon(coupon_code.strip())
	c = frappe.get_doc("Coupon Code", name)
	today = getdate()
	if c.valid_from and getdate(c.valid_from) > today:
		_coupon_fail("coupon_not_started", "This coupon is not valid yet", coupon_code=name, valid_from=str(c.valid_from))
	if c.valid_upto and getdate(c.valid_upto) < today:
		_coupon_fail("coupon_expired", "This coupon has expired", coupon_code=name, valid_upto=str(c.valid_upto))
	if cint(c.maximum_use) and cint(c.used) >= cint(c.maximum_use):
		_coupon_fail("coupon_used_up", "This coupon is no longer valid", coupon_code=name)
	if c.coupon_type == "Gift Card" and c.customer and c.customer != customer:
		_coupon_fail("coupon_customer", "This gift card cannot be used by this customer", coupon_code=name)
	rule = frappe.db.get_value("Pricing Rule", c.pricing_rule, ["disable", "coupon_code_based", "valid_from", "valid_upto", "selling"], as_dict=True)
	if not rule or rule.disable or not rule.coupon_code_based or not cint(rule.selling):
		_coupon_fail("coupon_rule", "The coupon's pricing rule is not active", coupon_code=name, pricing_rule=c.pricing_rule)
	for lim, bad in ((rule.valid_from, lambda d: getdate(d) > today), (rule.valid_upto, lambda d: getdate(d) < today)):
		if lim and bad(lim):
			_coupon_fail("coupon_rule", "The coupon's pricing rule is outside its dates", coupon_code=name, pricing_rule=c.pricing_rule)
	return {
		"meta": common.meta(), "coupon_code": name, "printed_code": c.coupon_code, "coupon_type": c.coupon_type,
		"pricing_rule": c.pricing_rule, "valid_from": str(c.valid_from) if c.valid_from else None,
		"valid_upto": str(c.valid_upto) if c.valid_upto else None,
		"remaining_uses": (cint(c.maximum_use) - cint(c.used)) if cint(c.maximum_use) else None,
		"customer_bound": bool(c.customer),
	}


# ---- DBX-37 price_check, DBX-38 loyalty_preview ------------------------------------------------------------------


def _stock_hint(item_code, profile):
	"""``(stock label, qty)``: out when nothing is left, low at or below ``daybox_low_stock_qty`` (default 5)."""
	qty = flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": profile.warehouse}, "actual_qty") or 0)
	low = flt(frappe.conf.get("daybox_low_stock_qty") or 5)
	return ("out" if qty <= 0 else "low" if qty <= low else "in_stock"), qty


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def price_check(code: str, customer: str | None = None, pos_profile: str | None = None):
	"""DBX-37: read-only price check of a barcode (a weighed or price-embedded label included, parsed with the tenant rules) or an item
	code: the unit price for this customer after pricing rules, the UOM and its factor, the offer that set the price, a stock hint."""
	from daybox_adapter.api import barcode

	common.require_cashier()
	if not isinstance(code, str) or not code.strip() or len(code) > 140:
		fail("ValidationFailed", "code is required (at most 140 characters)", reason="code")
	profile = _profile(pos_profile)
	item_code, uom, scan = barcode.resolve_item(code.strip())
	if not item_code:
		fail("ItemNotFound", f"No item for {code}", scanned=code)
	item = frappe.get_cached_doc("Item", item_code)
	groups = cartbuild.profile_item_groups(profile)
	if item.disabled or not item.is_sales_item or item.has_variants or (groups and item.item_group not in groups):
		fail("NotAnItem", f"Item {item_code} cannot be sold on this POS Profile", item_code=item_code)
	uom = uom or item.sales_uom or item.stock_uom
	_, factor = cartbuild._unit_conversion(item, uom)
	try:
		doc = cartbuild.build_invoice({"lines": [{"line_id": "pc", "item_code": item_code, "qty": 1, "uom": uom}], "customer": customer}, profile,
			{"customer": customer}, False, for_preview=True)
	except DayBoxError:
		raise
	except frappe.ValidationError as e:
		map_native(e)
	row = doc.items[0]
	rules = cartbuild._row_rules(row)
	frappe.db.rollback()
	stock, qty = _stock_hint(item_code, profile)
	out = {"meta": common.meta(), "item_code": item_code, "item_name": item.item_name, "price_minor": common.to_minor(row.rate), "uom": uom,
		"uom_factor_milli": int(round(flt(factor) * 1000)), "offer": rules[0] if rules else None, "stock": stock, "stock_qty": qty}
	if scan:
		out["measure"] = {"kind": scan["kind"], "price_minor" if scan["kind"] == "price" else "qty_milli": scan["value"]}
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def loyalty_preview(customer: str, payable_minor: int, redeem_points: int = 0, pos_profile: str | None = None):
	"""DBX-38: what redeeming ``redeem_points`` is worth and what a sale of ``payable_minor`` would earn, from the customer's native
	loyalty programme. Read only: nothing is locked or written (the sale re-checks the balance under the Customer row lock)."""
	common.require_cashier()
	if not isinstance(customer, str) or not frappe.db.exists("Customer", customer):
		fail("ValidationFailed", "Unknown customer", reason="customer")
	payable = common.minor(payable_minor, "payable_minor", minimum=0)
	redeem = common.minor(redeem_points or 0, "redeem_points", minimum=0)
	profile = _profile(pos_profile)
	if common.loyalty_provider() != "erpnext_native":
		fail("ValidationFailed", "Loyalty is handled by another provider on this site", reason="loyalty_provider", provider=common.loyalty_provider())
	common.profile_customer(profile, customer)
	program = frappe.db.get_value("Customer", customer, "loyalty_program")
	if not program:
		fail("ValidationFailed", "Customer is not in a loyalty program", reason="no_loyalty_program", customer=customer)
	from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_program_details_with_points

	total = common.to_money(payable)
	with common.elevated():  # native reads Customer and Loyalty Point Entry under the caller's permissions
		det = get_loyalty_program_details_with_points(customer, program, company=profile.company, silent=True) or {}
	balance = cint(det.get("loyalty_points"))
	conv = flt(det.get("conversion_factor"))
	# ERPNext's own test (validate_loyalty_points): the unrounded points * factor against the payable, so a value that
	# rounds down onto the payable is still too much (0.333 * 3 = 0.999 fits 1.00, 3 * 0.1 = 0.30000000000000004 not 0.30)
	max_points = min(balance, int(total / conv)) if conv else 0
	while max_points > 0 and max_points * conv > total:
		max_points -= 1
	max_points = max(0, max_points)
	if redeem > balance:
		fail("ValidationFailed", f"The customer has {balance} points", reason="loyalty_redeem", balance_points=balance)
	if redeem and redeem * conv > total:
		fail("ValidationFailed", "You can't redeem Loyalty Points having more value than the Total Amount.", reason="loyalty_redeem",
			max_redeem_points=max_points)
	# the points the sale earns, as make_loyalty_point_entry books them at submit: on the total less the redeemed value
	# (whole units, as ERPNext truncates it), the tier picked with that amount
	current = total - cint(redeem * conv)
	with common.elevated():
		tier = get_loyalty_program_details_with_points(customer, program, company=profile.company, silent=True,
			current_transaction_amount=current) or {}
	collection = flt(tier.get("collection_factor")) or 1.0
	return {"meta": common.meta(), "balance_points": balance, "redeem_points": redeem, "redeem_value_minor": common.to_minor(flt(redeem * conv, common.precision())),
		"max_redeem_points": max_points, "earn_points": max(0, cint(current / collection))}
