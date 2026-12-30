# SPDX-License-Identifier: GPL-3.0-only
"""Card (and other electronic) tender entry mode and the batch total at close (THREAT_MODEL T-HW1, P0-13; register OI-06).

* Entry mode. Every non-cash, non-credit-note tender of a sale is recorded on its Sales Invoice Payment row as
  ``daybox_entry_mode``: ``integrated`` when the tender claims a DayBox Payment Attempt (the till's terminal driver ran the
  payment and the attempt journal holds its outcome), else ``manual`` (the cashier typed an approval code from a stand-alone
  terminal). The adapter decides; a client ``entry_mode`` is never trusted. Each manual tender is a
  ``payment.manual_approval`` audit event in the sale's transaction.
* Batch total. At close the count of a non-cash mode IS the terminal's batch (settlement) total for the shift, keyed by the
  cashier from the settlement slip or filled by the till from its terminal driver (``daybox-hw`` ``PaymentTerminal::batch_total``,
  vendor fetch BLOCKED-EXTERNAL). Non-cash modes have no tolerance: any difference between the batch total and the card
  tenders blocks the close with ``VarianceApprovalRequired`` until a supervisor approves it with a reason (``shift_close``).
* Reports. ``summary`` gives per mode: tenders, counts, integrated and manual totals, batch total and difference. It is in the
  close result, the X report (``card_batch``) and the Z report.
"""

import frappe
from frappe.utils import cint

from daybox_adapter.api import common

ENTRY_FIELD = "daybox_entry_mode"
LAST4_FIELD, RRN_FIELD = "daybox_card_last4", "daybox_card_rrn"
INTEGRATED, MANUAL = "integrated", "manual"
REQUIRED, OPTIONAL = "required", "optional"
CODE_LEN, RRN_LEN = (4, 12), (6, 12)


def _has_field(field=ENTRY_FIELD) -> bool:
	return common.cached(f"cardbatch.has_field.{field}", lambda: frappe.get_meta("Sales Invoice Payment").has_field(field))


def code_policy(profile=None) -> str:
	"""``card_approval_code`` (site config ``daybox_card_approval_code`` or the profile's ``daybox_limits``): ``required`` (the
	default, also for any unknown value) or ``optional``. ASSUMED DEFAULT (owner may change): OWNER_DECISIONS.md."""
	from daybox_adapter.api import limits

	v = str(limits.get("card_approval_code", REQUIRED, profile) or REQUIRED).strip().lower()
	return OPTIONAL if v == OPTIONAL else REQUIRED


def card_fields(tender: dict) -> dict:
	"""The keyed card proof of a tender, checked: ``approval_code`` 4 to 12 letters or digits (stored upper case),
	``card_last4`` exactly 4 digits, ``card_rrn`` 6 to 12 digits. A full card number (13 or more digits) is refused
	outright and never echoed back. Absent fields are ``None``."""
	from daybox_adapter.api.errors import fail

	out = {}
	for key, digits_only, lo, hi in (("approval_code", False, *CODE_LEN), ("card_last4", True, 4, 4), ("card_rrn", True, *RRN_LEN)):
		v = tender.get(key)
		if v is None or v == "":
			out[key] = None
			continue
		if not isinstance(v, str):
			fail("ValidationFailed", f"{key} must be a string", reason=key)
		v = v.strip().upper()
		if sum(c.isdigit() for c in v) >= 13:
			fail("ValidationFailed", "A card number is never sent to DayBox; key the approval code only", reason="card_number")
		ok = v.isascii() and (v.isdigit() if digits_only else v.isalnum()) and lo <= len(v) <= hi
		if not ok:
			fail("ValidationFailed", f"{key} must be {lo} to {hi} {'digits' if digits_only else 'letters or digits'}", reason=key)
		out[key] = v
	return out


UPI_REF_LEN, REFUND_REF_LEN = (6, 22), (4, 22)


def checked_reference(value, key, lo, hi, reason):
	"""A keyed payment or refund reference (UPI UTR, app transaction id, refund approval code): a string, trimmed, upper-cased,
	``lo`` to ``hi`` ASCII letters or digits, never a card number. Anything else is a ``ValidationFailed`` with ``reason``
	(never a native error). Returns the normalised text."""
	import re

	from daybox_adapter.api.errors import fail

	if not isinstance(value, str) or len(value) > 140:
		fail("ValidationFailed", f"{key} must be a string of at most 140 characters", reason=reason)
	v = value.strip().upper()
	if re.search(r"\d{13,}", v):
		fail("ValidationFailed", "A card number is never sent to DayBox; key the reference only", reason="card_number")
	if not (v.isascii() and v.isalnum() and lo <= len(v) <= hi):
		fail("ValidationFailed", f"{key} must be {lo} to {hi} letters or digits", reason=reason)
	return v


def payment_reference(mode, value, profile=None):
	"""R4-06: the reference of a later payment (``invoice_payment``), checked like a sale's tender: a card mode (type Bank) takes the
	machine's approval code (4 to 12 letters or digits; required unless the tenant made codes optional; no supervisor skip on a
	later payment), any other non-cash mode its UTR or transaction id (6 to 22), never a card number. Cash keeps what was sent.
	Returns the normalised text or None."""
	from daybox_adapter.api.errors import fail

	mtype = frappe.get_cached_value("Mode of Payment", mode, "type") if isinstance(mode, str) else None
	if mtype is None or class_of_type(mtype) == CASH_CLASS:
		return value or None
	if value in (None, ""):
		if needs_code(mtype) and code_policy(profile) == OPTIONAL:
			return None
		fail("ValidationFailed", "A card or UPI payment needs its reference (approval code, UTR or transaction id)",
			reason="approval_code" if needs_code(mtype) else "upi_reference")
	if needs_code(mtype):
		return checked_reference(value, "reference_no", *CODE_LEN, "approval_code")
	return checked_reference(value, "reference_no", *UPI_REF_LEN, "upi_reference")


def refund_row_fields(row: dict, mop_type, r: dict, attempt) -> None:
	"""M1: the entry mode and checked reference of a refund (return) payment row. A refund of a tender that claims an attempt is
	``integrated`` (reference from the attempt unless keyed), any other non-cash refund is ``manual``."""
	if class_of_type(mop_type) == CASH_CLASS:
		return
	if _has_field():
		row[ENTRY_FIELD] = INTEGRATED if attempt is not None else MANUAL
	raw = r.get("reference_no")
	if raw is None or raw == "":
		row["reference_no"] = attempt.approval_code if attempt is not None else None
	else:
		row["reference_no"] = checked_reference(raw, "reference_no", *REFUND_REF_LEN, "reference_no")


# ---- mode classification (OI-96 / OI-97): one source of truth -----------------------------------------------------------
# The class of a mode is ERPNext's own Mode of Payment ``type``, never its name: Cash is the drawer, Bank is the card machine
# (it settles to the bank: approval code, card batch, duplicate code check with a second key), Phone is UPI and other phone
# payments (UTR or transaction id), General anything else (its own reference). Every DayBox decision about a mode reads it here:
# the manual entry of a tender (``mark_tender``, ``payment_reference``, ``refund_row_fields``), the close (counted, not counted
# per OI-94, the running card basis), the X and Z reports, the day summary and the duplicate reference checks. A mode's class
# is never overridden (a Cash mode is never in the card batch, a Bank mode always needs its approval code); only the running
# basis of a non-cash mode can be set per mode (``card_batch_mode_basis``).
CASH_CLASS, CARD_CLASS, PHONE_CLASS, OTHER_CLASS = "cash", "card", "phone", "other"
TYPE_CLASS = {"Cash": CASH_CLASS, "Bank": CARD_CLASS, "Phone": PHONE_CLASS, "General": OTHER_CLASS}


def mode_type(mode) -> str:
	"""ERPNext's Mode of Payment ``type`` of ``mode`` (Cash, Bank, Phone or General); General when unset or unknown."""
	if not isinstance(mode, str) or not mode:
		return "General"
	return frappe.get_cached_value("Mode of Payment", mode, "type") or "General"


def class_of_type(mtype) -> str:
	return TYPE_CLASS.get(mtype or "General", OTHER_CLASS)


def mode_class(mode) -> str:
	"""``cash``, ``card``, ``phone`` or ``other``: the class of ``mode`` from its ERPNext type (``TYPE_CLASS``)."""
	return class_of_type(mode_type(mode))


def is_cash(mode) -> bool:
	return mode_class(mode) == CASH_CLASS


def is_card(mode) -> bool:
	"""A card machine's mode (ERPNext type Bank)."""
	return mode_class(mode) == CARD_CLASS


def mark_tender(doc, row: dict, mop_type, tender: dict):
	"""Set the entry mode of one payment row and remember manual approvals for ``audit_manual``. ``mop_type`` is the ERPNext
	type; its class (``class_of_type``) decides: cash keeps no entry mode, a card mode takes the approval code, any other mode
	its UTR or transaction id."""
	if class_of_type(mop_type) == CASH_CLASS or tender.get("credit_note"):
		return
	mode = INTEGRATED if tender.get("attempt_id") else MANUAL
	if _has_field():
		row[ENTRY_FIELD] = mode
	if mode == MANUAL:
		card = card_fields(tender)
		bank = needs_code(mop_type)
		if bank:
			# H2: a card tender's reference is the validated approval code and nothing the client sent as reference_no
			row["reference_no"] = card["approval_code"]
		else:
			# H1: UPI and other manual non-card modes carry a keyed reference (UTR or app transaction id), never generated
			row["reference_no"] = checked_reference(tender.get("reference_no"), "reference_no", *UPI_REF_LEN, "upi_reference") \
				if tender.get("reference_no") not in (None, "") else _missing_upi_reference()
		for field, key in ((LAST4_FIELD, "card_last4"), (RRN_FIELD, "card_rrn")):
			if card[key] and _has_field(field):
				row[field] = card[key]
		ref = str(row.get("reference_no") or "")
		manual = doc.flags.daybox_manual_tenders or []
		manual.append({"mode_of_payment": row["mode_of_payment"], "amount_minor": common.to_minor(row["amount"]), "entry_mode": MANUAL,
			"reference_tail": ref[-4:] if ref else None, "approval_code": bool(ref), "card_last4": card["card_last4"]})
		doc.flags.daybox_manual_tenders = manual
		refs = doc.flags.daybox_manual_refs or []
		refs.append({"mode_of_payment": row["mode_of_payment"], "reference_no": ref or None, "card_rrn": card["card_rrn"],
			"amount_minor": common.to_minor(row["amount"]), "card_last4": card["card_last4"]})
		doc.flags.daybox_manual_refs = refs
		no_code = tender.get("card_no_code")
		if no_code not in (None, False, True):
			from daybox_adapter.api.errors import fail

			fail("ValidationFailed", "card_no_code must be true or false", reason="card_no_code")
		if no_code and card["approval_code"]:
			from daybox_adapter.api.errors import fail

			fail("ValidationFailed", "A tender cannot carry an approval code and card_no_code", reason="card_no_code")
		if bank and not card["approval_code"]:
			# no validated code (the cashier said so, or the client sent none): the same as the slip having no code. The
			# payment row shows it was taken without one and the supervisor policy runs (H2)
			doc.flags.daybox_card_no_code = (doc.flags.daybox_card_no_code or 0) + common.to_minor(row["amount"])
			manual[-1].update({"approval_code": False, "reference_tail": None})


def _missing_upi_reference():
	from daybox_adapter.api.errors import fail

	# ASSUMED DEFAULT (owner may change): no supervisor skip for a missing UPI reference (OWNER_DECISIONS.md)
	fail("ValidationFailed", "A UPI or other non-card payment needs its reference (UTR or transaction id)", reason="upi_reference")


def needs_code(mop_type) -> bool:
	"""A keyed tender of a card mode (Mode of Payment type Bank: the card machine settles to the bank) carries the machine's
	approval code. UPI and other Phone or General modes have their own reference. The class of the type (``TYPE_CLASS``)."""
	return class_of_type(mop_type) == CARD_CLASS


FIX_MODES_COMMAND = ("PILOT_SEED_OK=1 ../env/bin/python <repo>/tools/seed/pilot_seed.py check <site> --fix-modes "
	"(or in ERPNext: Mode of Payment > UPI > Type = Phone)")


def mode_type_problems() -> list:
	"""A manual UPI mode of the wrong type: an enabled Mode of Payment whose name says UPI but whose type is Bank is treated as a
	card machine (the till would ask for an approval code and the batch count would include it). Each entry: mode_of_payment,
	type, expected_type, risk, fix. Empty when every UPI mode is not Bank. Read-only; the pilot seed's ``--fix-modes`` repairs it."""
	rows = frappe.get_all("Mode of Payment", filters={"enabled": 1, "type": "Bank"}, fields=["name", "type"])
	return [{"mode_of_payment": r.name, "type": r.type, "expected_type": "Phone",
		"risk": "a UPI mode of type Bank is asked for a card approval code and counted in the card batch",
		"fix": FIX_MODES_COMMAND} for r in rows if "upi" in r.name.lower()]


def no_code_approval(doc, appr, profile):
	"""A keyed card tender without its approval code needs a supervisor when the tenant requires codes (the sale's own
	approval, ``sale_override`` bound to this body). Returns the approver, or None when no tender is short of a code."""
	amount = doc.flags.daybox_card_no_code or 0
	if not amount or code_policy(profile) == OPTIONAL:
		return None
	return appr.need("A card payment without its approval code needs a supervisor", approval_for="card_no_code",
		card_no_code_minor=amount)


def refuse_manual_while_unresolved(doc, actor, terminal_id, pos_profile, opening_entry, request_id, attempts_claimed=()):
	"""CT-07: refuse a manual card tender (no ``attempt_id``) while a connected-terminal attempt of this shift and till is
	unresolved. Allowed again once the attempt is approved, declined, cancelled or resolved by a supervisor. The refusal is
	audited (and committed, so it survives the rollback)."""
	from daybox_adapter.api import identity
	from daybox_adapter.api.errors import fail
	from daybox_adapter.terminals import guard

	manual = [t for t in doc.flags.daybox_manual_tenders or [] if is_card(t["mode_of_payment"])]
	if not manual:
		return
	rows = frappe.get_all("DayBox Payment Attempt", filters={"opening_entry": opening_entry, "state": ["in", list(guard.UNRESOLVED)],
		"name": ["like", "crd-%"]}, fields=["name", "state", "invoice", "evidence"])
	hits = guard.blocking(rows, terminal_id=terminal_id, claimed_by_this_sale=attempts_claimed)
	if not hits:
		return
	identity.audit("payment.manual_blocked", user=actor, terminal_id=terminal_id, pos_profile=pos_profile, opening_entry=opening_entry,
		request_id=request_id, amount_minor=sum(m["amount_minor"] for m in manual), details={"attempts": hits, "reason": guard.REASON},
		commit=True)
	fail("ValidationFailed", guard.MESSAGE, reason=guard.REASON, attempts=hits)


def audit_manual(doc, actor, terminal_id, pos_profile, opening_entry, request_id):
	from daybox_adapter.api import identity

	for m in doc.flags.daybox_manual_tenders or []:
		identity.audit("payment.manual_approval", user=actor, terminal_id=terminal_id, pos_profile=pos_profile, opening_entry=opening_entry,
			request_id=request_id, amount_minor=m["amount_minor"], details=m)


def _mode_type(mode) -> str:
	# duplicate references are compared within a mode TYPE; the class is a pure function of the type (``TYPE_CLASS``), so a
	# type is a class here and the SQL below can stay on ``mp.type``
	return mode_type(mode)


def reference_window_start():
	"""R4-06: the first posting date a reused reference is looked for: ``daybox_duplicate_reference_days`` days back (default 1:
	today and yesterday, so a shift past midnight and the next morning are covered; 0 = today only; a negative value = all
	history)."""
	from frappe.utils import add_days, nowdate

	v = frappe.conf.get("daybox_duplicate_reference_days")
	days = 1 if v in (None, "") else cint(v)
	return None if days < 0 else add_days(nowdate(), -days)


def lock_references(refs):
	"""R4-06: take a named lock per (mode type, reference) before the duplicate check, held until the request ends (``common.api``
	releases it after the commit or the rollback), so two tills keying the same code at the same moment cannot both read "no
	duplicate". Sorted, so two requests with the same two codes cannot deadlock. ``Unavailable`` (retryable) after the wait."""
	from daybox_adapter.api.errors import fail

	names = sorted({common.sha_hex(f"{frappe.local.site}|{t}|{v}")[:40] for t, v in refs if v})
	held = getattr(frappe.local, "daybox_held_locks", None)
	if held is None:
		held = frappe.local.daybox_held_locks = []
	for n in names:
		lock = f"dbx:ref:{n}"
		if lock in held:
			continue
		if cint(frappe.db.sql("select get_lock(%s, %s)", (lock, max(1, cint(frappe.conf.get("daybox_reference_lock_wait_s") or 10))))[0][0]) != 1:
			fail("Unavailable", "The same payment reference is being saved on another till; retry the same request", reason="busy")
		held.append(lock)


def _ref_pairs(doc):
	for m in doc.flags.daybox_manual_refs or []:
		for field, value in (("reference_no", m["reference_no"]), (RRN_FIELD, m["card_rrn"])):
			if value and not (field == RRN_FIELD and not _has_field(RRN_FIELD)):
				yield m["mode_of_payment"], field, value, m


def second_key_on() -> bool:
	"""OI-95: a card approval code (4 to 12 characters, often 6 digits: about 12 % of days at 500 card sales see two equal codes
	by chance) is a reused reference only when a second key agrees too (``code_second_key``). Site config
	``daybox_duplicate_code_second_key`` (default 1; 0 = the code alone, as before 2026-12-24). ASSUMED DEFAULT (owner may
	change): OWNER_DECISIONS.md."""
	v = frappe.conf.get("daybox_duplicate_code_second_key")
	return True if v in (None, "") else bool(cint(v))


def code_second_key(sql_alias="p", tender=None):
	"""OI-95: the second key of a card approval code hit, as SQL on the earlier Sales Invoice Payment row ``sql_alias``: the same
	amount, the same last 4 digits when both rows carry them, and the same RRN when both carry one (two different RRNs are two
	different card transactions). A row without last 4 or RRN still matches on the amount, so a reused slip is not missed because
	one of the two sales left the optional fields empty. Returns (sql, values, names of the keys used)."""
	tender = tender or {}
	from daybox_adapter.api.common import precision

	sql, vals, used = f" and round({sql_alias}.amount * %s) = %s", [10 ** precision(), cint(tender.get("amount_minor"))], ["amount"]
	for key, field in (("card_last4", LAST4_FIELD), ("card_rrn", RRN_FIELD)):
		v = tender.get(key)
		if v and _has_field(field):
			sql += f" and (coalesce({sql_alias}.`{field}`, '') = '' or {sql_alias}.`{field}` = %s)"
			vals.append(v)
			used.append(key)
	return sql, vals, used


def reference_hits(mode, field, value, terminal_id, company=None, profiles=None, tender=None) -> dict | None:
	"""Submitted sales (a payment row) and later payments (Payment Entry ``reference_no``) carrying ``value`` in a mode of the same
	TYPE as ``mode`` (R4-06: a card code under "Credit Card" and "Debit Card", a UTR under two UPI modes), within the window.
	Invoice names are shown only for invoices of ``company`` on one of ``profiles``; others are counted (``elsewhere``), so a
	refusal names no other store's bills.

	OI-95: with ``tender`` (the new sale's row: amount_minor, card_last4, card_rrn) a card approval code (``reference_no`` of a
	Bank mode) also needs ``code_second_key`` on an earlier sale's row. UTRs and RRNs (12 digits) and later payments' references
	(``tender`` None) are compared alone, as before."""
	mtype = _mode_type(mode)
	since = reference_window_start()
	date_sql, date_val = (" and si.posting_date >= %s", (since,)) if since else ("", ())
	key_sql, key_val, used = "", [], None
	if tender is not None and field == "reference_no" and needs_code(mtype) and second_key_on():
		key_sql, key_val, used = code_second_key("p", tender)
	rows = frappe.db.sql(f"select distinct si.name, si.daybox_terminal_id, si.company, si.pos_profile from `tabSales Invoice` si "
		f"join `tabSales Invoice Payment` p on p.parent=si.name and p.parenttype='Sales Invoice' "
		f"join `tabMode of Payment` mp on mp.name=p.mode_of_payment "
		f"where si.docstatus=1 and si.is_return=0 and mp.type=%s and p.`{field}`=%s{date_sql}{key_sql} limit 10",
		(mtype, value, *date_val, *key_val))
	pe = []
	if field == "reference_no":
		pe_date = (" and pe.posting_date >= %s", (since,)) if since else ("", ())
		pe = frappe.db.sql("select pe.name, pe.company from `tabPayment Entry` pe join `tabMode of Payment` mp on mp.name=pe.mode_of_payment "
			f"where pe.docstatus=1 and pe.payment_type='Receive' and mp.type=%s and pe.reference_no=%s{pe_date[0]} limit 10",
			(mtype, value, *pe_date[1]))
	if not rows and not pe:
		return None
	mine = lambda co, prof: (company is None or co == company) and (profiles is None or prof in profiles)  # noqa: E731
	out = {"mode_of_payment": mode, "reference_tail": value[-4:], "field": field,
		"invoices": [r[0] for r in rows if mine(r[2], r[3])], "payment_entries": [r[0] for r in pe if company is None or r[1] == company],
		"elsewhere": sum(1 for r in rows if not mine(r[2], r[3])) + sum(1 for r in pe if company is not None and r[1] != company),
		"other_terminal": bool(pe) or any((r[1] or "") != (terminal_id or "") for r in rows)}
	if used:
		out["matched_on"] = ["approval_code", *used]
	return out


def find_duplicates(doc, terminal_id, actor=None) -> list:
	"""M4: manual tenders whose approval code, UTR or RRN is already on a submitted sale or later payment of ANY till of the site
	(G1: a code keyed on till 2 and again on till 3 is the same phantom charge; ``other_terminal`` marks that case), compared by
	mode type within ``reference_window_start`` (R4-06), plus a code that appears twice in this bill (``same_bill``). The
	references are locked first (``lock_references``). Returns [{mode_of_payment, reference_tail, field, invoices,
	payment_entries, elsewhere, other_terminal, same_bill?}]."""
	from daybox_adapter.api import identity

	pairs = list(_ref_pairs(doc))
	lock_references([(_mode_type(m), v) for m, _f, v, _t in pairs])
	profiles = set(identity.supervisor_profiles(actor)) if actor else None
	out, seen = [], {}
	for mode, field, value, tender in pairs:
		key = (_mode_type(mode), field, value)
		if key in seen:
			out.append({"mode_of_payment": mode, "reference_tail": value[-4:], "field": field, "invoices": [], "payment_entries": [],
				"elsewhere": 0, "other_terminal": False, "same_bill": True, "also_mode": seen[key]})
			continue
		seen[key] = mode
		hit = reference_hits(mode, field, value, terminal_id, doc.get("company"), profiles, tender)
		if hit:
			out.append(hit)
	return out


def duplicate_approval(doc, appr, terminal_id, actor, pos_profile, opening_entry, request_id):
	"""M4: a reused approval code, RRN or UTR needs a supervisor (``approval_for`` ``duplicate_reference``) and is flagged in the
	audit (``payment.duplicate_reference``, counted in the Z report). Returns the approver or None."""
	dups = find_duplicates(doc, terminal_id, actor)
	if not dups:
		return None
	approver = appr.need("This approval code or reference was already used on a till today and needs a supervisor",
		approval_for="duplicate_reference", duplicates=dups)
	from daybox_adapter.api import identity

	identity.audit("payment.duplicate_reference", user=actor, terminal_id=terminal_id, pos_profile=pos_profile, opening_entry=opening_entry,
		request_id=request_id, approver=approver, details={"duplicates": dups})
	return approver


def cancelled_manual(opening_entry) -> list:
	"""H3: manual tenders of invoices cancelled in the shift (from the ``invoice.cancel`` audit): the terminal still holds these
	charges (void on terminal). [{invoice, manual_tenders}]."""
	import json

	from daybox_adapter.api import identity

	if not frappe.db.table_exists(identity.AUDIT_DT):
		return []
	out = []
	for r in frappe.get_all(identity.AUDIT_DT, filters={"event": "invoice.cancel", "opening_entry": opening_entry}, fields=["details"], order_by="creation asc"):
		d = json.loads(r.details or "{}")
		if d.get("manual_tenders"):
			out.append({"invoice": d.get("invoice"), "manual_tenders": d["manual_tenders"]})
	return out


def duplicate_count(opening_entry) -> int:
	from daybox_adapter.api import identity

	if not frappe.db.table_exists(identity.AUDIT_DT):
		return 0
	return frappe.db.count(identity.AUDIT_DT, {"event": "payment.duplicate_reference", "opening_entry": opening_entry})


def invoice_manual_tenders(si) -> list:
	"""The manual non-cash tenders of a submitted invoice, for the cancel approval and audit (H3)."""
	out = []
	for p in si.get("payments") or []:
		if flt_(p.amount) <= 0 or is_cash(p.mode_of_payment):
			continue
		if _has_field() and p.get(ENTRY_FIELD) != MANUAL:
			continue
		ref = p.get("reference_no") or ""
		out.append({"mode_of_payment": p.mode_of_payment, "amount_minor": common.to_minor(p.amount), "reference_tail": ref[-4:] if ref else None,
			"entry_mode": p.get(ENTRY_FIELD) or MANUAL})
	return out


def flt_(v):
	return frappe.utils.flt(v)


def summary(invoices, counted: dict | None = None) -> list:
	"""Per non-cash mode over ``invoices`` (names): net tenders (sales minus returns), integrated and manual counts and
	totals, and, when ``counted`` is given, the batch total and its difference."""
	names = [i if isinstance(i, str) else (i.get("sales_invoice") or i.get("name")) for i in (invoices or [])]
	names = [n for n in names if n]
	out: dict = {}

	def row(mode):
		return out.setdefault(mode, {"mode_of_payment": mode, "tenders_minor": 0, "count": 0, "integrated_count": 0, "integrated_minor": 0,
			"manual_count": 0, "manual_minor": 0, "unknown_count": 0, "manual_no_code_count": 0, "manual_tenders": []})

	if names:
		em = f"p.`{ENTRY_FIELD}`" if _has_field() else "null"
		for r in frappe.db.sql(f"select p.mode_of_payment mode, {em} em, si.is_return ret, p.amount amount, p.reference_no ref, p.parent invoice "
				"from `tabSales Invoice Payment` p "
				"join `tabSales Invoice` si on si.name=p.parent where p.parenttype='Sales Invoice' and p.parent in %(n)s", {"n": names}, as_dict=True):
			if is_cash(r.mode):
				continue
			x = row(r.mode)
			amt = common.to_minor(r.amount)
			x["tenders_minor"] += amt  # a return row is already negative
			if cint(r.ret):
				continue
			x["count"] += 1
			if r.em == INTEGRATED:
				x["integrated_count"] += 1
				x["integrated_minor"] += amt
			elif r.em == MANUAL:
				x["manual_count"] += 1
				x["manual_minor"] += amt
				if not r.ref:
					x["manual_no_code_count"] += 1
				# L3: which bills to look at (invoice and the last 4 of the reference), for the supervisor's drill-down
				x["manual_tenders"].append({"invoice": r.invoice, "amount_minor": amt, "reference_tail": r.ref[-4:] if r.ref else None})
			else:
				x["unknown_count"] += 1
	for mode, c in (counted or {}).items():
		if not is_cash(mode):
			row(mode)
	rows = sorted(out.values(), key=lambda x: x["mode_of_payment"])
	if counted is not None:
		for x in rows:
			x["batch_total_minor"] = counted.get(x["mode_of_payment"])
			x["difference_minor"] = None if x["batch_total_minor"] is None else x["batch_total_minor"] - x["tenders_minor"]
	return rows


SHIFT, RUNNING = "shift", "running"
BATCH_EVENT = "shift.card_batch"


def batch_basis(profile=None) -> str:
	"""M2 ``card_batch_basis`` (site config ``daybox_card_batch_basis`` or the profile's ``daybox_limits``): ``shift`` (default: the
	count of a non-cash mode is the terminal batch of this shift) or ``running`` (the count is the terminal's cumulative batch of the
	business day; the adapter takes off what the terminal's earlier closed shift of the day already counted). An unknown value is
	``shift``. OI-97: on ``running`` only the modes ``runs_on_running_basis`` names count a running total (card modes, ERPNext
	type Bank, unless ``card_batch_mode_basis`` says otherwise). ASSUMED DEFAULT (owner may change): OWNER_DECISIONS.md."""
	from daybox_adapter.api import limits

	v = str(limits.get("card_batch_basis", SHIFT, profile) or SHIFT).strip().lower()
	return RUNNING if v == RUNNING else SHIFT


MODE_BASIS_KEY = "card_batch_mode_basis"


def mode_basis_overrides(profile=None) -> dict:
	"""OI-97: the per-mode running basis override ``card_batch_mode_basis`` (site config ``daybox_card_batch_mode_basis`` or the
	profile's ``daybox_limits``): a JSON object ``{mode of payment: "running" | "shift"}``. Anything else (a malformed value, an
	entry that is neither) is left out; ``mode_basis_problems`` names it in health."""
	import json

	from daybox_adapter.api import limits

	raw = limits.get(MODE_BASIS_KEY, None, profile)
	if isinstance(raw, str):
		try:
			raw = json.loads(raw)
		except ValueError:
			return {}
	if not isinstance(raw, dict):
		return {}
	out = {}
	for k, v in raw.items():
		v = str(v or "").strip().lower()
		if isinstance(k, str) and v in (RUNNING, SHIFT):
			out[k] = v
	return out


def runs_on_running_basis(mode, profile=None, overrides=None) -> bool:
	"""OI-97: on the ``running`` card basis, is the count of ``mode`` the day's running total? A Cash mode never (it is not in the
	card batch, whatever the override says); a card mode (ERPNext type Bank) yes; a Phone or General mode (UPI, wallets,
	vouchers) no: its count is this shift's own figure. ``card_batch_mode_basis`` sets a non-cash mode either way."""
	c = mode_class(mode)
	if c == CASH_CLASS:
		return False
	ov = (mode_basis_overrides(profile) if overrides is None else overrides).get(mode)
	if ov in (RUNNING, SHIFT):
		return ov == RUNNING
	return c == CARD_CLASS


def _profile_doc(profile):
	if isinstance(profile, str):
		return frappe.get_cached_doc("POS Profile", profile) if frappe.db.exists("POS Profile", profile) else None
	return profile


def _mode_enabled(mode) -> bool:
	doc = frappe.get_cached_doc("Mode of Payment", mode) if frappe.db.exists("Mode of Payment", mode) else None
	return bool(doc) and bool(cint(doc.get("enabled") if doc.get("enabled") is not None else 1))


def profile_modes(profile) -> list:
	"""The POS Profile's payment rows as ERPNext defines them, classified: mode_of_payment, type (ERPNext), class, is_cash,
	default and allow_in_returns (the profile row), enabled (the Mode of Payment), card_batch_running (counted as the day's
	running total at close: only on the ``running`` basis, ``runs_on_running_basis``). Profile row order."""
	doc = _profile_doc(profile)
	if doc is None:
		return []
	running = batch_basis(doc) == RUNNING
	ov = mode_basis_overrides(doc)
	out = []
	for row in doc.get("payments") or []:
		m = row.mode_of_payment
		t = mode_type(m)
		c = class_of_type(t)
		out.append({"mode_of_payment": m, "type": t, "class": c, "is_cash": c == CASH_CLASS, "default": bool(row.get("default")),
			"allow_in_returns": bool(row.get("allow_in_returns")), "enabled": _mode_enabled(m),
			"card_batch_running": running and runs_on_running_basis(m, overrides=ov)})
	return out


def running_modes(profile, modes=None) -> list:
	"""OI-97: the modes whose count at close is the day's running total (``[]`` on the ``shift`` basis): of ``modes`` when given,
	else of the profile's payment rows. Sorted."""
	doc = _profile_doc(profile)
	if batch_basis(doc) != RUNNING:
		return []
	ov = mode_basis_overrides(doc)
	names = modes if modes is not None else [r.mode_of_payment for r in (doc.get("payments") if doc else []) or []]
	return sorted({m for m in names if runs_on_running_basis(m, overrides=ov)})


def running_basis_warnings() -> list:
	"""OI-96 / OI-97: health ``config_warnings`` for every enabled POS Profile on the ``running`` card basis (opt-in; the default
	``shift`` has neither limit). Read-only, never blocks. Each: pos_profile, basis, running_modes, limits, fix."""
	try:
		profiles = frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name")
	except Exception:  # noqa: BLE001 - a warning must never break health
		return []
	out = []
	for p in profiles:
		if batch_basis(p) != RUNNING:
			continue
		rm = running_modes(p)
		out.append({"pos_profile": p, "basis": RUNNING, "running_modes": rm,
			"limits": ["the running total is the sum since the card machine's last settlement, across midnight, once the close says "
				"the machine was settled (till API level 7) or a supervisor records it (card_batch_settled); a till below level 7 "
				"chains the closes of one opening date, as before: a shift across midnight and the next one are not chained (OI-96)",
				"a settlement during a shift starts the new batch from the next close: that shift's card sales before the "
				"settlement are not in its count (a shortage the supervisor approves with a reason); a close that does not say the "
				"machine was settled is refused batch_below_previous (OI-96)", "counted as the day's running total: "
				f"{', '.join(rm) or 'no mode'} (ERPNext Mode of Payment type Bank, or card_batch_mode_basis); every other non-cash "
				"mode is this shift's own figure. A till below API level 6 still counts every non-cash mode as a running total "
				"and is closed that way (OI-97)"],
			"fix": "keep the tills at API level 7 or later (they ask whether the machine was settled at each close), or set "
				"card_batch_basis back to shift (site config daybox_card_batch_basis or the profile's daybox_limits)"})
	return out


def mode_basis_problems() -> list:
	"""OI-97: health ``config_warnings`` for a ``card_batch_mode_basis`` entry that is ignored: a Cash mode (never in the card
	batch), a mode that does not exist, a value other than running or shift, or a value that is not a JSON object. Each: where
	(``site`` or the POS Profile), mode_of_payment, problem, fix. Read-only, never blocks."""
	import json

	from daybox_adapter.api import limits

	out = []
	try:
		sources = [("site", frappe.conf.get(limits.KEYS[MODE_BASIS_KEY]))]
		for p in frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name"):
			ov = limits.profile_overrides(p)
			if MODE_BASIS_KEY in ov:
				sources.append((p, ov[MODE_BASIS_KEY]))
		fix = "card_batch_mode_basis is a JSON object {mode of payment: running | shift} naming non-cash modes (CONFIG_REFERENCE)"
		for where, raw in sources:
			if raw in (None, ""):
				continue
			if isinstance(raw, str):
				try:
					raw = json.loads(raw)
				except ValueError:
					raw = None
			if not isinstance(raw, dict):
				out.append({"where": where, "mode_of_payment": None, "problem": "not a JSON object: ignored", "fix": fix})
				continue
			for m, v in raw.items():
				problem = None
				if str(v or "").strip().lower() not in (RUNNING, SHIFT):
					problem = "the value is neither running nor shift: ignored"
				elif not isinstance(m, str) or not frappe.db.exists("Mode of Payment", m):
					problem = "no such Mode of Payment: ignored"
				elif is_cash(m):
					problem = "a Cash mode is never in the card batch: ignored"
				if problem:
					out.append({"where": where, "mode_of_payment": m, "problem": problem, "fix": fix})
	except Exception:  # noqa: BLE001 - a warning must never break health
		return out
	return out


# OI-96: a settlement of the card machine (its batch is sent to the bank and its running total starts again at 0) is a boundary
# row in the terminal's card-batch chain, next to the closes (``shift.card_batch``): the running total is the sum since the last
# boundary, whatever the calendar day. Recorded by the close that says so (``shift_close`` ``terminal_settled``) or by a
# supervisor (``card_batch_settled``). Per POS Profile and terminal.
SETTLED_EVENT = "shift.card_settled"
BATCH_NO_MAX = 20
# How the chain is walked: ``boundary`` (API level 7: since the last settlement, across midnight) or ``day`` (a till that does
# not send ``terminal_settled``: the closes of one opening date, as before, a recorded settlement still a boundary).
CHAIN_BOUNDARY, CHAIN_DAY = "boundary", "day"


def check_batch_no(value):
	"""The terminal's batch number of a settlement (optional, from its slip): at most 40 printable characters, trimmed."""
	if value in (None, ""):
		return None
	if not isinstance(value, str) or not value.strip() or len(value.strip()) > BATCH_NO_MAX or not value.strip().isprintable():
		from daybox_adapter.api.errors import fail

		fail("ValidationFailed", f"terminal_batch_no is at most {BATCH_NO_MAX} printable characters", reason="terminal_batch_no")
	return value.strip()


def chain_head(terminal_id, day=None, pos_profile=None) -> dict:
	"""OI-96: where the terminal's current card batch starts. Walks its closes (``shift.card_batch``) and settlements
	(``shift.card_settled``) newest first: a settlement is a boundary (``{"kind": "settled", ...}``: the running total starts at
	0); a close is the last verified cumulative (``{"kind": "close", ...}``). ``day`` given (the ``day`` chain of an older till):
	only a close of that opening date counts, as before. ``pos_profile`` given: that profile's rows only. ``{}``: nothing
	before (a new batch). Each: kind, details, at (occurred_at), event row name."""
	import json

	from daybox_adapter.api import identity

	if not terminal_id or not frappe.db.table_exists(identity.AUDIT_DT):
		return {}
	flt_ = {"event": ["in", [BATCH_EVENT, SETTLED_EVENT]], "terminal_id": terminal_id}
	if pos_profile:
		flt_["pos_profile"] = pos_profile
	for r in frappe.get_all(identity.AUDIT_DT, filters=flt_, fields=["name", "event", "details", "occurred_at"],
			order_by="occurred_at desc, creation desc", limit=20):
		d = json.loads(r.details or "{}")
		if r.event == SETTLED_EVENT:
			return {"kind": "settled", "details": d, "at": r.occurred_at, "name": r.name}
		if day is not None and d.get("business_date") != str(day):
			continue
		return {"kind": "close", "details": d, "at": r.occurred_at, "name": r.name}
	return {}


def _last_batch(terminal_id, day=None, pos_profile=None) -> dict:
	"""The details of the close the terminal's current batch chains from (``{}`` after a settlement or when none). ``day``:
	the ``day`` chain (that opening date's closes); ``None``: the ``boundary`` chain (OI-96)."""
	h = chain_head(terminal_id, day, pos_profile)
	return h["details"] if h.get("kind") == "close" else {}


def _previous_running(terminal_id, day=None, pos_profile=None) -> dict:
	"""The last VERIFIED cumulative per mode (a figure somebody read off the card machine): a mode a forced close did not count
	keeps the figure from before it (R4-03). ``{}`` after a settlement (OI-96)."""
	return {k: int(v) for k, v in (_last_batch(terminal_id, day, pos_profile).get("running_minor") or {}).items()}


def pending_unverified(terminal_id, day=None, pos_profile=None) -> dict:
	"""R4-03: card tenders of earlier shifts of the batch that nobody counted (a forced close marked them ``not_counted``):
	``{mode: {"minor": total, "from": [opening entries]}}``. The next count of the terminal's cumulative includes them, so the
	next close takes them off its own figure and names them. A settlement sends them to the bank with the batch: the
	settlement row keeps them (``dropped_unverified``) and the new batch starts without them (OI-96)."""
	return {m: {"minor": int(v.get("minor") or 0), "from": list(v.get("from") or [])}
		for m, v in (_last_batch(terminal_id, day, pos_profile).get("pending_unverified") or {}).items()}


def settlement_details(terminal_id, pos_profile, batch_no, source, opening_entry=None) -> dict:
	"""The details of a settlement row: the batch it ends (the last verified cumulative and the uncounted tenders that went to
	the bank with it, so the audit still names them), the terminal's batch number and where it was recorded."""
	h = chain_head(terminal_id, None, pos_profile)
	ended = h.get("details") if h.get("kind") == "close" else {}
	return {"source": source, "batch_no": batch_no, "opening_entry": opening_entry,
		"ended_running_minor": {k: int(v) for k, v in (ended.get("running_minor") or {}).items()},
		**({"dropped_unverified": ended["pending_unverified"]} if ended.get("pending_unverified") else {}),
		"after": h.get("name"), "after_kind": h.get("kind")}


def settled_for(opening_entry):
	"""OI-96: the settlement the close of a shift recorded (``{"batch_no"}``), None when it recorded none."""
	import json

	from daybox_adapter.api import identity

	if not frappe.db.table_exists(identity.AUDIT_DT):
		return None
	r = frappe.db.get_value(identity.AUDIT_DT, {"event": SETTLED_EVENT, "opening_entry": opening_entry}, "details")
	return {"batch_no": json.loads(r).get("batch_no")} if r else None


def running_counts(counted: dict, expected: dict, terminal_id, day, not_counted=(), opening_entry=None, running=None,
	pos_profile=None, settled=False) -> dict:
	"""M2, basis ``running``: ``counted`` holds the terminal's cumulative batch of the day per mode in ``running`` (OI-97: the
	modes ``runs_on_running_basis`` names, card modes by default; ``None`` = every non-cash mode, how a till below API level 6
	keys them). Any other mode's count is this shift's own figure and passes through (a not counted one closes at its expected
	figure and needs the approval, like on the shift basis, but joins no running chain). Returns
	``{"own", "running", "pending", "carried", "unverified"}``:

	* own: this shift's counts. For a counted mode own = cumulative - the last verified cumulative - card tenders of earlier
	  shifts that were not counted (``carried``, named so a difference on this shift says where it may come from).
	* running: the new verified cumulative per mode (the baseline of the terminal's next shift today).
	* not_counted (R4-03, only a supervisor's forced close of another person's shift): modes nobody read off the machine. Their
	  own figure is the expected tenders (no invented difference), their cumulative stays at the last verified figure, and the
	  tenders join ``pending`` for the next count; the caller makes the close need a second supervisor (``unverified``).

	OI-96: ``day`` None walks the ``boundary`` chain (since the last settlement, across midnight); a date, the ``day`` chain of
	an older till. ``settled``: the machine was settled since the last close (the close says so): the count starts a new
	batch, nothing before it is taken off. A cumulative below the last verified one is refused (``batch_below_previous``,
	naming when that figure was counted). Cash modes pass through untouched."""
	from daybox_adapter.api.errors import fail

	modes = running
	head = {} if settled else chain_head(terminal_id, day, pos_profile)
	last = head.get("details") if head.get("kind") == "close" else {}
	prev = {k: int(v) for k, v in (last.get("running_minor") or {}).items()}
	pending = {m: {"minor": int(v.get("minor") or 0), "from": list(v.get("from") or [])}
		for m, v in (last.get("pending_unverified") or {}).items()}
	own, running, carried, unverified = dict(counted), dict(prev), {}, {}
	for mode, e in expected.items():
		if is_cash(mode):
			continue
		if modes is not None and mode not in modes:
			if mode in not_counted:
				own[mode] = int(e["expected_minor"])
				unverified[mode] = own[mode]
			continue
		if mode in not_counted:
			own[mode] = int(e["expected_minor"])
			unverified[mode] = own[mode]
			p = pending.setdefault(mode, {"minor": 0, "from": []})
			p["minor"] += own[mode]
			p["from"].append(opening_entry)
			continue
		if mode in counted:
			if counted[mode] < prev.get(mode, 0):
				fail("ValidationFailed", "The running batch total is below the one counted at the previous close of this terminal; "
					"if the card machine was settled since then, say so (terminal_settled)",
					reason="batch_below_previous", mode_of_payment=mode, previous_minor=prev.get(mode, 0),
					previous_at=str(head.get("at") or ""), chain=CHAIN_DAY if day is not None else CHAIN_BOUNDARY)
			gap = pending.pop(mode, None)
			own[mode] = counted[mode] - prev.get(mode, 0) - (gap["minor"] if gap else 0)
			running[mode] = counted[mode]
			if gap and gap["minor"]:
				carried[mode] = gap
		else:
			own[mode] = 0
	return {"own": own, "running": running, "pending": {m: p for m, p in pending.items() if p["minor"]}, "carried": carried,
		"unverified": unverified, "chain": CHAIN_DAY if day is not None else CHAIN_BOUNDARY, "settled": bool(settled),
		"after": head.get("name"), "after_kind": head.get("kind")}


def running_for(opening_entry):
	"""The running batch totals recorded at the close of a shift (None when it closed on the ``shift`` basis)."""
	import json

	from daybox_adapter.api import identity

	if not frappe.db.table_exists(identity.AUDIT_DT):
		return None
	r = frappe.db.get_value(identity.AUDIT_DT, {"event": BATCH_EVENT, "opening_entry": opening_entry}, "details")
	return (json.loads(r).get("running_minor") if r else None)


def running_modes_for(opening_entry):
	"""OI-97: the modes a running-basis close counted as the day's running total (None when it closed on the ``shift`` basis; a
	close before 2026-12-25 recorded none: every non-cash mode it counted, ``running_minor``'s keys)."""
	import json

	from daybox_adapter.api import identity

	if not frappe.db.table_exists(identity.AUDIT_DT):
		return None
	r = frappe.db.get_value(identity.AUDIT_DT, {"event": BATCH_EVENT, "opening_entry": opening_entry}, "details")
	if not r:
		return None
	d = json.loads(r)
	return d["running_modes"] if "running_modes" in d else sorted(d.get("shift_minor") or d.get("running_minor") or {})


def unverified_for(opening_entry) -> dict:
	"""R4-03: what the close of a shift left to reconcile: ``not_counted`` (modes a forced close did not read off the machine,
	expected tenders per mode) and ``carried`` (earlier uncounted tenders this close's count took off its own figure)."""
	import json

	from daybox_adapter.api import identity

	if not frappe.db.table_exists(identity.AUDIT_DT):
		return {"not_counted": {}, "carried": {}}
	r = frappe.db.get_value(identity.AUDIT_DT, {"event": BATCH_EVENT, "opening_entry": opening_entry}, "details")
	d = json.loads(r) if r else {}
	return {"not_counted": d.get("unverified_minor") or {}, "carried": d.get("carried_unverified") or {}}


NOT_COUNTED_EVENT = "shift.mode_not_counted"


def uncounted_needing_approval(uncounted: dict) -> dict:
	"""OI-94: the uncounted modes of a shift-basis close that need the variance approval: card modes (Mode of Payment type Bank,
	the card machine's batch) by default, every one with ``daybox_close_not_counted_approval`` = ``all``. ASSUMED DEFAULT
	(owner may change): OWNER_DECISIONS.md."""
	every = str(frappe.conf.get("daybox_close_not_counted_approval") or "card").strip().lower() == "all"
	return {m: v for m, v in uncounted.items() if every or is_card(m)}


def not_counted_for(opening_entry) -> dict:
	"""OI-94: {mode: expected minor} the close of a shift did not count (``shift.mode_not_counted``), plus R4-03's card modes a
	forced close on the running basis did not read off the machine."""
	import json

	from daybox_adapter.api import identity

	if not frappe.db.table_exists(identity.AUDIT_DT):
		return {}
	r = frappe.db.get_value(identity.AUDIT_DT, {"event": NOT_COUNTED_EVENT, "opening_entry": opening_entry}, "details")
	out = dict((json.loads(r) if r else {}).get("not_counted_minor") or {})
	for m, v in (unverified_for(opening_entry)["not_counted"] or {}).items():
		out.setdefault(m, v)
	return out


def not_counted_modes(opening_entry) -> list:
	return sorted(not_counted_for(opening_entry))


def tolerance(mode, cash_tolerance: int) -> int:
	"""Close tolerance of a mode: the tenant's cash tolerance for cash, none for card and other electronic modes."""
	return cash_tolerance if is_cash(mode) else 0
