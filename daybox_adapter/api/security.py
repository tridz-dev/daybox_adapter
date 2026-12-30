# SPDX-License-Identifier: GPL-3.0-only
"""Release-blocker security controls (THREAT_MODEL section 6, P0-1, P0-7, P0-10, P0-11; register OI-01 to OI-04).

* Terminal credential gate (OI-01, T-CR1, T-CR3). A till's credential is its own Frappe user with an API key, minted by
  ``api/enrol.py`` and recorded in a ``DayBox Terminal`` row. ``check_terminal`` runs on ``session_start`` and on every call
  that carries a session (``identity.require_session``): a till user may only work as its own Active terminal and profile;
  a terminal id that is enrolled to another till key is ``TerminalMismatch``; a terminal id whose rows are all Revoked is on
  the deny list (``TerminalDisabled``, not retryable); an id that was never enrolled is ``TerminalNotRegistered`` unless the
  site sets ``daybox_terminal_enrolment = "optional"`` (dev and test sites only). ``require_cashier`` refuses Administrator
  and any System Manager (the shared admin key pasted into a till).
* Fail-closed settings (OI-02, P0-7). ``fail_open_settings`` lists every security-relevant switch that is set to its open
  value; ``health`` reports it. An unknown value of a switch is read as its closed value.
* Request caps (OI-03, T-DS3): body bytes, string length, list length, nesting depth, tenders per request, at the adapter
  boundary for every DayBox method (``check_request_shape``, called by the error wall). Per-user rate limits on money writes
  (``throttle``) and the per-IP PIN failure lockout with backoff (``ip_*``) use Redis counters, which a rollback never undoes.
* Redaction (OI-04, T-LG3): ``scrub`` / ``scrub_text`` mask PINs, tokens, API secrets, webhook secrets, passwords and card
  numbers before anything reaches ``Error Log``, an audit row's details or an error body.
"""

import json
import re
import time

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from daybox_adapter.api.errors import fail

TERM = "DayBox Terminal"
ENROLMENT_KEY = "daybox_terminal_enrolment"
MASK = "***"


def _conf(key, default):
	v = frappe.conf.get(key)
	return default if v in (None, "") else v


# ---- OI-01: terminal credential gate -----------------------------------------------------------


def enrolment_required() -> bool:
	"""Fail closed: anything but the explicit value ``optional`` means every terminal must be enrolled."""
	return str(_conf(ENROLMENT_KEY, "required")).strip().lower() != "optional"


def denied_caller(user=None) -> str | None:
	"""Why ``user`` may not act as a till (T-CR3), or None. Administrator and System Managers never work a till."""
	user = user or frappe.session.user
	if user == "Administrator":
		return "administrator"
	if "System Manager" in frappe.get_roles(user):
		return "system_manager"
	return None


def _terminal_rows(user, terminal_id) -> list:
	if not frappe.db.table_exists(TERM):
		return []
	return frappe.db.sql(f"select name, terminal_id, till_user, pos_profile, status from `tab{TERM}` where terminal_id=%s or till_user=%s",
		(terminal_id, user), as_dict=True)


def check_terminal(user, terminal_id, pos_profile=None):
	"""The terminal credential rules above. Returns the caller's Active terminal row (None for a non-till caller on an
	unregistered terminal of a site with optional enrolment). Raises TerminalDisabled, TerminalMismatch or
	TerminalNotRegistered."""
	rows = _terminal_rows(user, terminal_id)
	mine = [r for r in rows if r.till_user == user]
	if mine:
		active = [r for r in mine if r.status == "Active"]
		if not active:
			fail("TerminalDisabled", "This till has been revoked; enrol it again", reason="revoked", terminal_id=terminal_id)
		row = active[0]
		if row.terminal_id != terminal_id:
			fail("TerminalMismatch", "This till key belongs to another terminal id", reason="terminal", terminal_id=terminal_id)
		if pos_profile and pos_profile != row.pos_profile:
			fail("TerminalMismatch", "This till is enrolled for another POS Profile", reason="profile", pos_profile=pos_profile)
		return row
	same_id = [r for r in rows if r.terminal_id == terminal_id]
	if any(r.status == "Active" for r in same_id):
		fail("TerminalMismatch", "This terminal id is enrolled to another till key", reason="other_till", terminal_id=terminal_id)
	if same_id:
		fail("TerminalDisabled", "This terminal has been revoked", reason="revoked", terminal_id=terminal_id)
	if enrolment_required():
		fail("TerminalNotRegistered", "This terminal is not enrolled; enrol the till first", reason="not_enrolled", terminal_id=terminal_id)
	return None


def touch_terminal(row):
	"""``last_seen_at`` of an enrolled terminal, at most once a minute."""
	if not row:
		return
	from frappe.utils import get_datetime, now_datetime

	seen = frappe.db.get_value(TERM, row.name, "last_seen_at")
	now = now_datetime()
	if not seen or (now - get_datetime(seen)).total_seconds() > 60:
		frappe.db.set_value(TERM, row.name, "last_seen_at", now, update_modified=False)


# ---- OI-02: fail-closed settings ---------------------------------------------------------------


def fail_open_settings() -> list:
	"""Every security-relevant switch currently set to its open value (empty on a correctly configured production site).
	Each entry: key, value, risk, blocks_production (``health`` is not ok on a ``daybox_production`` site with a blocking one)."""
	from daybox_adapter.api import identity

	out = []

	def flag(key, value, risk, blocking=True):
		out.append({"key": key, "value": value, "risk": risk, "blocks_production": blocking})

	if identity.session_compat():
		flag("daybox_session_compat", 1, "no session token or PIN is required")
	if identity.role_approval_compat():
		flag("daybox_role_approval_compat", 1, "a supervisor approves by role, without a second-person token")
	if not enrolment_required():
		flag(ENROLMENT_KEY, "optional", "unenrolled terminals may start sessions")
	if cint(_conf("daybox_pin_max_failures", 5)) > 10:
		flag("daybox_pin_max_failures", cint(frappe.conf.get("daybox_pin_max_failures")), "PIN guessing is not limited")
	if cint(_conf("daybox_session_absolute_s", 50400)) > 86400:
		flag("daybox_session_absolute_s", cint(frappe.conf.get("daybox_session_absolute_s")), "sessions outlive a day")
	if str(frappe.conf.get("daybox_empty_profile_users") or "").strip().lower() == "everyone":
		flag("daybox_empty_profile_users", "everyone", "a POS Profile with no users is open to every cashier")
	for key in ("daybox_cash_movement_supervisor_over_minor", "daybox_return_supervisor_over_minor"):
		v = frappe.conf.get(key)
		if v not in (None, "") and cint(v) == 0:
			flag(key, 0, "never needs a supervisor (an explicit tenant choice)", blocking=False)
	if cint(_conf("daybox_max_body_bytes", MAX_BODY_BYTES)) > 4 * MAX_BODY_BYTES:
		flag("daybox_max_body_bytes", cint(frappe.conf.get("daybox_max_body_bytes")), "oversized requests are accepted")
	store = counter_store_problem()  # R4-05: lockout and rate-limit counters in a Redis that may drop them
	if store:
		flag("daybox_security_redis", "evicting", store, blocking=False)
	return out


def empty_profile_means_everyone() -> bool:
	"""T-CF3: a POS Profile whose ``applicable_for_users`` is empty is open to nobody unless the site explicitly says
	``daybox_empty_profile_users = "everyone"``."""
	return str(frappe.conf.get("daybox_empty_profile_users") or "nobody").strip().lower() == "everyone"


# ---- OI-03: request caps and rate limits -------------------------------------------------------

MAX_BODY_BYTES = 512 * 1024
MAX_STRING = 4000
MAX_LIST = 1000
MAX_DEPTH = 12
LIST_CAPS = {"tenders": 10, "refunds": 10}


def _too(reason, **d):
	fail("ValidationFailed", "The request is too large", reason=reason, **d)


def check_request_shape(args: dict):
	"""Size caps on what a DayBox method received (T-DS3), before any work."""
	max_body = cint(_conf("daybox_max_body_bytes", MAX_BODY_BYTES))
	req = getattr(frappe.local, "request", None)
	if req is not None and cint(getattr(req, "content_length", 0) or 0) > max_body:
		_too("body_too_large", max_bytes=max_body)
	max_str = cint(_conf("daybox_max_string_chars", MAX_STRING))
	count = [0]

	def walk(v, depth, key=None):
		if depth > MAX_DEPTH:
			_too("too_deep", max_depth=MAX_DEPTH)
		if isinstance(v, str):
			if len(v) > max_str:
				# a JSON-in-a-string argument (form posts, in-process callers) is measured by what it holds
				if v[:1] in "[{" and len(v) <= max_body:
					try:
						return walk(json.loads(v), depth, key)
					except ValueError:
						pass
				_too("string_too_long", field=key, max_chars=max_str)
			count[0] += len(v)
		elif isinstance(v, dict):
			for k, x in v.items():
				walk(x, depth + 1, k)
		elif isinstance(v, (list, tuple)):
			cap = LIST_CAPS.get(key, MAX_LIST)
			if len(v) > cap:
				_too("too_many_items", field=key, max_items=cap)
			for x in v:
				walk(x, depth + 1, key)
		if count[0] > max_body:
			_too("body_too_large", max_bytes=max_body)

	for k, v in (args or {}).items():
		walk(v, 0, k)


# Money writes: (calls per window, window seconds) per user. Site config ``daybox_rate_limits`` overrides, e.g.
# {"submit_sale": [60, 60]}; a value of null removes a limit (fail_open_settings does not flag a tighter value).
RATE_LIMITS = {
	"submit_sale": (120, 60), "submit_return": (60, 60), "exchange_submit": (60, 60), "cash_movement": (30, 60), "bill_void": (30, 60),
	"invoice_cancel": (20, 60), "invoice_payment": (60, 60), "session_start": (30, 60), "supervisor_approve": (30, 60),
	# R4-02: the Admin settings unlock checks a PIN like a sign-in
	"admin_unlock": (10, 60),
	# R4-04 / R4-05: the catalogue reads, generous per till (a full load of 45k items at 500 a page is 90 pages)
	"catalogue_delta": (600, 60), "lookup_item": (600, 60), "cart_validate": (300, 60), "catalogue_reconcile": (60, 60),
	"catalogue_wait": (30, 60),
	# R4-09: per manager, called by enrol itself (the wrapper's own call would count every guest caller in one bucket, so
	# this key is not a method name); each new till profile adds a Sales Invoice naming-series option
	"till_profile_by_manager": (20, 3600),
	# the desk "Set DayBox PIN" action, per System Manager (api/pinadmin.py)
	"set_user_pin": (20, 60),
	# omni returns: a company-wide bill look-up by phone or number, per user (keeps a phone scrape across stores slow)
	"return_lookup": (60, 60),
	# one-click desk sign-in from a till (api/desk.py): a PIN check, per caller
	"desk_login_mint": (10, 60),
}


def _limits() -> dict:
	out = dict(RATE_LIMITS)
	extra = frappe.conf.get("daybox_rate_limits")
	if isinstance(extra, dict):
		for k, v in extra.items():
			if v is None:
				out.pop(k, None)
			elif isinstance(v, (list, tuple)) and len(v) == 2:
				out[k] = (cint(v[0]), cint(v[1]))
	return out


def _k(raw) -> str:
	"""A site-scoped Redis key (raw Redis calls below do not prefix keys themselves)."""
	return frappe.cache.make_key(raw)


_COUNTER_CONN: dict = {}  # url -> redis client, per worker process


def counters():
	"""The Redis that holds the security counters (R4-05): the R2-05 PIN attempt reservations, the per-IP PIN lock, the rate-limit
	windows and the long-poll slots. Never the cache Redis: a bench runs it ``allkeys-lru``, so a flood of large cache entries
	(catalogue pages) would evict these counters and reset every lock and limit. ``daybox_security_redis`` (a redis URL) when
	set; else the bench's queue Redis (``redis_queue``, ``noeviction`` in the bench's own config; jobs depend on it not dropping
	keys); the cache only when neither is configured (a test bench without a queue). ``counter_store_problem`` reports a store
	that may evict."""
	url = frappe.conf.get("daybox_security_redis")
	if url:  # a connection failure surfaces at the first command; every caller treats it as "no counter" (the audit tally still applies)
		conn = _COUNTER_CONN.get(url)
		if conn is None:
			import redis

			conn = _COUNTER_CONN[url] = redis.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
		return conn
	if frappe.conf.get("redis_queue"):
		from frappe.utils.background_jobs import get_redis_conn

		return get_redis_conn()
	return frappe.cache


def counter_store_problem():
	"""Why the security counters may be lost (a store that evicts keys under memory pressure), or None. Read-only, best effort."""
	try:
		store = counters()
		if store is frappe.cache:
			return "the security counters share the cache Redis (no redis_queue and no daybox_security_redis)"
		policy = (store.config_get("maxmemory-policy") or {}).get("maxmemory-policy")
		policy = policy.decode() if isinstance(policy, bytes) else policy
		if policy and policy != "noeviction" and not str(policy).startswith("volatile"):
			return f"the security counter Redis evicts any key (maxmemory-policy {policy}); set noeviction or volatile-lru"
	except Exception:  # noqa: BLE001  CONFIG may be disabled on a managed Redis: nothing to report
		return None
	return None


def _bump(key, window) -> int:
	store = counters()
	key = _k(key)
	n = store.incrby(key, 1)
	if n == 1:
		store.expire(key, window)
	return cint(n)


def counter_get(raw) -> int:
	return cint(counters().get(_k(raw)) or 0)


def counter_delete(raw):
	counters().delete(_k(raw))


def counter_delete_matching(raw_pattern):
	store = counters()
	for k in store.scan_iter(match=_k(raw_pattern), count=500):
		store.delete(k)


def over_limit(method: str, user=None):
	"""Count one call of ``method`` against the caller's fixed window; ``(limit, window_s, retry_after_s)`` when it is over,
	else None. None too for a method without a limit and when Redis is unreachable (the per-request locks still protect
	the data)."""
	lim = _limits().get(method)
	if not lim or lim[0] <= 0:
		return None
	limit, window = lim
	user = user or frappe.session.user
	bucket = int(time.time() // window)
	key = f"dbx:rl:{method}:{user}:{bucket}"
	try:
		n = _bump(key, window + 1)
	except Exception:  # noqa: BLE001
		return None
	if n > limit:
		return limit, window, max(1, int((bucket + 1) * window - time.time()) + 1)
	return None


def throttle(method: str, user=None):
	"""Per-user fixed-window limit on ``method`` (RateLimited, retryable after ``retry_after_s``)."""
	over = over_limit(method, user)
	if over:
		limit, window, retry = over
		fail("RateLimited", "Too many requests; wait and retry", method=method, limit=limit, window_s=window, retry_after_s=retry)


IP_MAX_FAILURES = 100
IP_WINDOW_S = 3600


def client_ip():
	"""The caller's address for an HTTP request, None in-process (Frappe takes X-Forwarded-For behind the proxy)."""
	if getattr(frappe.local, "request", None) is None and not getattr(frappe.local, "daybox_test_ip", None):
		return None
	return getattr(frappe.local, "daybox_test_ip", None) or getattr(frappe.local, "request_ip", None)


def _ip_key(ip):
	return f"dbx:pinfail:ip:{ip}"


def ip_locked(ip) -> bool:
	if not ip:
		return False
	try:
		n = counter_get(_ip_key(ip))
	except Exception:  # noqa: BLE001
		return False
	return n >= max(1, cint(_conf("daybox_ip_max_failures", IP_MAX_FAILURES)))


def ip_failed(ip):
	if not ip:
		return
	try:
		_bump(_ip_key(ip), cint(_conf("daybox_ip_window_s", IP_WINDOW_S)))
	except Exception:  # noqa: BLE001
		pass


def ip_clear(ip):
	if ip:
		try:
			counter_delete(_ip_key(ip))
		except Exception:  # noqa: BLE001
			pass


BACKOFF_MAX_FACTOR = 16


def backoff_factor(user) -> int:
	"""Lockout backoff: each lock of ``user`` in the last 24 h (since the user's last successful PIN) doubles the window
	over which failures count, up to 16x. A user who keeps guessing stays locked longer each round."""
	from daybox_adapter.api.identity import AUDIT_DT

	locks = cint(frappe.db.sql(
		f"select count(*) from `tab{AUDIT_DT}` a where a.event='auth.locked' and a.user=%s and a.details like %s "
		"and a.occurred_at > %s "  # site time, as occurred_at is written (not MariaDB's now(): another time zone)
		f"and a.occurred_at > coalesce((select max(r.occurred_at) from `tab{AUDIT_DT}` r where r.event in ('auth.session_start', 'pin.set') "
		"and r.user=%s), '1970-01-01')", (user, '%"crossed": true%', add_to_date(now_datetime(), days=-1), user))[0][0])
	return min(BACKOFF_MAX_FACTOR, 2 ** max(0, locks - 1)) if locks else 1


# ---- OI-04: redaction --------------------------------------------------------------------------

SECRET_KEYS = re.compile(r"(^|_)(pin|pwd|password|passwd|secret|token|api_key|apikey|authorization|auth|cvv|cvc|pan|card_number|"
	r"otp|signature|private_key|webhook_secret|sid)($|_)", re.I)
_TEXT_RULES = [
	(re.compile(r"\bdbx[sa]_[A-Za-z0-9_\-]{8,}"), MASK),  # session and supervisor tokens
	(re.compile(r"(?i)\b(token|bearer|basic)\s+[A-Za-z0-9._~+/=\-]+(:[A-Za-z0-9._~+/=\-]+)?"), r"\1 " + MASK),
	(re.compile(r"""(?ix)(["']?\b[\w-]*(?:pin|pwd|password|secret|token|api_key|authorization|cvv|otp)\b["']?\s*[:=]\s*)
		(["']?)[^"'\s,;}&)]+"""), r"\1\2" + MASK),
]
_DIGITS = re.compile(r"(?<![\d])(?:\d[ -]?){12,18}\d(?![\d])")


def _luhn(d: str) -> bool:
	total = 0
	for i, c in enumerate(reversed(d)):
		n = int(c)
		if i % 2:
			n = n * 2 - 9 if n > 4 else n * 2
		total += n
	return total % 10 == 0


def _pan(m):
	d = re.sub(r"\D", "", m.group(0))
	# 15 to 19 digits: today's card numbers; a 13- or 14-digit run is an EAN-13 or GTIN-14 barcode far more often
	return "****" + d[-4:] if 15 <= len(d) <= 19 and _luhn(d) else m.group(0)


def scrub_text(s):
	"""Mask secrets in free text (tracebacks, messages)."""
	if not isinstance(s, str) or not s:
		return s
	for rx, rep in _TEXT_RULES:
		s = rx.sub(rep, s)
	return _DIGITS.sub(_pan, s)


def _maskable(v) -> bool:
	"""A value under a secret-named key that could carry the secret (a flag such as ``pin_set: true`` stays readable)."""
	if isinstance(v, bool) or v is None or v == "":
		return False
	return isinstance(v, (str, int, float, dict, list, tuple))


def scrub(obj, _depth=0):
	"""A copy of ``obj`` with secret-named keys masked and free text scrubbed."""
	if _depth > 20:
		return MASK
	if isinstance(obj, dict):
		return {k: (MASK if isinstance(k, str) and SECRET_KEYS.search(k) and _maskable(v) else scrub(v, _depth + 1))
			for k, v in obj.items()}
	if isinstance(obj, (list, tuple)):
		return [scrub(v, _depth + 1) for v in obj]
	if isinstance(obj, str):
		return scrub_text(obj)
	return obj


def log_error(title, message=None):
	"""``frappe.log_error`` with nothing secret in the row. Frappe's own call would store the traceback WITH the local
	variables of every frame (``get_traceback(with_context=True)``: a ``pin`` argument in clear) and the request's
	``form_dict`` in ``metadata`` with a blocklist that misses ``pin`` and nested values. Here the traceback is taken without
	locals and scrubbed, the scrubbed request arguments are appended, and ``form_dict`` is swapped for a scrubbed copy
	while the row is built. The row then passes ``logscrub.ScrubbedErrorLog`` like every other (payment references, the
	request's secret values)."""
	from daybox_adapter.api import logscrub

	tb = scrub_text(message) if message else scrub_text(frappe.get_traceback(with_context=False))
	try:
		args = logscrub.scrub(dict(getattr(frappe.local, "daybox_body", None) or {}))
		if args:
			tb += "\n\nrequest arguments (scrubbed):\n" + json.dumps(args, default=str, sort_keys=True)[:4000]
	except Exception:  # noqa: BLE001
		pass
	fd = getattr(frappe.local, "form_dict", None)
	try:
		if fd is not None:
			frappe.local.form_dict = frappe._dict(logscrub.scrub(dict(fd)))
		frappe.log_error(title=scrub_text(title), message=tb, defer_insert=True)
	finally:
		if fd is not None:
			frappe.local.form_dict = fd
