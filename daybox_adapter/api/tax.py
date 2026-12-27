# SPDX-License-Identifier: GPL-3.0-only
"""Receipt tax payload: a country-independent core plus optional regional providers.

``core(doc)`` -> receipt key ``tax``: built only from the invoice's own data (tax rows, item-wise detail, totals, tax ids,
currency); labels come from the tax rows, never a fixed "GST"/"VAT". ``regional(doc)`` -> receipt key ``regional`` (omitted when
empty): a list of ``{"provider", "lines": [{"label","value"}], "qr"?, "data"?}`` from providers chosen by company country or installed
app (India, GCC, EU, US/Canada) plus a generic extra-lines hook (invoice field ``daybox_receipt_extra_lines`` or site config
``daybox_receipt_extra_lines``). A provider that has nothing to say, or raises, contributes nothing: a receipt never fails on it."""

import base64
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import flt, get_datetime, get_system_timezone

from daybox_adapter.api import common

GCC = {"United Arab Emirates", "Saudi Arabia", "Bahrain", "Oman", "Kuwait", "Qatar"}
EU = {"Austria", "Belgium", "Bulgaria", "Croatia", "Cyprus", "Czech Republic", "Czechia", "Denmark", "Estonia", "Finland", "France",
	"Germany", "Greece", "Hungary", "Ireland", "Italy", "Latvia", "Lithuania", "Luxembourg", "Malta", "Netherlands", "Poland",
	"Portugal", "Romania", "Slovakia", "Slovenia", "Spain", "Sweden"}
US_CA = {"United States", "Canada"}


def _m(v):
	return common.to_minor(flt(v))


def _company(doc) -> dict:
	"""Seam: ``{"name", "country", "tax_id"}`` of the invoice's company."""
	c = frappe.get_cached_doc("Company", doc.company)
	return {"name": c.company_name or c.name, "country": c.country, "tax_id": c.tax_id}


def _currency(code) -> dict:
	"""Seam: symbol and number format of the invoice currency (the System Settings format when the currency has none)."""
	sym, fmt = (frappe.db.get_value("Currency", code, ["symbol", "number_format"]) or (None, None)) if code else (None, None)
	return {"code": code, "symbol": sym or code, "number_format": fmt or frappe.db.get_single_value("System Settings", "number_format")}


def _signed(row, amount):
	return -abs(amount) if (row.get("add_deduct_tax") or "Add") == "Deduct" else amount


def _row_amount(t):
	v = t.get("tax_amount_after_discount_amount")
	return flt(v if v is not None else t.get("tax_amount"))


def _key(row, n):
	"""Identity of a child row: its name once saved, else its position (an unsaved draft)."""
	return row.get("name") or f"#{row.get('idx') or n + 1}"


def _raw_item_tax(doc, items, rows):
	"""``{(item_key, tax_key): (rate, amount in the invoice currency, signed)}`` from what ERPNext stored.

	v16 keeps a child table ``item_wise_tax_details`` (item_row, tax_row = row names; amount in the company currency, signed
	for Deduct; verified on the test bench cmp/dbxr-pos); an unsaved document still has ``_item_wise_tax_details`` (item, tax
	objects). Older versions keep a JSON ``item_wise_tax_detail`` per tax row keyed by item_code, which is split over the rows
	of that item by net amount."""
	conv = flt(doc.get("conversion_rate")) or 1.0
	ikeys = {id(i): _key(i, n) for n, i in enumerate(items)}
	tkeys = {id(t): _key(t, n) for n, t in enumerate(rows)}
	out = {}
	table = doc.get("item_wise_tax_details") or []
	if table:
		for d in table:
			k = (d.get("item_row"), d.get("tax_row"))
			r, a = out.get(k, (0.0, 0.0))
			out[k] = (flt(d.get("rate")), a + flt(d.get("amount")) / conv)
		return out
	draft = doc.get("_item_wise_tax_details") or []
	if draft:
		for d in draft:
			if id(d.get("item")) in ikeys and id(d.get("tax")) in tkeys:
				k = (ikeys[id(d["item"])], tkeys[id(d["tax"])])
				out[k] = (flt(d.get("rate")), out.get(k, (0, 0.0))[1] + flt(d.get("amount")) / conv)
		return out
	by_code = {}
	for i in items:
		by_code.setdefault(i.get("item_code"), []).append(i)
	for t in rows:
		try:
			detail = json.loads(t.get("item_wise_tax_detail") or "{}")
		except (TypeError, ValueError):
			detail = {}
		for code, v in (detail or {}).items():
			rate, amt = (list(v) + [0, 0])[:2] if isinstance(v, list) else (0, 0)
			group = by_code.get(code) or []
			weight = sum(abs(flt(i.get("net_amount"))) for i in group)
			for i in group:
				share = abs(flt(i.get("net_amount"))) / weight if weight else 1 / len(group)
				out[(ikeys[id(i)], tkeys[id(t)])] = (flt(rate), _signed(t, flt(amt)) * share)
	return out


def _item_taxes(doc, items, rows, taxes):
	"""Per item row: ``{account_head: {"rate", "amount_minor"}}``. Within each tax row the minor amounts are reconciled so
	they add up to the row's own ``amount_minor`` (rounding and currency conversion go to the largest line; a row ERPNext
	left without item detail is spread by net amount), so the lines always sum to ``total_tax_minor``."""
	raw = _raw_item_tax(doc, items, rows)
	ikeys = [_key(i, n) for n, i in enumerate(items)]
	per = [dict() for _ in items]
	for n, t in enumerate(rows):
		tk, target = _key(t, n), taxes[n]["amount_minor"]
		vals = [raw.get((ik, tk)) for ik in ikeys]
		if not any(v is not None for v in vals):
			weight = sum(abs(flt(i.get("net_amount"))) for i in items)
			if not target or not items:
				continue
			vals = [(flt(t.get("rate")), target * (abs(flt(i.get("net_amount"))) / weight if weight else 1 / len(items))) for i in items]
			mins = [round(v[1]) for v in vals]  # already in minor units
		else:
			mins = [_m(v[1]) if v is not None else 0 for v in vals]
		diff = target - sum(mins)
		if diff and items:
			j = max(range(len(items)), key=lambda x: abs(mins[x]))
			mins[j] += diff
		for x, v in enumerate(vals):
			if v is None and not mins[x]:
				continue
			head = t.get("account_head")
			prev = per[x].get(head)
			per[x][head] = {"rate": v[0] if v else flt(t.get("rate")), "amount_minor": mins[x] + (prev["amount_minor"] if prev else 0)}
	return per


def core(doc) -> dict:
	rows = [t for t in doc.get("taxes") or []]
	items = list(doc.get("items") or [])
	taxes = [{"description": t.get("description") or t.get("account_head"), "account_head": t.get("account_head"),
		"charge_type": t.get("charge_type"), "rate": flt(t.get("rate")), "amount_minor": _m(_signed(t, _row_amount(t))),
		"included_in_print_rate": bool(t.get("included_in_print_rate")), "deducted": (t.get("add_deduct_tax") or "Add") == "Deduct"}
		for t in rows]
	lines = []
	for n, (i, det) in enumerate(zip(items, _item_taxes(doc, items, rows, taxes))):
		total = sum(d["amount_minor"] for d in det.values())
		# zero-rated or exempt: the bill taxes something but this line carries no tax
		lines.append({"item_code": i.get("item_code"), "row": i.get("name"), "idx": i.get("idx") or n + 1, "taxes": det, "tax_minor": total,
			"taxable": bool(rows) and total != 0, "zero_rated": bool(rows) and total == 0})
	comp = _company(doc)
	return {
		"taxes": taxes, "items": lines,
		"inclusive": any(t["included_in_print_rate"] for t in taxes),
		"total_tax_minor": sum(t["amount_minor"] for t in taxes),
		"net_total_minor": _m(doc.get("net_total")), "grand_total_minor": _m(doc.get("grand_total")),
		"rounding_adjustment_minor": _m(doc.get("rounding_adjustment")), "rounded_total_minor": _m(doc.get("rounded_total") or doc.get("grand_total")),
		"company_tax_id": comp.get("tax_id"), "customer_tax_id": doc.get("tax_id"), "tax_category": doc.get("tax_category"),
		"tax_id_label": frappe.conf.get("daybox_tax_id_label") or "Tax ID",
		"currency": _currency(doc.get("currency")),
	}


# ---- regional providers ------------------------------------------------------------------------


def _line(label, value):
	return {"label": label, "value": str(value)} if value not in (None, "") else None


def _clean(lines):
	return [x for x in lines if x]


def india(doc, comp, tax):
	if "india_compliance" not in frappe.get_installed_apps():
		return None
	hsn = {}
	for i in doc.get("items") or []:
		r = hsn.setdefault(i.get("gst_hsn_code") or "-", {"hsn": i.get("gst_hsn_code") or "-", "qty": 0.0, "taxable_minor": 0, "cgst_minor": 0,
			"sgst_minor": 0, "igst_minor": 0, "cess_minor": 0})
		r["qty"] += flt(i.get("qty"))
		r["taxable_minor"] += _m(i.get("taxable_value") if i.get("taxable_value") is not None else i.get("net_amount"))
		for k in ("cgst", "sgst", "igst", "cess"):
			r[f"{k}_minor"] += _m(i.get(f"{k}_amount"))
	for r in hsn.values():
		r["tax_minor"] = sum(r[f"{k}_minor"] for k in ("cgst", "sgst", "igst", "cess"))
	company_gstin = doc.get("company_gstin") or (frappe.db.get_value("Company", doc.company, "gstin") if frappe.get_meta("Company").has_field("gstin") else None)
	lines = _clean([_line("GSTIN", company_gstin), _line("Customer GSTIN", doc.get("billing_address_gstin") or doc.get("customer_gstin")),
		_line("Place of supply", doc.get("place_of_supply")), _line("IRN", doc.get("irn")), _line("Ack No", doc.get("ack_no"))])
	out = {"provider": "india_gst", "lines": lines, "data": {"hsn_summary": sorted(hsn.values(), key=lambda r: r["hsn"]), "gst_category": doc.get("gst_category")}}
	if doc.get("signed_qr_code"):
		out["qr"] = {"format": "einvoice_signed", "payload": doc.get("signed_qr_code")}
	return out


class QrOmitted(ValueError):
	"""The QR cannot be built faithfully; the reason is logged and published in ``data.qr_omitted``."""


def _tlv(*vals):
	"""ZATCA phase 1 TLV (tag and length one byte each, UTF-8 values), base64. A value over 255 bytes cannot be encoded:
	it is never truncated (a cut name or a cut UTF-8 sequence would be a wrong QR); ``QrOmitted`` is raised instead."""
	b = b""
	for n, v in enumerate(vals, 1):
		raw = str(v).encode()
		if len(raw) > 255:
			raise QrOmitted(f"tlv_value_too_long:tag{n}:{len(raw)}")
		b += bytes([n, len(raw)]) + raw
	return base64.b64encode(b).decode()


def _timezone(doc):
	"""Timezone of the posting time: site config ``daybox_timezone`` (the company's), else the System Settings one."""
	return frappe.conf.get("daybox_timezone") or get_system_timezone() or "UTC"


def zatca_timestamp(doc) -> str:
	"""ISO 8601 UTC (``...Z``) of the invoice posting date and time, which ERPNext keeps in local time."""
	local = get_datetime(f"{doc.get('posting_date')} {doc.get('posting_time') or '00:00:00'}")
	if not isinstance(local, datetime):
		raise QrOmitted("no_posting_time")
	utc = local.replace(tzinfo=ZoneInfo(_timezone(doc)), microsecond=0).astimezone(ZoneInfo("UTC"))
	return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def zatca_payload(doc, comp, tax) -> str:
	"""Tags 1-5: seller, VAT number, UTC timestamp, total with VAT, VAT total. Amounts are printed absolute (a credit note shows
	its own totals; the document type says it is a return); the VAT total is the added tax rows only (a deducted row such as a
	withholding is not VAT)."""
	prec = 10 ** common.precision(doc.get("currency"))
	vat = abs(sum(t["amount_minor"] for t in tax["taxes"] if not t["deducted"])) / prec
	total = abs(flt(doc.get("grand_total")))
	return _tlv(comp["name"], comp["tax_id"], zatca_timestamp(doc), f"{total:.2f}", f"{vat:.2f}")


def gcc(doc, comp, tax):
	if comp.get("country") not in GCC:
		return None
	lines = _clean([_line("TRN", comp.get("tax_id")), _line("Customer TRN", doc.get("tax_id"))])
	out = {"provider": "gcc_vat", "lines": lines, "data": {"invoice_type": "tax_invoice" if doc.get("tax_id") else "simplified"}}
	if "ksa_compliance" in frappe.get_installed_apps() and doc.get("ksa_einv_qr"):
		out["qr"] = {"format": "zatca_tlv", "payload": doc.get("ksa_einv_qr")}
	elif comp.get("country") == "Saudi Arabia" and comp.get("tax_id"):
		try:
			out["qr"] = {"format": "zatca_tlv", "payload": zatca_payload(doc, comp, tax)}
		except QrOmitted as e:
			out["data"]["qr_omitted"] = str(e)
			frappe.logger("daybox").warning(f"ZATCA QR omitted for {doc.get('name')}: {e}")
	return out


def eu(doc, comp, tax):
	if comp.get("country") not in EU:
		return None
	lines = _clean([_line("VAT ID", comp.get("tax_id")), _line("Customer VAT ID", doc.get("tax_id"))])
	reverse = "reverse" in (doc.get("tax_category") or "").lower() or (bool(doc.get("tax_id")) and bool(tax["taxes"]) and tax["total_tax_minor"] == 0)
	if reverse:
		lines.append({"label": "Note", "value": "Reverse charge"})
	return {"provider": "eu_vat", "lines": lines, "data": {"reverse_charge": reverse}}


def us_ca(doc, comp, tax):
	if comp.get("country") not in US_CA:
		return None
	lines = [{"label": t["description"] or "Tax", "value": f"{t['rate']:g}% = {t['amount_minor']}"} for t in tax["taxes"]]
	return {"provider": "us_ca_sales_tax", "lines": lines, "data": {"jurisdictions": [{"name": t["description"], "rate": t["rate"], "amount_minor": t["amount_minor"]} for t in tax["taxes"]]}}


def extra_lines(doc, comp, tax):
	raw = doc.get("daybox_receipt_extra_lines") or frappe.conf.get("daybox_receipt_extra_lines")
	if isinstance(raw, str):
		try:
			raw = json.loads(raw)
		except ValueError:
			raw = [{"label": "", "value": x} for x in raw.splitlines() if x.strip()]
	lines = [{"label": str(x.get("label") or ""), "value": str(x.get("value") or "")} if isinstance(x, dict) else {"label": "", "value": str(x)} for x in raw or []]
	return {"provider": "extra_lines", "lines": lines} if lines else None


PROVIDERS = [india, gcc, eu, us_ca, extra_lines]


def regional(doc, tax=None) -> list:
	comp, tax = _company(doc), tax or core(doc)
	out = []
	for fn in PROVIDERS:
		try:
			r = fn(doc, comp, tax)
		except Exception as e:  # noqa: BLE001 -- a receipt never fails on a provider, but the failure is logged
			frappe.logger("daybox").warning(f"receipt provider {getattr(fn, '__name__', fn)} failed for {doc.get('name')}: {e!r}")
			r = None
		if r and (r.get("lines") or r.get("qr") or r.get("data")):
			out.append(r)
	return out
