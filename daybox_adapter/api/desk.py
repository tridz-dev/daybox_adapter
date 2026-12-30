# SPDX-License-Identifier: GPL-3.0-only
"""Till -> ERPNext desk hand-off (docs/CONFIG_REFERENCE.md, "Desk hand-off").

A supervisor at the till opens ERPNext desk pages (this POS Profile, this shift, Items, Pricing Rules ...) in the system
browser. By default the till opens a plain ``/app/...`` address and ERPNext asks for its normal login, then redirects there.

Optional one-click sign-in, OFF unless the site sets ``daybox_desk_login_enabled``: ``desk_login_mint`` checks the till key,
the live till session and a fresh supervisor PIN, then mints a random single-use token (``daybox_desk_login_ttl_s``, 60 s by
default) bound to that supervisor, that terminal and one desk path from the allowlist below. ``desk_login`` (a GET the browser
opens) consumes it, signs the supervisor in and redirects to the path. Both are audited (``desk.login_minted``, ``desk.login``,
``desk.login_refused``). Only over https (a localhost site is allowed, for the demo); never for Administrator or a System
Manager (they never work a till: ``security.denied_caller``), never for a user ERPNext's two-factor login applies to (the shortcut
would skip the second factor).

The token is kept only as its SHA-256 digest, in the security counter Redis (``security.counters``: never the evicting cache),
with a Redis expiry; it is read and deleted in one transaction, so a second use finds nothing.

The pure part (``clean_path``, ``secure_base``, ``TokenBook``) imports nothing from Frappe, so it is unit tested without a site
(``tests/test_desk_login.py``)."""

import hashlib
import json
import re
import secrets
import time
from urllib.parse import quote, unquote, urlsplit

TOKEN_PREFIX = "dbxd_"
KEY_PREFIX = "dbx:desk:"
TTL_DEFAULT, TTL_MIN, TTL_MAX = 60, 15, 120
PATH_MAX = 400
CONSUME_METHOD = "/api/method/daybox_adapter.api.desk.desk_login"

# Desk routes a till may hand off to. A document route takes one name (``/app/<route>/<name>``); a list route takes filters
# from QUERY_KEYS only; a report must be named in REPORTS.
DOC_ROUTES = frozenset({"pos-profile", "pos-opening-entry", "pos-closing-entry", "sales-invoice", "pos-invoice"})
LIST_ROUTES = frozenset({"item", "item-price", "pricing-rule", "daybox-terminal", "pos-closing-entry", "sales-invoice", "pos-invoice"})
REPORTS = frozenset({"DayBox PIN Status", "Sales Register"})
QUERY_KEYS = frozenset({"price_list", "terminal_id", "pos_profile"})
_SEG = re.compile(r"^(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2}){1,180}$")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


# ---- pure ---------------------------------------------------------------------------------------


def _decoded_ok(seg: str) -> bool:
	"""A percent-encoded segment whose decoded text is printable, has no control characters and is not a dot segment."""
	try:
		s = unquote(seg, errors="strict")
	except UnicodeDecodeError:
		return False
	return bool(s) and s not in (".", "..") and all(ch.isprintable() for ch in s)


def clean_path(path) -> str | None:
	"""``path`` when it is one of the allowlisted desk addresses, else None. Never an absolute URL, a scheme, ``//``, a
	backslash, a dot segment or a fragment."""
	if not isinstance(path, str) or not path or len(path) > PATH_MAX or not path.isascii():
		return None
	if "\\" in path or "#" in path or "//" in path or any(ord(c) < 33 for c in path):
		return None
	parts = urlsplit(path)
	if parts.scheme or parts.netloc or not parts.path.startswith("/app/"):
		return None
	segs = parts.path[len("/app/"):].split("/")
	if not all(_SEG.match(s) and _decoded_ok(s) for s in segs):
		return None
	if segs[0] == "query-report":
		if len(segs) != 2 or unquote(segs[1]) not in REPORTS:
			return None
	elif len(segs) == 1:
		if segs[0] not in LIST_ROUTES:
			return None
	elif len(segs) == 2:
		if segs[0] not in DOC_ROUTES:
			return None
	else:
		return None
	if parts.query:
		seen = set()
		for pair in parts.query.split("&"):
			k, eq, v = pair.partition("=")
			if not eq or k not in QUERY_KEYS or k in seen or not _SEG.match(v) or not _decoded_ok(v):
				return None
			seen.add(k)
		if len(segs) != 1 or segs[0] == "query-report":
			return None
	return path


def secure_base(url) -> bool:
	"""The site's own address may carry a sign-in token: https, or plain http only on this machine (the demo shop)."""
	if not isinstance(url, str):
		return False
	p = urlsplit(url)
	if p.scheme == "https" and p.hostname:
		return True
	return p.scheme == "http" and (p.hostname or "") in LOCAL_HOSTS


def token_digest(token: str) -> str:
	return hashlib.sha256(token.encode()).hexdigest()


def ttl_s(raw) -> int:
	try:
		v = int(raw)
	except (TypeError, ValueError):
		v = TTL_DEFAULT
	return max(TTL_MIN, min(TTL_MAX, v))


class TokenBook:
	"""Single-use sign-in tokens over a store with ``put(key, value, ttl_s)`` and an atomic ``take(key)`` (read and delete).
	``clock`` is ``time.time`` unless a test passes its own."""

	def __init__(self, store, clock=time.time):
		self.store, self.clock = store, clock

	def mint(self, user: str, terminal_id: str, path: str, ttl: int, **extra) -> str:
		token = TOKEN_PREFIX + secrets.token_urlsafe(32)
		rec = {"user": user, "terminal_id": terminal_id, "path": path, "exp": self.clock() + ttl, **extra}
		self.store.put(KEY_PREFIX + token_digest(token), json.dumps(rec, sort_keys=True), ttl)
		return token

	def take(self, token) -> tuple[dict | None, str | None]:
		"""``(record, None)`` for a live token, which is gone afterwards; ``(None, reason)`` otherwise: ``malformed``, ``unknown``
		(never minted, already used or expired out of the store) or ``expired``."""
		if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or not 20 < len(token) < 100:
			return None, "malformed"
		raw = self.store.take(KEY_PREFIX + token_digest(token))
		if raw is None:
			return None, "unknown"
		try:
			rec = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
		except (ValueError, AttributeError):
			return None, "unknown"
		if not isinstance(rec, dict) or float(rec.get("exp") or 0) < self.clock():
			return None, "expired"
		if clean_path(rec.get("path")) is None:
			return None, "path"
		return rec, None


def login_redirect(path: str | None) -> str:
	"""ERPNext's own login page, coming back to ``path`` (an allowlisted path, or the desk home)."""
	return "/login?redirect-to=" + quote(clean_path(path) or "/app", safe="")


# ---- site ---------------------------------------------------------------------------------------


class RedisStore:
	"""The security counter Redis (never the cache): SETEX on put, GET+DEL in one MULTI on take."""

	def __init__(self):
		from daybox_adapter.api import security

		self._r, self._k = security.counters(), security._k

	def put(self, key, value, ttl):
		self._r.setex(self._k(key), int(ttl), value)

	def take(self, key):
		pipe = self._r.pipeline(transaction=True)
		pipe.get(self._k(key))
		pipe.delete(self._k(key))
		got, _ = pipe.execute()
		return got


def enabled() -> bool:
	import frappe
	from frappe.utils import cint

	return bool(cint(frappe.conf.get("daybox_desk_login_enabled")))


def site_base() -> str:
	from frappe.utils import get_url

	return get_url().rstrip("/")


def status() -> dict:
	"""What ``bootstrap`` and ``health`` publish: whether one-click sign-in is on and usable on this site's address."""
	on = enabled()
	try:
		secure = secure_base(site_base())
	except Exception:  # noqa: BLE001  no request context (a console)
		secure = False
	return {"login_enabled": on and secure, "login_configured": on, "https": secure}


def eligible(user, pos_profile=None) -> bool:
	"""May ``user`` be signed in from a till: an enabled DayBox Supervisor on the profile's roster, not Administrator, not a
	System Manager, not a till's own user."""
	import frappe

	from daybox_adapter.api import identity, security

	if not isinstance(user, str) or not user or user in ("Administrator", "Guest"):
		return False
	if security.denied_caller(user):
		return False
	if frappe.db.exists("DayBox Terminal", {"till_user": user}):
		return False
	if _needs_two_factor(user):  # a one-click sign-in would skip ERPNext's second factor: such a user uses the login page
		return False
	return identity._supervisor_ok(user, pos_profile)


def _needs_two_factor(user) -> bool:
	try:
		from frappe.twofactor import should_run_2fa

		return bool(should_run_2fa(user))
	except Exception:  # noqa: BLE001  unknown: refuse the shortcut, the login page still works
		return True


import frappe  # noqa: E402  (below the pure part on purpose: the unit tests stub it)

from daybox_adapter.api import common  # noqa: E402
from daybox_adapter.api.errors import fail  # noqa: E402


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def desk_login_mint(terminal_id: str, path: str, supervisor_user: str, supervisor_pin: str):
	"""Mint a one-click desk sign-in for ``supervisor_user`` after their PIN (fresh: no approval token stands in for it).
	Needs the till key and the till's live session; ``path`` must be on the allowlist. The answer's ``url`` is opened once in
	the system browser within ``expires_in_s``."""
	common.require_cashier()
	from daybox_adapter.api import identity

	row = identity.require_session()
	if row is None:
		fail("ValidationFailed", "desk_login_mint needs a session token", reason="session")
	if not enabled():
		fail("PermissionDenied", "One-click desk sign-in is off on this site", reason="desk_login_disabled")
	base = site_base()
	if not secure_base(base):
		fail("PermissionDenied", "One-click desk sign-in needs the site on https", reason="https_required")
	if not isinstance(terminal_id, str) or not terminal_id or len(terminal_id) > 140:
		fail("ValidationFailed", "terminal_id is required", reason="terminal_id")
	if row.terminal_id != identity.WILDCARD and row.terminal_id != terminal_id:
		identity._invalid("terminal_mismatch")
	clean = clean_path(path)
	if clean is None:
		fail("ValidationFailed", "This desk address is not one a till may open", reason="path")
	profile = None if row.pos_profile == identity.WILDCARD else row.pos_profile
	who = row.get("cashier") or row.user
	ok = eligible(supervisor_user, profile)
	try:
		identity.verify_pin(supervisor_user, supervisor_pin, terminal_id, row.pos_profile, purpose="desk_login", force_fail=not ok)
	except Exception:
		identity.audit("desk.login_refused", user=who, terminal_id=terminal_id, pos_profile=row.pos_profile,
			approver=supervisor_user if isinstance(supervisor_user, str) else None,
			details={"why": "pin" if ok else "not_eligible", "path": clean}, commit=True)
		raise
	ttl = ttl_s(frappe.conf.get("daybox_desk_login_ttl_s"))
	token = TokenBook(RedisStore()).mint(supervisor_user, terminal_id, clean, ttl, till_user=row.user, pos_profile=row.pos_profile,
		by=who)
	identity.audit("desk.login_minted", user=supervisor_user, terminal_id=terminal_id, pos_profile=row.pos_profile,
		approver=supervisor_user, details={"path": clean, "by": who, "ttl_s": ttl})
	frappe.db.commit()
	return {"meta": common.meta(), "url": f"{base}{CONSUME_METHOD}?token={token}", "path": clean, "expires_in_s": ttl}


def _consume(token):
	"""The record of a usable token (consumed), or ``(None, reason, record-or-None)``."""
	from daybox_adapter.api import security

	if not enabled():
		return None, "desk_login_disabled", None
	if not secure_base(site_base()):
		return None, "https_required", None
	rec, why = TokenBook(RedisStore()).take(token)
	if rec is None:
		return None, why, None
	if not eligible(rec.get("user"), None if rec.get("pos_profile") in (None, "*") else rec.get("pos_profile")):
		return None, "not_eligible", rec
	if rec.get("terminal_id") and rec.get("till_user") and rec.get("pos_profile") not in (None, "*"):
		try:
			security.check_terminal(rec["till_user"], rec["terminal_id"], rec["pos_profile"])
		except Exception:  # noqa: BLE001  revoked or moved since the mint
			return None, "terminal", rec
	return rec, None, rec


@frappe.whitelist(allow_guest=True, methods=["GET"])
def desk_login(token: str | None = None, **_query):
	"""The browser end of a one-click sign-in: consume ``token``, sign its supervisor in, redirect to its desk path. Any
	refusal goes to ERPNext's login page (same answer for every reason; the reason is in the audit trail). Other query
	parameters a browser or proxy adds are ignored."""
	from daybox_adapter.api import identity

	frappe.local.flags.disable_traceback = True
	rec, why, seen = _consume(token)
	if rec is None:
		identity.audit("desk.login_refused", user=(seen or {}).get("user") or "Guest", terminal_id=(seen or {}).get("terminal_id"),
			details={"why": why, "stage": "consume"}, commit=True)
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = login_redirect((seen or {}).get("path"))
		return
	frappe.local.login_manager.login_as(rec["user"])
	identity.audit("desk.login", user=rec["user"], terminal_id=rec.get("terminal_id"), pos_profile=rec.get("pos_profile"),
		approver=rec["user"], details={"path": rec["path"], "by": rec.get("by")})
	frappe.db.commit()
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = rec["path"]
