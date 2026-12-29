# SPDX-License-Identifier: GPL-3.0-only
"""Dynamic UPI intent, provider webhook and status poll (parity 04-crosscutting, UPI dynamic QR).

``upi_intent_create`` records a payment attempt (``DayBox Payment Attempt``, state ``sent_to_device``) for an amount and returns a
``upi://pay`` intent the till shows as a QR. The provider confirms by calling ``payment_webhook`` (signed) or the till polls
``payment_attempt_status``; both end in the same idempotent state change (``sent_to_device`` to ``approved``, ``declined`` or
``cancelled``), after which the cashier names the attempt as a tender exactly as for a card (``payment.claim_for_tender``).

Tenant config (site config, no schema change):
    daybox_upi_vpa                  payee VPA, e.g. ``shop@okbank`` (required)
    daybox_upi_payee                payee name shown in the UPI app (default: the company)
    daybox_upi_mode_of_payment      Mode of Payment for the attempt (default: the profile's single UPI/Bank mode, else the one named)
    daybox_upi_webhook_secret       shared secret of the HMAC-SHA256 signature over ``<timestamp>.<raw body>`` (required for the webhook)
    daybox_upi_webhook_tolerance_s  how far the signed ``X-DayBox-Timestamp`` may be from now (default 300)
    daybox_upi_provider             dotted path ``fn(txn_ref, amount_minor) -> {"status", "event_id", "utr"}`` for the poll
    daybox_upi_expiry_minutes       how long an intent may be paid (default 10)
"""

import hashlib
import hmac
import json
import re
import time
from urllib.parse import quote

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from daybox_adapter.api import common, identity
from daybox_adapter.api.errors import fail
from daybox_adapter.api.payment import DT
from daybox_adapter.api.shift import _lock_opening

SIGNATURE_HEADER = "X-DayBox-Signature"
TIMESTAMP_HEADER = "X-DayBox-Timestamp"
EVENT_TTL_S = 7 * 24 * 3600  # how long a processed webhook event id is remembered across attempts
VPA = re.compile(r"^[A-Za-z0-9._\-]{2,256}@[A-Za-z][A-Za-z0-9]{1,63}$")
SUCCESS = {"succeeded", "success", "captured", "paid", "completed"}
FAILURE = {"failed", "failure", "declined", "rejected"}
EXPIRY = {"expired", "timeout"}
NEGATIVE = {"declined", "cancelled", "voided"}


# ---- config and helpers ------------------------------------------------------------------------


def _conf(key, default=None):
	v = frappe.conf.get(key)
	return default if v in (None, "") else v


def sign(secret: str, raw: bytes, timestamp=None) -> str:
	"""HMAC-SHA256 hex over ``<timestamp>.<raw>`` (the timestamp is signed so a captured body cannot be replayed later)."""
	msg = (f"{timestamp}.".encode() + raw) if timestamp is not None else raw
	return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def attempt_id_for(request_id: str) -> str:
	"""Attempt name for a request id: a hash, so two long request ids never collide on a truncated prefix."""
	return "upi-" + hashlib.sha256(str(request_id).encode()).hexdigest()[:48]


def txn_ref_for(attempt_id: str) -> str:
	"""UPI ``tr`` (transaction reference): alphanumeric, deterministic per attempt, at most 35 characters."""
	return "DBXU" + hashlib.sha1(attempt_id.encode()).hexdigest()[:20].upper()


def settings():
	"""``bootstrap.settings.upi``: whether a dynamic QR can be asked, and the payee name. The VPA itself stays here."""
	vpa = _conf("daybox_upi_vpa")
	return {"enabled": bool(vpa and VPA.match(str(vpa))), "payee": _conf("daybox_upi_payee") or None}


def build_intent(vpa, payee, amount, txn_ref, note=None, currency="INR") -> str:
	minor = common.to_minor(amount, 2)  # integer minor units, then formatted: no float formatting (L4)
	q = [("pa", vpa), ("pn", payee), ("am", f"{minor // 100}.{minor % 100:02d}"), ("cu", currency)]
	if note:
		q.append(("tn", note[:80]))
	q.append(("tr", txn_ref))
	return "upi://pay?" + "&".join(f"{k}={quote(str(v), safe='@.-_')}" for k, v in q)


def _mode(profile):
	named = _conf("daybox_upi_mode_of_payment")
	modes = [p.mode_of_payment for p in profile.get("payments")]
	if named:
		if named not in modes:
			fail("ModeNotMapped", f"Mode {named} is not on the POS Profile", mode=named)
		return named
	hits = [m for m in modes if "upi" in m.lower()]
	if len(hits) != 1:
		fail("ChannelNotConfigured", "Set daybox_upi_mode_of_payment (no single UPI mode on the POS Profile)", reason="upi_mode")
	return hits[0]


def _events(doc):
	try:
		ev = json.loads(doc.evidence or "{}")
	except ValueError:
		ev = {}
	return ev if isinstance(ev, dict) else {}


def _save(doc, state=None, ev=None, by="upi", **fields):
	if ev is not None:
		doc.evidence = json.dumps(ev, default=str, sort_keys=True)
	if state and state != doc.state:
		doc.state = state
		h = json.loads(doc.history or "[]")
		h.append({"state": state, "at": now_datetime().isoformat(), "by": by})
		doc.history = json.dumps(h)
	doc.update(fields)
	doc.save(ignore_permissions=True)


# ---- create ------------------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def upi_intent_create(request_id: str, terminal_id: str, opening_entry: str, amount_minor: int, invoice: str | None = None,
	note: str | None = None):
	"""A dynamic UPI intent for ``amount_minor`` on the caller's open shift. Idempotent by ``request_id``: a replay returns the
	same attempt and intent. The attempt is then paid by the customer's UPI app and confirmed by webhook or poll."""
	common.require_cashier()
	request_id = common.check_request_id(request_id)
	amount = common.minor(amount_minor, "amount_minor", minimum=1)
	vpa = _conf("daybox_upi_vpa")
	if not vpa or not VPA.match(str(vpa)):
		fail("ChannelNotConfigured", "UPI is not configured for this tenant (daybox_upi_vpa)", reason="upi_vpa")
	aid = attempt_id_for(request_id)
	with common.request_lock(request_id):
		existing = frappe.db.get_value(DT, aid, "name")
		if existing:
			doc = frappe.get_doc(DT, existing)
			if doc.owner != frappe.session.user and not common.is_supervisor():
				fail("PermissionDenied", "The attempt belongs to another cashier")
			if common.to_minor(doc.amount) != amount:
				fail("IdempotencyKeyReused", "request_id was used for a different amount", request_id=request_id)
			return _created(doc, True)
		oe = common.open_shift_for_caller(opening_entry)
		fence = _lock_opening(oe, exclusive=False) if oe else None
		if not fence or fence.status != "Open" or fence.docstatus != 1:
			fail("ShiftNotOpen", "No open shift for this payment", opening_entry=oe)
		if fence.daybox_state == "Closing":
			fail("ShiftClosing", "The shift is being closed; no new payment attempt", opening_entry=oe)
		# OI-103: only the shift's own cashier starts a payment on it. A supervisor signed in on a till whose shift is another
		# person's (switched in from the lock screen) is refused like the sale it would be for; the role-approval compat
		# switch (never production) keeps its legacy second-person meaning, as in submit_sale.
		if fence.user != frappe.session.user and not common.approval(fence.user, common.is_supervisor()):
			fail("PermissionDenied", "The shift belongs to another cashier")
		profile = common.profile_for_user(fence.pos_profile)
		currency = frappe.get_cached_value("Company", profile.company, "default_currency")
		if currency != "INR":
			fail("ChannelNotConfigured", "UPI needs an INR company", reason="upi_currency", currency=currency)
		if invoice and not frappe.db.exists("Sales Invoice", invoice):
			fail("ValidationFailed", "Invoice not found", reason="invoice", invoice=invoice)
		doc = frappe.new_doc(DT)
		now = now_datetime()
		doc.update({
			"attempt_id": aid, "request_id": request_id, "opening_entry": oe, "mode_of_payment": _mode(profile),
			"amount": common.to_money(amount), "state": "sent_to_device", "terminal_ref": txn_ref_for(aid),
			"note": (note or "")[:140] or None,
			"evidence": json.dumps({"provider": "upi", "events": [], "for_invoice": invoice, "terminal_id": terminal_id,
				"expires_at": add_to_date(now, minutes=cint(_conf("daybox_upi_expiry_minutes", 10))).isoformat()}),
			"history": json.dumps([{"state": "sent_to_device", "at": now.isoformat(), "by": frappe.session.user}]),
		})
		doc.insert(ignore_permissions=True)
		identity.audit("payment.upi_intent", opening_entry=oe, request_id=request_id, amount_minor=amount,
			details={"attempt": aid, "txn_ref": doc.terminal_ref, "invoice": invoice})
		frappe.db.commit()
		return _created(doc, False)


def _created(doc, replayed):
	from daybox_adapter.api.payment import attempt_dict

	profile = common.profile_for_user(frappe.db.get_value("POS Opening Entry", doc.opening_entry, "pos_profile"))
	payee = _conf("daybox_upi_payee") or frappe.db.get_value("Company", profile.company, "company_name") or profile.company
	return {"meta": common.meta(), "replayed": replayed, "attempt": attempt_dict(doc), "txn_ref": doc.terminal_ref,
		"intent": build_intent(_conf("daybox_upi_vpa"), payee, doc.amount, doc.terminal_ref, doc.note or f"Bill {doc.attempt_id[-8:]}"),
		"expires_at": _events(doc).get("expires_at")}


# ---- confirmation (webhook and poll share one path) -------------------------------------------


def _norm(status):
	s = str(status or "").strip().lower()
	return "succeeded" if s in SUCCESS else "failed" if s in FAILURE else "expired" if s in EXPIRY else "pending"


def apply_event(attempt_id, status, event_id=None, utr=None, amount_minor=None, source="webhook"):
	"""Record a provider outcome on the attempt, idempotently. Returns ``{"duplicate": bool, "state": str}``. The caller commits."""
	status = _norm(status)
	frappe.db.sql(f"select name from `tab{DT}` where name=%s for update", (attempt_id,))
	doc = frappe.get_doc(DT, attempt_id)
	ev = _events(doc)
	events = ev.setdefault("events", [])
	if event_id and any(e.get("event_id") == event_id for e in events):
		return {"duplicate": True, "state": doc.state}
	if status == "pending":
		return {"duplicate": False, "state": doc.state}
	events.append({"event_id": event_id, "status": status, "utr": utr, "source": source, "at": now_datetime().isoformat()})
	by = f"upi:{source}"
	if doc.state in ("approved", "applied", "refunded"):
		_save(doc, ev=ev, by=by)  # money already counted: a repeat or a contradictory report is evidence only
		return {"duplicate": True, "state": doc.state}
	if status == "succeeded":
		missing = amount_minor in (None, "")
		mismatch = not missing and cint(amount_minor) != common.to_minor(doc.amount)
		if doc.state in NEGATIVE or missing or mismatch:
			# paid after a decline/expiry, for another amount, or with no amount to check: the money may have moved, so a
			# supervisor decides (never auto-approve)
			ev["review"] = "late_success" if doc.state in NEGATIVE else "amount_missing" if missing else "amount_mismatch"
			ev["needs_utr"] = not utr  # M5: the provider's event id is not a bank UTR; a supervisor adds it from the statement
			_save(doc, state="unknown", ev=ev, by=by, approval_code=utr or None)
			identity.audit("payment.upi_review", user=doc.owner, opening_entry=doc.opening_entry, amount_minor=common.to_minor(doc.amount),
				details={"attempt": doc.name, "reason": ev["review"], "reported_minor": amount_minor, "event": event_id})
		elif doc.state == "sent_to_device":
			ev["needs_utr"] = not utr  # M5: never the event id or our txn_ref as the reference; NULL until the UTR is added
			_save(doc, state="approved", ev=ev, by=by, approval_code=utr or None)
			identity.audit("payment.upi_confirmed", user=doc.owner, opening_entry=doc.opening_entry, amount_minor=common.to_minor(doc.amount),
				details={"attempt": doc.name, "event": event_id, "source": source})
		else:
			_save(doc, ev=ev, by=by)
	elif doc.state == "sent_to_device":
		_save(doc, state="declined" if status == "failed" else "cancelled", ev=ev, by=by)
	else:
		_save(doc, ev=ev, by=by)
	return {"duplicate": False, "state": doc.state}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def payment_webhook():
	"""Provider-facing. Headers: ``X-DayBox-Timestamp`` (unix seconds, within ``daybox_upi_webhook_tolerance_s`` of now) and
	``X-DayBox-Signature`` (HMAC-SHA256 hex of ``<timestamp>.<raw body>``, optional ``sha256=`` prefix); a bad or stale signature is
	a 401 AuthFailed. Body: ``{"txn_ref", "event_id", "status", "utr"?, "amount_minor"?}`` (``event_id`` required; a success
	without ``amount_minor`` goes to supervisor review). Acks ``{"ok", "duplicate"?, "orphan"?}``: an unknown ``txn_ref`` is acked
	as an orphan (200, so the provider stops retrying) and an already processed ``event_id`` as a duplicate."""
	raw = frappe.request.get_data() if getattr(frappe.local, "request", None) else b""
	return handle_webhook(raw, frappe.get_request_header(SIGNATURE_HEADER), frappe.get_request_header(TIMESTAMP_HEADER))


def _event_key(event_id):
	return "daybox_upi_event:" + hashlib.sha256(event_id.encode()).hexdigest()


def handle_webhook(raw: bytes, signature: str | None, timestamp: str | None = None) -> dict:
	secret = _conf("daybox_upi_webhook_secret")
	sig = (signature or "").strip().removeprefix("sha256=")
	ts = str(timestamp or "").strip()
	if not secret or not sig or not ts.isdigit():
		fail("AuthFailed", "Invalid webhook signature")
	if not hmac.compare_digest(sign(str(secret), raw, ts), sig.lower()):
		fail("AuthFailed", "Invalid webhook signature")
	if abs(time.time() - int(ts)) > cint(_conf("daybox_upi_webhook_tolerance_s", 300)):
		fail("AuthFailed", "Webhook timestamp outside the allowed window", reason="stale")
	try:
		body = json.loads(raw or b"{}")
	except ValueError:
		fail("ValidationFailed", "Malformed webhook body", reason="malformed")
	if not isinstance(body, dict) or not body.get("txn_ref") or not body.get("status") or not body.get("event_id"):
		fail("ValidationFailed", "txn_ref, event_id and status are required", reason="malformed")
	event_id = str(body["event_id"])[:140]
	# a processed event id is remembered (across attempts, beyond the timestamp window): a replay never re-opens anything
	if frappe.cache().get_value(_event_key(event_id)):
		return {"ok": True, "duplicate": True}
	name = frappe.db.get_value(DT, {"terminal_ref": str(body["txn_ref"])[:140], "attempt_id": ["like", "upi-%"]}, "name")
	if not name:
		# Acked (the provider would otherwise retry for ever), but kept: after a database restore the attempt this event
		# confirms may be newer than the backup, and the money has moved. The audit row is what reconciliation finds
		# (BACKUP_RESTORE.md section 6); a signed body only, so a stranger cannot fill the table.
		identity.audit("payment.upi_unmatched", user="Guest", amount_minor=cint(body.get("amount_minor")) or None,
			details={"txn_ref": str(body["txn_ref"])[:140], "event_id": event_id, "status": str(body["status"])[:40],
				"utr": str(body.get("utr") or "")[:64] or None}, commit=True)
		return {"ok": True, "orphan": True}
	res = apply_event(name, body["status"], event_id=event_id, utr=body.get("utr"), amount_minor=body.get("amount_minor"), source="webhook")
	frappe.db.commit()
	frappe.cache().set_value(_event_key(event_id), name, expires_in_sec=EVENT_TTL_S)
	return {"ok": True, "duplicate": res["duplicate"]}


# ---- poll --------------------------------------------------------------------------------------


def fake_provider(txn_ref, amount_minor=None):
	"""Test provider (``daybox_upi_provider = "daybox_adapter.api.upi.fake_provider"``): reports what ``fake_set`` stored."""
	v = frappe.cache().hget("daybox_upi_fake", txn_ref)
	return json.loads(v) if v else {"status": "pending"}


def fake_set(txn_ref, status, event_id=None, utr=None, amount_minor=None):
	frappe.cache().hset("daybox_upi_fake", txn_ref, json.dumps({"status": status, "event_id": event_id or f"fake-{txn_ref}-{status}", "utr": utr,
		"amount_minor": amount_minor}))


def fake_clear(txn_ref):
	frappe.cache().hdel("daybox_upi_fake", txn_ref)


def _poll_provider(doc):
	"""``(provider_status, result)`` from the configured provider; ``unreachable`` when it is configured and failing, ``none`` when unset.
	A ``succeeded`` result must carry ``amount_minor``; without it the attempt goes to supervisor review (``apply_event``)."""
	fn = _conf("daybox_upi_provider")
	if not fn:
		return "none", {}
	try:
		res = frappe.get_attr(fn)(txn_ref=doc.terminal_ref, amount_minor=common.to_minor(doc.amount)) or {}
	except Exception:  # noqa: BLE001
		return "unreachable", {}
	return _norm(res.get("status")), res


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def payment_attempt_status(attempt_id: str, refresh: bool = False):
	"""``PaymentAttemptStatus`` of an attempt (wire.rs). With ``refresh`` and a configured provider, a still-pending UPI attempt is
	polled and a confirmation recorded exactly as the webhook would; a pending attempt past its expiry becomes ``cancelled``."""
	from daybox_adapter.api.payment import attempt_dict

	common.require_cashier()
	if not isinstance(attempt_id, str) or not frappe.db.exists(DT, attempt_id):
		fail("ValidationFailed", "attempt not found", reason="attempt", attempt_id=attempt_id)
	doc = frappe.get_doc(DT, attempt_id)
	if doc.owner != frappe.session.user and not common.is_supervisor():
		fail("PermissionDenied", "The attempt belongs to another cashier")
	is_upi = attempt_id.startswith("upi-")
	is_card = attempt_id.startswith("crd-")
	pstatus, source = "none", "none"
	if is_card and doc.state == "sent_to_device":
		from daybox_adapter.api import cardterm

		pstatus = cardterm.refresh(doc) if refresh in (True, 1, "1", "true", "True") else "pending"
		doc.reload()
	if is_upi and doc.state == "sent_to_device":
		pstatus = "pending"
		if refresh in (True, 1, "1", "true", "True"):
			pstatus, res = _poll_provider(doc)
			if pstatus in ("succeeded", "failed", "expired"):
				apply_event(attempt_id, pstatus, event_id=res.get("event_id"), utr=res.get("utr"), amount_minor=res.get("amount_minor"), source="poll")
				frappe.db.commit()
				doc.reload()
			elif pstatus != "unreachable":
				exp = _events(doc).get("expires_at")
				if exp and now_datetime() > get_datetime(exp):
					apply_event(attempt_id, "expired", event_id=f"expiry-{attempt_id}", source="poll")
					frappe.db.commit()
					doc.reload()
					pstatus = "expired"
				else:
					pstatus = "pending"
	ev = _events(doc)
	last = (ev.get("events") or [None])[-1]
	if last:
		pstatus = last["status"] if doc.state != "sent_to_device" or pstatus == "none" else pstatus
		source = last["source"]
	allowed = ["wait", "report_approved", "report_declined"] if doc.state == "sent_to_device" else ["resolve_supervisor"] if doc.state == "unknown" \
		else ["resolve_orphan"] if doc.state == "approved" and not doc.invoice else []
	return {"meta": common.meta(), "attempt": attempt_dict(doc), "provider": "upi" if is_upi else _events(doc).get("provider") if is_card else None, "provider_status": pstatus,
		"provider_event_id": last.get("event_id") if last else None, "source": source, "observed_at": last.get("at") if last else None,
		"evidence": {k: v for k, v in ev.items() if k in ("events", "review", "expires_at", "for_invoice")} or None, "allowed_actions": allowed}
