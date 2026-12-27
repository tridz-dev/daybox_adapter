# SPDX-License-Identifier: GPL-3.0-only
"""DBX-04 shift_status, DBX-05 shift_open, DBX-06 shift_close_prepare, DBX-07 shift_close."""

import json

import frappe
from frappe.exceptions import UniqueValidationError
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime, nowdate

from daybox_adapter.api import common, identity, limits
from daybox_adapter.api.errors import DayBoxError, fail

OE = "POS Opening Entry"
CE = "POS Closing Entry"


# ---- representation ---------------------------------------------------------------------------


def _shift_status(oe) -> str:
	if oe.docstatus == 2:
		return "Cancelled"
	if oe.status == "Open":
		return "Closing" if oe.get("daybox_state") == "Closing" else "Open"
	return "Closed" if oe.status == "Closed" else oe.status


def shift_dict(oe_name: str) -> dict:
	oe = frappe.get_doc(OE, oe_name)
	invoices = _session_invoices(oe) if oe.status == "Open" else []
	return {
		"status": _shift_status(oe),
		"opening_entry": oe.name,
		"pos_profile": oe.pos_profile,
		"terminal_id": oe.get("daybox_terminal_id"),
		"cashier": oe.user,
		"period_start": get_datetime(oe.period_start_date).isoformat(),
		"posting_date": str(oe.posting_date),
		"stale": getdate(oe.period_start_date) != getdate(),
		"opening_balances": [
			{"mode_of_payment": d.mode_of_payment, "amount_minor": common.to_minor(d.opening_amount)}
			for d in oe.balance_details
		],
		"sale_count": len(invoices),
		"checklist": _loads(oe.get("daybox_checklist")),
		"closing_entry": oe.get("pos_closing_entry") or None,
	}


def _loads(text):
	try:
		return json.loads(text) if text else None
	except ValueError:
		return None


def _truthy(v) -> bool:
	return v in (True, 1, "1", "true", "True")


# ---- configurable checklist (a DayBox extension: ERPNext has none) -------------------------------


def checklist_config(phase: str | None = None) -> list:
	"""Site config ``daybox_shift_checklist`` normalised: [{id, label, required, phase}]. Malformed entries are skipped."""
	raw = frappe.conf.get("daybox_shift_checklist")
	out, seen = [], set()
	if not isinstance(raw, list):
		return out
	for e in raw:
		if not isinstance(e, dict):
			continue
		i, label, ph = e.get("id"), e.get("label"), e.get("phase")
		if not isinstance(i, str) or not i.strip() or not isinstance(label, str) or not label.strip() or ph not in ("open", "close"):
			continue
		if i in seen:
			continue
		seen.add(i)
		out.append({"id": i, "label": label, "required": bool(e.get("required")), "phase": ph})
	return [c for c in out if phase in (None, c["phase"])]


def _checklist_answers(phase: str, answers):
	"""Validate the answers against the configured items of ``phase``; returns the document to store (None when no item is
	configured for the phase: the answers are then ignored)."""
	items = checklist_config(phase)
	if not items:
		return None
	answers = common.parse(answers)
	if answers is None:
		answers = []
	if not isinstance(answers, list):
		fail("ValidationFailed", "checklist must be a list of {id, done, note}", reason="checklist")
	by_id = {c["id"]: c for c in items}
	given = {}
	for a in answers:
		if not isinstance(a, dict) or not isinstance(a.get("id"), str) or a["id"] not in by_id or a["id"] in given \
			or not isinstance(a.get("done"), bool):
			fail("ValidationFailed", "checklist has a malformed, duplicate or unknown item", reason="checklist")
		note = a.get("note")
		if note is not None and (not isinstance(note, str) or len(note) > 500):
			fail("ValidationFailed", "checklist note must be a string of at most 500 characters", reason="checklist")
		given[a["id"]] = (a["done"], note or None)
	missing = [c["id"] for c in items if c["required"] and not given.get(c["id"], (False,))[0]]
	if missing:
		fail("ValidationFailed", "Required checklist items are not done", reason="checklist_incomplete", missing=missing)
	return {"phase": phase, "by": frappe.session.user, "at": now_datetime().isoformat(),
		"items": [{"id": c["id"], "label": c["label"], "required": c["required"], "done": given.get(c["id"], (False, None))[0],
			"note": given.get(c["id"], (False, None))[1]} for c in items]}


def _checklist_audit(stored, oe_name, oe, request_id):
	if stored:
		identity.audit("shift.checklist", terminal_id=oe.get("daybox_terminal_id"), pos_profile=oe.get("pos_profile"),
			opening_entry=oe_name, request_id=request_id, details={"phase": stored["phase"], "items": stored["items"]})


def current_shift(pos_profile: str | None = None) -> dict:
	filters = {"status": "Open", "docstatus": 1}
	if pos_profile:
		filters["pos_profile"] = pos_profile
	else:
		filters["user"] = frappe.session.user
	name = frappe.db.get_value(OE, filters, "name", order_by="period_start_date desc")
	return shift_dict(name) if name else {"status": "None"}


# ---- native helpers (ERPNext internals, doc 22 section 8) ------------------------------------


def _session_invoices(oe):
	from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_session_invoices

	return get_session_invoices(oe.period_start_date, now_datetime(), oe.pos_profile, oe.user)


def expected_figures(oe) -> dict:
	"""Per-mode expected cash from the invoices of the shift (doc 22 section 4.7).

	expected = opening + sales (payment rows as tendered) - returns - change given.
	"""
	from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
		get_change_payment_row,
		get_payment_rows_by_invoice,
		get_taxes,
	)

	invoices = _session_invoices(oe)
	rows_by_invoice = get_payment_rows_by_invoice(invoices) if invoices else {}
	modes = {}

	def row(mode):
		return modes.setdefault(mode, {"opening": 0, "sales": 0, "returns": 0, "change": 0})

	for d in oe.balance_details:
		row(d.mode_of_payment)["opening"] += common.to_minor(d.opening_amount)
	for p in frappe.get_cached_doc("POS Profile", oe.pos_profile).get("payments"):
		row(p.mode_of_payment)
	for inv in invoices:
		rows = rows_by_invoice.get((inv.doctype, inv.name), [])
		for r in rows:
			m = row(r.mode_of_payment)
			if inv.is_return:
				m["returns"] += -common.to_minor(r.amount)
			else:
				m["sales"] += common.to_minor(r.amount)
		if flt(inv.change_amount):
			cr = get_change_payment_row(rows, inv.account_for_change_amount)
			if cr:
				row(cr.mode_of_payment)["change"] += common.to_minor(inv.change_amount)
	movements = {}
	for mv in frappe.get_all("DayBox Cash Movement", filters={"opening_entry": oe.name},
		fields=["mode_of_payment", "kind", "amount"]):
		sign = 1 if mv.kind == "pay_in" else -1
		movements[mv.mode_of_payment] = movements.get(mv.mode_of_payment, 0) + sign * common.to_minor(mv.amount)
		row(mv.mode_of_payment)
	expected = []
	for mode, m in modes.items():
		expected.append(
			{
				"mode_of_payment": mode,
				"opening_minor": m["opening"],
				"sales_minor": m["sales"],
				"returns_minor": m["returns"],
				"change_given_minor": m["change"],
				"cash_movements_minor": movements.get(mode, 0),
				"expected_minor": m["opening"] + m["sales"] - m["returns"] - m["change"] + movements.get(mode, 0),
			}
		)
	taxes = [
		{"account_head": t.account_head, "amount_minor": common.to_minor(t.tax_amount)}
		for t in (get_taxes(invoices) if invoices else [])
	]
	return {
		"invoices": invoices,
		"unconfirmed_attempts": frappe.db.count("DayBox Payment Attempt",
			{"opening_entry": oe.name, "state": ["in", ["unknown", "sent_to_device"]]}),
		"unclaimed_approved": unclaimed_approved(oe.name),
		"expected": expected,
		"invoice_count": len(invoices),
		"net_sales_minor": sum(common.to_minor(i.net_total) for i in invoices),
		"taxes": taxes,
	}


def money_sides(invoices) -> dict:
	"""Sales and returns as paid (DESIGN_REVIEW fix 4; the till reads them with ``daybox_core::summary``): per side the
	count, the grand total and the rounding adjustment, all positive magnitudes. ERPNext settles a bill at
	``rounded_total or grand_total`` while the closing entry and the X report used to sum ``grand_total`` (a ₹507.00 bill
	read ₹507.36), so the rounding travels as its own figure and every screen shows the same sales, returns and net."""
	by_dt = {}
	for i in invoices:
		by_dt.setdefault(i.get("doctype") or "Sales Invoice", []).append(i.name)
	rounded = {}
	for dt, names in by_dt.items():
		for r in frappe.get_all(dt, filters={"name": ["in", names]}, fields=["name", "rounded_total"]):
			rounded[(dt, r.name)] = r.rounded_total
	out = {k: {"count": 0, "total_minor": 0, "rounding_minor": 0} for k in ("sales", "returns")}
	for i in invoices:
		side = out["returns" if i.is_return else "sales"]
		grand = abs(common.to_minor(i.grand_total))
		rt = rounded.get((i.get("doctype") or "Sales Invoice", i.name))
		settled = abs(common.to_minor(rt)) if flt(rt) else grand
		side["count"] += 1
		side["total_minor"] += grand
		side["rounding_minor"] += settled - grand
	return out


def unclaimed_approved(oe_name) -> list:
	"""Approved card or phone attempts of the shift that no bill claimed (the provider took the money, no invoice holds it),
	per mode: [{mode_of_payment, count, amount_minor}]. A close refuses while any is left; a supervisor resolves each through
	``payment_attempt_resolve`` (refunded or not_charged, with evidence)."""
	by_mode = {}
	for a in frappe.get_all("DayBox Payment Attempt", filters={"opening_entry": oe_name, "state": "approved", "invoice": ["is", "not set"]},
		fields=["mode_of_payment", "amount"]):
		m = by_mode.setdefault(a.mode_of_payment, {"mode_of_payment": a.mode_of_payment, "count": 0, "amount_minor": 0})
		m["count"] += 1
		m["amount_minor"] += common.to_minor(a.amount)
	return sorted(by_mode.values(), key=lambda m: m["mode_of_payment"])


def _lock_opening(name: str, exclusive=True):
	"""Row lock on the POS Opening Entry: the sale fence (doc 22 section 4.11)."""
	suffix = "for update" if exclusive else "lock in share mode"
	rows = frappe.db.sql(
		f"select name, status, docstatus, user, daybox_cashier, pos_profile, daybox_state, daybox_terminal_id, period_start_date "
		f"from `tab{OE}` where name=%s {suffix}",
		(name,),
		as_dict=True,
	)
	if not rows:
		fail("ShiftNotOpen", f"POS Opening Entry {name} not found", opening_entry=name)
	return rows[0]


def _clear_unique_message():
	frappe.local.message_log = []
	frappe.local.response.pop("daybox_error", None)


def _is_request_id_collision(exc) -> bool:
	return "daybox_request_id" in str(exc)


# ---- operations -------------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_status(pos_profile: str | None = None, opening_entry: str | None = None):
	is_sup = common.require_cashier()
	if opening_entry:
		common.end_snapshot()
		row = frappe.db.get_value(OE, opening_entry, ["user"], as_dict=True)
		if not row:
			fail("ShiftNotOpen", f"POS Opening Entry {opening_entry} not found", opening_entry=opening_entry)
		if row.user != frappe.session.user and not is_sup:
			fail("PermissionDenied", "Only the cashier of the shift or a supervisor can read it")
		identity.guard_shift(frappe.db.get_value(OE, opening_entry, ["name", "daybox_terminal_id", "pos_profile"], as_dict=True), is_sup, "shift_status")
		return {"meta": common.meta(), "shift": shift_dict(opening_entry)}
	if pos_profile:
		common.profile_for_user(pos_profile)
	return {"meta": common.meta(), "shift": current_shift(pos_profile)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_open(terminal_id: str, pos_profile: str, request_id: str, balance_details=None, payload_hash: str | None = None,
	checklist=None):
	"""Open (or resume) the shift of this terminal, idempotent by request_id."""
	common.require_cashier()
	identity.check_bound(identity.require_session(), terminal_id, pos_profile)  # R2-02: the shift is the session's own till and profile
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	common.check_wire_hash(payload_hash)  # before the balances are normalised in place
	balances = common.parse(balance_details) or []
	if not isinstance(balances, list):
		fail("ValidationFailed", "balance_details must be a list", reason="malformed")
	profile = common.profile_for_user(pos_profile)
	common.check_pricing_engine(profile)  # the refusal of bootstrap, again: an app may have been installed since (review R4-5)
	if not isinstance(terminal_id, str) or not terminal_id.strip():
		fail("ValidationFailed", "terminal_id is required", reason="terminal_id")
	seen_modes = set()
	for b in balances:
		if not isinstance(b, dict) or b.get("mode_of_payment") in seen_modes:
			fail("ValidationFailed", "balance_details has a malformed or duplicate row", reason="balance_details")
		seen_modes.add(b.get("mode_of_payment"))
		b["amount_minor"] = common.minor(b.get("amount_minor"), "amount_minor", minimum=0)
	name = common.lock_name(request_id)
	if not common.acquire_lock(name):
		fail("DuplicateInFlight", "A request with this id is already running", request_id=request_id)
	user_lock = None
	try:
		common.begin_read_committed()
		existing = frappe.db.get_value(OE, {"daybox_request_id": request_id}, ["name", "user"], as_dict=True)
		if existing:
			if existing.user != frappe.session.user and not common.is_supervisor():
				fail("IdempotencyKeyReused", "request_id belongs to another cashier", request_id=request_id)
			prior = frappe.db.get_value(OE, existing.name, ["daybox_terminal_id", "pos_profile"], as_dict=True)  # R2-09
			if (prior.daybox_terminal_id and prior.daybox_terminal_id != terminal_id) or prior.pos_profile != pos_profile:
				fail("IdempotencyKeyReused", "request_id was used for another till or profile", request_id=request_id)
			return {"meta": common.meta(), "shift": shift_dict(existing.name), "replayed": True}

		# The POS Profile row lock closes the check-then-insert race (ESCALATIONS #2). The open rows are then
		# read without locking (index pos_profile,status,docstatus): the profile lock already serialises
		# openings of this profile, and sales on other profiles are not queued behind it (review H2).
		# R2-07: one person, one open shift. The person's lock comes first, then the profile's (a fixed order, no cycle), so two
		# tills opening for the same cashier at once serialise here; the unique index on ``daybox_open_user`` is the DB-level guard.
		user_lock = f"dbx:{frappe.local.site}:shiftuser:{frappe.session.user}"
		if cint(frappe.db.sql("select get_lock(%s, %s)", (user_lock, cint(frappe.conf.get("daybox_shift_user_lock_wait_s") or 10)))[0][0]) != 1:
			fail("DuplicateInFlight", "This person is already opening a shift", reason="user_lock")
		frappe.db.sql("select name from `tabPOS Profile` where name=%s for update", (pos_profile,))
		open_rows = frappe.db.sql(
			f"select name, user, daybox_cashier, daybox_terminal_id from `tab{OE}` where pos_profile=%s and status='Open' and docstatus=1",
			(pos_profile,),
			as_dict=True,
		)
		who = common.acting_cashier()
		for o in open_rows:
			if o.user == frappe.session.user and (o.daybox_terminal_id or terminal_id) == terminal_id:
				frappe.db.commit()
				return {"meta": common.meta(), "shift": shift_dict(o.name), "replayed": True}
		for o in open_rows:
			fail("ShiftAlreadyOpen", f"{pos_profile} already has an open shift ({o.user}'s); close it first", opening_entry=o.name,
				cashier=o.user)
		if frappe.db.exists(OE, {"user": frappe.session.user, "status": "Open", "docstatus": 1}):
			fail("ShiftAlreadyOpen", "Cashier is currently assigned to another POS", user=frappe.session.user)

		if common.require_naming_series() and not profile.get("daybox_naming_series"):
			# one series per profile: without it every profile of the company queues on one series row until commit
			# (about 1.4 s per sale, DEVIATIONS 29). Opening a shift is where a misconfigured profile is caught.
			fail("ValidationFailed", f"POS Profile {pos_profile} has no daybox_naming_series; set one (one series per profile)",
				reason="naming_series", pos_profile=pos_profile)
		stored = _checklist_answers("open", checklist)
		allowed = {p.mode_of_payment for p in profile.get("payments")}
		actor = frappe.session.user
		doc = frappe.new_doc(OE)
		doc.update(
			{
				"period_start_date": now_datetime(),
				"posting_date": nowdate(),
				"user": frappe.session.user,
				"pos_profile": pos_profile,
				"company": profile.company,
				"daybox_request_id": request_id,
				"daybox_terminal_id": terminal_id,
				"daybox_cashier": who,
				"daybox_state": "Open",
				"daybox_checklist": json.dumps(stored) if stored else None,
			}
		)
		for b in balances:
			mode = b.get("mode_of_payment")
			if mode not in allowed:
				fail("ModeNotMapped", f"Mode {mode} is not on POS Profile {pos_profile}", mode=mode)
			doc.append("balance_details", {"mode_of_payment": mode, "opening_amount": common.to_money(b["amount_minor"])})
		try:
			doc.flags.ignore_permissions = True
			with common.elevated():
				common.stamp(doc, actor)
				doc.insert()
				doc.submit()
		except UniqueValidationError as e:
			if "daybox_open_user" in str(e):  # the DB-level guard of R2-07
				_clear_unique_message()
				frappe.db.rollback()
				fail("ShiftAlreadyOpen", "Cashier is currently assigned to another POS", user=frappe.session.user)
			if not _is_request_id_collision(e):
				raise
			_clear_unique_message()
			frappe.db.rollback()
			existing = frappe.db.get_value(OE, {"daybox_request_id": request_id}, "name")
			if existing:
				return {"meta": common.meta(), "shift": shift_dict(existing), "replayed": True}
			raise
		except frappe.ValidationError as e:
			if isinstance(e, DayBoxError):
				raise
			fail("ValidationFailed", common.plain(e), native_exc=type(e).__name__)
		_checklist_audit(stored, doc.name, doc, request_id)
		from daybox_adapter.api.park import adopt_carried

		adopt_carried(terminal_id, doc.name)  # bills carried over from the last shift of this terminal and profile
		frappe.db.commit()
		return {"meta": common.meta(), "shift": shift_dict(doc.name), "replayed": False}
	except BaseException:
		frappe.db.rollback()  # before the lock goes, like common.request_lock
		raise
	finally:
		if user_lock:
			frappe.db.sql("select release_lock(%s)", (user_lock,))
		common.release_lock(name)


_plain = common.plain


def _parked_filters(opening_entry: str) -> dict:
	"""The open held bills of a shift: on its own till (a bill a supervisor moved to another till, ``park.held_transfer``,
	keeps its shift until that till adopts it, and no longer holds this close)."""
	f = {"opening_entry": opening_entry, "status": "parked"}
	term = frappe.db.get_value(OE, opening_entry, "daybox_terminal_id")
	if term:
		f["terminal_id"] = term
	return f


def _parked_ids(opening_entry: str) -> list:
	return frappe.get_all("DayBox Parked Bill", filters=_parked_filters(opening_entry), pluck="name")


def _parked_count(opening_entry: str) -> int:
	return frappe.db.count("DayBox Parked Bill", _parked_filters(opening_entry))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_close_prepare(opening_entry: str, request_id: str | None = None):
	"""Fence the shift (daybox_state=Closing) and compute expected per mode. Idempotent.
	``shift_close_abort`` lifts the fence."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	common.begin_read_committed()  # the exclusive lock wait ends with a view that sees the sale it waited for
	oe = _lock_opening(opening_entry, exclusive=True)
	if oe.status != "Open" or oe.docstatus != 1:
		fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
	if oe.user != frappe.session.user and not is_sup:
		fail("PermissionDenied", "Only the cashier of the shift or a supervisor can close it")
	identity.guard_shift(oe, is_sup, "shift_close_prepare")
	frappe.db.set_value(OE, opening_entry, "daybox_state", "Closing", update_modified=False)
	doc = frappe.get_doc(OE, opening_entry)
	fig = expected_figures(doc)
	frappe.db.commit()
	running_set = set(_cb().running_modes(oe.pos_profile, [e["mode_of_payment"] for e in fig["expected"]]))
	out = {
		"meta": common.meta(),
		"shift": shift_dict(opening_entry),
		# OI-97: each mode's class from its ERPNext type and whether its count is the day's running total (cardbatch)
		"modes": [{"mode_of_payment": e["mode_of_payment"], "is_cash": _cb().is_cash(e["mode_of_payment"]),
			"class": _cb().mode_class(e["mode_of_payment"]), "card_batch_running": e["mode_of_payment"] in running_set}
			for e in fig["expected"]],
		"unconfirmed_attempts": fig["unconfirmed_attempts"],
		"unclaimed_approved": fig["unclaimed_approved"],
		"parked_count": _parked_count(opening_entry),
		"unposted_movements": _unposted_movements(opening_entry),  # M3: pay-ins, pay-outs and drops with no ledger entry
		"card_batch_basis": _cb().batch_basis(oe.pos_profile),
	}
	if is_sup:
		# A supervisor's own view (and the harness drain): the figures. A cashier counts blind: the expected amounts are
		# only in the shift_close reply, after the count is submitted (DESIGN S-07, ADAPTER_REQUESTS 9).
		out.update({"expected": fig["expected"], "invoice_count": fig["invoice_count"],
			"net_sales_minor": fig["net_sales_minor"], "taxes": fig["taxes"]})
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_close_abort(opening_entry: str):
	"""DBX-08: lift the close fence (daybox_state back to Open) so sales can resume. Idempotent. Only the
	shift's cashier or a supervisor; takes the same exclusive row lock as prepare and close."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	common.begin_read_committed()
	oe = _lock_opening(opening_entry, exclusive=True)
	if oe.status != "Open" or oe.docstatus != 1:
		fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
	if oe.user != frappe.session.user and not is_sup:
		fail("PermissionDenied", "Only the cashier of the shift or a supervisor can abort its close")
	identity.guard_shift(oe, is_sup, "shift_close_abort")
	if oe.daybox_state == "Closing":
		frappe.db.set_value(OE, opening_entry, "daybox_state", "Open", update_modified=False)
	frappe.db.commit()
	return {"meta": common.meta(), "shift": shift_dict(opening_entry)}


def sees_expected(is_sup: bool, profile=None) -> bool:
	"""Blind count (XREPORT-BLIND): a cashier must not read the expected drawer figure mid-shift, or the blind close is
	moot. Supervisors always see it; a cashier only when the tenant opts in (site config
	``daybox_cashier_sees_expected_cash``, or ``cashier_sees_expected_cash`` in the POS Profile's ``daybox_limits``)."""
	return bool(is_sup) or bool(cint(limits.get("cashier_sees_expected_cash", 0, profile) or 0))


def blind_rows(rows: list) -> list:
	"""Per-mode rows without the expected amount (sales, returns, change and movements stay)."""
	return [{k: v for k, v in r.items() if k != "expected_minor"} for r in rows]


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def cash_reconciliation(opening_entry: str | None = None):
	"""DBX-25 X report: expected per mode, sales, returns, movements. Read only (no fence)."""
	is_sup = common.require_cashier()
	name = common.open_shift_for_caller(opening_entry)
	if not name:
		fail("ShiftNotOpen", "No open shift", opening_entry=opening_entry)
	common.end_snapshot()
	oe = frappe.get_doc(OE, name)
	if oe.status != "Open":
		fail("ShiftNotOpen", f"{name} is not open", opening_entry=name)
	if oe.user != frappe.session.user and not is_sup:
		fail("PermissionDenied", "Only the cashier of the shift or a supervisor can read its figures")
	identity.guard_shift(oe, is_sup, "cash_reconciliation")
	fig = expected_figures(oe)
	rows = fig["expected"] if sees_expected(is_sup, oe.pos_profile) else blind_rows(fig["expected"])
	return {"meta": common.meta(), "shift": shift_dict(name), "expected": rows, "invoice_count": fig["invoice_count"],
		"net_sales_minor": fig["net_sales_minor"], "taxes": fig["taxes"], "unconfirmed_attempts": fig["unconfirmed_attempts"],
		"unclaimed_approved": fig["unclaimed_approved"]}


def _cb():
	from daybox_adapter.api import cardbatch

	return cardbatch


def _unposted_movements(oe_name) -> int:
	return len(frappe.get_all("DayBox Cash Movement", filters={"opening_entry": oe_name, "journal_entry": ["is", "not set"]}, pluck="name"))


def _card_batch(ce) -> list:
	"""Card and electronic tenders of a closed shift against the batch totals counted at close (cardbatch.summary)."""
	from daybox_adapter.api import cardbatch

	counted = {r.mode_of_payment: common.to_minor(r.closing_amount) for r in ce.payment_reconciliation}
	return cardbatch.summary(ce.sales_invoices, counted)


def _close_result(ce_name: str, replayed: bool) -> dict:
	ce = frappe.get_doc(CE, ce_name)
	rows = [
		{
			"mode_of_payment": r.mode_of_payment,
			"expected_minor": common.to_minor(r.expected_amount),
			"counted_minor": common.to_minor(r.closing_amount),
			"difference_minor": common.to_minor(r.difference),
		}
		for r in ce.payment_reconciliation
	]
	return {
		"meta": common.meta(),
		"closing_entry": ce.name,
		"status": ce.status if ce.status in ("Submitted", "Queued", "Failed") else "Submitted",
		"rows": rows,
		"total_difference_minor": sum(r["difference_minor"] for r in rows),
		"variance_approved_by": ce.get("daybox_approved_by"),
		"card_batch": _card_batch(ce),
		"card_unverified": _cb().unverified_for(ce.pos_opening_entry),  # R4-03
		"not_counted": _cb().not_counted_modes(ce.pos_opening_entry),  # OI-94: modes closed at their expected figure, not counted
		"card_settled": _cb().settled_for(ce.pos_opening_entry),  # OI-96: the close recorded a settlement of the card machine
		"replayed": replayed,
		# the closed shift's sales and returns as paid, the same figures as the X report and the receipts
		**money_sides([frappe._dict(name=r.sales_invoice, grand_total=r.grand_total, is_return=r.is_return, doctype="Sales Invoice")
			for r in ce.sales_invoices]),
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_close(opening_entry: str, request_id: str, counts=None, variance_reason: str | None = None,
	supervisor_token: str | None = None, difference=None, payload_hash: str | None = None,
	carry_over_parked=False, checklist=None, card_batch_per_mode=None, terminal_settled=None, terminal_batch_no=None):
	"""Close the shift with counted cash. The difference is always recomputed here; any client
	``difference`` is ignored. ``card_batch_per_mode`` (API level 6, capability ``card_batch_per_mode``): the till keyed a running
	total only for the modes ``settings.card_batch_running_modes`` names (OI-97); absent, every non-cash mode on the running
	basis is a running total, as a till below level 6 keys it. ``terminal_settled`` (API level 7, capability
	``card_batch_settled``, OI-96): the till asked whether the card machine was settled since the last close: true records the
	settlement (``terminal_batch_no``: its batch number, optional) and the count starts a new batch; true or false chains the
	running total by settlement, across midnight. Absent (a till below level 7): the closes of one opening date, as before.
	Both are ignored on the ``shift`` basis."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	common.check_wire_hash(payload_hash)  # before the counts are normalised in place
	if card_batch_per_mode not in (None, False, True, 0, 1):
		fail("ValidationFailed", "card_batch_per_mode must be true or false", reason="card_batch_per_mode")
	if terminal_settled not in (None, False, True, 0, 1):
		fail("ValidationFailed", "terminal_settled must be true or false", reason="terminal_settled")
	terminal_batch_no = _cb().check_batch_no(terminal_batch_no)
	if terminal_batch_no and not terminal_settled:
		fail("ValidationFailed", "terminal_batch_no goes with terminal_settled", reason="terminal_batch_no")
	counts = common.parse(counts) or []
	if not isinstance(counts, list) or any(not isinstance(c, dict) or not c.get("mode_of_payment") for c in counts):
		fail("ValidationFailed", "counts must be a list of {mode_of_payment, counted_minor}", reason="counts")
	not_counted = set()
	for c in counts:
		nc = c.get("not_counted")  # R4-03: a forced close says so explicitly for a card mode nobody read off the machine
		if nc not in (None, False, True):
			fail("ValidationFailed", "not_counted must be true or false", reason="not_counted")
		if nc:
			not_counted.add(c["mode_of_payment"])
			c["counted_minor"] = 0
		c["counted_minor"] = common.minor(c.get("counted_minor"), "counted_minor", minimum=0)
	name = common.lock_name(request_id)
	if not common.acquire_lock(name):
		fail("DuplicateInFlight", "A request with this id is already running", request_id=request_id)
	try:
		common.begin_read_committed()
		# The exclusive row lock comes before any figure is read (review B3): a sale holding the shared
		# fence finishes first, and this READ COMMITTED transaction then sees its invoice.
		oe = _lock_opening(opening_entry, exclusive=True)
		existing = frappe.db.get_value(CE, {"daybox_request_id": request_id}, ["name", "pos_opening_entry", "user"], as_dict=True)
		if existing:
			if existing.pos_opening_entry != opening_entry or (existing.user != frappe.session.user and not is_sup):
				fail("IdempotencyKeyReused", "request_id was used for another shift", request_id=request_id)
			identity.guard_shift(oe, is_sup, "shift_close")  # R4-12: a replay shows the result only to whom the close itself may
			return _close_result(existing.name, True)
		if oe.status != "Open" or oe.docstatus != 1:
			fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
		if oe.user != frappe.session.user and not is_sup:
			fail("PermissionDenied", "Only the cashier of the shift or a supervisor can close it")
		identity.guard_shift(oe, is_sup, "shift_close")
		oe_doc = frappe.get_doc(OE, opening_entry)
		fig = expected_figures(oe_doc)
		if fig["unconfirmed_attempts"]:
			fail("PaymentAttemptUnknown", "A card or phone payment attempt is unconfirmed; resolve it before closing",
				unconfirmed_attempts=fig["unconfirmed_attempts"])
		if fig["unclaimed_approved"]:
			fail("PaymentAttemptUnknown", "An approved card or phone payment is not attached to any bill; a supervisor must "
				"resolve it (refunded or not charged) before closing", reason="approved_unclaimed",
				unclaimed_approved=fig["unclaimed_approved"])
		parked = _parked_ids(opening_entry)
		if parked and not _truthy(carry_over_parked):
			fail("ParkedBillsOpen", "Parked bills are still open on this shift; recall or discard them, or carry them over",
				parked_count=len(parked))
		if parked:
			identity.audit("shift.carry_over_parked", terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile,
				opening_entry=opening_entry, request_id=request_id, details={"count": len(parked), "park_ids": parked})
		stored = _checklist_answers("close", checklist)

		counted = {}
		for c in counts:
			counted[c["mode_of_payment"]] = counted.get(c["mode_of_payment"], 0) + c["counted_minor"]
		expected = {e["mode_of_payment"]: e for e in fig["expected"]}
		unknown = set(counted) - set(expected)
		missing = {m for m, e in expected.items() if m not in counted and (e["expected_minor"] or e["sales_minor"])}
		if unknown or missing:
			fail("ValidationFailed", "Counts must cover each mode with money in it",
				reason="counts", unknown=sorted(unknown), missing=sorted(missing))
		from daybox_adapter.api import cardbatch

		running = None
		forced = oe.user != frappe.session.user and is_sup
		running_basis = cardbatch.batch_basis(oe.pos_profile) == cardbatch.RUNNING
		if running_basis and not_counted and (not forced or any(cardbatch.is_cash(m) or m not in expected for m in not_counted)):
			fail("ValidationFailed", "not_counted is only for a card mode of a supervisor's forced close on the running card basis",
				reason="not_counted")
		# OI-94 (API level 5, ``close_not_counted``): on the shift basis a till marks the modes its close did not ask for (it
		# has no figure the cashier counted, and its own may be 0 after a restart) instead of sending a figure nobody counted.
		# Cash is always counted. A mode with nothing in it has nothing to count. The mode closes at its expected figure, is
		# named ``not_counted`` in the result, the audit (``shift.mode_not_counted``) and the Z report, and a card mode (or every
		# mode, ``daybox_close_not_counted_approval`` = ``all``) needs the variance approval for its whole expected figure.
		uncounted = {}
		if not running_basis and not_counted:
			if any(cardbatch.is_cash(m) for m in not_counted):
				fail("ValidationFailed", "Cash is always counted at a close", reason="not_counted")
			for m in sorted(not_counted):
				e = expected[m]
				if e["expected_minor"] or e["sales_minor"]:
					uncounted[m] = e["expected_minor"]
					counted[m] = e["expected_minor"]
		if running_basis:
			# M2: two shifts on one terminal: the keyed figure of a card mode is the terminal's cumulative batch of the day. R4-03:
			# a forced close keys it like the owner would (read off the machine, or a photo of the slip), or marks the mode
			# not_counted; the server never supplies the figure itself, so no unverified number enters the running chain
			# OI-97: a level-6 till keyed a running total only for the running modes (card modes by ERPNext type unless
			# card_batch_mode_basis says otherwise); an older till keyed one for every non-cash mode
			per_mode = bool(card_batch_per_mode)
			rmodes = set(cardbatch.running_modes(oe.pos_profile, list(expected))) if per_mode else None
			# OI-96: a level-7 till said whether the machine was settled since the last close: the chain is the batch since the
			# last settlement, across midnight (a settlement now: a new batch from 0); an older till chains by opening date
			by_boundary = terminal_settled is not None
			rc = cardbatch.running_counts(counted, expected, oe.daybox_terminal_id,
				None if by_boundary else getdate(oe.period_start_date), not_counted=not_counted, opening_entry=opening_entry,
				running=rmodes, pos_profile=oe.pos_profile, settled=bool(terminal_settled))
			rc["modes"] = sorted(rmodes) if per_mode else sorted(m for m in expected if not cardbatch.is_cash(m))
			rc["per_mode"] = per_mode
			counted, running = rc["own"], rc
		unverified = running["unverified"] if running else cardbatch.uncounted_needing_approval(uncounted)
		carried = running["carried"] if running else {}
		diffs = {m: counted.get(m, 0) - e["expected_minor"] for m, e in expected.items()}
		tolerance = cint(limits.get("cash_variance_tolerance_minor", 0, oe.pos_profile) or 0)
		from daybox_adapter.api import cardbatch

		# a card or other electronic mode has no tolerance: its count is the terminal batch total (OI-06, T-HW1)
		over = {m: d for m, d in diffs.items() if abs(d) > cardbatch.tolerance(m, tolerance)}
		approved_by = None
		if over or unverified:
			# R4-03: a card mode left uncounted needs the same second supervisor as a difference, for its whole expected figure
			amount = sum(abs(d) for d in over.values()) + sum(unverified.values())
			extra = {**({"card_not_counted_minor": unverified} if unverified else {}),
				**({"carried_unverified": carried} if carried else {})}
			# a supervisor's forced close of another till's shift is approved on the closing till (identity.approval_till)
			appr_till, appr_profile = identity.approval_till(oe, is_sup)
			appr = identity.Approval(supervisor_token, "variance_approval", request_id, appr_till, opening_entry, oe.user,
				is_sup=is_sup, role_user=common.approval(oe.user, is_sup), amount_minor=amount, pos_profile=appr_profile)
			if not appr.approver and not supervisor_token:
				if is_sup and frappe.session.user == oe.user and identity.role_approval_compat():
					fail("SupervisorRequired", "A supervisor cannot approve the variance of their own shift",
						reason="self_approval", differences_minor=over)
				fail("VarianceApprovalRequired", "A card count left out needs a second supervisor" if unverified and not over
					else "Cash difference above tolerance needs a supervisor",
					differences_minor=over, modes=sorted(set(over) | set(unverified)), tolerance_minor=tolerance,
					approval={"action": "variance_approval", "scope": appr.scope()}, **extra)
			if not variance_reason:
				fail("ValidationFailed", "variance_reason is required", reason="variance_reason")
			approved_by = appr.need("Cash difference above tolerance needs a supervisor", differences_minor=over, **extra)
			identity.audit("shift.variance", terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
				request_id=request_id, approver=approved_by, amount_minor=amount,
				details={"user": oe.user, "differences_minor": over, "reason": variance_reason, "shift_terminal": oe.daybox_terminal_id,
					"approval_terminal": appr_till, "cross_till": appr_till != oe.daybox_terminal_id, **extra})
			if unverified:
				identity.audit("shift.card_not_counted", terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile,
					opening_entry=opening_entry, request_id=request_id, approver=approved_by, amount_minor=sum(unverified.values()),
					details={"user": oe.user, "card_not_counted_minor": unverified, "reason": variance_reason})
		if uncounted:
			identity.audit(cardbatch.NOT_COUNTED_EVENT, terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile,
				opening_entry=opening_entry, request_id=request_id, approver=approved_by, amount_minor=sum(uncounted.values()),
				details={"user": oe.user, "not_counted_minor": uncounted, "approved": sorted(unverified)})

		ce = frappe.new_doc(CE)
		now = now_datetime()
		ce.update(
			{
				"period_start_date": oe.period_start_date,
				"period_end_date": now,
				"posting_date": nowdate(),
				"posting_time": now.strftime("%H:%M:%S"),
				"company": oe_doc.company,
				"pos_profile": oe.pos_profile,
				"user": oe.user,
				"pos_opening_entry": opening_entry,
				"grand_total": 0,
				"net_total": 0,
				"total_quantity": 0,
				"total_taxes_and_charges": 0,
				"daybox_request_id": request_id,
				"daybox_approved_by": approved_by,
				"daybox_variance_reason": variance_reason if over else None,
				"daybox_checklist": json.dumps(stored) if stored else None,
			}
		)
		for inv in fig["invoices"]:
			ce.append(
				"sales_invoices",
				{
					"sales_invoice": inv.name,
					"posting_date": inv.posting_date,
					"grand_total": inv.grand_total,
					"customer": inv.customer,
					"is_return": inv.is_return,
					"return_against": inv.return_against,
				},
			)
			ce.grand_total += flt(inv.grand_total)
			ce.net_total += flt(inv.net_total)
			ce.total_quantity += flt(inv.total_qty)
			ce.total_taxes_and_charges += flt(inv.total_taxes_and_charges)
		for t in fig["taxes"]:
			ce.append("taxes", {"account_head": t["account_head"], "amount": common.to_money(t["amount_minor"])})
		for mode, e in expected.items():
			ce.append(
				"payment_reconciliation",
				{
					"mode_of_payment": mode,
					"opening_amount": common.to_money(e["opening_minor"]),
					"expected_amount": common.to_money(e["expected_minor"]),
					"closing_amount": common.to_money(counted.get(mode, 0)),
					"difference": common.to_money(diffs[mode]),
				},
			)
		actor = frappe.session.user
		try:
			ce.flags.ignore_permissions = True
			with common.elevated():
				common.stamp(ce, actor)
				ce.insert()
				ce.submit()
		except UniqueValidationError as e:
			if not _is_request_id_collision(e):
				raise
			_clear_unique_message()
			frappe.db.rollback()
			existing = frappe.db.get_value(CE, {"daybox_request_id": request_id}, "name")
			if existing:
				return _close_result(existing, True)
			raise
		except frappe.ValidationError as e:
			if isinstance(e, DayBoxError):
				raise
			fail("ValidationFailed", common.plain(e), native_exc=type(e).__name__)
		if running is not None:
			if running["settled"]:
				# OI-96: the boundary row first (the batch it ends, the uncounted tenders that went to the bank with it), then the
				# close, which is the first verified cumulative of the new batch
				identity.audit(cardbatch.SETTLED_EVENT, user=oe.user, terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile,
					opening_entry=opening_entry, request_id=request_id, approver=approved_by,
					details=cardbatch.settlement_details(oe.daybox_terminal_id, oe.pos_profile, terminal_batch_no, "close", opening_entry))
			identity.audit(cardbatch.BATCH_EVENT, user=oe.user, terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile,
				opening_entry=opening_entry, request_id=request_id,
				details={"basis": cardbatch.RUNNING, "business_date": str(getdate(oe.period_start_date)), "running_minor": running["running"],
					"chain": running["chain"], "settled": running["settled"], "after": running["after"],  # OI-96
					"shift_minor": {m: v for m, v in counted.items() if not cardbatch.is_cash(m)},
					"running_modes": running["modes"], "per_mode": running["per_mode"],  # OI-97
					# R4-03: uncounted card tenders the next count of this terminal today takes off its own figure
					**({"pending_unverified": running["pending"]} if running["pending"] else {}),
					**({"unverified_minor": unverified} if unverified else {}), **({"carried_unverified": carried} if carried else {})})
		_checklist_audit(stored, opening_entry, oe, request_id)
		identity.revoke_user(oe.user, "shift_closed", terminal_id=oe.daybox_terminal_id)
		frappe.db.commit()
		return _close_result(ce.name, False)
	except BaseException:
		frappe.db.rollback()  # before the lock goes, like common.request_lock
		raise
	finally:
		common.release_lock(name)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def card_batch_settled(request_id: str, terminal_id: str, pos_profile: str, batch_no: str | None = None):
	"""OI-96 (API level 7, capability ``card_batch_settled``): a supervisor records that the card machine of ``terminal_id`` was
	settled (its batch sent to the bank, its running total back at 0) outside a close. A boundary row in the terminal's
	card-batch chain (``shift.card_settled``): the next close on the running basis counts the new batch from 0, whatever the
	day. ``batch_no``: the terminal's batch number from the slip (optional). Idempotent by ``request_id``; audited."""
	is_sup = common.require_cashier()
	request_id = common.check_request_id(request_id)
	if not isinstance(terminal_id, str) or not terminal_id.strip():
		fail("ValidationFailed", "terminal_id is required", reason="terminal_id")
	if not isinstance(pos_profile, str) or not frappe.db.exists("POS Profile", pos_profile):
		fail("ValidationFailed", "pos_profile is not a POS Profile", reason="pos_profile")
	batch_no = _cb().check_batch_no(batch_no)
	if not is_sup:
		fail("PermissionDenied", "Only a supervisor can record a settlement of the card machine")
	from daybox_adapter.api import security

	with common.request_lock(request_id):
		common.begin_read_committed()
		done = _audit_event(_cb().SETTLED_EVENT, request_id)
		if done:
			d = json.loads(done.details or "{}")
			if d.get("terminal_id") != terminal_id or d.get("pos_profile") != pos_profile or d.get("batch_no") != security.scrub(batch_no):
				fail("IdempotencyKeyReused", "request_id was used for another settlement", request_id=request_id)
			return {"meta": common.meta(), "terminal_id": terminal_id, "pos_profile": pos_profile, "batch_no": batch_no, "replayed": True}
		details = _cb().settlement_details(terminal_id, pos_profile, batch_no, "supervisor")
		identity.audit(_cb().SETTLED_EVENT, terminal_id=terminal_id, pos_profile=pos_profile, request_id=request_id,
			approver=frappe.session.user, details={**details, "terminal_id": terminal_id, "pos_profile": pos_profile})
		frappe.db.commit()
		return {"meta": common.meta(), "terminal_id": terminal_id, "pos_profile": pos_profile, "batch_no": batch_no, "replayed": False}


# ---- cancel, Z report, closing list (lane C) ----------------------------------------------------


def _audit_event(event: str, request_id: str):
	if not frappe.db.table_exists(identity.AUDIT_DT):
		return None
	return frappe.db.get_value(identity.AUDIT_DT, {"event": event, "request_id": request_id},
		["opening_entry", "user", "details"], as_dict=True)


def _reason(reason) -> str:
	if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
		fail("ValidationFailed", "reason is required (at most 500 characters)", reason="reason")
	return reason.strip()


def _native_cancel(doc):
	doc.flags.ignore_permissions = True
	try:
		with common.elevated():
			doc.cancel()
	except frappe.ValidationError as e:
		if isinstance(e, DayBoxError):
			raise
		fail("ValidationFailed", common.plain(e), reason="not_cancellable", native_exc=type(e).__name__)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def shift_cancel(opening_entry: str, request_id: str, reason: str, supervisor_token: str | None = None, terminal_id: str | None = None):
	"""ERPNext's native cancel of the POS Opening Entry, behind a supervisor approval (action ``shift_cancel``)."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	reason = _reason(reason)
	with common.request_lock(request_id):
		common.begin_read_committed()
		done = _audit_event("shift.cancel", request_id)
		if done:
			if done.opening_entry != opening_entry:
				fail("IdempotencyKeyReused", "request_id was used for another shift", request_id=request_id)
			if frappe.db.get_value(OE, opening_entry, "user") != frappe.session.user and not is_sup:
				fail("PermissionDenied", "Only the cashier of the shift or a supervisor can read it")
			return {"meta": common.meta(), "shift": shift_dict(opening_entry), "replayed": True}
		oe = _lock_opening(opening_entry, exclusive=True)
		if oe.user != frappe.session.user and not is_sup:
			fail("PermissionDenied", "Only the cashier of the shift or a supervisor can cancel it")
		if oe.docstatus == 2:
			# already cancelled (the audit row may be missing: a site without the table, or a cancel from the desk): the
			# document state answers the replay
			return {"meta": common.meta(), "shift": shift_dict(opening_entry), "replayed": True}
		if oe.status != "Open" or oe.docstatus != 1:
			fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
		if terminal_id and oe.daybox_terminal_id and oe.daybox_terminal_id != terminal_id:
			fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
		parked = _parked_count(opening_entry)
		if parked:
			fail("ParkedBillsOpen", "Parked bills are still open on this shift", parked_count=parked)
		sales = len(_session_invoices(frappe.get_doc(OE, opening_entry)))
		if sales:
			# a shift with submitted sales is closed (shift_close), never cancelled: its invoices would lose their shift
			fail("ValidationFailed", "The shift has sales; close it instead of cancelling it", reason="has_sales",
				invoice_count=sales, opening_entry=opening_entry)
		approver = identity.Approval(supervisor_token, "shift_cancel", request_id, oe.daybox_terminal_id, opening_entry, oe.user,
			is_sup=is_sup, role_user=common.approval(oe.user, is_sup)).need("Cancelling a shift needs a supervisor")
		_native_cancel(frappe.get_doc(OE, opening_entry))
		identity.audit("shift.cancel", terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
			request_id=request_id, approver=approver, details={"reason": reason, "user": oe.user})
		identity.revoke_user(oe.user, "shift_cancelled", terminal_id=oe.daybox_terminal_id)
		frappe.db.commit()
		return {"meta": common.meta(), "shift": shift_dict(opening_entry), "replayed": False}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def closing_cancel(closing_entry: str, request_id: str, reason: str, supervisor_token: str | None = None):
	"""ERPNext's native cancel of the POS Closing Entry, behind a supervisor approval (action ``closing_cancel``). The native
	cancel reopens the POS Opening Entry and refuses while the profile has another open entry (``reason=not_cancellable``)."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	reason = _reason(reason)
	with common.request_lock(request_id):
		common.begin_read_committed()
		ce0 = frappe.db.get_value(CE, closing_entry, ["pos_opening_entry", "user", "docstatus"], as_dict=True)
		if not ce0:
			fail("ValidationFailed", f"POS Closing Entry {closing_entry} not found", reason="no_closing")
		done = _audit_event("shift.closing_cancel", request_id)
		if done:
			if done.opening_entry != ce0.pos_opening_entry or (_loads(done.details) or {}).get("closing_entry") != closing_entry:
				fail("IdempotencyKeyReused", "request_id was used for another closing entry", request_id=request_id)
			if ce0.user != frappe.session.user and not is_sup:
				fail("PermissionDenied", "Only the cashier of the shift or a supervisor can read it")
			return {"meta": common.meta(), "closing_entry": closing_entry, "opening_entry": ce0.pos_opening_entry,
				"status": "Cancelled", "replayed": True}
		oe = _lock_opening(ce0.pos_opening_entry, exclusive=True)
		if ce0.docstatus != 1:
			fail("ValidationFailed", f"{closing_entry} is not submitted", reason="not_cancellable")
		if ce0.user != frappe.session.user and not is_sup:
			fail("PermissionDenied", "Only the cashier of the shift or a supervisor can cancel its closing")
		approver = identity.Approval(supervisor_token, "closing_cancel", request_id, oe.daybox_terminal_id, ce0.pos_opening_entry,
			ce0.user, is_sup=is_sup, role_user=common.approval(ce0.user, is_sup)).need("Cancelling a closing needs a supervisor")
		_native_cancel(frappe.get_doc(CE, closing_entry))
		identity.audit("shift.closing_cancel", terminal_id=oe.daybox_terminal_id, pos_profile=oe.pos_profile,
			opening_entry=ce0.pos_opening_entry, request_id=request_id, approver=approver,
			details={"reason": reason, "closing_entry": closing_entry, "user": ce0.user})
		frappe.db.commit()
		return {"meta": common.meta(), "closing_entry": closing_entry, "opening_entry": ce0.pos_opening_entry,
			"status": "Cancelled", "replayed": False}


def _print_count(ce) -> int:
	if not frappe.db.table_exists(identity.AUDIT_DT):
		return 0
	n = 0
	for d in frappe.get_all(identity.AUDIT_DT, filters={"event": "shift.z_print", "opening_entry": ce.pos_opening_entry},
		pluck="details"):
		if (_loads(d) or {}).get("closing_entry") == ce.name:  # the stored structure, not its JSON spacing
			n += 1
	return n


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def z_report(closing_entry: str | None = None, terminal_id: str | None = None, print=False):
	"""The Z report of a POS Closing Entry (newest of the terminal, else the caller's newest). ``print`` records the print."""
	is_sup = common.require_cashier()
	common.end_snapshot()
	if not closing_entry:
		cond, args = "ce.docstatus in (1, 2)", []
		if terminal_id:
			cond += " and oe.daybox_terminal_id=%s"
			args.append(terminal_id)
		if not (is_sup and terminal_id):
			cond += " and ce.user=%s"
			args.append(frappe.session.user)
		else:
			cond += " and ce.pos_profile in %s"
			args.append(tuple(identity.supervisor_profiles()) or ("",))
		rows = frappe.db.sql(f"select ce.name from `tab{CE}` ce join `tab{OE}` oe on oe.name=ce.pos_opening_entry where {cond} "
			"order by ce.period_end_date desc, ce.creation desc limit 1", args)
		closing_entry = rows[0][0] if rows else None
	if not closing_entry or not frappe.db.exists(CE, closing_entry):
		fail("ValidationFailed", "No closing entry", reason="no_closing")
	ce = frappe.get_doc(CE, closing_entry)
	if ce.docstatus not in (1, 2):
		fail("ValidationFailed", "No closing entry", reason="no_closing")
	if ce.user != frappe.session.user and not is_sup:
		fail("PermissionDenied", "Only the cashier of the shift or a supervisor can read its Z report")
	oe = frappe.get_doc(OE, ce.pos_opening_entry)
	if ce.user != frappe.session.user:  # a supervisor reads a Z report of their own profiles only (R2-02)
		identity.guard_shift(oe, is_sup, "z_report")
	rows = []
	for r in ce.payment_reconciliation:
		rows.append({"mode_of_payment": r.mode_of_payment,
			"is_cash": _cb().is_cash(r.mode_of_payment), "class": _cb().mode_class(r.mode_of_payment),
			"opening_minor": common.to_minor(r.opening_amount), "expected_minor": common.to_minor(r.expected_amount),
			"counted_minor": common.to_minor(r.closing_amount), "difference_minor": common.to_minor(r.difference)})
	mv = {"pay_in_minor": 0, "pay_out_minor": 0, "drop_minor": 0, "count": 0, "unposted_count": 0}
	for m in frappe.get_all("DayBox Cash Movement", filters={"opening_entry": oe.name}, fields=["kind", "amount", "journal_entry"]):
		mv[f"{m.kind}_minor"] += common.to_minor(m.amount)
		mv["count"] += 1
		mv["unposted_count"] += 0 if m.journal_entry else 1
	currency = frappe.get_cached_value("POS Profile", ce.pos_profile, "currency") or frappe.get_cached_value("Company", ce.company, "default_currency")
	prints = _print_count(ce)
	out = {
		"meta": common.meta(), "report": "Z", "closing_entry": ce.name, "opening_entry": oe.name, "pos_profile": ce.pos_profile,
		"company": ce.company, "currency": currency, "cashier": ce.user, "terminal_id": oe.get("daybox_terminal_id"),
		"period_start": get_datetime(ce.period_start_date).isoformat(), "period_end": get_datetime(ce.period_end_date).isoformat(),
		"posting_date": str(ce.posting_date), "status": "Cancelled" if ce.docstatus == 2 else "Submitted", "rows": rows,
		"total_difference_minor": sum(r["difference_minor"] for r in rows),
		"invoice_count": len(ce.sales_invoices), "returns_count": sum(1 for i in ce.sales_invoices if i.is_return),
		"grand_total_minor": common.to_minor(ce.grand_total), "net_total_minor": common.to_minor(ce.net_total),
		"total_quantity": flt(ce.total_quantity), "total_taxes_minor": common.to_minor(ce.total_taxes_and_charges),
		"taxes": [{"account_head": t.account_head, "amount_minor": common.to_minor(t.amount)} for t in ce.taxes],
		"cash_movements": mv, "variance_approved_by": ce.get("daybox_approved_by"), "variance_reason": ce.get("daybox_variance_reason"),
		"checklist": {"open": _loads(oe.get("daybox_checklist")), "close": _loads(ce.get("daybox_checklist"))},
		"print_count": prints,
		"card_batch": _card_batch(ce),
		"cancelled_manual_tenders": _cb().cancelled_manual(oe.name),  # H3: charged on a terminal, invoice cancelled: void there
		"duplicate_approved_count": _cb().duplicate_count(oe.name),  # M4: reused approval code, RRN or UTR a supervisor approved
		"card_batch_basis": _cb().RUNNING if _cb().running_for(oe.name) is not None else _cb().SHIFT,
		"card_batch_running_minor": _cb().running_for(oe.name),
		"card_batch_running_modes": _cb().running_modes_for(oe.name),  # OI-97: the modes counted as running totals (None: shift)
		"card_batch_settled": _cb().settled_for(oe.name),  # OI-96: the close said the card machine was settled ({batch_no}, or None)
		# R4-03: card tenders a forced close did not count, and earlier uncounted ones this close's count absorbed: to reconcile
		"card_unverified": _cb().unverified_for(oe.name),
		# OI-94: modes the close did not count (closed at their expected figure; reconcile them with the provider's statement)
		"not_counted": _cb().not_counted_modes(oe.name),
		"not_counted_minor": _cb().not_counted_for(oe.name),
	}
	if _truthy(print):
		identity.audit("shift.z_print", terminal_id=oe.get("daybox_terminal_id"), pos_profile=ce.pos_profile, opening_entry=oe.name,
			details={"closing_entry": ce.name})
		frappe.db.commit()
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def closing_list(terminal_id: str | None = None, limit=10):
	"""Recent closing entries (newest first): the caller's own, or every one of the terminal for a supervisor."""
	is_sup = common.require_cashier()
	common.end_snapshot()
	n = max(1, min(50, cint(limit) or 10))
	cond, args = "ce.docstatus in (1, 2)", []
	if terminal_id:
		cond += " and oe.daybox_terminal_id=%s"
		args.append(terminal_id)
	if not (is_sup and terminal_id):
		cond += " and ce.user=%s"
		args.append(frappe.session.user)
	else:  # a supervisor lists the closings of their own profiles only
		cond += " and ce.pos_profile in %s"
		args.append(tuple(identity.supervisor_profiles()) or ("",))
	rows = frappe.db.sql(
		f"select ce.name closing_entry, ce.pos_opening_entry opening_entry, ce.user cashier, ce.period_start_date, ce.period_end_date, "
		f"ce.docstatus, (select coalesce(sum(r.difference), 0) from `tabPOS Closing Entry Detail` r where r.parent=ce.name) diff "
		f"from `tab{CE}` ce join `tab{OE}` oe on oe.name=ce.pos_opening_entry where {cond} "
		f"order by ce.period_end_date desc, ce.creation desc limit {n}", args, as_dict=True)
	return {"meta": common.meta(), "closings": [{"closing_entry": r.closing_entry, "opening_entry": r.opening_entry,
		"cashier": r.cashier, "period_start": get_datetime(r.period_start_date).isoformat(),
		"period_end": get_datetime(r.period_end_date).isoformat(), "status": "Cancelled" if r.docstatus == 2 else "Submitted",
		"total_difference_minor": common.to_minor(r.diff)} for r in rows]}
