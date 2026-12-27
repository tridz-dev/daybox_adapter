# SPDX-License-Identifier: GPL-3.0-only
"""Variable-measure barcodes (GS1 prefixes 20 to 29) re-parsed on the server: a port of ``daybox-core/src/barcode.rs``.

The rules are tenant configuration (site config ``daybox_barcode_rules``, a list of
``{prefix, item_digits, value_digits, inner_check_weights|null, final_check, kind: price|quantity|count, multiplier}``), sent to the till in
``bootstrap.pos.barcode_rules``. Layout: ``prefix | item | [inner check] | value | [EAN check]``. A code that matches no rule (prefix and
length) is an ordinary item barcode; one that matches a rule and fails a check digit is refused, never sold on a guess.
"""

import frappe
from frappe.utils import cint

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail

MAX_AMOUNT = 10**13  # the same ceiling as daybox-core money (minor units)
DEFAULT_VOID_REASONS = ["customer_changed_mind", "wrong_item", "cashier_error", "price_dispute", "other"]


def _conf(key, default):
	v = frappe.conf.get(key)
	return default if v is None else v


def rules() -> list:
	out = []
	for r in _conf("daybox_barcode_rules", None) or []:
		out.append({
			"prefix": str(r.get("prefix") or ""), "item_digits": cint(r.get("item_digits")), "value_digits": cint(r.get("value_digits")),
			"inner_check_weights": [cint(w) for w in r["inner_check_weights"]] if r.get("inner_check_weights") else None,
			"final_check": bool(r.get("final_check")), "kind": r.get("kind") or "quantity", "multiplier": cint(r.get("multiplier") or 1),
		})
	return out


def _total_len(r) -> int:
	return len(r["prefix"]) + r["item_digits"] + (1 if r["inner_check_weights"] else 0) + r["value_digits"] + (1 if r["final_check"] else 0)


def rules_problem(allow_ean8=False):
	"""Why the configured rules are unusable (None when fine): the same checks as ``BarcodeRules::validate``."""
	rs = rules()
	for i, r in enumerate(rs):
		if not r["prefix"] or not r["prefix"].isdigit():
			return f"barcode rule {i}: prefix must be one or more digits"
		if r["item_digits"] < 1:
			return f"barcode rule {i}: item_digits must be at least 1"
		if not 1 <= r["value_digits"] <= 18:
			return f"barcode rule {i}: value_digits must be 1 to 18"
		if r["multiplier"] <= 0:
			return f"barcode rule {i}: multiplier must be positive"
		if r["kind"] not in ("price", "quantity", "count"):
			return f"barcode rule {i}: kind must be price, quantity or count"
		if _total_len(r) == 8 and not allow_ean8:
			return f"barcode rule {i}: a rule of 8 digits collides with EAN-8 retail codes"
		for j, o in enumerate(rs[i + 1:], start=i + 1):
			if _total_len(o) == _total_len(r) and o["prefix"] == r["prefix"]:
				return f"barcode rules {i} and {j}: same prefix and length"
	return None


def pos_settings(profile=None) -> dict:
	"""``bootstrap.pos``: the settings the till enforces before it asks the server (the server re-checks every one)."""
	from daybox_adapter.api import cartbuild, identity, limits

	over = limits.get("void_approval_over_minor", None, profile)
	ratio = _conf("daybox_min_embedded_ratio_bp", None)
	return {
		"bill_discount_max_bp": int(round(cartbuild.max_bill_pct(profile) * 100)),
		"bill_discount_hard_cap_bp": int(round(cartbuild.supervisor_pct(profile) * 100)),
		"void_reasons": list(_conf("daybox_void_reasons", None) or DEFAULT_VOID_REASONS),
		"void_approval_over_minor": cint(over) if over is not None else None,
		"barcode_rules": [{"prefix": r["prefix"], "item_digits": r["item_digits"], "value_digits": r["value_digits"],
			"inner_check_weights": r["inner_check_weights"], "final_check": r["final_check"], "kind": r["kind"], "multiplier": r["multiplier"]}
			for r in rules()],
		"min_embedded_price": cint(_conf("daybox_min_embedded_price", 0)),
		"min_embedded_ratio_bp": cint(ratio) if ratio is not None else None,
		"duplicate_label": "allow" if str(_conf("daybox_duplicate_label", "refuse")) == "allow" else "refuse",
		"allow_ean8_rules": bool(cint(_conf("daybox_allow_ean8_rules", 0))),
		"require_server_approval": True,  # this adapter verifies supervisor tokens (supervisor_approve, bill_void)
		"rules_problem": rules_problem(bool(cint(_conf("daybox_allow_ean8_rules", 0)))),
		"session_required": identity.status()["session_required"],
	}


def gs1_check_digit(data: str) -> int:
	s = sum(int(ch) * (3 if i % 2 == 0 else 1) for i, ch in enumerate(reversed(data)))
	return (10 - s % 10) % 10


def gs1_valid(code: str) -> bool:
	return len(code) >= 2 and code.isdigit() and int(code[-1]) == gs1_check_digit(code[:-1])


def _inner_check(value: str, weights) -> int:
	s = sum(int(ch) * weights[i % len(weights)] for i, ch in enumerate(value))
	return (10 - s % 10) % 10


def parse(code: str):
	"""None for an ordinary barcode; else ``{item, lookup_key, kind, value}`` where for ``price`` ``value`` is the line total in minor units
	and for ``quantity`` and ``count`` it is the quantity in thousandths. Refuses (ValidationFailed, ``reason`` barcode_*) a
	check-digit failure, a zero or out-of-range value."""
	matching = [r for r in rules() if code.isdigit() and code.startswith(r["prefix"]) and len(code) == _total_len(r)]
	if not matching:
		return None
	r = max(matching, key=lambda x: len(x["prefix"]))
	if r["final_check"] and not gs1_valid(code):
		fail("ValidationFailed", "barcode: check digit does not match, rescan", reason="barcode_check_digit")
	at = len(r["prefix"])
	item = code[at:at + r["item_digits"]]
	at += r["item_digits"]
	inner = None
	if r["inner_check_weights"]:
		inner = int(code[at])
		at += 1
	value = code[at:at + r["value_digits"]]
	if r["inner_check_weights"] and _inner_check(value, r["inner_check_weights"]) != inner:
		fail("ValidationFailed", "barcode: price or weight check digit does not match, rescan", reason="barcode_inner_check")
	v = int(value)
	if v == 0:
		fail("ValidationFailed", "barcode: no weight or price in the code", reason="barcode_zero")
	scaled = v * r["multiplier"] * (1000 if r["kind"] == "count" else 1)
	if scaled <= 0 or (r["kind"] == "price" and scaled > MAX_AMOUNT) or scaled > 2**63 - 1:
		fail("ValidationFailed", "barcode: value out of range", reason="barcode_range")
	key = r["prefix"] + item
	body = _total_len(r) - (1 if r["final_check"] else 0)
	key += "0" * (body - len(key))
	if r["final_check"]:
		key += str(gs1_check_digit(key))
	return {"item": item, "lookup_key": key, "kind": r["kind"], "value": scaled, "code": code}


def resolve_item(code: str):
	"""(item_code, uom, scan) of a scanned code or item code: a variable label through its catalogue key, a plain barcode through Item
	Barcode, else the item code itself; (None, None, scan) when nothing matches."""
	scan = parse(code)
	key = scan["lookup_key"] if scan else code
	row = frappe.db.get_value("Item Barcode", {"barcode": key}, ["parent", "uom"], as_dict=True)
	if row:
		return row.parent, row.uom, scan
	if not scan and frappe.db.exists("Item", code):
		return code, None, None
	return None, None, scan


def verify_cart(lines) -> dict:
	"""Re-parse every line's ``barcode``: {line index: scan} for variable labels. Refuses a code that does not belong to the line's item,
	a weighed or counted quantity that is not the label's, a price label not sold as one unit at the label's price, a price at or
	below zero or below the tenant floor, and the same label twice (policy ``refuse``)."""
	out, seen = {}, set()
	if not isinstance(lines, list):
		return out
	cfg = pos_settings()
	for i, ln in enumerate(lines):
		code = ln.get("barcode") if isinstance(ln, dict) else None
		if code in (None, ""):
			continue
		if not isinstance(code, str) or len(code) > 64:
			fail("ValidationFailed", "barcode must be a string of at most 64 characters", reason="barcode", line_index=i)
		item_code = ln.get("item_code")
		scan = parse(code)
		if not scan:
			if code != item_code and not frappe.db.exists("Item Barcode", {"barcode": code, "parent": item_code}):
				fail("ValidationFailed", "The barcode does not belong to the line's item", reason="barcode_item", line_index=i, item_code=item_code)
			continue
		owner = frappe.db.get_value("Item Barcode", {"barcode": scan["lookup_key"]}, "parent")
		if owner != item_code:
			fail("ValidationFailed", "The label's item is not the line's item", reason="barcode_item", line_index=i, item_code=item_code,
				label_item=owner)
		if code in seen and cfg["duplicate_label"] == "refuse":
			fail("ValidationFailed", "this label is already in the cart", reason="duplicate_label", line_index=i)
		seen.add(code)
		qty = common.number(ln.get("qty"), "qty", minimum=0, exclusive_min=True)
		if scan["kind"] == "price":
			price = scan["value"]
			if abs(qty - 1) > 1e-9:
				fail("ValidationFailed", "A price label is sold as one unit", reason="barcode_qty", line_index=i, qty=qty)
			if ln.get("rate_minor") is None or cint(ln["rate_minor"]) != price:
				fail("ValidationFailed", "A price label's line is priced at the label's price", reason="barcode_price", line_index=i,
					label_price_minor=price, rate_minor=ln.get("rate_minor"))
			if price <= 0 or price < cfg["min_embedded_price"]:
				fail("ValidationFailed", "The label's price is below the allowed minimum", reason="barcode_price_floor", line_index=i,
					label_price_minor=price, min_embedded_price=cfg["min_embedded_price"])
		elif abs(qty * 1000 - scan["value"]) > 1e-6:
			fail("ValidationFailed", "The quantity is not the label's", reason="barcode_qty", line_index=i, qty=qty, label_qty_milli=scan["value"])
		out[i] = scan
	return out


def check_price_ratio(scan, list_rate_minor, index=None):
	"""A price label whose price is below ``min_embedded_ratio_bp`` of the item's list price is refused."""
	ratio = pos_settings()["min_embedded_ratio_bp"]
	if ratio is not None and list_rate_minor and scan["value"] * 10_000 < ratio * list_rate_minor:
		fail("ValidationFailed", "The label's price is too far below the item's price", reason="barcode_price_ratio", line_index=index,
			label_price_minor=scan["value"], list_rate_minor=list_rate_minor, min_embedded_ratio_bp=ratio)
