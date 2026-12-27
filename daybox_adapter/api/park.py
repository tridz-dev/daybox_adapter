# SPDX-License-Identifier: GPL-3.0-only
"""Server-side park / hold / recall of bills (gap G2; the till used to keep parked bills in memory).

``park`` stores the cart payload (JSON) in a ``DayBox Parked Bill`` row scoped to a terminal and an open shift. ``park_list``
lists the open ones of that terminal and shift, ``recall`` marks one recalled exactly once and returns the cart,
``park_discard`` marks it discarded. Each write is idempotent per ``request_id`` (a replay answers the first result with
``replayed: true``; the same id for another payload or park_id is ``IdempotencyKeyReused``). A bill parked on one terminal or
shift is invisible to another (``ValidationFailed reason=parked_not_found``).
"""

import json

import frappe
from frappe.utils import now_datetime

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail
from daybox_adapter.api.shift import OE, _lock_opening

DT = "DayBox Parked Bill"
MAX_PAYLOAD = 256 * 1024
MAX_PARKED = 200  # open parked bills per terminal and shift


def _view(b, replayed=None, with_cart=True):
	out = {"park_id": b.park_id, "terminal_id": b.terminal_id, "opening_entry": b.opening_entry, "status": b.status,
		"label": b.label, "note": b.note, "customer": b.customer, "cashier": b.cashier, "parked_at": common.iso(b.parked_at),
		"closed_at": common.iso(b.closed_at), "closed_by": b.closed_by}
	if with_cart:
		out["cart"] = json.loads(b.payload) if b.payload else None
	if replayed is not None:
		out["replayed"] = replayed
	return out


def _txt(v, field, limit, required=False):
	if v is None or v == "":
		if required:
			fail("ValidationFailed", f"{field} is required", reason=field)
		return None
	if not isinstance(v, str) or len(v) > limit:
		fail("ValidationFailed", f"{field} must be a string of at most {limit} characters", reason=field)
	return v.strip() or None


def _shift(terminal_id, opening_entry, exclusive=False, allow_closing=False):
	"""The caller's open shift on this terminal; a supervisor is not a second person here: park belongs to the shift's cashier."""
	terminal_id = _txt(terminal_id, "terminal_id", 140, True)
	opening_entry = _txt(opening_entry, "opening_entry", 140, True)
	oe = _lock_opening(opening_entry, exclusive=exclusive)
	if oe.status != "Open" or oe.docstatus != 1:
		fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
	if oe.daybox_state == "Closing" and not allow_closing:
		fail("ShiftClosing", "The shift is being closed", opening_entry=opening_entry)
	if (oe.daybox_terminal_id or terminal_id) != terminal_id:
		fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
	if oe.user != frappe.session.user:
		fail("PermissionDenied", "The shift belongs to another cashier")
	return terminal_id, opening_entry


def _replay_scope(terminal_id, opening_entry):
	"""A replay answers stored data, so it first passes the terminal and user scope of the shift (state is not re-checked:
	a replay after the shift closed still answers its own first result)."""
	oe = _lock_opening(opening_entry, exclusive=False)
	if (oe.daybox_terminal_id or terminal_id) != terminal_id:
		fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
	if oe.user != frappe.session.user:
		fail("PermissionDenied", "The shift belongs to another cashier")


def adopt_carried(terminal_id, opening_entry):
	"""Move the bills carried over from closed shifts of this terminal and POS Profile (``shift_close`` with
	``carry_over_parked``; the ``shift.carry_over_parked`` audit names them) onto ``opening_entry``, the next shift opened
	there, so park_list / recall / park_discard reach them (review finding 1); also the bills a supervisor moved here from
	another till (``held_transfer``). Returns the moved park ids."""
	oe = frappe.db.get_value(OE, opening_entry, ["pos_profile", "daybox_terminal_id"], as_dict=True)
	if not oe or (oe.daybox_terminal_id or terminal_id) != terminal_id:
		return []
	rows = frappe.db.sql(
		f"select b.name, b.park_id, b.opening_entry from `tab{DT}` b join `tab{OE}` o on o.name=b.opening_entry "
		"where b.status='parked' and b.terminal_id=%s and o.daybox_terminal_id=%s and o.pos_profile=%s and o.status='Closed' "
		"and o.docstatus=1 and o.name<>%s for update", (terminal_id, terminal_id, oe.pos_profile, opening_entry), as_dict=True)
	carried = set()
	for a in frappe.get_all("DayBox Audit Event", filters={"event": "shift.carry_over_parked",
		"opening_entry": ["in", list({r.opening_entry for r in rows})]}, pluck="details") if rows else []:
		try:
			carried.update((json.loads(a or "{}") or {}).get("park_ids") or [])
		except ValueError:
			pass
	moved = [r for r in rows if r.park_id in carried or r.name in carried]
	moved += _transferred_in(terminal_id, oe.pos_profile, opening_entry)
	for r in moved:
		frappe.db.set_value(DT, r.name, "opening_entry", opening_entry, update_modified=False)
	if moved:
		from daybox_adapter.api import identity

		identity.audit("shift.carry_over_adopted", terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
			details={"park_ids": [r.park_id for r in moved], "from": sorted({r.opening_entry for r in moved})})
	return [r.park_id for r in moved]


def _transferred_in(terminal_id, pos_profile, opening_entry):
	"""Held bills a supervisor moved to this till from another till's shift of the same POS Profile (``held_transfer``; the
	``park.supervisor_transfer`` audit names them and this till), still parked: they join ``opening_entry``."""
	rows = frappe.db.sql(
		f"select b.name, b.park_id, b.opening_entry from `tab{DT}` b join `tab{OE}` o on o.name=b.opening_entry "
		"where b.status='parked' and b.terminal_id=%s and coalesce(o.daybox_terminal_id, '')<>%s and o.pos_profile=%s "
		"and b.opening_entry<>%s for update", (terminal_id, terminal_id, pos_profile, opening_entry), as_dict=True)
	if not rows:
		return []
	named = set()
	for a in frappe.get_all("DayBox Audit Event", filters={"event": HELD_ACTIONS["transfer"], "terminal_id": terminal_id,
		"opening_entry": ["in", list({r.opening_entry for r in rows})]}, pluck="details"):
		try:
			d = json.loads(a or "{}") or {}
		except ValueError:
			continue
		if d.get("to_terminal") == terminal_id:
			named.add(d.get("park_id"))
	return [r for r in rows if r.park_id in named]


def _not_found(park_id):
	fail("ValidationFailed", "No such parked bill on this terminal and shift", reason="parked_not_found", park_id=park_id)


def _lock_bill(park_id, terminal_id, opening_entry):
	rows = frappe.db.sql(f"select name from `tab{DT}` where name=%s and terminal_id=%s and opening_entry=%s for update",
		(park_id, terminal_id, opening_entry))
	if not rows:
		_not_found(park_id)
	return frappe.get_doc(DT, park_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def park(request_id: str, terminal_id: str, opening_entry: str, cart, label: str | None = None, customer: str | None = None,
	note: str | None = None):
	"""Park a cart. ``cart`` is the client's JSON object (a ``lines`` list is required and non-empty) or its JSON text."""
	common.require_cashier()
	request_id = common.check_request_id(request_id)
	cart = common.parse(cart)
	if not isinstance(cart, dict) or not isinstance(cart.get("lines"), list) or not cart["lines"]:
		fail("ValidationFailed", "Nothing to park: cart.lines must be a non-empty list", reason="cart")
	text = common.canonical_json(cart)
	if len(text) > MAX_PAYLOAD:
		fail("ValidationFailed", "cart is too large", reason="cart")
	label, customer, note = _txt(label, "label", 140), _txt(customer, "customer", 140), _txt(note, "note", 500)
	if customer and not frappe.db.exists("Customer", customer):
		customer = None  # an unknown customer is dropped, never stored as a dangling reference
	terminal_id, opening_entry = _txt(terminal_id, "terminal_id", 140, True), _txt(opening_entry, "opening_entry", 140, True)
	payload = common.payload_hash({"terminal_id": terminal_id, "shift_id": opening_entry, "cart": cart, "label": label,
		"customer": customer, "note": note})
	with common.request_lock(request_id):
		common.begin_read_committed()
		existing = frappe.db.get_value(DT, {"request_id": request_id}, "name")
		if existing:
			b = frappe.get_doc(DT, existing)
			_replay_scope(terminal_id, opening_entry)
			if b.payload_hash != payload or b.owner != frappe.session.user:
				fail("IdempotencyKeyReused", "request_id was used for a different parked bill", request_id=request_id)
			return {"meta": common.meta(), **_view(b, True)}
		_shift(terminal_id, opening_entry)
		from daybox_adapter.api import cartbuild

		def sns_of(ln):
			return [x.strip() for x in (ln.get("serial_nos") or []) if isinstance(x, str)] if isinstance(ln, dict) else []

		# a serial can sit on one parked bill only (matrix 03 #48); the per-serial locks, held to commit, make the check and
		# the insert one step against a concurrent park or sale of the same serial
		cartbuild.lock_serials([sn for ln in cart["lines"] for sn in sns_of(ln)])
		for ln in cart["lines"]:
			for sn, why in cartbuild.reserved_serials(sns_of(ln), terminal_id).items():
				fail("ValidationFailed", f"Serial {sn} is reserved on another bill", reason="serial_reserved",
					item_code=ln.get("item_code"), serial_no=sn, **why)
		open_n = frappe.db.count(DT, {"terminal_id": terminal_id, "opening_entry": opening_entry, "status": "parked"})
		if open_n >= MAX_PARKED:
			fail("ValidationFailed", "Too many parked bills on this shift", reason="park_limit", limit=MAX_PARKED)
		b = frappe.new_doc(DT)
		b.update({"park_id": f"PK-{request_id}", "request_id": request_id, "terminal_id": terminal_id, "opening_entry": opening_entry,
			"status": "parked", "label": label, "note": note, "customer": customer, "cashier": frappe.session.user,
			"payload": text, "payload_hash": payload, "parked_at": now_datetime()})
		b.flags.ignore_permissions = True
		common.stamp(b, frappe.session.user)
		b.insert()
		result = {"meta": common.meta(), **_view(b, False)}
		frappe.db.commit()
		return result


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def park_list(terminal_id: str, opening_entry: str, with_cart: bool = False):
	"""The open parked bills of this terminal and shift, oldest first (carts only when ``with_cart``)."""
	common.require_cashier()
	terminal_id, opening_entry = _shift(terminal_id, opening_entry, allow_closing=True)  # the close step lists them
	if adopt_carried(terminal_id, opening_entry):  # a shift opened before the carry-over moved them
		frappe.db.commit()
	rows = frappe.get_all(DT, filters={"terminal_id": terminal_id, "opening_entry": opening_entry, "status": "parked"},
		pluck="name", order_by="parked_at asc, creation asc", limit=MAX_PARKED)
	wc = with_cart in (True, 1, "1", "true", "True")
	return {"meta": common.meta(), "parked": [_view(frappe.get_doc(DT, n), with_cart=wc) for n in rows]}


def _close(request_id, terminal_id, opening_entry, park_id, status):
	request_id = common.check_request_id(request_id)
	park_id = _txt(park_id, "park_id", 64, True)
	terminal_id, opening_entry = _txt(terminal_id, "terminal_id", 140, True), _txt(opening_entry, "opening_entry", 140, True)
	with common.request_lock(request_id):
		common.begin_read_committed()
		done = frappe.db.get_value(DT, {"close_request_id": request_id}, "name")
		if done:
			b = frappe.get_doc(DT, done)
			_replay_scope(terminal_id, opening_entry)
			if b.park_id != park_id or b.status != status or b.closed_by != frappe.session.user \
				or b.terminal_id != terminal_id or b.opening_entry != opening_entry:
				fail("IdempotencyKeyReused", "request_id was used for a different request", request_id=request_id)
			return {"meta": common.meta(), **_view(b, True, with_cart=(status == "recalled"))}
		_shift(terminal_id, opening_entry)
		adopt_carried(terminal_id, opening_entry)
		b = _lock_bill(park_id, terminal_id, opening_entry)
		if b.status != "parked":
			fail("ValidationFailed", f"Parked bill is already {b.status}", reason="parked_not_found", park_id=park_id, status=b.status)
		b.db_set({"status": status, "closed_at": now_datetime(), "closed_by": frappe.session.user, "close_request_id": request_id},
			update_modified=False)
		b.reload()
		result = {"meta": common.meta(), **_view(b, False, with_cart=(status == "recalled"))}
		frappe.db.commit()
		return result


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def recall(request_id: str, terminal_id: str, opening_entry: str, park_id: str):
	"""Take a parked bill back: marks it recalled (once) and returns the cart."""
	common.require_cashier()
	return _close(request_id, terminal_id, opening_entry, park_id, "recalled")


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def park_discard(request_id: str, terminal_id: str, opening_entry: str, park_id: str):
	"""Throw a parked bill away (marks it discarded, keeps the row)."""
	common.require_cashier()
	return _close(request_id, terminal_id, opening_entry, park_id, "discarded")


# ---- a supervisor's review of another person's held bills (FC-1) -----------------------------------
#
# A supervisor closing another person's shift (a forced close, often from another till) met held bills it could only carry
# over. ``held_review`` lists them with their carts and value; ``held_discard`` throws one away and ``held_transfer`` moves one
# to the supervisor's own till (the next shift there, or the one open there now, adopts it). Both are supervisor-only, need the
# supervisor's own PIN typed again (the person at the till proves it is them, as for an unlock), a reason, and are audited
# (``park.supervisor_discard`` / ``park.supervisor_transfer``: what was thrown away or moved, its value, whose bill and why).
# Keyed by ``request_id``: a replay answers the first result.

HELD_ACTIONS = {"discard": "park.supervisor_discard", "transfer": "park.supervisor_transfer"}


def held_value(cart) -> int | None:
	"""The bill's value at the prices it was held with, before tax (minor units): per line the list rate, or the cashier's
	override, times the quantity, less the line discount. None when a line carries no rate (the till prices it itself)."""
	from frappe.utils import cint, flt

	total = 0
	for ln in (cart or {}).get("lines") or []:
		if not isinstance(ln, dict):
			return None
		rate = ln.get("rate_minor") if ln.get("rate_minor") is not None else ln.get("list_rate_minor")
		if rate is None:
			return None
		gross = round(flt(ln.get("qty")) * cint(rate))
		total += gross - cint(ln.get("discount_amount_minor") or 0) - round(gross * flt(ln.get("discount_pct") or 0) / 100)
	return total


def _summary(b):
	cart = json.loads(b.payload) if b.payload else {}
	lines = [{"item_code": ln.get("item_code"), "qty": ln.get("qty")} for ln in cart.get("lines") or [] if isinstance(ln, dict)]
	return cart, lines


def _supervisor(is_sup):
	if not is_sup:
		fail("PermissionDenied", "Only a supervisor can review, discard or move another person's held bills", reason="supervisor_only")


def _foreign_shift(opening_entry, action):
	"""The open shift of another person whose held bills a supervisor acts on (the cross-till rule of ``guard_shift``)."""
	opening_entry = _txt(opening_entry, "opening_entry", 140, True)
	oe = _lock_opening(opening_entry, exclusive=False)
	if oe.status != "Open" or oe.docstatus != 1:
		fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
	if oe.user == frappe.session.user:
		fail("ValidationFailed", "These are your own held bills: recall or void them on your shift", reason="own_shift",
			opening_entry=opening_entry)
	from daybox_adapter.api import identity

	identity.guard_shift(oe, True, action)
	return oe


def _held_rows(oe):
	filters = {"opening_entry": oe.name, "status": "parked"}
	if oe.daybox_terminal_id:
		filters["terminal_id"] = oe.daybox_terminal_id
	return frappe.get_all(DT, filters=filters, pluck="name", order_by="parked_at asc, creation asc", limit=MAX_PARKED)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def held_review(opening_entry: str, terminal_id: str | None = None):
	"""A supervisor's list of the open held bills of another person's shift, with carts and value (``value_minor``, see
	``held_value``), oldest first. ``terminal_id`` is the supervisor's own till (checked against the session)."""
	_supervisor(common.require_cashier())
	oe = _foreign_shift(opening_entry, "held_review")
	frappe.db.commit()  # the cross-till audit row
	out = []
	for n in _held_rows(oe):
		b = frappe.get_doc(DT, n)
		cart, lines = _summary(b)
		out.append({**_view(b), "value_minor": held_value(cart), "line_count": len(lines)})
	return {"meta": common.meta(), "opening_entry": oe.name, "shift_cashier": oe.user, "shift_terminal": oe.daybox_terminal_id,
		"pos_profile": oe.pos_profile, "parked": out}


def _held_act(kind, request_id, terminal_id, opening_entry, park_id, reason, supervisor_pin):
	from daybox_adapter.api import identity
	from daybox_adapter.api.shift import _audit_event, _reason

	request_id = common.check_request_id(request_id)
	park_id = _txt(park_id, "park_id", 64, True)
	reason = _reason(reason)
	terminal_id = _txt(terminal_id, "terminal_id", 140, True)  # the supervisor's own till (the session's, check_bound)
	opening_entry = _txt(opening_entry, "opening_entry", 140, True)
	row = identity.require_session()
	profile = row.pos_profile if row is not None and row.get("pos_profile") != identity.WILDCARD else None
	# the supervisor's own PIN, every time (also for a replay): the till is theirs only while it is them at it
	identity.verify_pin(frappe.session.user, supervisor_pin, terminal_id, profile, purpose=f"held_{kind}")
	event = HELD_ACTIONS[kind]
	with common.request_lock(request_id):
		common.begin_read_committed()
		done = _audit_event(event, request_id)
		if done:
			d = json.loads(done.details or "{}")
			if done.opening_entry != opening_entry or done.user != frappe.session.user or d.get("park_id") != park_id:
				fail("IdempotencyKeyReused", "request_id was used for a different request", request_id=request_id)
			return {"meta": common.meta(), "action": kind, "park_id": park_id, "value_minor": d.get("value_minor"),
				"to_terminal": d.get("to_terminal"), "replayed": True}
		oe = _foreign_shift(opening_entry, f"held_{kind}")
		term = oe.daybox_terminal_id or terminal_id
		b = _lock_bill(park_id, term, opening_entry)
		if b.status != "parked":
			fail("ValidationFailed", f"Parked bill is already {b.status}", reason="parked_not_found", park_id=park_id, status=b.status)
		cart, lines = _summary(b)
		value = held_value(cart)
		details = {"park_id": b.park_id, "reason": reason, "bill_cashier": b.cashier, "shift_cashier": oe.user,
			"shift_terminal": oe.daybox_terminal_id, "customer": b.customer, "line_count": len(lines), "lines": lines[:50],
			"value_minor": value, "parked_at": common.iso(b.parked_at)}
		if kind == "discard":
			b.db_set({"status": "discarded", "closed_at": now_datetime(), "closed_by": frappe.session.user, "close_request_id": request_id},
				update_modified=False)
		else:
			if terminal_id == oe.daybox_terminal_id:
				fail("ValidationFailed", "The held bill is already on this till", reason="same_till", park_id=park_id)
			if profile and profile != oe.pos_profile:
				fail("ValidationFailed", "A held bill moves only to a till of the same POS Profile", reason="other_profile",
					pos_profile=oe.pos_profile)
			# the row keeps its shift; this till's next park_list or shift_open adopts it (adopt_carried, the audit names it)
			b.db_set({"terminal_id": terminal_id}, update_modified=False)
			details["to_terminal"] = terminal_id
		identity.audit(event, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry, request_id=request_id,
			approver=frappe.session.user, amount_minor=value, details=details)
		frappe.db.commit()
		return {"meta": common.meta(), "action": kind, "park_id": b.park_id, "value_minor": value,
			"to_terminal": details.get("to_terminal"), "replayed": False}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def held_discard(request_id: str, terminal_id: str, opening_entry: str, park_id: str, reason: str, supervisor_pin: str):
	"""A supervisor throws away a held bill of another person's shift (supervisor's own PIN, a reason; audited)."""
	_supervisor(common.require_cashier())
	return _held_act("discard", request_id, terminal_id, opening_entry, park_id, reason, supervisor_pin)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def held_transfer(request_id: str, terminal_id: str, opening_entry: str, park_id: str, reason: str, supervisor_pin: str):
	"""A supervisor moves a held bill of another till's shift to their own till (``terminal_id``, same POS Profile): the shift open
	there, or the next one opened there, lists it (supervisor's own PIN, a reason; audited)."""
	_supervisor(common.require_cashier())
	return _held_act("transfer", request_id, terminal_id, opening_entry, park_id, reason, supervisor_pin)
