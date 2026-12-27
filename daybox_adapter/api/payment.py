# SPDX-License-Identifier: GPL-3.0-only
"""DBX-17 payment_attempt_report, DBX-18 payment_attempt_resolve (doc 22 section 4.4).

A card or phone payment attempt is mirrored here for audit and for the close fence. The state machine is
monotonic and the adapter never calls a device or gateway: ``unknown`` is left only by a supervisor
through ``payment_attempt_resolve``, never by a retry.
"""

import json

import frappe
from frappe.utils import cint, flt, now_datetime

from daybox_adapter.api import common, identity
from daybox_adapter.api.errors import fail
from daybox_adapter.api.shift import _lock_opening

DT = "DayBox Payment Attempt"

# client-reportable transitions (applied is set by the server when the invoice commits)
TRANSITIONS = {
	"created": {"sent_to_device", "cancelled"},
	"sent_to_device": {"approved", "declined", "cancelled", "unknown"},
	"approved": {"voided"},
	"unknown": set(),  # only payment_attempt_resolve
	"declined": set(), "cancelled": set(), "voided": set(), "refunded": set(),
	"applied": set(),  # applied -> refunded is the server's alone: submit_return sets it, no client report can (review N5)
}
INITIAL = {"created", "sent_to_device", "approved", "declined", "cancelled", "unknown"}


def attempt_dict(a) -> dict:
	return {
		"attempt_id": a.attempt_id, "request_id": a.request_id, "mode_of_payment": a.mode_of_payment,
		"amount_minor": common.to_minor(a.amount), "state": a.state, "terminal_ref": a.terminal_ref,
		"approval_code": a.approval_code, "started_at": common.iso(a.creation), "updated_at": common.iso(a.modified),
		"note": a.note, "opening_entry": a.opening_entry, "invoice": a.invoice, "resolution": a.resolution,
		"needs_utr": needs_utr(a),
	}


def needs_utr(a) -> bool:
	"""M5: a confirmed UPI attempt that arrived with no bank UTR (kept in the evidence JSON, no schema change)."""
	try:
		ev = json.loads(a.evidence) if a.evidence else {}
	except ValueError:
		return False
	return bool(isinstance(ev, dict) and ev.get("needs_utr") and not a.approval_code)


def _history(a, state):
	h = json.loads(a.history or "[]")
	h.append({"state": state, "at": now_datetime().isoformat(), "by": frappe.session.user})
	return json.dumps(h)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def payment_attempt_report(attempt=None, opening_entry: str | None = None):
	"""Record or advance an attempt. Idempotent by attempt_id; transitions are checked server-side."""
	common.require_cashier()
	attempt = common.parse(attempt)
	if not isinstance(attempt, dict) or not attempt.get("attempt_id") or not isinstance(attempt["attempt_id"], str) \
		or len(attempt["attempt_id"]) > 64:
		fail("ValidationFailed", "attempt.attempt_id is required (at most 64 characters)", reason="attempt")
	aid, state = attempt["attempt_id"], attempt.get("state")
	if state not in TRANSITIONS or state in ("applied", "refunded"):
		fail("ValidationFailed", f"state {state} cannot be reported", reason="illegal_transition", state=state)
	common.begin_read_committed()
	row = frappe.db.sql(f"select name from `tab{DT}` where name=%s for update", (aid,))
	if not row:
		oe = common.open_shift_for_caller(opening_entry)
		if not oe:
			fail("ShiftNotOpen", "No open shift for this attempt", opening_entry=oe)
		# The shift row is taken in share mode (the sale fence): a close, which takes it exclusively, either waits for
		# this attempt to be recorded or is seen by it, and no attempt is created once the shift is Closing (review N5)
		fence = _lock_opening(oe, exclusive=False)
		if fence.status != "Open" or fence.docstatus != 1:
			fail("ShiftNotOpen", "No open shift for this attempt", opening_entry=oe)
		if fence.daybox_state == "Closing":
			fail("ShiftClosing", "The shift is being closed; no new payment attempt", opening_entry=oe)
		# OI-103: only the shift's own cashier starts a payment on it. A supervisor signed in on a till whose shift is another
		# person's (switched in from the lock screen) is refused like the sale it would be for; the role-approval compat
		# switch (never production) keeps its legacy second-person meaning, as in submit_sale.
		if fence.user != frappe.session.user and not common.approval(fence.user, common.is_supervisor()):
			fail("PermissionDenied", "The shift belongs to another cashier")
		if state not in INITIAL:
			fail("ValidationFailed", f"an attempt cannot start in {state}", reason="illegal_transition", state=state)
		mode = attempt.get("mode_of_payment")
		if not mode or not frappe.db.exists("Mode of Payment", mode):
			fail("ModeNotMapped", f"Mode of Payment {mode} not found", mode=mode)
		doc = frappe.new_doc(DT)
		doc.update({
			"attempt_id": aid, "request_id": attempt.get("request_id"), "opening_entry": oe, "mode_of_payment": mode,
			"amount": common.to_money(common.minor(attempt.get("amount_minor"), "amount_minor", minimum=1)),
			"state": state, "terminal_ref": attempt.get("terminal_ref"), "approval_code": attempt.get("approval_code"),
			"note": attempt.get("note"), "history": json.dumps([{"state": state, "at": now_datetime().isoformat(),
				"by": frappe.session.user}]),
		})
		try:
			doc.insert(ignore_permissions=True)
		except frappe.DuplicateEntryError:
			frappe.db.rollback()
			doc = frappe.get_doc(DT, aid)
			if doc.owner != frappe.session.user and not common.is_supervisor():  # another cashier's attempt id: not shown
				fail("PermissionDenied", "The attempt belongs to another cashier")
		frappe.db.commit()
		return {"meta": common.meta(), **attempt_dict(doc)}
	doc = frappe.get_doc(DT, aid)
	if doc.owner != frappe.session.user and not common.is_supervisor():
		fail("PermissionDenied", "The attempt belongs to another cashier")
	if state == doc.state:  # replay: refresh evidence fields only
		changed = False
		for f in ("terminal_ref", "approval_code", "note"):
			if attempt.get(f) and attempt[f] != doc.get(f):
				doc.set(f, attempt[f])
				changed = True
		if changed:
			doc.save(ignore_permissions=True)
			frappe.db.commit()
		return {"meta": common.meta(), **attempt_dict(doc)}
	if state not in TRANSITIONS[doc.state]:
		fail("ValidationFailed", f"{doc.state} to {state} is not allowed", reason="illegal_transition", **{"from": doc.state, "to": state})
	doc.state = state
	for f in ("terminal_ref", "approval_code", "note"):
		if attempt.get(f):
			doc.set(f, attempt[f])
	if state == "approved" and not doc.approval_code:
		fail("ValidationFailed", "approved needs approval_code", reason="approval_code")
	doc.history = _history(doc, state)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"meta": common.meta(), **attempt_dict(doc)}


# Outcomes a supervisor may record. ``unknown`` (the terminal or provider did not say): what really happened. ``approved``
# with no invoice (an orphan: the provider took the money, no sale claimed it): how the money left, so it never vanishes.
UNKNOWN_OUTCOMES = {"approved": "approved", "not_charged": "voided", "refunded": "refunded"}
ORPHAN_OUTCOMES = {"refunded": "refunded", "not_charged": "voided"}


def _with_resolution(doc, evidence, resolution):
	"""Keep what the provider reported (UPI evidence is JSON) and add the supervisor's evidence beside it."""
	entry = {"resolution": resolution, "evidence": str(evidence).strip(), "by": frappe.session.user, "at": now_datetime().isoformat(),
		"from_state": doc.state}
	try:
		ev = json.loads(doc.evidence) if doc.evidence else {}
	except ValueError:
		ev = None
	if isinstance(ev, dict) and ev:
		ev["resolution"] = entry
		return json.dumps(ev, default=str, sort_keys=True)
	return entry["evidence"] if not doc.evidence else f"{doc.evidence}\n[{resolution} by {entry['by']}] {entry['evidence']}"


OPEN_STATES = ("unknown", "sent_to_device")  # the outcome never came back: what really happened is a supervisor's word


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def payment_attempts_open(opening_entry: str | None = None):
	"""The payment attempts that block the close of a shift: outcome never came back (``unknown``, ``sent_to_device``) or
	``approved`` with no bill. The shift's cashier (the till's "Payments to resolve" screen) or a supervisor. Oldest first."""
	common.require_cashier()
	oe = common.open_shift_for_caller(opening_entry)
	if not oe or not frappe.db.exists("POS Opening Entry", oe):
		fail("ShiftNotOpen", "No shift to list payment attempts for", opening_entry=opening_entry)
	if frappe.db.get_value("POS Opening Entry", oe, "user") != frappe.session.user and not common.is_supervisor():
		fail("PermissionDenied", "Only the cashier of the shift or a supervisor can list its payment attempts")
	rows = frappe.get_all(DT, filters={"opening_entry": oe, "state": ["in", [*OPEN_STATES, "approved"]]}, fields=["name"],
		order_by="creation asc")
	out = [attempt_dict(frappe.get_doc(DT, r.name)) for r in rows]
	return {"meta": common.meta(), "opening_entry": oe, "attempts": [a for a in out if a["state"] != "approved" or not a["invoice"]]}


def _check_link(doc, invoice):
	"""A bill an attempt is resolved as charged against: a submitted sale of the attempt's shift that has a payment row of the
	attempt's mode covering its amount, and that no other attempt already holds."""
	si = frappe.db.get_value("Sales Invoice", invoice, ["name", "docstatus", "is_return", "pos_profile", "owner"], as_dict=True)
	if not si or si.docstatus != 1 or si.is_return:
		fail("ValidationFailed", "The bill must be a submitted sale", reason="invoice", invoice=invoice)
	oe = frappe.db.get_value("POS Opening Entry", doc.opening_entry, ["pos_profile", "user"], as_dict=True) if doc.opening_entry else None
	if oe and (si.pos_profile != oe.pos_profile or si.owner != oe.user):
		fail("ValidationFailed", "The bill is not from the attempt's shift", reason="invoice", invoice=invoice)
	paid = frappe.db.sql("select coalesce(sum(amount), 0) from `tabSales Invoice Payment` where parenttype='Sales Invoice' and "
		"parent=%s and mode_of_payment=%s", (invoice, doc.mode_of_payment))[0][0]
	if common.to_minor(paid) < common.to_minor(doc.amount):
		fail("ValidationFailed", f"The bill has no {doc.mode_of_payment} payment of this amount", reason="invoice", invoice=invoice)
	if frappe.db.exists(DT, {"invoice": invoice, "mode_of_payment": doc.mode_of_payment, "name": ["!=", doc.name]}):
		fail("ValidationFailed", "Another payment attempt already holds this bill", reason="invoice", invoice=invoice)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def payment_attempt_resolve(attempt_id: str, resolution: str, evidence: str | None = None, supervisor_token: str | None = None,
	request_id: str | None = None, terminal_id: str | None = None, invoice: str | None = None, utr: str | None = None):
	"""A supervisor records what really happened to an attempt, with evidence. Never retries a payment.

	``unknown`` (or ``sent_to_device``, no answer): approved -> approved (with ``invoice``: applied to that bill),
	not_charged -> voided, refunded -> refunded. ``approved`` that no sale claimed (no invoice): refunded -> refunded (the
	money went back out of band), not_charged -> voided (no money moved, e.g. a test or a provider reversal), approved with
	``invoice`` -> applied (the sale was saved another way and holds this money). Each is audited, never deleted.

	``utr`` (6 to 22 letters or digits): the bank reference from the UPI statement. With ``approved`` it is stored on the attempt; on an
	attempt that is already ``approved`` or ``applied`` and ``needs_utr`` (the provider confirmed with no UTR) it only adds the UTR,
	to the bill's payment row too (audit ``payment.utr_added``).

	Who: a signed-in supervisor, or the till's cashier session with a ``payment_resolve`` supervisor token (the supervisor's
	PIN typed on the till; bound to the attempt's amount, its shift and ``request_id``). Never the person who ran the attempt."""
	common.require_cashier()
	if resolution not in UNKNOWN_OUTCOMES:
		fail("ValidationFailed", "resolution must be approved, not_charged or refunded", reason="resolution")
	if utr is not None and resolution == "approved":
		from daybox_adapter.api import cardbatch

		utr = cardbatch.checked_reference(utr, "utr", *cardbatch.UPI_REF_LEN, "utr")
	elif utr is not None:
		fail("ValidationFailed", "utr goes only with resolution approved", reason="utr")
	if not evidence or not str(evidence).strip():
		fail("ValidationFailed", "evidence is required", reason="evidence")
	if invoice is not None and (not isinstance(invoice, str) or not invoice.strip() or resolution != "approved"):
		fail("ValidationFailed", "invoice goes only with resolution approved", reason="invoice")
	if not common.is_supervisor() and not supervisor_token:
		fail("SupervisorRequired", "Only a supervisor can resolve a payment attempt",
			approval={"action": "payment_resolve", "scope": {"attempt_id": attempt_id}})
	common.end_snapshot()
	if not frappe.db.sql(f"select name from `tab{DT}` where name=%s for update", (attempt_id,)):
		fail("ValidationFailed", "attempt not found", reason="attempt", attempt_id=attempt_id)
	doc = frappe.get_doc(DT, attempt_id)  # the row lock waits for a sale claiming it: an applied attempt is seen as applied
	add_utr = bool(utr) and doc.state in ("approved", "applied") and needs_utr(doc)
	orphan = doc.state == "approved" and not doc.invoice
	outcomes = UNKNOWN_OUTCOMES if doc.state in OPEN_STATES else ORPHAN_OUTCOMES if orphan else {}
	if invoice and (doc.state in OPEN_STATES or orphan):
		outcomes = {**outcomes, "approved": "applied"}
	if doc.resolution == resolution and doc.state == ("applied" if invoice else {**UNKNOWN_OUTCOMES, **ORPHAN_OUTCOMES}[resolution]) \
			and (not invoice or doc.invoice == invoice):
		return {"meta": common.meta(), **attempt_dict(doc)}  # idempotent by (attempt_id, resolution)
	if resolution not in outcomes and not add_utr:
		fail("ValidationFailed", f"an attempt in {doc.state} cannot be resolved as {resolution}" if outcomes else
			f"only an unknown attempt or an approved one no sale claimed can be resolved (state is {doc.state})",
			reason="illegal_transition", state=doc.state)
	approver = frappe.session.user
	if not common.is_supervisor():
		shift_user = frappe.db.get_value("POS Opening Entry", doc.opening_entry, "user") if doc.opening_entry else None
		appr = identity.Approval(supervisor_token, "payment_resolve", common.check_request_id(request_id), terminal_id,
			doc.opening_entry, shift_user, amount_minor=common.to_minor(doc.amount))
		approver = appr.need("Resolving a payment attempt needs a supervisor")
	if doc.owner == approver:
		fail("SupervisorRequired", "A supervisor cannot resolve an attempt they ran themselves", reason="self_approval")
	if add_utr:
		doc.approval_code = utr
		doc.evidence = _with_resolution(doc, evidence, "utr_added")
		doc.history = _history(doc, doc.state)
		doc.save(ignore_permissions=True)
		if doc.invoice:
			frappe.db.sql("update `tabSales Invoice Payment` set reference_no=%s where parenttype='Sales Invoice' and parent=%s "
				"and mode_of_payment=%s and (reference_no is null or reference_no='')", (utr, doc.invoice, doc.mode_of_payment))
		identity.audit("payment.utr_added", user=doc.owner, opening_entry=doc.get("opening_entry"), terminal_id=terminal_id,
			request_id=request_id, approver=approver, amount_minor=common.to_minor(doc.amount),
			details={"attempt": attempt_id, "mode": doc.mode_of_payment, "invoice": doc.invoice, "reference_tail": utr[-4:]})
		frappe.db.commit()
		return {"meta": common.meta(), **attempt_dict(doc)}
	if invoice:
		_check_link(doc, invoice)
	target, from_state = outcomes[resolution], doc.state
	if utr and target == "approved":
		doc.approval_code = utr
	doc.update({"state": target, "resolution": resolution, "resolved_by": approver,
		"evidence": _with_resolution(doc, evidence, resolution)})
	if invoice:
		doc.invoice = invoice
	doc.history = _history(doc, target)
	doc.save(ignore_permissions=True)
	event = "payment.orphan_resolve" if from_state == "approved" else "payment.void" if target == "voided" else "payment.resolve"
	identity.audit(event, user=doc.owner, opening_entry=doc.get("opening_entry"), terminal_id=terminal_id, request_id=request_id,
		approver=approver, amount_minor=common.to_minor(doc.amount),
		details={"attempt": attempt_id, "resolution": resolution, "mode": doc.mode_of_payment, "from_state": from_state,
			"invoice": invoice, "evidence": str(evidence).strip()[:140]})
	frappe.db.commit()
	return {"meta": common.meta(), **attempt_dict(doc)}


def claim_for_tender(attempt_id, mode, amount_minor, opening_entry=None, actor=None):
	"""A sale tender that names an attempt: it must be approved, for this mode and amount, unused, and belong to
	the sale's shift and cashier (review N5). Any other cashier's approved attempt, or one of another shift, is
	refused as not found: its existence is not shown."""
	if not isinstance(attempt_id, str) or not frappe.db.exists(DT, attempt_id):
		fail("TenderInvalid", "Payment attempt not found", attempt_id=attempt_id)
	frappe.db.sql(f"select name from `tab{DT}` where name=%s for update", (attempt_id,))
	a = frappe.get_doc(DT, attempt_id)
	if (opening_entry and a.opening_entry != opening_entry) or (actor and a.owner != actor):
		fail("TenderInvalid", "Payment attempt not found", attempt_id=attempt_id, reason="attempt_owner")
	if a.state in ("unknown", "sent_to_device"):
		fail("PaymentAttemptUnknown", "The payment attempt is not confirmed; a supervisor must resolve it",
			attempt_id=attempt_id, state=a.state)
	if a.state != "approved" or a.invoice:
		fail("TenderInvalid", f"Payment attempt is {a.state}, only an unused approved attempt can be a tender",
			attempt_id=attempt_id, state=a.state)
	if a.mode_of_payment != mode or common.to_minor(a.amount) != amount_minor:
		fail("TenderInvalid", "Payment attempt differs from the tender in mode or amount", attempt_id=attempt_id,
			attempt_mode=a.mode_of_payment, attempt_amount_minor=common.to_minor(a.amount))
	return a


def mark_refunded(attempts, refunds, invoice):
	"""``applied`` -> ``refunded``, the server's own transition: set by ``submit_return`` when a refund row names the
	attempt and refunds at least what the attempt took (a partial refund leaves it ``applied``)."""
	for r in refunds:
		a = attempts.get(r.get("attempt_id"))
		if a and a.state == "applied" and common.to_money(r["amount_minor"]) >= flt(a.amount):
			a.state = "refunded"
			a.history = _history(a, "refunded")
			a.save(ignore_permissions=True)


def mark_applied(names, invoice):
	for n in names:
		a = frappe.get_doc(DT, n)
		a.update({"state": "applied", "invoice": invoice})
		a.history = _history(a, "applied")
		a.save(ignore_permissions=True)


# ---- pay later, later payment and write-off (W6) --------------------------------------------------------------------
# The POS Profile drives both (allow_partial_payment, write_off_limit), as in ERPNext. The tenant site config keys
# ``daybox_pay_later`` and ``daybox_write_off_limit_minor``, when set, override the profile (posfields).


def pay_later_enabled(profile=None) -> bool:
	from daybox_adapter.api import posfields

	return posfields.pay_later_allowed(profile or {})


def write_off_limit(profile=None) -> int:
	from daybox_adapter.api import posfields

	return posfields.write_off_limit_minor(profile)


def check_pay_later(doc, profile, outstanding_minor):
	"""A sale paid short is allowed only when the tenant enabled it, for a named customer, inside the customer's credit
	limit (the native check at submit only runs as a non-credit-controller; this one is explicit and refuses first)."""
	if not pay_later_enabled(profile):
		fail("TenderShort", "Pay later is not enabled for this tenant", reason="pay_later_disabled", outstanding_minor=outstanding_minor)
	if not doc.customer or doc.customer == profile.customer:
		fail("TenderShort", "Pay later needs a named customer", reason="pay_later_customer", outstanding_minor=outstanding_minor)
	from erpnext.selling.doctype.customer.customer import get_credit_limit, get_customer_outstanding

	limit = flt(get_credit_limit(doc.customer, doc.company))
	if limit > 0:
		# serialise terminals selling to the same customer: the row lock is held to the end of the sale's transaction, so the
		# next terminal reads the outstanding only after this invoice is committed (or rolled back)
		frappe.db.get_value("Customer", doc.customer, "name", for_update=True)
		owed = flt(get_customer_outstanding(doc.customer, doc.company, ignore_outstanding_sales_order=False))
		if owed + common.to_money(outstanding_minor) > limit:
			fail("TenderInvalid", "The customer's credit limit would be crossed", reason="credit_limit",
				credit_limit_minor=common.to_minor(limit), customer_outstanding_minor=common.to_minor(owed),
				outstanding_minor=outstanding_minor)


def _write_off_account(profile, company):
	acct = profile.get("write_off_account") or frappe.get_cached_value("Company", company, "write_off_account")
	cc = profile.get("write_off_cost_center") or profile.get("cost_center")
	if not acct:
		fail("ModeNotMapped", "No write-off account on the POS Profile or the company", reason="write_off_account")
	return acct, cc


def apply_write_off(doc, profile, write_off_minor):
	doc.write_off_account, doc.write_off_cost_center = _write_off_account(profile, doc.company)
	doc.write_off_amount = common.to_money(write_off_minor)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def invoice_payment(request_id: str, terminal_id: str, opening_entry: str, invoice: str, mode_of_payment: str, amount_minor: int,
	reference_no: str | None = None, write_off_minor: int = 0, supervisor_token: str | None = None):
	"""A later payment against an invoice left with an outstanding amount (pay later or partial payment): a native Payment
	Entry allocated to the invoice, with an optional write-off of a small remainder (a Payment Entry deduction). Idempotent
	by ``request_id``. A cash payment joins the shift's expected cash as a ``pay_in`` movement (no journal: the Payment Entry
	already posted the ledger). A write-off above ``daybox_write_off_limit_minor`` needs a supervisor token
	(action ``write_off``, amount = the write-off)."""
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	amount = common.minor(amount_minor, "amount_minor", minimum=1)
	wo = common.minor(write_off_minor or 0, "write_off_minor", minimum=0)
	if reference_no is not None and (not isinstance(reference_no, str) or len(reference_no) > 140):
		fail("ValidationFailed", "reference_no must be a string of at most 140 characters", reason="reference_no")
	from daybox_adapter.api import cardbatch
	from daybox_adapter.api.shift import OE, _lock_opening

	sent_reference = reference_no
	with common.request_lock(request_id):
		common.begin_read_committed()
		prior = frappe.db.get_value(identity.AUDIT_DT, {"event": "invoice.payment", "request_id": request_id},
			["amount_minor", "details", "opening_entry", "terminal_id"], as_dict=True)
		if prior:
			d = json.loads(prior.details or "{}")
			if (d.get("invoice") != invoice or cint(prior.amount_minor) != amount or d.get("write_off_minor", 0) != wo
				or d.get("mode_of_payment") != mode_of_payment
				or d.get("reference_no") not in (sent_reference, (sent_reference or "").strip().upper() or None)
				or prior.opening_entry != opening_entry or (prior.terminal_id or terminal_id) != terminal_id or (d.get("caller") != frappe.session.user and not common.is_supervisor())):
				fail("IdempotencyKeyReused", "request_id was used for another payment", request_id=request_id)
			# the same shift owner / terminal checks as the first call, before the replay shows anything
			roe = _lock_opening(opening_entry, exclusive=False)
			if (roe.daybox_terminal_id or terminal_id) != terminal_id:
				fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
			if roe.user != frappe.session.user and not common.approval(roe.user, is_sup):
				fail("PermissionDenied", "The shift belongs to another cashier")
			return _payment_result(invoice, d, True)
		# R4-06: checked and normalised like a sale's tender (stored normalised; a replay above matches either spelling)
		reference_no = cardbatch.payment_reference(mode_of_payment, reference_no, frappe.db.get_value(OE, opening_entry, "pos_profile"))
		oe = _lock_opening(opening_entry, exclusive=False)
		if oe.status != "Open" or oe.docstatus != 1:
			fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
		if oe.daybox_state == "Closing":
			fail("ShiftClosing", "The shift is being closed", opening_entry=opening_entry)
		if (oe.daybox_terminal_id or terminal_id) != terminal_id:
			fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
		role_user = common.approval(oe.user, is_sup)
		if oe.user != frappe.session.user and not role_user:
			fail("PermissionDenied", "The shift belongs to another cashier")
		actor, approver = oe.user, role_user
		profile = common.profile_for_user(oe.pos_profile)
		if not isinstance(invoice, str) or not frappe.db.sql("select name from `tabSales Invoice` where name=%s for update", (invoice,)):
			fail("ItemNotFound", "Invoice not found", invoice=invoice)
		si = frappe.get_doc("Sales Invoice", invoice)
		if si.docstatus != 1 or si.is_return or si.pos_profile != oe.pos_profile or not si.is_created_using_pos:
			fail("ValidationFailed", "Not a payable POS invoice of this profile", reason="invoice", invoice=invoice)
		owing = common.to_minor(si.outstanding_amount)
		if owing <= 0:
			fail("ValidationFailed", "The invoice has nothing outstanding", reason="not_outstanding", invoice=invoice, outstanding_minor=owing)
		if amount + wo > owing:
			fail("TenderInvalid", "Payment and write-off are above what is outstanding", reason="overpay", outstanding_minor=owing)
		if mode_of_payment not in {p.mode_of_payment for p in profile.get("payments")}:
			fail("ModeNotMapped", f"Mode {mode_of_payment} is not on the POS Profile", mode=mode_of_payment)
		account = frappe.db.get_value("Mode of Payment Account", {"parent": mode_of_payment, "company": si.company}, "default_account")
		if not account:
			fail("ModeNotMapped", f"Mode of Payment {mode_of_payment} has no account", mode=mode_of_payment)
		mtype = cardbatch.mode_type(mode_of_payment)  # ERPNext's type, classified in cardbatch (OI-96/97)
		dup = None
		if not cardbatch.is_cash(mode_of_payment) and reference_no:
			# R4-06: the same reused-reference rule as a sale (any till, same mode type, the window), under the reference's lock
			cardbatch.lock_references([(mtype, reference_no)])
			dup = cardbatch.reference_hits(mode_of_payment, "reference_no", reference_no, terminal_id, si.company,
				set(identity.supervisor_profiles(actor)))
		wo_needs = bool(wo and wo > write_off_limit(profile) and not approver)
		if dup and wo_needs:
			fail("ValidationFailed", "A reused reference and a write-off above the limit need two approvals; take the payment without the "
				"write-off first", reason="duplicate_reference_with_write_off", duplicates=[dup])
		if wo_needs:
			approver = identity.Approval(supervisor_token, "write_off", request_id, terminal_id, opening_entry, oe.user,
				is_sup=is_sup, amount_minor=wo).need("This write-off is above the tenant limit and needs a supervisor",
				threshold_minor=write_off_limit(profile), write_off_minor=wo, approval_for="write_off")
		if dup:
			approver = identity.Approval(supervisor_token, "duplicate_reference", request_id, terminal_id, opening_entry, oe.user,
				is_sup=is_sup, role_user=approver, amount_minor=amount).need(
				"This approval code or reference was already used and needs a supervisor", approval_for="duplicate_reference", duplicates=[dup])
			identity.audit("payment.duplicate_reference", user=actor, terminal_id=terminal_id, pos_profile=oe.pos_profile,
				opening_entry=opening_entry, request_id=request_id, approver=approver, details={"duplicates": [dup], "invoice": invoice})
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		with common.elevated():
			pe = get_payment_entry("Sales Invoice", invoice, party_amount=common.to_money(amount + wo))
		pe.update({"mode_of_payment": mode_of_payment, "paid_to": account, "paid_amount": common.to_money(amount),
			"received_amount": common.to_money(amount), "reference_no": reference_no or request_id,
			"reference_date": frappe.utils.nowdate(), "remarks": f"DayBox later payment {request_id} shift {opening_entry}"})
		pe.paid_to_account_currency = frappe.get_cached_value("Account", account, "account_currency")
		for r in pe.references:
			r.allocated_amount = common.to_money(amount + wo)
		if wo:
			acct, cc = _write_off_account(profile, si.company)
			pe.append("deductions", {"account": acct, "cost_center": cc, "amount": common.to_money(wo)})
		pe.flags.ignore_permissions = True
		common.stamp(pe, actor)
		with common.elevated():
			pe.insert()
			pe.submit()
		common.stamp_ledgers(pe.doctype, pe.name, actor)
		if cardbatch.is_cash(mode_of_payment):
			m = frappe.new_doc("DayBox Cash Movement")
			m.update({"movement_id": f"IP-{request_id}", "request_id": request_id, "opening_entry": opening_entry,
				"terminal_id": terminal_id, "kind": "pay_in", "mode_of_payment": mode_of_payment, "amount": common.to_money(amount),
				"reason_code": "invoice_payment", "remarks": f"{invoice} {pe.name}", "approved_by": approver,
				"posted_at": now_datetime()})
			m.flags.ignore_permissions = True
			common.stamp(m, actor)
			m.insert()
		d = {"invoice": invoice, "payment_entry": pe.name, "mode_of_payment": mode_of_payment, "write_off_minor": wo,
			"reference_no": reference_no, "caller": frappe.session.user, "outstanding_minor": owing - amount - wo}
		identity.audit("invoice.payment", user=actor, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
			request_id=request_id, approver=approver, amount_minor=amount, details=d)
		if wo:
			identity.audit("invoice.write_off", user=actor, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
				request_id=request_id, approver=approver, amount_minor=wo, details=d)
		out = _payment_result(invoice, d, False)
		frappe.db.commit()
		return out


def _payment_result(invoice, d, replayed):
	owing = common.to_minor(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"))
	return {"meta": common.meta(), "invoice": invoice, "payment_entry": d.get("payment_entry"), "replayed": replayed,
		"mode_of_payment": d.get("mode_of_payment"), "write_off_minor": d.get("write_off_minor", 0), "outstanding_minor": owing}
