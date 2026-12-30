# SPDX-License-Identifier: GPL-3.0-only
"""Connected card payments (docs/CARD_TERMINALS.md): the till asks, the adapter drives the provider's connector.

``card_terminal_start`` records a ``DayBox Payment Attempt`` (``sent_to_device``) and commits it before the provider is called,
so a crash between the two leaves an attempt to resolve, never money with no record. It then hands the charge to the
connector configured for the shift's POS Profile (``daybox_card_terminal``, see ``daybox_adapter.terminals``):

- Pine Labs cloud: the bill is uploaded to the Plutus terminal; the answer is "pay on the card machine";
- N-Genius: an order is made; the answer carries the pay link the till shows as a QR on the customer display.

The till then polls ``payment_attempt_status`` with ``refresh`` (``upi.payment_attempt_status`` sends ``crd-`` attempts here),
which asks the connector and records the outcome exactly once. ``approved`` attempts are claimed by a Card tender
(``payment.claim_for_tender``), so shift close, review and supervisor resolution work as for any attempt. ``unknown`` is never
retried automatically; a supervisor resolves it with the terminal slip or the provider's portal.
"""

import hashlib
import json

import frappe
from frappe.utils import now_datetime

from daybox_adapter import terminals
from daybox_adapter.terminals import guard
from daybox_adapter.api import common, identity
from daybox_adapter.api.errors import fail
from daybox_adapter.api.payment import DT, attempt_dict
from daybox_adapter.api.shift import _lock_opening
from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError

PREFIX = "crd-"
# Attempt states the provider may still change; anything else is final here (a supervisor owns ``unknown``).
OPEN = ("sent_to_device",)


def attempt_id_for(request_id: str) -> str:
	return PREFIX + hashlib.sha256(str(request_id).encode()).hexdigest()[:48]


def txn_ref_for(attempt_id: str) -> str:
	"""Our transaction number at the provider (Pine Labs ``TransactionNumber``, N-Genius ``merchantOrderReference``) and the
	key the till's tender names: alphanumeric, deterministic, 24 characters."""
	return "DBXC" + hashlib.sha1(attempt_id.encode()).hexdigest()[:20].upper()


def _site_conf():
	v = frappe.conf.get("daybox_card_terminal")
	if isinstance(v, str):
		try:
			v = json.loads(v)
		except ValueError:
			v = None
	return v if isinstance(v, dict) else None


def connector_for_profile(profile_name, http=None):
	try:
		return terminals.connector_for(_site_conf(), profile_name, http=http)
	except ConnectorError as e:
		fail("ChannelNotConfigured", f"Card terminal not usable: {e}", reason="card_terminal")


def settings(profile_name=None):
	"""``bootstrap.settings.card_terminal``: whether Card goes to a connected terminal, and how the till shows the wait."""
	cfg = terminals.config_for(_site_conf(), profile_name)
	if not cfg:
		return {"enabled": False}
	try:
		cls = terminals.registry().get(cfg.get("connector"))
	except ConnectorError as e:
		return {"enabled": False, "problem": str(e)}
	if not cls:
		return {"enabled": False, "problem": f"connector {cfg.get('connector')!r} is not installed"}
	return {"enabled": True, "connector": cls.name, "label": cls.label, "can_cancel": bool(cls.can_cancel),
		"shows_qr": bool(getattr(cls, "shows_qr", False)), "poll_secs": 3}


def _mode(profile, cfg):
	modes = [p.mode_of_payment for p in profile.get("payments")]
	named = (cfg or {}).get("mode_of_payment") or frappe.conf.get("daybox_card_mode_of_payment")
	if named:
		if named not in modes:
			fail("ModeNotMapped", f"Mode {named} is not on the POS Profile", mode=named)
		return named
	hits = [m for m in modes if "card" in m.lower()]
	if len(hits) != 1:
		fail("ChannelNotConfigured", "Set mode_of_payment in daybox_card_terminal (no single card mode on the POS Profile)",
			reason="card_mode")
	return hits[0]


def _ev(doc):
	try:
		ev = json.loads(doc.evidence or "{}")
	except ValueError:
		ev = {}
	return ev if isinstance(ev, dict) else {}


def _save(doc, state=None, ev=None, by="card", **fields):
	if ev is not None:
		doc.evidence = json.dumps(ev, default=str, sort_keys=True)
	if state and state != doc.state:
		doc.state = state
		h = json.loads(doc.history or "[]")
		h.append({"state": state, "at": now_datetime().isoformat(), "by": by})
		doc.history = json.dumps(h)
	doc.update(fields)
	doc.save(ignore_permissions=True)


def _charge(doc, currency, phone=None):
	return Charge(txn_ref_for(doc.attempt_id), common.to_minor(doc.amount), currency, cashier=doc.owner, phone=phone)


def _currency(doc):
	profile = frappe.db.get_value("POS Opening Entry", doc.opening_entry, "pos_profile")
	company = frappe.db.get_value("POS Profile", profile, "company")
	return profile, frappe.get_cached_value("Company", company, "default_currency")


def record(doc, result, source):
	"""Write a connector result on the attempt, once. Returns the provider status word for ``payment_attempt_status``."""
	frappe.db.sql(f"select name from `tab{DT}` where name=%s for update", (doc.name,))
	doc.reload()
	ev = _ev(doc)
	events = ev.setdefault("events", [])
	# the till's provider words (``UpiState``): a cancel took no money (``expired``); an unknown outcome is not final for the
	# till, which keeps watching while a supervisor resolves the attempt (the shift close lists it)
	status = {APPROVED: "succeeded", DECLINED: "failed", CANCELLED: "expired", UNKNOWN: "unreachable"}.get(result.state, "pending")
	if result.display:
		ev["display"] = result.display
	if result.terminal_ref:
		ev["vendor_ref"] = result.terminal_ref
	if result.state == PENDING:
		ev["last_message"] = result.message
		_save(doc, ev=ev)
		return status
	events.append({"status": status, "source": source, "at": now_datetime().isoformat(), "message": result.message,
		"vendor": result.evidence})
	if result.evidence.get("review"):
		ev["review"] = result.evidence["review"]
	by = f"card:{source}"
	if doc.state not in OPEN:
		# already final: a repeat or a contradicting report is kept as evidence only; a late approval after a decline or a
		# cancel goes to a supervisor (money may have moved)
		if result.state == APPROVED and doc.state in ("declined", "cancelled"):
			ev["review"] = "late_success"
			_save(doc, state="unknown", ev=ev, by=by, approval_code=result.approval_code or None)
			identity.audit("payment.card_review", user=doc.owner, opening_entry=doc.opening_entry,
				amount_minor=common.to_minor(doc.amount), details={"attempt": doc.name, "reason": "late_success"})
		else:
			_save(doc, ev=ev, by=by)
		return status
	state = {APPROVED: "approved", DECLINED: "declined", CANCELLED: "cancelled", UNKNOWN: "unknown"}[result.state]
	if state == "approved" and ev.get("kind") == "refund":
		# money went back to the card: booked on the return at once (never an orphan), the sale's attempt is refunded
		_save(doc, state="applied", ev=ev, by=by, approval_code=result.approval_code or None, invoice=ev.get("for_invoice"))
		_mark_original_refunded(ev.get("original"), common.to_minor(doc.amount))
		identity.audit("payment.card_refund_approved", user=doc.owner, opening_entry=doc.opening_entry,
			amount_minor=common.to_minor(doc.amount), details={"attempt": doc.name, "original": ev.get("original"), "source": source})
		return status
	_save(doc, state=state, ev=ev, by=by, approval_code=(result.approval_code or None) if state == "approved" else doc.approval_code)
	identity.audit(f"payment.card_{state}", user=doc.owner, opening_entry=doc.opening_entry, amount_minor=common.to_minor(doc.amount),
		details={"attempt": doc.name, "source": source, "message": (result.message or "")[:140]})
	return status


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def card_terminal_start(request_id: str, terminal_id: str, opening_entry: str, amount_minor: int, invoice: str | None = None,
	customer_mobile: str | None = None):
	"""Send ``amount_minor`` to the card terminal (or pay-by-QR) of the caller's open shift. Idempotent by ``request_id``: a
	replay returns the same attempt and never charges twice."""
	common.require_cashier()
	request_id = common.check_request_id(request_id)
	amount = common.minor(amount_minor, "amount_minor", minimum=1)
	aid = attempt_id_for(request_id)
	with common.request_lock(request_id):
		existing = frappe.db.get_value(DT, aid, "name")
		if existing:
			doc = frappe.get_doc(DT, existing)
			if doc.owner != frappe.session.user and not common.is_supervisor():
				fail("PermissionDenied", "The attempt belongs to another cashier")
			if common.to_minor(doc.amount) != amount:
				fail("IdempotencyKeyReused", "request_id was used for a different amount", request_id=request_id)
			return _answer(doc, True)
		oe = common.open_shift_for_caller(opening_entry)
		fence = _lock_opening(oe, exclusive=False) if oe else None
		if not fence or fence.status != "Open" or fence.docstatus != 1:
			fail("ShiftNotOpen", "No open shift for this payment", opening_entry=oe)
		if fence.daybox_state == "Closing":
			fail("ShiftClosing", "The shift is being closed; no new payment attempt", opening_entry=oe)
		if fence.user != frappe.session.user and not common.approval(fence.user, common.is_supervisor()):
			fail("PermissionDenied", "The shift belongs to another cashier")
		profile = common.profile_for_user(fence.pos_profile)
		conn = connector_for_profile(profile.name)
		if not conn:
			fail("ChannelNotConfigured", "No card terminal is connected for this POS Profile (daybox_card_terminal)",
				reason="card_terminal")
		currency = frappe.get_cached_value("Company", profile.company, "default_currency")
		if invoice and not frappe.db.exists("Sales Invoice", invoice):
			fail("ValidationFailed", "Invoice not found", reason="invoice", invoice=invoice)
		doc = frappe.new_doc(DT)
		now = now_datetime()
		doc.update({
			"attempt_id": aid, "request_id": request_id, "opening_entry": oe, "mode_of_payment": _mode(profile, conn.cfg),
			"amount": common.to_money(amount), "state": "sent_to_device", "terminal_ref": txn_ref_for(aid),
			"evidence": json.dumps({"provider": conn.name, "events": [], "for_invoice": invoice, "terminal_id": terminal_id}),
			"history": json.dumps([{"state": "sent_to_device", "at": now.isoformat(), "by": frappe.session.user}]),
		})
		doc.insert(ignore_permissions=True)
		identity.audit("payment.card_start", opening_entry=oe, request_id=request_id, amount_minor=amount,
			details={"attempt": aid, "connector": conn.name, "invoice": invoice})
		frappe.db.commit()  # journal first: the attempt exists before the provider hears of it
		try:
			# the customer's mobile goes to the provider only (mobile money push); it is not stored on the attempt
			result = conn.start(_charge(doc, currency, phone=(customer_mobile or "")[:20] or None))
		except ConnectorError as e:
			# refused before anything was sent (config, currency, credentials): no money can have moved
			_save(doc, state="declined", ev={**_ev(doc), "events": [{"status": "failed", "source": "start", "message": str(e)}]},
				by="card:start")
			frappe.db.commit()
			fail("ChannelNotConfigured", f"Card terminal refused the payment before sending it: {e}", reason="card_terminal")
		except Exception as e:  # noqa: BLE001  a connector bug after the call may have left: unknown, never declined
			from daybox_adapter.terminals.base import Result

			result = Result(UNKNOWN, message=f"connector error: {type(e).__name__}")
		record(doc, result, "start")
		frappe.db.commit()
		doc.reload()
		return _answer(doc, False)


def _answer(doc, replayed):
	ev = _ev(doc)
	display = ev.get("display") or {}
	return {"meta": common.meta(), "replayed": replayed, "attempt": attempt_dict(doc), "txn_ref": doc.terminal_ref,
		"connector": ev.get("provider"), "qr": display.get("qr"), "display_text": display.get("text"),
		"vendor_ref": ev.get("vendor_ref")}


def refresh(doc):
	"""Ask the connector about an open attempt and record a final answer. Returns the provider status word."""
	ev = _ev(doc)
	ref = ev.get("vendor_ref")
	if doc.state not in OPEN:
		return "none"
	if not ref:
		return "pending"
	profile, currency = _currency(doc)
	conn = connector_for_profile(profile)
	if not conn or conn.name != ev.get("provider"):
		return "unreachable"  # the configuration changed under an open attempt: a supervisor resolves it
	try:
		if ev.get("kind") == "refund":
			orig_ref = _ev(frappe.get_doc(DT, ev["original"])).get("vendor_ref")
			result = conn.refund_status(_charge(doc, currency), ref, orig_ref)
		else:
			result = conn.status(_charge(doc, currency), ref)
	except Exception:  # noqa: BLE001
		return "unreachable"
	if result.state == UNKNOWN and not result.evidence.get("review"):
		# a status read that could not tell is not an outcome: keep waiting; the till's deadline ends the wait
		return "unreachable"
	status = record(doc, result, "poll")
	frappe.db.commit()
	return status


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def card_terminal_cancel(attempt_id: str):
	"""Ask the provider to cancel an open attempt. Only a request: the outcome still comes from ``payment_attempt_status``."""
	common.require_cashier()
	if not isinstance(attempt_id, str) or not attempt_id.startswith(PREFIX) or not frappe.db.exists(DT, attempt_id):
		fail("ValidationFailed", "attempt not found", reason="attempt", attempt_id=attempt_id)
	doc = frappe.get_doc(DT, attempt_id)
	if doc.owner != frappe.session.user and not common.is_supervisor():
		fail("PermissionDenied", "The attempt belongs to another cashier")
	ev = _ev(doc)
	requested, message = False, "already final"
	if doc.state in OPEN and ev.get("vendor_ref"):
		profile, currency = _currency(doc)
		conn = connector_for_profile(profile)
		if conn and conn.can_cancel:
			try:
				r = conn.cancel(_charge(doc, currency), ev["vendor_ref"])
				requested, message = True, r.message
			except Exception as e:  # noqa: BLE001
				message = f"cancel not sent: {type(e).__name__}"
		elif conn:
			message = "this provider has no cancel: the payment link expires on its own"
			requested = True
		ev["cancel_requested_at"] = now_datetime().isoformat()
		_save(doc, ev=ev)
		identity.audit("payment.card_cancel", opening_entry=doc.opening_entry, amount_minor=common.to_minor(doc.amount),
			details={"attempt": doc.name, "message": (message or "")[:140]})
		frappe.db.commit()
	return {"meta": common.meta(), "attempt": attempt_dict(doc), "requested": requested, "message": message}


# ---- provider post-back and the terminal's batch total (connector contract v2) -----------------------------------------------

@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def card_terminal_webhook(connector: str, profile: str | None = None):
	"""Provider-facing post-back (``?connector=pinelabs_cloud&profile=<POS Profile>``). The connector checks the signature
	(``parse_webhook``); a bad one is a 401 AuthFailed and nothing is stored. The packet is a hint: the open attempt it names is
	confirmed with the provider's own ``status`` before it is recorded, so a replay, a duplicate or a forged-but-signed packet
	cannot settle anything the provider does not say. Acks ``{"ok", "duplicate"?, "orphan"?, "ignored"?}`` (200 for an unknown
	reference too, so the provider stops retrying)."""
	raw = frappe.request.get_data() if getattr(frappe.local, "request", None) else b""
	headers = dict(frappe.request.headers) if getattr(frappe.local, "request", None) else {}
	return handle_webhook(connector, profile, raw, headers)


def handle_webhook(connector: str, profile: str | None, raw: bytes, headers: dict) -> dict:
	try:
		conn = terminals.connector_for(_site_conf(), profile)
	except ConnectorError:
		conn = None
	if not conn or conn.name != connector or not conn.has_webhook:
		fail("AuthFailed", "Invalid webhook")  # the same answer for every cause: nothing to learn about the site's setup
	try:
		event = conn.parse_webhook(headers, raw)
	except ConnectorError:
		fail("AuthFailed", "Invalid webhook signature")
	if event is None:
		return {"ok": True, "ignored": True}
	name = _attempt_for_vendor_ref(conn.name, event.terminal_ref)
	if not name:
		return {"ok": True, "orphan": True}
	with common.request_lock(f"card-webhook-{name}"):
		doc = frappe.get_doc(DT, name)
		if doc.state not in OPEN:
			return {"ok": True, "duplicate": True, "state": doc.state}
		status = refresh(doc)  # the provider's own answer decides; an unreachable one is left to the poll
		doc.reload()
		identity.audit("payment.card_webhook", user=doc.owner, opening_entry=doc.opening_entry, details={"attempt": name,
			"connector": conn.name, "hint": event.result.state, "status": status, "state": doc.state})
		frappe.db.commit()
		return {"ok": True, "duplicate": False, "state": doc.state}


def _attempt_for_vendor_ref(provider: str, ref: str):
	"""The attempt of ``provider`` whose vendor reference is ``ref``, in any state (the evidence holds it): a replayed post-back
	for a finished attempt is a duplicate, not an orphan. An open one wins when several carry the reference."""
	import re

	if not re.fullmatch(r"[\w.-]{1,64}", str(ref or "")):  # also keeps LIKE wildcards out of the pattern
		return None
	rows = frappe.get_all(DT, filters={"attempt_id": ["like", PREFIX + "%"], "evidence": ["like", f"%{ref}%"]},
		fields=["name", "state", "evidence"], limit=20)
	return guard.match_vendor_ref(rows, provider, ref, OPEN)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def card_terminal_batch_total(opening_entry: str | None = None, batch_ref: str | None = None):
	"""The connected terminal's batch total for the shift's POS Profile (connector ``batch_total``), for the card count at shift
	close: ``{"available": true, "count", "amount_minor", "currency", "batch_ref", "closed"}``. ``{"available": false, "reason"}``
	when the connector has none or the provider cannot say right now: the cashier keys the settlement slip as before. A lost
	answer is never a total of zero."""
	common.require_cashier()
	oe = common.open_shift_for_caller(opening_entry)
	if not oe:
		fail("ShiftNotOpen", "No open shift", opening_entry=opening_entry)
	pos_profile = frappe.db.get_value("POS Opening Entry", oe, "pos_profile")
	profile = common.profile_for_user(pos_profile)
	conn = connector_for_profile(profile.name)
	if not conn:
		return {"available": False, "reason": "no_terminal"}
	if not conn.has_batch_total:
		return {"available": False, "reason": "not_supported", "connector": conn.name}
	currency = frappe.get_cached_value("Company", profile.company, "default_currency")
	try:
		b = conn.batch_total(currency, (batch_ref or None) and str(batch_ref)[:40])
	except ConnectorError as e:
		return {"available": False, "reason": "refused", "message": str(e)[:200], "connector": conn.name}
	except Exception as e:  # noqa: BLE001  TransportError or a connector bug: unavailable, never zero
		return {"available": False, "reason": "unreachable", "message": type(e).__name__, "connector": conn.name}
	return {"available": True, "connector": conn.name, "count": b.count, "amount_minor": b.amount_minor, "currency": b.currency,
		"batch_ref": b.batch_ref, "closed": b.closed}


# ---- refunds of a connected card payment (a return) -------------------------------------------------------------------


def _mark_original_refunded(original, amount_minor):
	if not original or not frappe.db.exists(DT, original):
		return
	o = frappe.get_doc(DT, original)
	if o.state == "applied" and amount_minor >= common.to_minor(o.amount):
		_save(o, state="refunded", by="card:refund")


def refundable_attempt(orig_invoice, mode, amount_minor, profile_name):
	"""The connected card attempt of ``orig_invoice`` in ``mode`` a refund of ``amount_minor`` goes back to, when the profile's
	connector can refund; ``None`` keeps the keyed refund (the cashier types the terminal's reference)."""
	try:
		conn = terminals.connector_for(_site_conf(), profile_name) if _site_conf() else None
	except ConnectorError:
		return None  # not installed or misconfigured: the cashier keys the refund as before
	if not conn or not getattr(conn, "can_refund", False):
		return None
	rows = frappe.get_all(DT, filters={"invoice": orig_invoice, "mode_of_payment": mode, "state": "applied",
		"attempt_id": ["like", PREFIX + "%"]}, fields=["name", "amount", "evidence"], order_by="creation asc")
	for a in rows:
		if _ev_raw(a.evidence).get("provider") == conn.name and _ev_raw(a.evidence).get("kind") != "refund" \
			and common.to_minor(a.amount) >= amount_minor:
			return a.name
	return None


def _ev_raw(raw):
	try:
		v = json.loads(raw or "{}")
	except ValueError:
		return {}
	return v if isinstance(v, dict) else {}


def _vendor_evidence(doc):
	out = {}
	for e in _ev(doc).get("events") or []:
		out.update(e.get("vendor") or {})
	return out


def start_refunds(ret_name, opening_entry, rows):
	"""After the return is committed: send each ``(original attempt, amount_minor)`` back to the provider as its own refund
	attempt (journal first, like a sale). Returns what the till shows: one ``{attempt, state, message, display_text}`` per
	refund. A refused or lost refund is never retried here; it stays for a supervisor (``unknown``) or is refunded by hand."""
	out = []
	for original, amount in rows:
		o = frappe.get_doc(DT, original)
		oev = _ev(o)
		aid = attempt_id_for(f"refund:{ret_name}:{original}")
		if frappe.db.exists(DT, aid):
			d = frappe.get_doc(DT, aid)
			out.append(_refund_answer(d))
			continue
		profile, currency = _currency(o)
		conn = connector_for_profile(profile)
		d = frappe.new_doc(DT)
		now = now_datetime()
		d.update({
			"attempt_id": aid, "request_id": hashlib.sha256(aid.encode()).hexdigest()[:32], "opening_entry": opening_entry, "mode_of_payment": o.mode_of_payment,
			"amount": common.to_money(amount), "state": "sent_to_device", "terminal_ref": txn_ref_for(aid),
			"evidence": json.dumps({"provider": conn.name, "kind": "refund", "original": original, "for_invoice": ret_name, "events": []}),
			"history": json.dumps([{"state": "sent_to_device", "at": now.isoformat(), "by": frappe.session.user}]),
		})
		d.insert(ignore_permissions=True)
		identity.audit("payment.card_refund_start", opening_entry=opening_entry, amount_minor=amount,
			details={"attempt": aid, "original": original, "invoice": ret_name, "connector": conn.name})
		frappe.db.commit()
		try:
			result = conn.refund(_charge(d, currency), oev.get("vendor_ref"), _vendor_evidence(o))
		except ConnectorError as e:
			_save(d, state="declined", ev={**_ev(d), "events": [{"status": "failed", "source": "start", "message": str(e)}]}, by="card:refund")
			frappe.db.commit()
			d.reload()
			out.append(_refund_answer(d, str(e)))
			continue
		except Exception as e:  # noqa: BLE001
			from daybox_adapter.terminals.base import Result

			result = Result(UNKNOWN, message=f"connector error: {type(e).__name__}")
		record(d, result, "start")
		frappe.db.commit()
		d.reload()
		out.append(_refund_answer(d, result.message))
	return out


def _refund_answer(d, message=None):
	ev = _ev(d)
	return {"attempt_id": d.name, "amount_minor": common.to_minor(d.amount), "state": d.state, "message": message or ev.get("last_message"),
		"display_text": (ev.get("display") or {}).get("text")}


def poll_open_refunds():
	"""Scheduler (every minute): ask the provider about refunds still at the terminal (Pine Labs completes them there)."""
	for name in frappe.get_all(DT, filters={"state": "sent_to_device", "attempt_id": ["like", PREFIX + "%"],
		"evidence": ["like", '%"kind": "refund"%']}, pluck="name", limit=50):
		try:
			refresh(frappe.get_doc(DT, name))
		except Exception:  # noqa: BLE001
			frappe.db.rollback()
			frappe.log_error(title=f"DayBox card refund poll {name}")
