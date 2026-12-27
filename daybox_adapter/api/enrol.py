# SPDX-License-Identifier: GPL-3.0-only
"""Till-key enrolment (docs/research/ui-framework/SETUP_CONFIG_UX_PLAN.md section 14): a POS manager enrols a till from the
till, the till gets its own API key and secret, and never keeps the manager's password.

Design points the code relies on:

* ``start`` is the only call that takes a password. It runs Frappe's own credential check (``LoginManager.authenticate``, with
  its login-attempt throttle) on a detached ``LoginManager``: no session row, no ``sid`` cookie. It answers with an enrol token
  (random 32 bytes, kept as a SHA-256 digest in ``DayBox Enrolment``), valid 10 minutes, bound to the manager and the caller's IP.
* Every later manager call carries ``enrol_token`` in the JSON body. Every method is POST only and refuses form content types.
* The till user is the till's identity. Its cashiers sign in on that till with the PIN given to ``mint_till_key`` (``till_pin``):
  the Frappe user is the till, the PIN is the shop's till PIN, the person is named by the till's own cashier screen.
* The API secret is returned ONCE, in the response of the request that creates it, and is never stored anywhere in clear
  (Frappe keeps it encrypted in ``__Auth``). The mint row is committed with the work, so ``delivered`` is true the moment the
  request commits; a replay of a committed ``request_id`` is ``secret_already_delivered`` (same body) or
  ``IdempotencyKeyReused`` (other body); a request that failed before its commit left no row and is simply run again. A till
  that lost the response rotates (``rotate_till_key`` with a fresh enrol token). The request hash never covers the PIN.
* Rotation keeps the API key and replaces the secret. Frappe v16 checks an API key and secret in ``validate_auth_via_api_keys``
  and raises ``AuthenticationError`` on a mismatch BEFORE ``validate_auth_via_hooks`` runs, so an ``auth_hooks`` entry can never
  accept a previous secret: the overlap window is 0 s and the old secret stops working at once.
* The secret never reaches an audit row, a log line or an error body.
"""

import hashlib
import json
import re
import secrets
from datetime import timedelta

import frappe
from frappe.utils import cint, get_datetime, now_datetime

from daybox_adapter import __version__
from daybox_adapter.api import common, identity
from daybox_adapter.api.errors import DayBoxError, fail

ENR = "DayBox Enrolment"
TERM = "DayBox Terminal"
ENROLLER = "DayBox Enroller"
TOKEN_TTL_S = 600
START_FAIL_MAX, START_FAIL_WINDOW_S = 5, 900
MINT_MAX, MINT_WINDOW_S = 10, 3600
ROTATE_MAX, ROTATE_WINDOW_S = 3, 3600
ROTATION_OVERLAP_S = 0  # see the module docstring
UNLOCK_TTL_S = 300
ENVIRONMENTS = ("production", "staging", "training", "local")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_LOCAL_IPS = ("127.0.0.1", "::1", "localhost")
_SECRET_KEY = re.compile(r"SECRET|TOKEN|PASSWORD|API_KEY", re.I)


# ---- request guards ----------------------------------------------------------------------------


def _ip() -> str:
	return getattr(frappe.local, "request_ip", None) or "127.0.0.1"


def _wire():
	"""POST with a JSON (or no) body: a form content type is refused (no cookie session, no CSRF surface)."""
	req = getattr(frappe.local, "request", None)
	if req is None:
		return
	ct = (req.content_type or "").lower()
	if "x-www-form-urlencoded" in ct or "multipart" in ct:
		fail("ValidationFailed", "The request must be JSON", reason="content_type")


def _plain_http_ok() -> bool:
	req = getattr(frappe.local, "request", None)
	if req is None:
		return True
	proto = (req.headers.get("X-Forwarded-Proto") or req.scheme or "").split(",")[0].strip().lower()
	return proto == "https" or _ip() in _LOCAL_IPS


def _text(v, name, maxlen=140, required=True):
	if v is None or v == "":
		if required:
			fail("ValidationFailed", f"{name} is required", reason=name)
		return None
	if not isinstance(v, str) or len(v) > maxlen:
		fail("ValidationFailed", f"{name} is not valid", reason=name)
	return v.strip()


def _terminal_id(v, required=True):
	v = _text(v, "terminal_id", 32, required)
	if v is not None and not _ID.match(v):
		fail("ValidationFailed", "terminal_id is 1 to 32 letters, digits, dot, dash or underscore", reason="terminal_id")
	return v


def _retry_after(oldest, window_s) -> int:
	return max(1, int((get_datetime(oldest) + timedelta(seconds=window_s) - now_datetime()).total_seconds()) + 1)


def _recent(filters_sql, args, window_s):
	"""(count, oldest creation) of Enrolment rows in the last ``window_s`` seconds."""
	since = now_datetime() - timedelta(seconds=window_s)
	rows = frappe.db.sql(f"select creation from `tab{ENR}` where {filters_sql} and creation > %s order by creation", (*args, since))
	return len(rows), (rows[0][0] if rows else None)


def _new(**values):
	d = frappe.get_doc({"doctype": ENR, **values})
	d.flags.ignore_permissions = True
	d.insert(ignore_permissions=True)
	return d


# ---- the manager behind a token ----------------------------------------------------------------


def _may_enrol(user) -> bool:
	if not user or not frappe.db.get_value("User", user, "enabled"):
		return False
	roles = set(frappe.get_roles(user))
	return ENROLLER in roles or "System Manager" in roles


def _manager(enrol_token) -> str:
	if not isinstance(enrol_token, str) or not enrol_token or len(enrol_token) > 200:
		fail("AuthRequired", "The enrolment token is not valid", reason="enrol_token")
	row = frappe.db.get_value(ENR, {"kind": "token", "token_hash": identity._hash_token(enrol_token)},
		["name", "manager", "ip", "expires_at", "revoked_at"], as_dict=True)
	if not row or row.revoked_at or not row.expires_at or get_datetime(row.expires_at) <= now_datetime() or row.ip != _ip():
		fail("AuthRequired", "The enrolment token is not valid", reason="enrol_token")  # one body for every cause
	if not _may_enrol(row.manager):
		identity.audit("enrol.refused", user=row.manager, details={"reason": "not_enroller", "ip": _ip()}, commit=True)
		fail("EnrolRefused", "This account cannot enrol tills")
	return row.manager


def _profile_users() -> dict:
	out: dict = {}
	for r in frappe.get_all("POS Profile User", filters={"parenttype": "POS Profile"}, fields=["parent", "user"]):
		out.setdefault(r.parent, set()).add(r.user)
	return out


def _manager_profiles(manager) -> list:
	sysmgr = "System Manager" in set(frappe.get_roles(manager))
	users = _profile_users()
	rows = frappe.get_all("POS Profile", filters={"disabled": 0}, fields=["name", "company", "currency", "warehouse", "disabled"], order_by="name")
	return [r for r in rows if sysmgr or not users.get(r.name) or manager in users[r.name]]


def _limited(what, count, limit, oldest, window_s, user=None, **d):
	if count >= limit:
		retry = _retry_after(oldest, window_s)
		identity.audit("enrol.refused", user=user, details={"reason": what, "ip": _ip(), **d}, commit=True)
		fail("EnrolRateLimited", "Too many attempts", retry_after_s=retry)


# ---- start / logout ----------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def start(usr: str, pwd: str, terminal_id: str | None = None):
	"""A manager's credentials once -> an enrol token (no Frappe session, no cookie). One ``AuthFailed`` body for a bad
	login whatever the cause; ``EnrolRefused`` for a valid login without the DayBox Enroller role (or System Manager)."""
	_wire()
	if not _plain_http_ok():
		fail("ValidationFailed", "Enrolment needs https", reason="plain_http_refused")
	if not isinstance(usr, str) or not isinstance(pwd, str) or not usr.strip() or not pwd:
		fail("AuthFailed", "Login failed")
	_terminal_id(terminal_id, required=False)
	ip = _ip()
	n, oldest = _recent("kind='fail' and ip=%s", (ip,), START_FAIL_WINDOW_S)
	_limited("rate_limited", n, START_FAIL_MAX, oldest, START_FAIL_WINDOW_S, user="Guest")

	from frappe.auth import LoginManager
	from frappe.twofactor import should_run_2fa

	lm = object.__new__(LoginManager)  # detached: authenticate() creates no session and sets no cookie
	lm.user = None
	manager = None
	try:
		lm.authenticate(user=usr.strip(), pwd=pwd)
		manager = lm.user
		if should_run_2fa(manager):
			manager = None  # a second factor cannot be answered from the till
	except frappe.AuthenticationError:
		manager = None
	finally:
		frappe.local.response.pop("message", None)  # Frappe's own reason text would tell the causes apart
	if not manager:
		_new(kind="fail", ip=ip)
		identity.audit("enrol.refused", user="Guest", details={"reason": "bad_login", "ip": ip}, commit=True)
		fail("AuthFailed", "Login failed")
	if not _may_enrol(manager):
		_new(kind="fail", ip=ip)
		identity.audit("enrol.refused", user=manager, details={"reason": "not_enroller", "ip": ip}, commit=True)
		fail("EnrolRefused", "This account cannot enrol tills")
	token = secrets.token_urlsafe(32)
	_new(kind="token", token_hash=identity._hash_token(token), manager=manager, ip=ip,
		expires_at=now_datetime() + timedelta(seconds=TOKEN_TTL_S))
	identity.audit("enrol.started", user=manager, terminal_id=terminal_id, details={"ip": ip})
	frappe.db.commit()
	return {"meta": common.meta(), "enrol_token": token, "expires_in_s": TOKEN_TTL_S,
		"manager": {"user": manager, "full_name": frappe.db.get_value("User", manager, "full_name")}, "site": frappe.local.site}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def logout(enrol_token: str):
	"""Revoke the enrol token."""
	_wire()
	manager = _manager(enrol_token)
	frappe.db.set_value(ENR, {"kind": "token", "token_hash": identity._hash_token(enrol_token)}, "revoked_at", now_datetime(), update_modified=False)
	identity.audit("enrol.logout", user=manager)
	frappe.db.commit()
	return {"meta": common.meta(), "revoked": True}


# ---- reads for the wizard ----------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def list_pos_profiles(enrol_token: str):
	"""Enabled POS Profiles the manager may assign: the profile lists the manager, or lists nobody, or the manager is a
	System Manager."""
	_wire()
	manager = _manager(enrol_token)
	return {"meta": common.meta(), "profiles": [{"name": r.name, "company": r.company, "currency": r.currency, "warehouse": r.warehouse,
		"disabled": bool(r.disabled)} for r in _manager_profiles(manager)]}


def _active_ids() -> list:
	return frappe.get_all(TERM, filters={"status": "Active"}, pluck="terminal_id")


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def suggest_terminal_id(enrol_token: str, pos_profile: str | None = None):
	"""The first free ``T<n>`` among the Active DayBox Terminal rows of the site."""
	_wire()
	_manager(enrol_token)
	taken = sorted(_active_ids(), key=lambda s: (len(s), s.lower()))
	low = {t.lower() for t in taken}
	n = 1
	while f"t{n}" in low:
		n += 1
	return {"meta": common.meta(), "suggested": f"T{n}", "taken": taken}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def list_tills(enrol_token: str):
	_wire()
	_manager(enrol_token)
	rows = frappe.get_all(TERM, fields=["terminal_id", "label", "pos_profile", "status", "key_id", "minted_at", "last_seen_at"], order_by="creation desc")
	return {"meta": common.meta(), "tills": [{"terminal_id": r.terminal_id, "label": r.label, "pos_profile": r.pos_profile, "status": r.status,
		"key_id": r.key_id, "created_at": identity._iso(r.minted_at), "last_seen_at": identity._iso(r.last_seen_at)} for r in rows]}


# ---- per-till profile --------------------------------------------------------------------------


def till_series(terminal_id) -> str:
	"""One Sales Invoice series per till: ``ACC-SINV-<ID>-.YYYY.-`` (the counter row of a series is locked until commit, so tills
	on one series queue behind each other)."""
	return f"ACC-SINV-{re.sub(r'[^A-Z0-9]+', '', terminal_id.upper())[:12] or 'T'}-.YYYY.-"


def _add_series(series):
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	opts = [o for o in (frappe.get_meta("Sales Invoice").get_field("naming_series").options or "").split("\n") if o]
	if series not in opts:
		make_property_setter("Sales Invoice", "naming_series", "options", "\n".join([*opts, series]), "Text")
		frappe.clear_cache(doctype="Sales Invoice")


def _enrol_lock(kind, terminal_id) -> str:
	"""R4-09: ``GET_LOCK`` names are server-wide, so the site is in the name (two sites on one MariaDB enrol independently).
	A name past 64 characters (the MySQL cap) is hashed whole, never cut."""
	name = f"dbx:{frappe.local.site}:enrol:{kind}:{terminal_id.lower()}"
	return name if len(name) <= 64 else "dbx:enrol:" + hashlib.sha256(name.encode()).hexdigest()[:40]


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def create_till_profile(enrol_token: str, base_profile: str, terminal_id: str):
	"""A POS Profile of this till's own, copied from ``base_profile`` (warehouse, payments, taxes, limits and the cashiers on its
	user list, the roster of people who may sign in), named ``<base> - <terminal id>`` with its own Sales Invoice series. ERPNext
	allows one open opening entry per profile and user, so two tills open at once only on separate profiles; the till's own series
	keeps their bill numbers from queueing on one counter. Idempotent: an existing till profile is returned as it is. Then
	``mint_till_key`` with the returned ``pos_profile``."""
	_wire()
	manager = _manager(enrol_token)
	terminal_id = _terminal_id(terminal_id)
	base_profile = _text(base_profile, "base_profile")
	if base_profile not in {r.name for r in _manager_profiles(manager)}:
		fail("ProfileAccessDenied", "This POS Profile cannot be copied by this account", pos_profile=base_profile)
	name = f"{base_profile} - {terminal_id}"
	if len(name) > 140:  # R4-09: a cut name could drop the terminal id, and two tills would share one profile
		fail("ValidationFailed", "The till profile name would be longer than 140 characters; use a shorter base profile or terminal id",
			reason="profile_name_too_long", max_length=140)
	series = till_series(terminal_id)
	created = False
	lock = _enrol_lock("profile", terminal_id)
	if not common.acquire_lock(lock):
		fail("Unavailable", "Another enrolment of this terminal id is running", reason="busy")
	try:
		if frappe.db.exists("POS Profile", name):
			# R4-09: return an existing profile only when it is this till's own copy of this base (its own series is the marker)
			if frappe.db.get_value("POS Profile", name, "daybox_naming_series") != series:
				fail("ValidationFailed", "A POS Profile of this name exists and is not this till's own profile", reason="profile_name_taken",
					pos_profile=name)
		else:
			from daybox_adapter.api import security

			security.throttle("till_profile_by_manager", user=manager)  # R4-09: each new profile adds a naming-series option
			base = frappe.get_doc("POS Profile", base_profile)
			doc = frappe.copy_doc(base)
			doc.name = name
			doc.__newname = name
			tills = set(frappe.get_all(TERM, pluck="till_user"))
			doc.set("applicable_for_users", [{"user": r.user, "default": 0} for r in base.get("applicable_for_users") or []
				if r.user and r.user not in tills])  # the cashiers stay, any other till goes
			doc.daybox_naming_series = series
			doc.flags.ignore_permissions = True
			_add_series(series)
			doc.insert(ignore_permissions=True)
			created = True
			identity.audit("enrol.till_profile", user=manager, terminal_id=terminal_id, pos_profile=name, details={"base": base_profile, "series": series})
		frappe.db.commit()
	finally:
		common.release_lock(lock)
	return {"meta": common.meta(), "pos_profile": name, "naming_series": series, "created": created, "terminal_id": terminal_id}


# ---- mint --------------------------------------------------------------------------------------


def _till_email(terminal_id) -> str:
	# Frappe refuses an address whose domain has no dot, and a site may be named "frontend" (frappe_docker's default) or
	# "demo": such a site gets ".invalid" (RFC 2606) so enrolment works; a dotted site name keeps its till users unchanged.
	domain = frappe.local.site
	if "." not in domain:
		domain = f"{re.sub(r'[^a-z0-9-]+', '-', domain.lower()).strip('-') or 'site'}.invalid"
	return f"till-{re.sub(r'[^a-z0-9]+', '-', terminal_id.lower()).strip('-')}@{domain}"


def _taken(row):
	fail("TerminalIdTaken", f"Terminal id {row.terminal_id} is already used by another till", terminal_id=row.terminal_id,
		taken_by_label=row.label, key_id=row.key_id, created_at=identity._iso(row.minted_at))


def _set_keys(user_doc) -> str:
	"""Frappe's ``generate_keys`` without its permission check: a new secret (and a key when the user has none)."""
	secret = frappe.generate_hash(length=15)
	if not user_doc.api_key:
		user_doc.api_key = frappe.generate_hash(length=15)
	user_doc.api_secret = secret
	user_doc.flags.ignore_permissions = True
	user_doc.flags.ignore_password_policy = True
	user_doc.save(ignore_permissions=True)
	return secret


def _assign(pos_profile, user) -> bool:
	"""Add the till user to the profile's applicable users (elevated; audited by the caller). A profile that lists nobody is
	open to nobody (P0-7, ``security.empty_profile_means_everyone``), so the till is added; only a site that opted into
	``daybox_empty_profile_users = "everyone"`` leaves such a profile alone."""
	users = _profile_users().get(pos_profile)
	from daybox_adapter.api import security

	if not users and security.empty_profile_means_everyone():
		return False
	if user not in (users or ()):  # an empty list means nobody (P0-7), so the till is added to it
		d = frappe.get_doc({"doctype": "POS Profile User", "parent": pos_profile, "parenttype": "POS Profile",
			"parentfield": "applicable_for_users", "user": user})
		d.flags.ignore_permissions = True
		d.insert(ignore_permissions=True)
		frappe.clear_document_cache("POS Profile", pos_profile)
	return True


def _unassign(pos_profile, user):
	frappe.db.sql("delete from `tabPOS Profile User` where parent=%s and parenttype='POS Profile' and user=%s", (pos_profile, user))
	frappe.clear_document_cache("POS Profile", pos_profile)


def _replayed(kind, request_id, manager, request_hash):
	prior = frappe.db.get_value(ENR, {"request_id": request_id}, ["kind", "manager", "request_hash"], as_dict=True)
	if prior:
		if prior.kind != kind or prior.manager != manager or prior.request_hash != request_hash:
			fail("IdempotencyKeyReused", "request_id was used for a different request")
		fail("ValidationFailed", "The secret of this request was already delivered; rotate the key", reason="secret_already_delivered")


def _request_hash(**body) -> str:
	return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def mint_till_key(enrol_token: str, terminal_id: str, pos_profile: str, request_id: str, label: str | None = None, till_pin: str | None = None):
	"""Create the till user, its terminal row and its API key. The secret is in this response only."""
	_wire()
	manager = _manager(enrol_token)
	terminal_id = _terminal_id(terminal_id)
	pos_profile = _text(pos_profile, "pos_profile")
	request_id = _text(request_id, "request_id")
	label = _text(label, "label", 140, False) or terminal_id
	if till_pin is not None and identity.pin_problem(till_pin):
		fail("ValidationFailed", f"The PIN is not acceptable ({identity.pin_min()} to {identity.PIN_MAX} digits, not a repeated, counting or common pattern)", reason="pin_policy",
			min_length=identity.pin_min(), max_length=identity.PIN_MAX)
	rhash = _request_hash(op="mint", terminal_id=terminal_id, pos_profile=pos_profile, label=label, has_pin=till_pin is not None)
	_replayed("mint", request_id, manager, rhash)
	n, oldest = _recent("kind='mint' and manager=%s", (manager,), MINT_WINDOW_S)
	_limited("mint_rate_limited", n, MINT_MAX, oldest, MINT_WINDOW_S, user=manager)
	if pos_profile not in {r.name for r in _manager_profiles(manager)}:
		fail("ProfileAccessDenied", "This POS Profile cannot be assigned by this account", pos_profile=pos_profile)

	lock = _enrol_lock("mint", terminal_id)
	if not common.acquire_lock(lock):
		fail("Unavailable", "Another enrolment of this terminal id is running", reason="busy")
	try:
		cols = "name, terminal_id, label, key_id, minted_at"
		taken = frappe.db.sql(f"select {cols} from `tab{TERM}` where terminal_id=%s and status='Active' limit 1", (terminal_id,), as_dict=True)
		if taken:
			_taken(taken[0])
		email = _till_email(terminal_id)
		other = frappe.db.sql(f"select {cols} from `tab{TERM}` where till_user=%s and status='Active' limit 1", (email,), as_dict=True)
		if other:
			_taken(other[0])
		pw = secrets.token_urlsafe(32)
		reused = bool(frappe.db.exists("User", email))
		if reused:
			u = frappe.get_doc("User", email)
			u.enabled = 1
			u.set("roles", [{"role": common.CASHIER}])
		else:
			u = frappe.get_doc({"doctype": "User", "email": email, "first_name": f"Till {terminal_id}", "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "roles": [{"role": common.CASHIER}], "new_password": pw})
		u.flags.ignore_permissions = True
		u.flags.ignore_password_policy = True
		secret = _set_keys(u) if u.get("name") else None
		if secret is None:  # a new user: keys go in with the insert
			u.api_key = frappe.generate_hash(length=15)
			secret = frappe.generate_hash(length=15)
			u.api_secret = secret
			u.insert(ignore_permissions=True)
		if reused:
			from frappe.utils.password import update_password

			update_password(email, pw)  # a fresh random password; setting new_password on a save would send the user a mail
		assigned = _assign(pos_profile, email)
		if till_pin is not None:
			identity.set_pin(email, till_pin, by=manager)
		minted = now_datetime()
		key_id = u.api_key[:8]
		t = frappe.get_doc({"doctype": TERM, "terminal_id": terminal_id, "label": label, "pos_profile": pos_profile, "till_user": email,
			"created_by": manager, "key_id": key_id, "status": "Active", "profile_assigned": 1 if assigned else 0, "minted_at": minted})
		t.flags.ignore_permissions = True
		t.insert(ignore_permissions=True)
		_new(kind="mint", manager=manager, ip=_ip(), request_id=request_id, request_hash=rhash, terminal_id=terminal_id, delivered=1)
		identity.audit("enrol.minted", user=manager, terminal_id=terminal_id, pos_profile=pos_profile, request_id=request_id,
			details={"key_id": key_id, "till_user": email, "profile_assigned": assigned, "pin_set": till_pin is not None})
		frappe.db.commit()
	finally:
		common.release_lock(lock)
	return {"meta": common.meta(), "api_key": u.api_key, "api_secret": secret, "user": email, "terminal_id": terminal_id,
		"pos_profile": pos_profile, "adapter_version": __version__, "minted_at": identity._iso(minted), "key_id": key_id}


# ---- rotate / revoke ---------------------------------------------------------------------------


def _active_terminal(terminal_id):
	row = frappe.db.get_value(TERM, {"terminal_id": terminal_id, "status": "Active"},
		["name", "terminal_id", "label", "pos_profile", "till_user", "key_id", "profile_assigned"], as_dict=True)
	if not row:
		fail("EnrolNotFound", "No active till with this terminal id", terminal_id=terminal_id)
	return row


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def rotate_till_key(terminal_id: str, request_id: str, enrol_token: str | None = None):
	"""A new secret for the till's user (the API key stays, so ``key_id`` is stable). Called by the till with its current key
	or by a manager with an enrol token. The old secret stops working at once (``previous_valid_for_s`` 0: module docstring)."""
	_wire()
	terminal_id = _terminal_id(terminal_id)
	request_id = _text(request_id, "request_id")
	if enrol_token is not None:
		caller, via = _manager(enrol_token), "manager"
	else:
		caller, via = frappe.session.user, "till"
		if caller in (None, "Guest"):
			fail("AuthRequired", "Authentication required")
	term = _active_terminal(terminal_id)
	if via == "till" and term.till_user != caller:
		fail("PermissionDenied", "This key belongs to another till")
	rhash = _request_hash(op="rotate", terminal_id=terminal_id)
	_replayed("rotate", request_id, caller, rhash)
	since = now_datetime() - timedelta(seconds=ROTATE_WINDOW_S)
	rows = frappe.db.sql(f"select occurred_at from `tab{identity.AUDIT_DT}` where event='enrol.rotated' and terminal_id=%s and occurred_at > %s "
		"order by occurred_at", (terminal_id, since))
	_limited("rotate_rate_limited", len(rows), ROTATE_MAX, rows[0][0] if rows else None, ROTATE_WINDOW_S, user=caller, terminal_id=terminal_id)
	u = frappe.get_doc("User", term.till_user)
	u.enabled = 1
	secret = _set_keys(u)
	frappe.db.set_value(TERM, term.name, "key_id", u.api_key[:8], update_modified=False)
	_new(kind="rotate", manager=caller, ip=_ip(), request_id=request_id, request_hash=rhash, terminal_id=terminal_id, delivered=1)
	identity.audit("enrol.rotated", user=caller, terminal_id=terminal_id, pos_profile=term.pos_profile, request_id=request_id,
		details={"key_id": u.api_key[:8], "via": via})
	frappe.db.commit()
	return {"meta": common.meta(), "api_key": u.api_key, "api_secret": secret, "key_id": u.api_key[:8], "previous_valid_for_s": ROTATION_OVERLAP_S}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def revoke_till_key(terminal_id: str, enrol_token: str | None = None):
	"""Disable the till user, clear its keys, mark the terminal Revoked and revoke its open DayBox Sessions. A manager with an
	enrol token revokes any till; a till with its own key revokes only itself (a "sign out / reset" on the till)."""
	_wire()
	terminal_id = _terminal_id(terminal_id)
	if enrol_token is not None:
		who, by = _manager(enrol_token), "manager"
		term = _active_terminal(terminal_id)
	else:
		who, by = frappe.session.user, "self"
		if who in (None, "Guest"):
			fail("AuthRequired", "Authentication required")
		term = _active_terminal(terminal_id) if frappe.db.exists(TERM, {"terminal_id": terminal_id, "status": "Active", "till_user": who}) else None
		if term is None:
			fail("PermissionDenied", "This key belongs to another till")
	user = term.till_user
	frappe.db.set_value("User", user, {"enabled": 0, "api_key": None}, update_modified=True)
	frappe.db.sql("delete from `__Auth` where doctype='User' and name=%s and fieldname='api_secret'", (user,))
	frappe.clear_document_cache("User", user)
	if term.profile_assigned:
		_unassign(term.pos_profile, user)
	frappe.db.set_value(TERM, term.name, {"status": "Revoked", "revoked_at": now_datetime(), "revoked_by": who}, update_modified=False)
	sessions = identity.revoke_user(user, "terminal_revoked")
	identity.audit("enrol.revoked", user=who, terminal_id=terminal_id, pos_profile=term.pos_profile,
		details={"key_id": term.key_id, "sessions_revoked": len(sessions), "by": by})
	frappe.db.commit()
	return {"meta": common.meta(), "terminal_id": terminal_id, "revoked": True, "sessions_revoked": len(sessions)}


# ---- till-key calls ----------------------------------------------------------------------------


def _till_row(user):
	return frappe.db.get_value(TERM, {"till_user": user, "status": "Active"}, ["name", "terminal_id", "pos_profile"], as_dict=True)


def _profile_allowed(pos_profile, user) -> bool:
	if not pos_profile or not frappe.db.exists("POS Profile", pos_profile) or frappe.db.get_value("POS Profile", pos_profile, "disabled"):
		return False
	users = _profile_users().get(pos_profile)
	from daybox_adapter.api import security

	return user in users if users else security.empty_profile_means_everyone()


def _open_shift(terminal_id):
	if not terminal_id:
		return None
	return frappe.db.get_value("POS Opening Entry", {"daybox_terminal_id": terminal_id, "docstatus": 1, "status": "Open"}, "name", order_by="creation desc")


def _environment() -> str:
	env = str(frappe.conf.get("daybox_environment") or "production").strip().lower()
	return env if env in ENVIRONMENTS else "production"


def _own_terminal(terminal_id):
	"""The caller's till row; ``terminal_id`` must be that till's id."""
	common.require_cashier(session=False)
	till = _till_row(frappe.session.user)
	if not till:
		fail("TerminalNotRegistered", "This key is not an enrolled till")
	if till.terminal_id != terminal_id:
		fail("PermissionDenied", "This key belongs to another till")
	return till


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def check(pos_profile: str | None = None, terminal_id: str | None = None):
	"""The cheap authenticated probe of ``config test``: till key, DayBox Cashier role, no PIN session."""
	_wire()
	common.require_cashier(session=False)
	user = frappe.session.user
	till = _till_row(user)
	tid = till.terminal_id if till else (_text(terminal_id, "terminal_id", 140, False))
	profile = _text(pos_profile, "pos_profile", 140, False) or (till.pos_profile if till else None)
	if till:
		frappe.db.set_value(TERM, till.name, "last_seen_at", now_datetime(), update_modified=False)
		frappe.db.commit()
	return {"meta": common.meta(), "ok": True, "user": user, "terminal_id": tid, "pos_profile_allowed": _profile_allowed(profile, user) if profile else None,
		"adapter_version": __version__, "environment": _environment(), "open_shift": _open_shift(tid),
		"parked_bills": cint(frappe.db.count("DayBox Parked Bill", {"terminal_id": tid, "status": "parked"})) if tid else 0}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def admin_unlock(terminal_id: str, supervisor_user: str, supervisor_pin: str):
	"""The till's Admin settings: a supervisor's PIN checked online (same lockout as every PIN).

	R4-02: whether the name may unlock (a supervisor on the till's profile) is decided before the hash. A right PIN of anyone
	else is counted and answered as a wrong PIN, with the same ``attempts_remaining``, so the call is no PIN oracle; only an
	eligible name is exempt from the till's own lock (a locked till can still be released), every other name meets it. The
	call is rate limited per till (``security.RATE_LIMITS``) and every refusal is audited."""
	_wire()
	terminal_id = _terminal_id(terminal_id)
	till = _own_terminal(terminal_id)
	sup = _text(supervisor_user, "supervisor_user", 140)
	try:
		eligible = identity._supervisor_ok(sup, till.pos_profile)
		identity.verify_pin(sup, supervisor_pin, terminal_id, till.pos_profile, purpose="admin_unlock", force_fail=not eligible,
			till_lock_exempt=eligible)
	except DayBoxError:
		identity.audit("admin.unlock_refused", user=frappe.session.user, terminal_id=terminal_id, pos_profile=till.pos_profile,
			approver=sup, commit=True)
		raise
	identity.audit("admin.unlocked", user=frappe.session.user, terminal_id=terminal_id, pos_profile=till.pos_profile, approver=sup)
	frappe.db.commit()
	return {"meta": common.meta(), "ok": True, "supervisor": sup, "full_name": frappe.db.get_value("User", sup, "full_name"),
		"ttl_s": UNLOCK_TTL_S, "open_shift": _open_shift(terminal_id)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def config_audit(terminal_id: str, entries):
	"""Config changes made on the till, one ``config.changed`` audit event per entry (max 50). A secret-like key must carry
	the masked value ``***``."""
	_wire()
	terminal_id = _terminal_id(terminal_id)
	till = _own_terminal(terminal_id)
	entries = common.parse(entries)
	if not isinstance(entries, list) or not entries or len(entries) > 50:
		fail("ValidationFailed", "entries is a list of 1 to 50 entries", reason="entries")
	clean = []
	for e in entries:
		if not isinstance(e, dict):
			fail("ValidationFailed", "An entry is not an object", reason="entries")
		row = {}
		for k in ("action", "key", "old", "new", "actor", "at"):
			v = e.get(k)
			if v is not None and not isinstance(v, str | int | float | bool):
				fail("ValidationFailed", "An entry value is not a scalar", reason="entries", field=k)
			if isinstance(v, str) and len(v) > 500:
				fail("ValidationFailed", "An entry value is longer than 500 characters", reason="entries", field=k)
			row[k] = v
		if not row["action"] or not row["key"]:
			fail("ValidationFailed", "An entry needs action and key", reason="entries")
		# TOKEN_REF names where a secret lives (store:till), it is not one
		secretish = _SECRET_KEY.search(str(row["key"])) and not str(row["key"]).upper().endswith("TOKEN_REF")
		if secretish and any(row[k] not in (None, "", "***") for k in ("old", "new")):
			fail("ValidationFailed", "A secret setting must be logged masked (***)", reason="unmasked_secret", key=str(row["key"])[:80])
		clean.append(row)
	for row in clean:
		identity.audit("config.changed", user=frappe.session.user, terminal_id=terminal_id, pos_profile=till.pos_profile, details=row)
	frappe.db.commit()
	return {"meta": common.meta(), "stored": len(clean)}
