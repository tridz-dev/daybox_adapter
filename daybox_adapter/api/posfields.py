# SPDX-License-Identifier: GPL-3.0-only
"""POS Settings custom invoice fields (POS Field) and item search fields (POS Search Fields), plus the profile-driven
pay-later and write-off settings (parity 01)."""

import frappe
from frappe.utils import cint, flt

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail

SI = "Sales Invoice"
# field types the till can take as typed input; anything else (Table, Attach, HTML ...) is never published or written
# Standard Sales Invoice fields a cashier may fill through a POS Field. Anything else that is not a custom field (money,
# discounts, accounts, stock, returns, child tables ...) is never published nor written, whatever POS Settings lists.
SAFE_STANDARD = frozenset({"po_no", "po_date", "remarks"})
INPUT_TYPES = ("Data", "Small Text", "Text", "Long Text", "Int", "Float", "Currency", "Percent", "Check", "Date",
	"Datetime", "Time", "Select", "Link", "Phone")


def invoice_fields() -> list:
	"""POS Settings.invoice_fields as the bootstrap ``settings.invoice_fields`` schema. A row whose fieldname is not a
	Sales Invoice field, or whose type is not an input type, is dropped (ERPNext reads it from the POS Invoice meta)."""
	meta = frappe.get_meta(SI)
	out = []
	for r in frappe.get_all("POS Field", filters={"parent": "POS Settings", "parenttype": "POS Settings"},
		fields=["fieldname", "label", "fieldtype", "options", "default_value", "reqd", "read_only"], order_by="idx"):
		df = meta.get_field(r.fieldname) if r.fieldname else None
		ftype = r.fieldtype or (df.fieldtype if df else None)
		if not df or ftype not in INPUT_TYPES or df.fieldtype not in INPUT_TYPES or not cashier_settable(df):
			continue
		out.append({"fieldname": r.fieldname, "label": r.label or df.label or r.fieldname, "fieldtype": ftype,
			"options": r.options if r.options is not None else df.options, "default_value": r.default_value,
			"reqd": bool(cint(r.reqd)), "read_only": bool(cint(r.read_only))})
	return out


def cashier_settable(df) -> bool:
	"""A POS Field may target a custom field or one of ``SAFE_STANDARD``; never a standard money/accounting/stock field."""
	return bool(df.get("is_custom_field")) or df.fieldname in SAFE_STANDARD


def apply_invoice_fields(doc, values) -> dict:
	"""Write the cashier's POS Field values to ``doc`` (see ``check_invoice_fields``). Returns what was written."""
	written = check_invoice_fields(values)
	for name, v in written.items():
		doc.set(name, v)
	return written


def check_invoice_fields(values) -> dict:
	"""Validate the cashier's POS Field values without touching an invoice (called before the invoice is built). Unknown,
	not cashier-settable or read-only fields are refused; a required field with no value (and no default) is refused with
	reason ``invoice_field_required``. Returns ``{fieldname: typed value}`` to write."""
	values = common.parse(values) or {}
	if not isinstance(values, dict):
		fail("ValidationFailed", "invoice_fields must be an object", reason="malformed")
	schema = {f["fieldname"]: f for f in invoice_fields()}
	unknown = sorted(k for k in values if k not in schema)
	if unknown:
		fail("ValidationFailed", "Not a POS invoice field", reason="invoice_field_unknown", fields=unknown)
	written = {}
	for name, f in schema.items():
		v = values.get(name)
		if f["read_only"] and v not in (None, "") and str(v) != str(f["default_value"] or ""):
			fail("ValidationFailed", f"{f['label']} is read-only", reason="invoice_field_read_only", field=name)
		if v in (None, ""):
			v = f["default_value"]
		if f["fieldtype"] == "Select" and v not in (None, "") and f["options"]:
			if str(v) not in [o for o in (f["options"] or "").split("\n")]:
				fail("ValidationFailed", f"{f['label']}: {v} is not an option", reason="invoice_field_option", field=name)
		if f["reqd"] and (v in (None, "") or (f["fieldtype"] == "Check" and not cint(v))):
			fail("ValidationFailed", f"{f['label']} is required", reason="invoice_field_required", field=name)
		if v in (None, ""):
			continue
		if f["fieldtype"] == "Link" and f["options"] and not frappe.db.exists(f["options"], v):
			fail("ValidationFailed", f"{f['label']}: {f['options']} {v} not found", reason="invoice_field_link", field=name)
		if f["fieldtype"] in ("Int", "Check"):
			v = cint(v)
		elif f["fieldtype"] in ("Float", "Currency", "Percent"):
			v = flt(v)
		written[name] = v
	return written


COST_MARKERS = ("valuation", "purchase_rate", "cost", "margin", "last_purchase")


def is_cost_field(fieldname) -> bool:
	"""Buying-side columns (valuation, last purchase rate, cost, margin) are never shipped to a till."""
	n = (fieldname or "").lower()
	return any(m in n for m in COST_MARKERS)


def search_fields() -> list:
	"""POS Settings.pos_search_fields: Item columns item search also matches (ERPNext ``point_of_sale.get_items``).
	Cost and valuation columns are dropped: the values reach every till (catalogue search_fields) and the search SQL."""
	meta = frappe.get_meta("Item")
	out = []
	for r in frappe.get_all("POS Search Fields", filters={"parent": "POS Settings", "parenttype": "POS Settings"},
		fields=["fieldname", "field"], order_by="idx"):
		if r.fieldname and not is_cost_field(r.fieldname) and meta.get_field(r.fieldname) and frappe.db.has_column("Item", r.fieldname):
			out.append({"fieldname": r.fieldname, "label": r.field or r.fieldname})
	return out


def search_values(item_rows) -> dict:
	"""{item_code: {fieldname: value}} for the configured search fields (empty values dropped)."""
	names = [r.name for r in item_rows]
	cols = [f["fieldname"] for f in search_fields()]
	if not names or not cols:
		return {}
	rows = frappe.get_all("Item", filters={"name": ["in", names]}, fields=["name", *cols])
	return {r.name: {c: str(r.get(c)) for c in cols if r.get(c) not in (None, "")} for r in rows}


# ---- pay later and write-off: profile first, tenant site config as an override ----


def pay_later_allowed(profile) -> bool:
	"""``daybox_pay_later`` in site config, when set (0 or 1), overrides the POS Profile's allow_partial_payment."""
	conf = frappe.conf.get("daybox_pay_later")
	if conf is not None and conf != "":
		return bool(cint(conf))
	return bool(cint(profile.get("allow_partial_payment")))


def write_off_limit_minor(profile=None) -> int:
	"""Most a cashier may write off without a supervisor. ``daybox_write_off_limit_minor`` (site config or the profile's
	``daybox_limits``) when set; otherwise the POS Profile's write_off_limit, but only when the site opts in with
	``daybox_write_off_use_profile = 1``. Default off: 0, every write-off needs a supervisor (DEVIATIONS, "Write-off limit from the POS Profile is opt-in")."""
	from daybox_adapter.api import limits

	conf = limits.get("write_off_limit_minor", None, profile)
	if conf is not None and conf != "":
		return cint(conf)
	if profile and cint(frappe.conf.get("daybox_write_off_use_profile") or 0):
		return common.to_minor(flt(profile.get("write_off_limit")))
	return 0


def default_profile(user: str | None = None) -> str | None:
	"""The enabled POS Profile where ``user`` is flagged default in applicable_for_users (ERPNext ``get_pos_profile``)."""
	user = user or frappe.session.user
	rows = frappe.db.sql(
		"select p.name from `tabPOS Profile` p join `tabPOS Profile User` u on u.parent = p.name "
		"where u.user = %s and u.`default` = 1 and p.disabled = 0 order by p.name limit 1", (user,))
	return rows[0][0] if rows else None


def profile_print(profile) -> dict:
	return {"print_format": profile.get("print_format"), "letter_head": profile.get("letter_head"),
		"select_print_heading": profile.get("select_print_heading"), "tc_name": profile.get("tc_name")}
