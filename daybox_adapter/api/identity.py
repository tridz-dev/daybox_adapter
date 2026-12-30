# SPDX-License-Identifier: GPL-3.0-only
"""Identity layer (docs/research/ui-framework/SESSION_CONTRACT.md): cashier PINs, session tokens, supervisor approval
tokens, the append-only audit trail. THREAT_MODEL P0-1 to P0-3, P0-6.

Nothing here stores a PIN or a token: PINs are PBKDF2 hashes, tokens are kept as SHA-256 digests.
"""

import hashlib
import hmac
import json
import secrets
from datetime import timedelta

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from daybox_adapter.api.errors import fail

PIN_DT = "DayBox Cashier PIN"
SESSION_DT = "DayBox Session"
APPROVAL_DT = "DayBox Approval Token"
AUDIT_DT = "DayBox Audit Event"
SESSION_HEADER = "X-DayBox-Session"
TOKEN_PREFIX = "dbxs_"
APPROVAL_PREFIX = "dbxa_"
WILDCARD = "*"  # terminal of a test session (see ``test_token``)

# Test hooks. ``TEST_SESSIONS`` lets ``test_token`` hand out deterministic tokens for a terminal-agnostic session row;
# ``COMPAT_OVERRIDE`` forces a compatibility switch in-process. Only the suites set them; a gunicorn worker never imports them.
TEST_SESSIONS = False
COMPAT_OVERRIDE: dict = {}

ACTIONS = {
	# action -> scope fields that must be present when the approval is requested
	"sale_override": ("payload_hash", "opening_entry"),
	"return_approval": ("amount_minor", "opening_entry"),
	"write_off": ("amount_minor", "opening_entry"),  # a write-off above the tenant limit (sale or later payment)
	"invoice_cancel": ("amount_minor", "opening_entry"),  # cancelling a submitted POS invoice
	"cash_movement": ("amount_minor", "opening_entry"),
	"variance_approval": ("amount_minor", "opening_entry"),
	"shift_cancel": ("opening_entry",),  # ERPNext native cancel of a POS Opening Entry
	"closing_cancel": ("opening_entry",),  # ERPNext native cancel of a POS Closing Entry
	"bill_void": ("amount_minor", "lines_hash", "opening_entry"),  # a whole-bill void: the bill's payable and the hash of its lines
	"payment_resolve": ("amount_minor", "opening_entry"),  # resolving an unknown or unclaimed payment attempt: its amount
	"duplicate_reference": ("amount_minor", "opening_entry"),  # a later payment with a reused approval code or UTR (R4-06)
	"desk_handoff": (),  # a cashier session opens the ERPNext desk links sheet (api/desk.py); never consumed, the audit row is the record
}
PREVIEW_ACTION_NEEDS = ("opening_entry",)  # a sale_override used by price_preview needs no hash (never consumed there)


# ---- switches and knobs ------------------------------------------------------------------------


def _conf(key, default):
	v = frappe.conf.get(key)
	return default if v in (None, "") else v


def session_compat() -> bool:
	"""COMPATIBILITY ONLY, never production: no session token is required (static Frappe tokens, pre-phase-6)."""
	if "session" in COMPAT_OVERRIDE:
		return bool(COMPAT_OVERRIDE["session"])
	return bool(cint(frappe.conf.get("daybox_session_compat")))


def role_approval_compat() -> bool:
	"""COMPATIBILITY ONLY, never production: a supervisor logged in on another cashier's shift approves by role."""
	if "role_approval" in COMPAT_OVERRIDE:
		return bool(COMPAT_OVERRIDE["role_approval"])
	return bool(cint(frappe.conf.get("daybox_role_approval_compat")))


def status() -> dict:
	return {"session_required": not session_compat(), "session_compat": session_compat(), "role_approval_compat": role_approval_compat()}


def _hash_token(token: str) -> str:
	return hashlib.sha256(token.encode()).hexdigest()


def _iso(v):
	return get_datetime(v).isoformat() if v else None


# ---- audit -------------------------------------------------------------------------------------


def _scrub(details):
	from daybox_adapter.api import security

	return security.scrub(details)


def audit(event, user=None, terminal_id=None, pos_profile=None, opening_entry=None, request_id=None, approver=None,
	amount_minor=None, details=None, commit=False):
	"""Append one audit event in the caller's transaction (``commit=True`` for a refusal that is about to roll the
	transaction back: failed PINs and lockouts must survive it). Never raises into the caller's flow for a missing
	table (a site that has not created it yet): ``deploy_gate`` reports that."""
	try:
		doc = frappe.get_doc({
			"doctype": AUDIT_DT, "event": event, "occurred_at": now_datetime(), "user": user or frappe.session.user,
			"terminal_id": terminal_id, "pos_profile": pos_profile, "opening_entry": opening_entry, "request_id": request_id,
			"approver": approver, "amount_minor": amount_minor,
			"details": json.dumps(_scrub(details), default=str, sort_keys=True) if details else None,
		})
		doc.flags.ignore_permissions = True
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
	except Exception:  # noqa: BLE001
		if not frappe.db.table_exists(AUDIT_DT):
			return
		raise
	if commit:
		frappe.db.commit()


# ---- PINs --------------------------------------------------------------------------------------

_DENY = {"000000", "111111", "222222", "333333", "444444", "555555", "666666", "777777", "888888", "999999", "123456",
	"654321", "123123", "112233", "121212", "696969", "000001", "999000"}


def _iterations() -> int:
	return max(1000, cint(_conf("daybox_pin_iterations", 600000)))


def _digest(pin: str, salt_hex: str, iterations: int) -> str:
	return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt_hex), iterations).hex()


PIN_MAX = 8
PIN_FLOOR = 4  # the lowest minimum a tenant may configure (documented as weaker)


def pin_min() -> int:
	"""Shortest accepted PIN: site config ``daybox_pin_min_length``, default 6, never below 4 or above 8."""
	return min(PIN_MAX, max(PIN_FLOOR, cint(_conf("daybox_pin_min_length", 6))))


def _trivial(pin: str) -> bool:
	"""All one digit, an ascending or descending run (123456, 654321, 7890 ...), one block repeated (121212, 123123) or a listed
	common PIN."""
	if pin in _DENY or len(set(pin)) == 1:
		return True
	d = [int(c) for c in pin]
	steps = {(b - a) % 10 for a, b in zip(d, d[1:])}
	if steps in ({1}, {9}):  # +1 or -1 at every step, 9 wraps to 0
		return True
	n = len(pin)
	return any(n % k == 0 and pin == pin[:k] * (n // k) for k in range(1, n // 2 + 1))


def pin_problem(pin, user=None):
	"""Why ``pin`` is not acceptable as a new PIN (None when it is)."""
	if not isinstance(pin, str) or not pin.isascii() or not pin.isdigit():
		return "digits"
	if not (pin_min() <= len(pin) <= PIN_MAX):
		return "length"
	if _trivial(pin):
		return "weak"
	if user:
		mobile = "".join(ch for ch in str(frappe.db.get_value("User", user, "mobile_no") or "") if ch.isdigit())
		if mobile and len(mobile) >= len(pin) and mobile.endswith(pin):
			return "weak"
	return None


RESET_MARK = "reset:"  # DayBox Cashier PIN.set_by of a PIN somebody else set: the person must choose their own at the next sign-in


def must_change(user) -> bool:
	"""True when ``user``'s PIN was set by another person (R2-06): it is known to the setter, so it works once, to choose a new one."""
	return str(frappe.db.get_value(PIN_DT, user, "set_by") or "").startswith(RESET_MARK)


def set_pin(user: str, pin: str, by: str | None = None, forced: bool = False, via: str | None = None):
	"""Store the PBKDF2 hash of ``pin`` for ``user`` (replaces any earlier one) and clear the failure tally. ``forced`` (a reset by
	another person) marks the PIN as one the owner must replace at the next sign-in. Every live session of ``user`` ends
	(``pin_changed``) and the in-flight attempt tally restarts (R2-04, R2-06). ``via`` names the path in the audit event."""
	problem = pin_problem(pin, user)
	if problem:
		fail("ValidationFailed", f"The PIN is not acceptable ({pin_min()} to {PIN_MAX} digits, not a repeated, counting or common pattern)",
			reason="pin_policy", problem=problem, min_length=pin_min(), max_length=PIN_MAX)
	salt = secrets.token_hex(16)
	iters = _iterations()
	values = {"pin_hash": _digest(pin, salt, iters), "pin_salt": salt, "iterations": iters, "set_on": now_datetime(),
		"set_by": (RESET_MARK if forced else "") + (by or frappe.session.user)}
	if frappe.db.exists(PIN_DT, user):
		frappe.db.set_value(PIN_DT, user, values)
	else:
		d = frappe.get_doc({"doctype": PIN_DT, "user": user, **values})
		d.flags.ignore_permissions = True
		d.insert(ignore_permissions=True)
	details = {**({"forced_change": True} if forced else {}), **({"via": via} if via else {})}
	audit("pin.set", user=user, approver=by or frappe.session.user, details=details or None)
	revoke_person(user, "pin_changed")
	clear_attempts(user)


def _check_pin(user, pin) -> bool:
	"""Constant-time PIN comparison that always does the hashing work (a user without a PIN costs the same)."""
	row = frappe.db.get_value(PIN_DT, user, ["pin_hash", "pin_salt", "iterations"], as_dict=True) if isinstance(user, str) and user else None
	pin = pin if isinstance(pin, str) and pin.isascii() and pin.isdigit() and 0 < len(pin) <= 64 else ""
	if not row or not row.pin_hash:
		hmac.compare_digest(_digest(pin or "0", "00" * 16, _iterations()), "0" * 64)
		return False
	return hmac.compare_digest(_digest(pin, row.pin_salt, cint(row.iterations) or _iterations()), row.pin_hash)


def _failures(user=None, terminal_id=None, global_=False) -> int:
	"""Failed PINs counted for the lockout. ``user`` + ``terminal_id``: this person at this till (a lockout at one till cannot be
	caused from another, R2-04); ``user`` with ``global_``: the person across all tills, a much higher bar; ``terminal_id`` alone: the
	till, counted since its last successful sign-in or supervisor unlock."""
	if user is not None:
		from daybox_adapter.api import security

		window = cint(_conf("daybox_pin_window_s", 900)) * security.backoff_factor(user)  # lockout backoff (P0-10)
		since = now_datetime() - timedelta(seconds=window)
		where_t, args_t = ("", [])
		if not global_:
			where_t, args_t = (" and a.terminal_id=%s", [terminal_id])
		return cint(frappe.db.sql(
			f"select count(*) from `tab{AUDIT_DT}` a where a.event='auth.pin_failed' and a.user=%s and a.occurred_at > %s{where_t} "
			f"and a.occurred_at > coalesce((select max(r.occurred_at) from `tab{AUDIT_DT}` r where (r.event='auth.session_start' and r.user=%s) "
			f"or (r.event='supervisor.approve' and r.approver=%s) or (r.event='pin.set' and r.user=%s)), '1970-01-01')",
			(user, since, *args_t, user, user, user))[0][0])
	window = cint(_conf("daybox_terminal_window_s", 3600))
	since = now_datetime() - timedelta(seconds=window)
	return cint(frappe.db.sql(
		f"select count(*) from `tab{AUDIT_DT}` a where a.event='auth.pin_failed' and a.terminal_id=%s and a.occurred_at > %s "
		f"and a.occurred_at > coalesce((select max(r.occurred_at) from `tab{AUDIT_DT}` r where r.terminal_id=%s "
		f"and r.event in ('auth.session_start', 'admin.unlocked')), '1970-01-01')",
		(terminal_id, since, terminal_id))[0][0])


def _att_key(user, terminal_id):
	return f"dbx:pinatt:{user}:{terminal_id}"


def _reserve_attempt(user, terminal_id) -> int:
	"""R2-05: the attempt is counted in Redis (``INCR``, atomic) before the slow hash, so N parallel requests cannot all read the
	same tally and get N guesses; the audit row stays the durable record. 0 when Redis is unreachable (the audit tally still applies)."""
	from daybox_adapter.api import security

	try:
		return security._bump(_att_key(user, terminal_id), cint(_conf("daybox_pin_window_s", 900)))
	except Exception:  # noqa: BLE001
		return 0


def clear_attempts(user, terminal_id=None):
	"""Forget the in-flight tally after a success or a reset (one till, or every till the person typed at)."""
	from daybox_adapter.api import security

	try:
		if terminal_id:
			security.counter_delete(_att_key(user, terminal_id))
		else:
			security.counter_delete_matching(f"dbx:pinatt:{user}:*")
	except Exception:  # noqa: BLE001
		pass


def verify_pin(user: str, pin, terminal_id: str, pos_profile=None, purpose="session_start", force_fail=False, till_lock_exempt=False):
	"""Check ``pin`` for ``user`` from ``terminal_id`` under the lockout rules. Returns None, or raises ``AuthFailed`` (the
	same body and, as far as hashing goes, the same work for a wrong PIN, an unknown user and a locked user or terminal).
	Every failure and lock is an audit event, committed before the refusal.

	Policy (R2-04): a person locks at ``daybox_pin_max_failures`` (5) wrong PINs at one till; across all tills the bar is
	``daybox_pin_max_failures_global`` (default 4x), so one stolen till key cannot lock somebody out everywhere. A till locks at
	``daybox_terminal_max_failures`` (20) since its last good sign-in or supervisor unlock; ``till_lock_exempt`` lifts the till's
	own lock for one check: ``admin_unlock`` passes it only for a name that is a supervisor on the till's profile (R4-02), so a
	locked till can always be released and the lock still stops a spray of other names."""
	from daybox_adapter.api import security

	max_user = max(1, cint(_conf("daybox_pin_max_failures", 5)))
	max_global = max(max_user, cint(_conf("daybox_pin_max_failures_global", max_user * 4)))
	max_term = max(1, cint(_conf("daybox_terminal_max_failures", 20)))
	ip = security.client_ip()  # per-IP limit (P0-10): many users or terminals guessed from one address
	ip_locked = security.ip_locked(ip)
	attempts = _reserve_attempt(user, terminal_id) if isinstance(user, str) and user else 0
	term_locked = not till_lock_exempt and _failures(terminal_id=terminal_id) >= max_term
	locked = (ip_locked or term_locked or _failures(user=user, terminal_id=terminal_id) >= max_user
		or _failures(user=user, global_=True) >= max_global or attempts > max_user)
	ok = _check_pin(user, pin) and not force_fail  # always hashed, also when locked; force_fail: a name that may not sign in (counted like a wrong PIN)
	if locked:
		recent = frappe.db.sql(f"select 1 from `tab{AUDIT_DT}` where event='auth.locked' and terminal_id=%s "
			"and occurred_at > %s limit 1", (terminal_id, add_to_date(now_datetime(), seconds=-60)))  # site time, as occurred_at
		if not recent:  # one row a minute per till: a burst of typed names cannot grow the audit trail without bound
			audit("auth.locked", user=user, terminal_id=terminal_id, pos_profile=pos_profile,
				details={"purpose": purpose, **({"ip": ip, "by": "ip"} if ip_locked else {})}, commit=True)
		fail("AuthFailed", "PIN check failed", attempts_remaining=0)
	if not ok:
		security.ip_failed(ip)
		audit("auth.pin_failed", user=user, terminal_id=terminal_id, pos_profile=pos_profile,
			details={"purpose": purpose, **({"ip": ip} if ip else {})}, commit=True)
		left = min(max_user - _failures(user=user, terminal_id=terminal_id), max_term - _failures(terminal_id=terminal_id))  # the same sum for any name typed
		if left <= 0:
			audit("auth.locked", user=user, terminal_id=terminal_id, pos_profile=pos_profile,
				details={"purpose": purpose, "crossed": True}, commit=True)
		fail("AuthFailed", "PIN check failed", attempts_remaining=max(0, left))
	clear_attempts(user, terminal_id)


# ---- sessions ----------------------------------------------------------------------------------


def request_token():
	"""The session token of this request: the ``X-DayBox-Session`` header, else (in-process callers) the context value."""
	req = getattr(frappe.local, "request", None)
	if req is not None:
		tok = (req.headers.get(SESSION_HEADER) or "").strip()
		if tok:
			return tok
	tok = getattr(frappe.local, "daybox_session_token", None)
	if tok is not None:
		return tok  # an explicit token (``""`` is "none": the suites use it to test a missing one)
	if TEST_SESSIONS and req is None and frappe.session.user not in (None, "Guest", "Administrator"):
		return _test_token_value(frappe.session.user)
	return None


def issue_session(user, terminal_id, pos_profile, device_info=None, supersede=True, cashier=None) -> dict:
	"""A new opaque session for ``user`` bound to the terminal and POS Profile. Older live sessions of the user are
	revoked (``superseded``). Returns the token (once) and the lifetimes."""
	now = now_datetime()
	absolute = cint(_conf("daybox_session_absolute_s", 50400))
	lock = f"dbx:{frappe.local.site}:till:{user}"  # R2-08: two sign-ins on one till cannot both read the old set and leave two live sessions
	got = cint(frappe.db.sql("select get_lock(%s, %s)", (lock, max(1, cint(_conf("daybox_session_lock_wait_s", 5)))))[0][0]) == 1
	if not got:  # R4-10: without the lock two sign-ins could both leave a live session; the till retries the same sign-in
		fail("Unavailable", "Another sign-in on this till is still running; try again", reason="busy")
	try:
		if supersede:
			old = frappe.get_all(SESSION_DT, filters={"user": user, "revoked_at": ["is", "not set"], "terminal_id": ["!=", WILDCARD]}, pluck="name")
			for name in old:
				revoke(name, "superseded", audit_event="auth.superseded")
			if cashier and cashier != user:  # R2-03: one person, one live session: signing in here ends their session on another till
				revoke_user(cashier, "signed_in_elsewhere")
		out = _insert_session(user, terminal_id, pos_profile, device_info, cashier, now, absolute)
		frappe.db.commit()  # the new row is visible before the lock goes, so the next sign-in supersedes it
		return out
	finally:
		frappe.db.sql("select release_lock(%s)", (lock,))


def _insert_session(user, terminal_id, pos_profile, device_info, cashier, now, absolute) -> dict:
	token = TOKEN_PREFIX + secrets.token_urlsafe(32)
	sid = "SES-" + secrets.token_hex(8)
	d = frappe.get_doc({"doctype": SESSION_DT, "session_id": sid, "token_hash": _hash_token(token), "user": user,
		"cashier": cashier if cashier and cashier != user else None, "terminal_id": terminal_id, "pos_profile": pos_profile, "issued_at": now, "last_seen": now,
		"expires_at": now + timedelta(seconds=absolute), "device_info": json.dumps(device_info, default=str)[:900] if device_info else None})
	d.flags.ignore_permissions = True
	d.insert(ignore_permissions=True)
	return {"token": token, "session_id": sid, "issued_at": _iso(now), "expires_at": _iso(d.expires_at),
		"absolute_timeout_s": absolute, "idle_timeout_s": cint(_conf("daybox_session_idle_s", 3600))}


def revoke(name, reason, audit_event="auth.token_revoked"):
	row = frappe.db.get_value(SESSION_DT, name, ["user", "terminal_id", "pos_profile", "revoked_at"], as_dict=True)
	if not row or row.revoked_at or row.terminal_id == WILDCARD:
		return False
	frappe.db.set_value(SESSION_DT, name, {"revoked_at": now_datetime(), "revoked_reason": reason}, update_modified=False)
	if audit_event:
		audit(audit_event, user=row.user, terminal_id=row.terminal_id, pos_profile=row.pos_profile, details={"session": name, "reason": reason})
	return True


def revoke_user(user, reason, terminal_id=None):
	"""Live sessions of ``user``: their own and the ones a till holds for them (``cashier``)."""
	names = []
	for key in ("user", "cashier"):
		filters = {key: user, "revoked_at": ["is", "not set"], "terminal_id": ["!=", WILDCARD]}
		if terminal_id:
			filters["terminal_id"] = terminal_id
		names += [n for n in frappe.get_all(SESSION_DT, filters=filters, pluck="name") if n not in names]
	return [n for n in names if revoke(n, reason)]


def revoke_person(user, reason):
	"""Live sessions in which ``user`` is the person (R4-08): those a till holds for them (``cashier``) and their own sign-ins
	with nobody named. Unlike ``revoke_user`` it never reaches the named cashiers of a till whose key ``user`` is, so a PIN
	change of a till user cannot sign out every person at that till."""
	names = frappe.get_all(SESSION_DT, filters={"cashier": user, "revoked_at": ["is", "not set"], "terminal_id": ["!=", WILDCARD]}, pluck="name")
	names += [n for n in frappe.get_all(SESSION_DT, filters={"user": user, "cashier": ["is", "not set"], "revoked_at": ["is", "not set"],
		"terminal_id": ["!=", WILDCARD]}, pluck="name") if n not in names]
	return [n for n in names if revoke(n, reason)]


def _invalid(reason, **d):
	fail("SessionInvalid", f"The session is not valid ({reason})", reason=reason, **d)


def _bound_args() -> list:
	"""Every place a till can name its terminal or profile in this request (R2-02): the JSON document, and Frappe's bound arguments
	(form-encoded body or query string, ``form_dict``) that the method itself reads. A non-JSON request is no longer read as empty:
	its form fields are checked against the session like the JSON ones, so the binding check always runs."""
	from daybox_adapter.api import common

	out = []
	try:
		b = common.received_body()
		if isinstance(b, dict):
			out.append(b)
	except Exception:  # noqa: BLE001  not a JSON object: the form fields below still carry the arguments
		pass
	fd = getattr(frappe.local, "form_dict", None)
	if fd:
		out.append({k: fd.get(k) for k in ("terminal_id", "pos_profile")})
	return out


def _body() -> dict:
	"""First value found per key (kept for callers that want one dict); the binding check uses ``_bound_args``."""
	merged = {}
	for b in _bound_args():
		for k, v in b.items():
			merged.setdefault(k, v)
	return merged


def check_bound(row, terminal_id=None, pos_profile=None):
	"""``terminal_id`` / ``pos_profile`` named by an endpoint must be the session's own (a keyed call that carries them)."""
	if row is None or row.get("terminal_id") == WILDCARD:
		return
	if isinstance(terminal_id, str) and terminal_id and terminal_id != row.terminal_id:
		_invalid("terminal_mismatch")
	if isinstance(pos_profile, str) and pos_profile and pos_profile != row.pos_profile:
		_invalid("profile_mismatch")


def check_person(row, person):
	"""R2-01: the person behind a session must still be an enabled user holding a DayBox role and still be on the till profile's
	roster; otherwise the session is revoked (committed) and refused. Run on every call, not only at sign-in."""
	if row is None or not person or row.get("terminal_id") == WILDCARD:
		return
	why = None
	u = frappe.db.get_value("User", person, "enabled")
	if not u:
		why = "user_disabled"
	elif not ({"DayBox Cashier", "DayBox Supervisor"} & set(frappe.get_roles(person))):
		why = "role_removed"
	elif row.get("cashier") and row.get("pos_profile") and not frappe.db.exists(
		"POS Profile User", {"parent": row.pos_profile, "parenttype": "POS Profile", "user": person}):
		why = "roster_removed"
	if why:
		frappe.db.rollback()
		revoke_user(person, why)
		frappe.db.commit()
		_invalid(why)


def lookup_session(token, touch=True):
	"""(row, None) for a live session, or (None, reason). Does not check the user or the bindings."""
	if not token or not isinstance(token, str):
		return None, "missing"
	row = frappe.db.get_value(SESSION_DT, {"token_hash": _hash_token(token)},
		["name", "user", "cashier", "terminal_id", "pos_profile", "issued_at", "last_seen", "expires_at", "revoked_at", "revoked_reason"], as_dict=True)
	if not row:
		return None, "unknown"
	if row.revoked_at:
		return None, {"superseded": "superseded", "locked": "locked", "logout": "logout", "shift_closed": "shift_closed",
			"user_disabled": "user_disabled", "role_removed": "role_removed", "roster_removed": "roster_removed", "pin_changed": "pin_changed",
			"signed_in_elsewhere": "signed_in_elsewhere"}.get(row.revoked_reason, "revoked")
	now = now_datetime()
	if get_datetime(row.expires_at) <= now:
		return None, "expired_absolute"
	if row.terminal_id != WILDCARD:
		idle = cint(_conf("daybox_session_idle_s", 3600))
		if (now - get_datetime(row.last_seen)).total_seconds() > idle:
			return None, "expired_idle"
		if touch and (now - get_datetime(row.last_seen)).total_seconds() > 30:
			frappe.db.set_value(SESSION_DT, row.name, "last_seen", now, update_modified=False)
	return row, None


def _terminal_gate(row):
	"""OI-01: the session's terminal must still be valid for its user (revoked -> the session dies with it)."""
	from daybox_adapter.api import security
	from daybox_adapter.api.errors import DayBoxError

	try:
		security.check_terminal(row.user, row.terminal_id, row.pos_profile)
	except DayBoxError as e:
		if e.code == "TerminalDisabled":
			frappe.db.rollback()
			revoke(row.name, "terminal_revoked")
			frappe.db.commit()
		raise


def require_session() -> dict:
	"""The live session of this request, bound to the caller's Frappe user, terminal and profile (``SessionInvalid``
	otherwise). A site in ``daybox_session_compat`` returns None and checks nothing."""
	if session_compat():
		return None
	cached = getattr(frappe.local, "daybox_session_row", None)
	token = request_token()
	if cached is not None and cached.get("_token") == token:
		return cached
	row, why = lookup_session(token)
	if not row:
		_invalid(why)
	if row.user != frappe.session.user:
		_invalid("user_mismatch")
	if row.terminal_id != WILDCARD:
		_terminal_gate(row)
		for body in _bound_args():
			check_bound(row, body.get("terminal_id"), body.get("pos_profile"))
	row = frappe._dict(row)
	row["_token"] = token
	frappe.local.daybox_session_row = row
	return row


def session_info(token) -> dict:
	"""The ``health`` view of a token: never raises."""
	row, why = lookup_session(token)
	if not row or row.user != frappe.session.user:
		return {"valid": False, "reason": why or "user_mismatch", "expires_at": None, "idle_expires_at": None}
	idle = cint(_conf("daybox_session_idle_s", 3600))
	return {"valid": True, "reason": None, "expires_at": _iso(row.expires_at),
		"idle_expires_at": _iso(get_datetime(row.last_seen) + timedelta(seconds=idle))}


def _test_token_value(user) -> str:
	return f"{TOKEN_PREFIX}test_{hashlib.sha256(('daybox-test|' + user).encode()).hexdigest()[:32]}"


def test_token(user) -> str:
	"""A deterministic, terminal-agnostic session token for ``user`` (suites only; ``TEST_SESSIONS`` must be set).
	The row is created once and committed on first use only when missing."""
	if not TEST_SESSIONS:
		raise RuntimeError("test sessions are disabled")
	token = _test_token_value(user)
	th = _hash_token(token)
	now = now_datetime()
	name = frappe.db.get_value(SESSION_DT, {"token_hash": th}, "name")
	if name:
		if get_datetime(frappe.db.get_value(SESSION_DT, name, "expires_at")) < now + timedelta(hours=2):
			frappe.db.set_value(SESSION_DT, name, "expires_at", now + timedelta(days=2), update_modified=False)
		return token
	d = frappe.get_doc({"doctype": SESSION_DT, "session_id": "SES-TEST-" + th[:8], "token_hash": th, "user": user, "terminal_id": WILDCARD,
		"pos_profile": WILDCARD, "issued_at": now, "last_seen": now, "expires_at": now + timedelta(days=2)})
	d.flags.ignore_permissions = True
	d.insert(ignore_permissions=True)
	return token


# ---- supervisor approvals ----------------------------------------------------------------------


def _supervisor_ok(user, pos_profile=None) -> bool:
	if not user or not frappe.db.get_value("User", user, "enabled"):
		return False
	if "DayBox Supervisor" not in frappe.get_roles(user):
		return False
	if pos_profile:
		assigned = frappe.get_all("POS Profile User", filters={"parent": pos_profile}, pluck="user")
		if assigned and user not in assigned:
			return False
	return True


APPROVERS_MAX = 12  # the pick list on the till (U14): a handful of names, never the whole site


def approvers(session, terminal_id, opening_entry=None) -> list:
	"""U14: who may approve on this till now, for the approval's pick list. Names only (``user``, ``full_name``), never a
	PIN, a hash or a lock state. The same rule ``issue_approval`` applies before it hashes a PIN: an enabled user with the
	DayBox Supervisor role on this till's POS Profile roster (when the profile has one), who has a PIN, is not a till's own
	user, and is neither the person at the till nor the owner of ``opening_entry`` (no self-approval). For a shift of another
	profile (a cross-till close) the approver must be on that profile's roster too (``use_approval``'s ``profile_scope``).
	Order: the people who last approved on this till first (most recent first), then by name; at most ``APPROVERS_MAX``."""
	from daybox_adapter.api import common

	if not isinstance(terminal_id, str) or not terminal_id or len(terminal_id) > 140:
		fail("ValidationFailed", "terminal_id is required", reason="terminal_id")
	if opening_entry is not None and (not isinstance(opening_entry, str) or len(opening_entry) > 140):
		fail("ValidationFailed", "opening_entry must be a POS Opening Entry name", reason="opening_entry")
	if session.terminal_id != WILDCARD and session.terminal_id != terminal_id:
		_invalid("terminal_mismatch")
	who = session.get("cashier") or session.user
	profile = None if session.pos_profile == WILDCARD else session.pos_profile
	shift_user, shift_profile = None, None
	if opening_entry:
		oe = frappe.db.get_value("POS Opening Entry", opening_entry, ["user", "pos_profile"], as_dict=True)
		if not oe:
			fail("ShiftNotOpen", f"POS Opening Entry {opening_entry} not found", opening_entry=opening_entry)
		shift_user, shift_profile = oe.user, oe.pos_profile
	tills = set(frappe.get_all("DayBox Terminal", pluck="till_user")) if frappe.db.table_exists("DayBox Terminal") else set()
	cands = set(frappe.get_all("Has Role", filters={"role": common.SUPERVISOR, "parenttype": "User"}, pluck="parent"))
	cands -= {who, shift_user, "Administrator", "Guest", None, *tills}
	if cands:
		cands &= set(frappe.get_all(PIN_DT, filters={"user": ["in", sorted(cands)]}, pluck="user"))
	ok = [u for u in cands if _supervisor_ok(u, profile) and (not shift_profile or shift_profile == profile or _supervisor_ok(u, shift_profile))]
	if not ok:
		return []
	names = dict(frappe.get_all("User", filters={"name": ["in", ok]}, fields=["name", "full_name"], as_list=True))
	recent = frappe.db.sql(f"select supervisor, max(creation) from `tab{APPROVAL_DT}` where terminal_id=%s and supervisor in %s "
		"group by supervisor", (terminal_id, ok))
	last = {r[0]: r[1] for r in recent}
	ordered = sorted(ok, key=lambda u: (u not in last, -(get_datetime(last[u]).timestamp()) if u in last else 0,
		(names.get(u) or u).lower(), u))
	return [{"user": u, "full_name": names.get(u) or u, "recent": u in last} for u in ordered[:APPROVERS_MAX]]


def issue_approval(session, action, terminal_id, request_id, supervisor_user, supervisor_pin, scope, reason=None) -> dict:
	from daybox_adapter.api import common

	if action not in ACTIONS:
		fail("ValidationFailed", "Unknown approval action", reason="action", allowed=sorted(ACTIONS))
	common.check_request_id(request_id)
	if not isinstance(terminal_id, str) or not terminal_id:
		fail("ValidationFailed", "terminal_id is required", reason="terminal_id")
	if session.terminal_id != WILDCARD and session.terminal_id != terminal_id:
		_invalid("terminal_mismatch")
	who = session.get("cashier") or session.user  # the person at the till, not its key
	scope = scope if isinstance(scope, dict) else {}
	for f in ACTIONS[action]:
		if scope.get(f) in (None, ""):
			fail("ValidationFailed", f"scope.{f} is required for {action}", reason="scope", field=f)
	amount = scope.get("amount_minor")
	if amount is not None:
		amount = common.minor(amount, "scope.amount_minor", minimum=0)
	bound = scope.get("lines_hash") if action == "bill_void" else scope.get("payload_hash")
	phash = common.strip_hash_prefix(bound) if bound else None
	oe_name = scope.get("opening_entry")
	shift_user = frappe.db.get_value("POS Opening Entry", oe_name, "user") if oe_name else None
	if oe_name and not shift_user:
		fail("ShiftNotOpen", f"POS Opening Entry {oe_name} not found", opening_entry=oe_name)
	supervisor_user = supervisor_user if isinstance(supervisor_user, str) else ""
	# R4-02: eligibility is decided before the hash, so a right PIN of someone who may not approve is counted and answered
	# exactly like a wrong PIN (same attempts_remaining): the call confirms nobody's PIN
	eligible = _supervisor_ok(supervisor_user, None if session.pos_profile == WILDCARD else session.pos_profile)
	try:
		verify_pin(supervisor_user, supervisor_pin, terminal_id, session.pos_profile, purpose="supervisor_approve", force_fail=not eligible)
	except Exception:
		if not eligible:
			audit("supervisor.denied", user=who, terminal_id=terminal_id, request_id=request_id, approver=supervisor_user,
				details={"action": action, "why": "not_a_supervisor"}, commit=True)
		raise
	if supervisor_user in (who, shift_user):
		audit("supervisor.denied", user=who, terminal_id=terminal_id, request_id=request_id, approver=supervisor_user,
			details={"action": action, "why": "self_approval"}, commit=True)
		fail("SupervisorRequired", "A supervisor cannot approve their own shift or session; ask another supervisor", reason="self_approval")
	token = APPROVAL_PREFIX + secrets.token_urlsafe(32)
	now = now_datetime()
	ttl = cint(_conf("daybox_approval_ttl_s", 120))
	aid = "APR-" + secrets.token_hex(8)
	d = frappe.get_doc({"doctype": APPROVAL_DT, "approval_id": aid, "token_hash": _hash_token(token), "action": action,
		"supervisor": supervisor_user, "cashier": who, "terminal_id": terminal_id, "request_id": request_id,
		"opening_entry": oe_name, "amount_minor": amount, "payload_hash": phash, "expires_at": now + timedelta(seconds=ttl),
		"reason": (reason or "")[:500] or None})
	d.flags.ignore_permissions = True
	d.insert(ignore_permissions=True)
	audit("supervisor.approve", user=who, terminal_id=terminal_id, pos_profile=session.pos_profile, opening_entry=oe_name,
		request_id=request_id, approver=supervisor_user, amount_minor=amount, details={"action": action, "approval": aid, "reason": reason})
	frappe.db.commit()
	return {"supervisor_token": token, "approval_id": aid, "expires_at": _iso(d.expires_at), "ttl_s": ttl, "action": action,
		"approver": supervisor_user, "approver_name": frappe.db.get_value("User", supervisor_user, "full_name"),
		"scope": {k: v for k, v in {"amount_minor": amount, ("lines_hash" if action == "bill_void" else "payload_hash"): f"sha256:{phash}" if phash else None,
			"opening_entry": oe_name}.items() if v is not None}}


def _bad(reason, **d):
	fail("SupervisorTokenInvalid", "The supervisor approval is not valid", reason=reason, **d)


def use_approval(token, action, request_id, terminal_id=None, opening_entry=None, shift_user=None, amount_minor=None,
	payload_hash=None, consume=True, pos_profile=None) -> str:
	"""Validate (and with ``consume`` spend, inside the caller's transaction) a supervisor token for exactly this
	operation. Returns the approving supervisor. Raises SupervisorTokenInvalid. ``pos_profile``: the approver must also be on
	that profile's roster (a cross-till approval, where the token was issued on another till's profile)."""
	if not isinstance(token, str) or not token:
		_bad("unknown")
	row = frappe.db.get_value(APPROVAL_DT, {"token_hash": _hash_token(token)}, ["name", "action", "supervisor", "cashier", "terminal_id",
		"request_id", "opening_entry", "amount_minor", "payload_hash", "expires_at", "used_at"], as_dict=True)
	if not row:
		_bad("unknown")
	if row.used_at:
		_bad("used")
	if get_datetime(row.expires_at) <= now_datetime():
		_bad("expired")
	if row.action != action:
		_bad("action")
	if row.request_id != request_id:
		_bad("request_id")
	if row.cashier != frappe.session.user:
		_bad("cashier")
	if terminal_id is not None and row.terminal_id != terminal_id:
		_bad("terminal")
	if row.opening_entry and opening_entry is not None and row.opening_entry != opening_entry:
		_bad("scope", field="opening_entry")
	if row.amount_minor is not None and cint(row.amount_minor) != cint(amount_minor):
		_bad("scope", field="amount_minor")
	if row.payload_hash and row.payload_hash != (payload_hash or None):
		_bad("scope", field="payload_hash")
	if row.supervisor in (frappe.session.user, shift_user):
		_bad("self_approval")
	if not _supervisor_ok(row.supervisor):
		_bad("supervisor")
	if pos_profile and not _supervisor_ok(row.supervisor, pos_profile):
		_bad("profile_scope", pos_profile=pos_profile)
	if consume:
		frappe.db.sql(f"update `tab{APPROVAL_DT}` set used_at=%s, used_request_id=%s where name=%s and used_at is null",
			(now_datetime(), request_id, row.name))
		if not cint(frappe.db.sql("select row_count()")[0][0]):
			_bad("used")
		audit("supervisor.approval_used", terminal_id=terminal_id, opening_entry=opening_entry, request_id=request_id, approver=row.supervisor,
			amount_minor=amount_minor, details={"action": action, "approval": row.name})
	return row.supervisor


def peek_approval(token, action) -> str | None:
	"""For a preview (never spends): the supervisor a live, unused token of ``action`` for this cashier names, else
	``SupervisorTokenInvalid``. The request and the payload hash are not known to a preview, so they are not compared."""
	if not token:
		return None
	row = frappe.db.get_value(APPROVAL_DT, {"token_hash": _hash_token(token)},
		["action", "supervisor", "cashier", "expires_at", "used_at"], as_dict=True)
	if not row:
		_bad("unknown")
	if row.used_at:
		_bad("used")
	if get_datetime(row.expires_at) <= now_datetime():
		_bad("expired")
	if row.action != action:
		_bad("action")
	if row.cashier != frappe.session.user:
		_bad("cashier")
	if not _supervisor_ok(row.supervisor):
		_bad("supervisor")
	return row.supervisor


class Approval:
	"""The approval of one keyed request: the compat role approver (a supervisor logged in on another cashier's shift) or
	a supervisor token, spent at most once and only when a branch really needs it."""

	def __init__(self, token, action, request_id, terminal_id, opening_entry, shift_user, is_sup=False, role_user=None,
		amount_minor=None, payload_hash=None, pos_profile=None):
		self.token, self.action, self.request_id = token or None, action, request_id
		self.pos_profile = pos_profile  # set for a cross-till approval: the approver must be on the shift's profile too
		self.terminal_id, self.opening_entry, self.shift_user = terminal_id, opening_entry, shift_user
		self.is_sup, self.amount_minor, self.payload_hash = is_sup, amount_minor, payload_hash
		self.approver = role_user  # the compat path: already a second person
		self.spent = False

	def scope(self) -> dict:
		s = {"opening_entry": self.opening_entry}
		if self.amount_minor is not None:
			s["amount_minor"] = self.amount_minor
		if self.payload_hash:
			s["lines_hash" if self.action == "bill_void" else "payload_hash"] = f"sha256:{self.payload_hash}"
		return s

	def _use(self, consume):
		return use_approval(self.token, self.action, self.request_id, self.terminal_id, self.opening_entry, self.shift_user,
			self.amount_minor, self.payload_hash, consume=consume, pos_profile=self.pos_profile)

	def peek(self):
		"""The supervisor a supplied token names, validated but not spent (None without a token)."""
		if self.approver or not self.token:
			return self.approver
		return self._use(False)

	def need(self, message, **details):
		"""The approver for a branch that needs one: the compat approver, or the token (spent now), else SupervisorRequired
		naming the action and scope to ask for."""
		if self.approver:
			return self.approver
		if self.token:
			self.approver = self._use(True)
			self.spent = True
			return self.approver
		from daybox_adapter.api import common

		common.supervisor_required(self.is_sup and role_approval_compat(), message, approval={"action": self.action, "scope": self.scope()}, **details)


# ---- user lifecycle (R2-01) ---------------------------------------------------------------------


def on_user_change(doc, method=None):
	"""``User`` on_update / on_trash: a disabled or deleted person, or one who lost every DayBox role, ends their live sessions now."""
	if not frappe.db.table_exists(SESSION_DT):
		return
	gone = method == "on_trash" or not cint(doc.get("enabled"))
	if not gone:
		roles = {r.role for r in doc.get("roles") or []}
		gone = not ({"DayBox Cashier", "DayBox Supervisor"} & roles)
	if gone:
		revoke_user(doc.name, "user_disabled" if method != "on_trash" and not cint(doc.get("enabled")) else "role_removed")


def on_profile_change(doc, method=None):
	"""``POS Profile`` on_update: a named person who left the roster loses the session bound to that profile."""
	if not frappe.db.table_exists(SESSION_DT):
		return
	roster = {r.user for r in doc.get("applicable_for_users") or [] if r.user}
	for row in frappe.get_all(SESSION_DT, filters={"pos_profile": doc.name, "revoked_at": ["is", "not set"], "cashier": ["is", "set"]},
		fields=["name", "cashier"]):
		if row.cashier not in roster:
			revoke(row.name, "roster_removed")


# ---- shift scope of a session (R2-03) -----------------------------------------------------------


def guard_shift(oe, is_sup, action):
	"""A call that names only an ``opening_entry`` acts on the shift of the session's own till. Another till's shift is refused,
	except for a supervisor who is on that shift's POS Profile roster: that handover is explicit and audited (``shift.cross_till``).
	No-op for a compatibility site and for the terminal-agnostic test sessions."""
	row = require_session()
	if row is None or row.get("terminal_id") == WILDCARD:
		return
	term, prof = oe.get("daybox_terminal_id"), oe.get("pos_profile")
	if (term and term != row.terminal_id) or (prof and prof != row.pos_profile):
		if not is_sup:
			fail("PermissionDenied", "This shift belongs to another till", reason="terminal_mismatch", opening_entry=oe.get("name"))
		if not frappe.db.exists("POS Profile User", {"parent": prof, "parenttype": "POS Profile", "user": frappe.session.user}):
			fail("PermissionDenied", "You are not assigned to this shift's POS Profile", reason="profile_scope", opening_entry=oe.get("name"))
		if action in CROSS_TILL_POLLS and _cross_till_seen(row, oe.get("name"), action):
			return  # FH: a read the till repeats every few seconds (its shift poll) is audited once per window, not per poll
		audit("shift.cross_till", terminal_id=row.terminal_id, pos_profile=row.pos_profile, opening_entry=oe.get("name"),
			details={"action": action, "shift_terminal": term, "shift_profile": prof}, commit=True)


# Reads a till repeats on a timer during a supervisor's forced close (the shift poll, the figures): one audit row per
# supervisor, till, shift and read every CROSS_TILL_AUDIT_EVERY_S seconds. Every write (prepare, close, abort) is audited
# each time.
CROSS_TILL_POLLS = frozenset({"shift_status", "xreport", "cash_reconciliation", "z_report"})
CROSS_TILL_AUDIT_EVERY_S = 300


def _cross_till_seen(row, opening_entry, action) -> bool:
	"""True when this read was audited inside the window (a cache key, set on the first one). A cache that cannot be
	reached audits every time (never fewer rows than before)."""
	key = f"daybox:cross_till:{frappe.session.user}:{row.terminal_id}:{opening_entry}:{action}"
	try:
		if frappe.cache.get_value(key):
			return True
		frappe.cache.set_value(key, 1, expires_in_sec=CROSS_TILL_AUDIT_EVERY_S)
	except Exception:
		return False
	return False


def approval_till(oe, is_sup) -> tuple:
	"""The till a supervisor approval for ``oe`` is bound to, and the profile its approver must also be on.

	An approval is issued for the till it is typed on (``issue_approval`` binds it to the session's terminal). For the
	shift's own till that is the shift's terminal. A supervisor closing the shift of **another** till (a forced close; the
	cross-till rule of ``guard_shift``: they are on the shift's POS Profile roster) gets the approval on their own till, so it
	is bound to the closing till, and the approver must be on the shift's profile as well as the closing till's: a supervisor
	of another store cannot approve it. Returns ``(terminal_id, pos_profile or None)``; the profile is set only for a
	cross-till approval."""
	term = oe.get("daybox_terminal_id")
	if not is_sup or oe.get("user") == frappe.session.user:
		return term, None
	row = require_session()
	if row is None or row.get("terminal_id") in (None, WILDCARD) or not term or row.terminal_id == term:
		return term, None
	return row.terminal_id, oe.get("pos_profile")


def supervisor_profiles(user=None) -> list:
	"""The POS Profiles ``user`` is on (a supervisor's reach for cross-till reports)."""
	return frappe.get_all("POS Profile User", filters={"user": user or frappe.session.user, "parenttype": "POS Profile"}, pluck="parent", distinct=True)
