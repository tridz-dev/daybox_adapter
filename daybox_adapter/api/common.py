# SPDX-License-Identifier: GPL-3.0-only
"""Shared helpers: money, meta, roles, named locks, canonical hash."""

import functools
import hashlib
import inspect
import json
import re
import sys
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import erpnext
import frappe
from frappe.utils import cint, flt, get_datetime, now_datetime

from daybox_adapter import __version__
from daybox_adapter.api.errors import fail

CASHIER = "DayBox Cashier"
SUPERVISOR = "DayBox Supervisor"


def legacy(name: str) -> bool:
	"""True when the pre-phase-3 behaviour of one latency optimisation is wanted. Only the parity tests and the
	before/after timing runs set it. It switches the five latency optimisations back, nothing else: the totals and
	row guards, the hook tracing, the table guard and the deploy gate stay on under ``DAYBOX_LEGACY=all`` (review R4-10): ``frappe.flags.daybox_legacy_<name>`` in a process, or the environment
	variable ``DAYBOX_LEGACY`` (comma separated names, or ``all``) for a whole gunicorn. Names: ``smv`` (second
	set_missing_values), ``links`` (link validation), ``elevation`` (insert as Administrator), ``reload`` (reload
	after the insert), ``cache`` (per-request caches)."""
	if frappe.flags.get(f"daybox_legacy_{name}") or frappe.flags.get("daybox_legacy_all"):
		return True
	import os

	env = {x.strip() for x in os.environ.get("DAYBOX_LEGACY", "").split(",") if x.strip()}
	return "all" in env or name in env


def request_cache():
	"""The per-request cache dict (set by the ``api`` wrapper, cleared when the request ends), or None."""
	return getattr(frappe.local, "daybox_cache", None)


def cached(key, compute):
	c = request_cache()
	if c is None or legacy("cache"):
		return compute()
	if key not in c:
		c[key] = compute()
	return c[key]


def precision(currency: str | None = None) -> int:
	"""Minor-unit digits. The currency's own smallest fraction first (0.001 -> 3 for KWD, BHD, OMR; 1 -> 0 for
	JPY), then System Settings.currency_precision, then 2 (review H6: a site-wide precision of 2 must not
	turn KWD into 2 digits)."""
	return cached(("precision", currency), lambda: _precision(currency))


def _precision(currency):
	currency = currency or frappe.db.get_default("currency")
	if currency:
		fraction = frappe.db.get_value("Currency", currency, "smallest_currency_fraction_value")
		if fraction:
			text = format(Decimal(str(fraction)).normalize(), "f")
			return len(text.split(".")[1]) if "." in text else 0
	configured = cint(frappe.db.get_single_value("System Settings", "currency_precision"))
	return configured or 2


def to_minor(value, places: int | None = None) -> int:
	"""Document money -> integer minor units, half away from zero, in Decimal (no float drift)."""
	p = precision() if places is None else places
	d = Decimal(str(value if value is not None else 0)) * (Decimal(10) ** p)
	return int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_money(minor) -> float:
	"""Integer minor units -> document money, ``flt(minor / 10**p, p)``."""
	p = precision()
	return flt(cint(minor) / 10**p, p)


_DIGITS = re.compile(r"^-?\d{1,18}$")
_NUMBER = re.compile(r"^-?\d{1,12}(\.\d{1,6})?$")


def minor(value, field: str, minimum: int | None = 0, maximum: int | None = None) -> int:
	"""Strict integer minor units: int (not bool) or a string of digits. No coercion of 12.7 or 'abc'."""
	if isinstance(value, bool):
		fail("ValidationFailed", f"{field} must be an integer", reason="money", field=field)
	if isinstance(value, str) and _DIGITS.match(value):
		value = int(value)
	if not isinstance(value, int):
		fail("ValidationFailed", f"{field} must be an integer number of minor units", reason="money", field=field)
	if (minimum is not None and value < minimum) or (maximum is not None and value > maximum) or abs(value) > 10**15:
		fail("ValidationFailed", f"{field} is out of range", reason="money_range", field=field)
	return value


def number(value, field: str, minimum=None, maximum=None, exclusive_min=False) -> float:
	"""Strict finite number (quantity, percent): int or float or a plain decimal string, never bool."""
	if isinstance(value, bool) or value is None:
		fail("ValidationFailed", f"{field} must be a number", reason="number", field=field)
	if isinstance(value, str):
		if not _NUMBER.match(value):
			fail("ValidationFailed", f"{field} must be a number", reason="number", field=field)
		value = float(value)
	if not isinstance(value, int | float) or value != value or value in (float("inf"), float("-inf")):
		fail("ValidationFailed", f"{field} must be a number", reason="number", field=field)
	if (minimum is not None and (value <= minimum if exclusive_min else value < minimum)) or (
		maximum is not None and value > maximum
	):
		fail("ValidationFailed", f"{field} is out of range", reason="number_range", field=field)
	return value


def config_version() -> str:
	return cached(("config_version",), _config_version)


def _config_version() -> str:
	parts = [
		str(frappe.db.get_single_value("POS Settings", "modified")),
		str(frappe.db.get_single_value("POS Settings", "invoice_type")),
		str(frappe.db.get_single_value("System Settings", "rounding_method")),
		str(frappe.db.get_single_value("System Settings", "currency_precision")),
	]
	parts += [str(r) for r in frappe.db.get_all("POS Profile", fields=["name", "modified"], as_list=True, order_by="name")]
	parts += [str(r) for r in frappe.db.get_all("Mode of Payment", fields=["name", "modified"], as_list=True, order_by="name")]
	return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def meta() -> dict:
	return {
		"adapter_version": __version__,
		"erpnext_version": erpnext.__version__,
		"config_version": config_version(),
		"server_time": get_datetime(now_datetime()).isoformat(),
	}


def roles() -> set:
	return set(frappe.get_roles())


def require_cashier(supervisor_ok=True, session=True) -> bool:
	"""The caller must hold DayBox Cashier or DayBox Supervisor and, unless the site runs ``daybox_session_compat``, a
	live cashier session token (``X-DayBox-Session``, SESSION_CONTRACT). Returns True for a supervisor (the role: what
	a supervisor may *approve* is decided by ``supervisor_token`` or, in ``daybox_role_approval_compat``, by ``approval``)."""
	if frappe.session.user in (None, "Guest"):
		fail("AuthRequired", "Authentication required")
	r = roles()
	is_sup = SUPERVISOR in r
	if CASHIER not in r and not is_sup:
		fail("PermissionDenied", "DayBox Cashier or DayBox Supervisor role required")
	from daybox_adapter.api import security

	denied = security.denied_caller()
	if denied:  # THREAT_MODEL T-CR3: an admin key pasted into a till never sells
		fail("PermissionDenied", "Administrator and System Manager accounts cannot work a till", reason=denied)
	if session:
		from daybox_adapter.api import identity

		row = identity.require_session()
		if row is not None and row.get("cashier") and row["cashier"] != frappe.session.user:
			# The till key proved the device and the session the person: from here the request is that ERPNext user's (owner,
			# approvals, shift gates, audit), and the user's own roles decide what they may do.
			identity.check_person(row, row["cashier"])  # R2-01: enabled, still holds a DayBox role, still on the roster
			frappe.set_user(row["cashier"])
			frappe.local.daybox_till_user = row.user
			r = roles()
			is_sup = SUPERVISOR in r
			if CASHIER not in r and not is_sup:
				fail("PermissionDenied", "DayBox Cashier or DayBox Supervisor role required")
			denied = security.denied_caller()
			if denied:
				fail("PermissionDenied", "Administrator and System Manager accounts cannot work a till", reason=denied)
	return is_sup


def acting_cashier() -> str:
	"""The person at the till. An enrolled till signs a named ERPNext user in and ``require_cashier`` makes the request theirs,
	so this is the session user; ``daybox_till_user`` (set then) names the device key."""
	return frappe.session.user


def is_supervisor() -> bool:
	return SUPERVISOR in roles()


def require_sales_invoice_mode():
	if frappe.db.get_single_value("POS Settings", "invoice_type") != "Sales Invoice":
		fail(
			"ValidationFailed",
			"POS Settings.invoice_type must be Sales Invoice for the DayBox adapter",
			reason="invoice_mode",
		)


def profile_for_user(pos_profile: str):
	"""Own access rule (elevation): profile exists, enabled, user listed (or list empty)."""
	if not pos_profile or not frappe.db.exists("POS Profile", pos_profile):
		fail("ProfileAccessDenied", f"POS Profile {pos_profile} not found", pos_profile=pos_profile)
	profile = frappe.get_cached_doc("POS Profile", pos_profile)
	if profile.disabled:
		fail("ProfileAccessDenied", f"POS Profile {pos_profile} is disabled", pos_profile=pos_profile)
	users = [r.user for r in profile.get("applicable_for_users") or [] if r.user]
	if users and frappe.session.user not in users:  # no supervisor bypass: a supervisor is assigned like anyone (review H4)
		fail("ProfileAccessDenied", "User is not assigned to this POS Profile", pos_profile=pos_profile)
	if not users:
		from daybox_adapter.api import security

		if not security.empty_profile_means_everyone():  # P0-7 / T-CF3: an emptied user list opens the profile to nobody
			fail("ProfileAccessDenied", "This POS Profile lists no users; assign the till or cashier to it", pos_profile=pos_profile,
				reason="no_users")
	return profile


# ---- named locks (MariaDB GET_LOCK, doc 22 section 4.11) -------------------------------------


def lock_name(request_id: str) -> str:
	return f"dbx:{frappe.local.site}:{request_id}"  # GET_LOCK is server wide: two sites on one MariaDB must not share a request id (R2-11)


def acquire_lock(name: str) -> bool:
	"""Take the request's named lock. Past it the request is doing its work: the error wall no longer reads a
	KeyError/TypeError/... as malformed input (review finding 3)."""
	got = cint(frappe.db.sql("select get_lock(%s, 0)", (name,))[0][0]) == 1
	if got:
		frappe.local.daybox_stage = "work"
	return got


def release_lock(name: str):
	frappe.db.sql("select release_lock(%s)", (name,))


def _release_held_locks():
	"""Named locks a request took to hold until its end (``cardbatch.lock_references``, R4-06): released when the outermost
	DayBox method returns. A request leaving with an exception is rolled back first, so a waiter never reads its uncommitted rows."""
	held = getattr(frappe.local, "daybox_held_locks", None)
	if not held:
		return
	frappe.local.daybox_held_locks = []
	try:
		if sys.exc_info()[0] is not None:
			frappe.db.rollback()
		for name in held:
			release_lock(name)
	except Exception:  # noqa: BLE001  a lost connection frees its locks itself
		pass


def lock_in_use(name: str) -> bool:
	return frappe.db.sql("select is_used_lock(%s)", (name,))[0][0] is not None


def end_snapshot():
	"""Drop the REPEATABLE READ snapshot (read-only so far) so the next read sees committed data."""
	frappe.db.rollback()


# ---- idempotency ------------------------------------------------------------------------------


def canonical_json(x) -> str:
	"""The canonical form daybox-core and this adapter share (CHANGES.md D15, golden vectors in
	``docs/research/erpnext-v16/benchmarks/golden/payload_hash_vectors.json``): Python
	``json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`` over integer-only numbers,
	no Unicode normalisation. Nulls are kept (``"reference":null``)."""
	return json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha_hex(text: str) -> str:
	return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strip_hash_prefix(h) -> str:
	h = str(h or "")
	return h[7:] if h.startswith("sha256:") else h


def qty_milli(qty) -> int:
	if isinstance(qty, bool) or qty is None:
		fail("ValidationFailed", "qty must be a number", reason="number", field="qty")
	try:
		return int((Decimal(str(qty)) * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP))
	except ArithmeticError:
		fail("ValidationFailed", "qty must be a number", reason="number", field="qty")


def payload_object(opening_entry, cart, tenders, expected_total_minor, customer=None, effects=None, ext_refs=None,
	list_rate=None) -> dict:
	"""The object daybox-core hashes (``SaleRequest::canonical_json``) rebuilt from the wire request.

	shift_id = opening_entry; lines carry qty_milli, list_rate_minor (the wire ``rate_minor`` when sent,
	else ``list_rate(line)`` = the catalogue price the client cached), discount kind and value in basis
	points or minor units; the bill discount is one kind and one value; tenders use the mode name, the
	amount the customer handed over (``tendered_minor`` when sent, else ``amount_minor``) and the
	reference. Nulls are kept, as in the golden vectors. See DEVIATIONS.md 13."""
	lines = []
	for ln in cart.get("lines") or []:
		pct, amt = ln.get("discount_pct"), ln.get("discount_amount_minor")
		if pct not in (None, 0) and amt not in (None, 0):
			fail("ValidationFailed", "send a percent or an amount discount on a line, not both", reason="discount",
				line_id=ln.get("line_id"))
		if pct not in (None, 0):
			kind, value = "percent_bp", int((Decimal(str(pct)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
		elif amt not in (None, 0):
			kind, value = "amount_minor", amt
		else:
			kind, value = "none", 0
		# the list price the client hashed (``list_rate_minor``); the older wire sent it as ``rate_minor`` when it
		# differed from the cached one; failing both, the catalogue price the client most likely cached
		rate = ln.get("list_rate_minor")
		if rate is None:
			rate = ln.get("rate_minor")
		if rate is None and list_rate is not None:
			rate = list_rate(ln)
		lines.append({"item_code": ln.get("item_code"), "qty_milli": qty_milli(ln.get("qty")), "list_rate_minor": rate,
			"discount_kind": kind, "discount_value": value})
	bpct, bamt = cart.get("additional_discount_pct"), cart.get("additional_discount_amount_minor")
	if bpct not in (None, 0):
		bkind = "percent_on_net_bp" if cart.get("apply_discount_on") == "Net Total" else "percent_on_grand_bp"
		bvalue = int((Decimal(str(bpct)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
	elif bamt not in (None, 0):
		bkind, bvalue = "amount_minor", bamt
	else:
		bkind, bvalue = "none", 0
	tl = []
	for t in tenders or []:
		tl.append({"mode": t.get("mode_of_payment") or ("credit_note" if t.get("credit_note") else None),
			"amount_minor": t.get("tendered_minor") if t.get("tendered_minor") is not None else t.get("amount_minor"),
			"reference": t.get("reference_no")})
	return {
		"shift_id": opening_entry, "lines": lines, "bill_discount_kind": bkind, "bill_discount_value": bvalue,
		"tenders": tl, "expected_total_minor": expected_total_minor, "customer": customer,
		"effects": effects or [], "ext_refs": ext_refs or {},
	}


def check_client_hash(sent, obj: dict):
	"""A client's ``payload_hash`` (optional on keyed writes other than sales and returns) must equal the
	server's hash of the same request object, else ValidationFailed reason=payload_hash_mismatch."""
	if sent in (None, ""):
		return
	server = payload_hash(obj)
	if strip_hash_prefix(sent) != server:
		fail("ValidationFailed", "payload_hash does not match the request", reason="payload_hash_mismatch",
			server_payload_hash=f"sha256:{server}")


def payload_hash(obj: dict) -> str:
	"""sha256 hex over the canonical JSON. The wire form is ``sha256:<hex>``."""
	return sha_hex(canonical_json(obj))


# The wire hash (doc 22 section 1.1, review N1): the hash of the request body the adapter received, minus
# ``request_id`` and ``payload_hash`` (top level) and ``supervisor_token`` (any depth). Omitted fields stay omitted,
# nulls the client sent stay null, integral floats are integers (``2.0`` -> ``2``), then ``canonical_json``.
WIRE_HASH_EXCLUDED_TOP = ("request_id", "payload_hash")
WIRE_HASH_EXCLUDED_ANY = ("supervisor_token",)


def _wire_norm(x, top=False):
	if isinstance(x, dict):
		return {k: _wire_norm(v) for k, v in x.items()
			if not (top and k in WIRE_HASH_EXCLUDED_TOP) and k not in WIRE_HASH_EXCLUDED_ANY}
	if isinstance(x, (list, tuple)):
		return [_wire_norm(v) for v in x]
	if isinstance(x, float) and x.is_integer() and abs(x) < 1e15:
		return int(x)
	return x


def wire_canonical_json(body: dict) -> str:
	"""Canonical JSON of the wire request body as received (see ``WIRE_HASH_EXCLUDED_*``)."""
	return canonical_json(_wire_norm(body, top=True))


def wire_payload_hash(body: dict) -> str:
	"""sha256 hex of ``wire_canonical_json(body)``; the wire form of a client value is ``sha256:<hex>``."""
	return sha_hex(wire_canonical_json(body))


def received_body() -> dict:
	"""The request body as the adapter received it, for the wire hash. Over HTTP that is ``form_dict`` (the whole
	JSON body, minus Frappe's ``cmd``); in-process the arguments the caller passed (the ``api`` wrapper records
	them, defaults not passed stay omitted)."""
	req = getattr(frappe.local, "request", None)
	if req is not None and getattr(req, "method", None) in ("POST", "PUT", "PATCH"):
		# Over HTTP the body is hashed as it was sent (review D7): the JSON document itself, not Frappe's merge of it with
		# the query string, and not the arguments the wrapper bound (an unknown key would be missing there). Anything but
		# JSON would reach the methods as strings (a form-encoded cart is one), so a keyed write refuses it.
		body = req.get_json(silent=True) if req.mimetype == "application/json" else None
		if not isinstance(body, dict):
			fail("ValidationFailed", "The request body must be a JSON object (Content-Type: application/json)", reason="content_type")
		return dict(body)
	fd = frappe.local.form_dict
	if fd and fd.get("cmd"):
		return {k: v for k, v in fd.items() if k != "cmd"}
	return dict(getattr(frappe.local, "daybox_body", None) or {})


def request_hash() -> str:
	"""sha256 hex of the request being served (doc 22 section 1.1)."""
	return wire_payload_hash(received_body())


def check_wire_hash(sent):
	"""A client's optional ``payload_hash`` must equal the wire hash of the request, else ValidationFailed
	reason=payload_hash_mismatch. Used by the keyed writes whose hash is optional (shift_open, shift_close,
	customer_create, send_bill)."""
	if sent in (None, ""):
		return
	server = request_hash()
	if strip_hash_prefix(sent) != server:
		fail("ValidationFailed", "payload_hash does not match the request", reason="payload_hash_mismatch",
			server_payload_hash=f"sha256:{server}")


def parse(value):
	if isinstance(value, str):
		try:
			return json.loads(value)
		except ValueError:
			fail("ValidationFailed", "Malformed JSON argument", reason="json")
	return value


def check_request_id(request_id):
	import uuid

	try:
		uuid.UUID(str(request_id))
	except Exception:
		fail("ValidationFailed", "request_id must be a UUID", reason="request_id")
	return str(request_id)


class elevated:
	"""Run native ERPNext helpers that check *user* permissions (e.g. ``get_party_account`` ->
	``check_account_permission``) as Administrator, then restore the caller's whole session state
	(``frappe.set_user`` also replaces session.sid, session.data, form_dict, caches and role
	permissions). Keep the block as small as possible: the document is still stamped as the cashier
	so ``owner`` and ``modified_by`` stay the cashier (the POS Closing Entry matches by owner)."""

	_ATTRS = ("cache", "form_dict", "jenv_restricted", "jenv_unrestricted", "role_permissions",
		"new_doc_templates", "user_perms")

	def __enter__(self):
		loc = frappe.local
		self.user = frappe.session.user
		self.sid = loc.session.sid
		self.data = loc.session.data
		self.saved = {a: getattr(loc, a, None) for a in self._ATTRS}
		frappe.set_user("Administrator")

	def __exit__(self, *exc):
		loc = frappe.local
		loc.session.user = self.user
		loc.session.sid = self.sid
		loc.session.data = self.data
		for a, v in self.saved.items():
			setattr(loc, a, v)
		return False


def stamp(doc, user: str):
	"""Pre-set owner/modified_by/creation/modified so a document inserted while elevated still
	belongs to ``user`` (Frappe keeps them when ``flags.keep_user_and_timestamp`` is set). The child rows
	get the same stamp: with the flag set Frappe does not copy it to them, and they would otherwise end up
	owned by whoever the session was at insert time (review N7)."""
	now = now_datetime()
	doc.owner = doc.modified_by = user
	doc.creation = doc.modified = now
	doc.flags.keep_user_and_timestamp = True
	for child in doc.get_all_children():
		child.owner = child.modified_by = user
		child.creation = child.modified = now


def stamp_ledgers(doctype: str, name: str, user: str):
	"""Put ``user`` on the owner and modified_by of the ledger rows a voucher posted (GL Entry, Stock Ledger
	Entry, Payment Ledger Entry). They are written by ERPNext's ``on_submit`` as whoever the session is at that
	moment (Administrator while elevated, or the supervisor who approved on a cashier's shift), and the
	per-cashier audit trail needs the cashier (review N7). Two indexed UPDATEs per table, only rows that differ."""
	for dt in ("GL Entry", "Stock Ledger Entry", "Payment Ledger Entry"):
		frappe.db.sql(
			f"update `tab{dt}` set owner=%s, modified_by=%s where voucher_type=%s and voucher_no=%s and (owner<>%s or modified_by<>%s)",
			(user, user, doctype, name, user, user))


def stamp_credit_rows(invoice: str, user: str):
	"""A credit note applied as a tender posts a Journal Entry (credit note reconciliation) with its GL and Payment Ledger
	Entry rows, as Administrator. They reference the new invoice; they belong to the cashier too (review D4). Returns the
	Journal Entry names."""
	names = frappe.db.sql_list("select distinct parent from `tabJournal Entry Account` where reference_type='Sales Invoice' "
		"and reference_name=%s", (invoice,))
	for je in names:
		frappe.db.sql("update `tabJournal Entry` set owner=%s, modified_by=%s where name=%s", (user, user, je))
		frappe.db.sql("update `tabJournal Entry Account` set owner=%s, modified_by=%s where parent=%s", (user, user, je))
		stamp_ledgers("Journal Entry", je, user)
	return names


def approval(shift_user: str, is_sup: bool):
	"""Who approves a supervisor-only branch (review N2, H4). A supervisor on **another** cashier's shift is a
	second person: returns ``frappe.session.user`` (the document is stamped to ``shift_user``). The shift's own
	user, supervisor or not, is not: returns None, and the branch is refused with SupervisorRequired
	(``reason=self_approval`` for a supervisor, who must ask another one)."""
	from daybox_adapter.api import identity

	if frappe.session.user != shift_user and is_sup and identity.role_approval_compat():
		return frappe.session.user
	return None


def supervisor_required(is_sup: bool, message: str, **details):
	"""SupervisorRequired for a branch that needs a second person. A supervisor on their own shift is told to
	ask another supervisor (``reason=self_approval``)."""
	if is_sup and "reason" not in details:
		details["reason"] = "self_approval"
		message += "; a supervisor cannot approve on their own shift, ask another supervisor"
	fail("SupervisorRequired", message, **details)


# ---- request lock helper, config, indexes -----------------------------------------------------

from contextlib import contextmanager  # noqa: E402


@contextmanager
def request_lock(request_id: str):
	"""Named lock ``dbx:<request_id>`` for the whole request; a second holder gets DuplicateInFlight.

	On an exception the transaction is rolled back *before* the lock is released (review finding 9): a replay of the same
	request_id that takes the lock in between must not see, or wait on, the uncommitted rows of this attempt. Entering the
	lock also ends the argument-parsing stage of the error wall (finding 3)."""
	name = lock_name(request_id)
	if not acquire_lock(name):
		fail("DuplicateInFlight", "A request with this id is already running", request_id=request_id)
	try:
		end_snapshot()
		yield
	except BaseException:
		frappe.db.rollback()
		raise
	finally:
		release_lock(name)


def begin_read_committed():
	"""Start a fresh transaction at READ COMMITTED.

	REPEATABLE READ pins the snapshot at the first consistent read; a sale that waits on a Bin row
	lock held by a concurrent sale would then validate stock against stale data after the winner
	committed. At READ COMMITTED every statement sees what is committed when it runs. Only used by
	the sale and return paths, right after the named lock is taken (nothing is held yet)."""
	if frappe.flags.get("daybox_isolation_rr"):  # test hook: the old REPEATABLE READ behaviour, to show what changed
		end_snapshot()
		return
	frappe.db.sql("rollback")
	frappe.db.sql("set transaction isolation level read committed")
	frappe.db.sql("start transaction")


def require_naming_series() -> bool:
	"""Site flag ``daybox_require_naming_series`` (default on): a POS Profile must name its own Sales Invoice
	series before a shift opens on it (review M7, phase 3)."""
	v = frappe.conf.get("daybox_require_naming_series")
	return True if v in (None, "") else bool(cint(v))


def loyalty_provider() -> str:
	"""Loyalty provider of this site (one per site and company, review D3). Default: ERPNext native."""
	return frappe.conf.get("daybox_loyalty_provider") or "erpnext_native"


def clear_native_loyalty(doc):
	"""For a non-native provider: no native earn on the invoice or its returns (review D3).

	``loyalty_program`` is cleared (that is what native earn, return re-earn and cancel reversal key
	on) and ``dont_create_loyalty_points`` is set (covers submit on the invoice itself)."""
	if loyalty_provider() != "erpnext_native":
		_clear_loyalty_fields(doc)


def _clear_loyalty_fields(doc):
	doc.loyalty_program = ""
	doc.dont_create_loyalty_points = 1
	doc.redeem_loyalty_points = 0
	doc.loyalty_points = 0
	doc.loyalty_amount = 0


def insert_submitted(doc, actor: str | None = None):
	"""Insert ``doc`` as a submitted document stamped to the cashier. For a non-native loyalty
	provider the invoice is inserted as a draft and submitted after ``loyalty_program`` is cleared:
	Frappe re-fetches ``loyalty_program`` from the customer on every validation of a new document, and
	native earn, return re-earn and cancel reversal all key on that field (review D3). A submit of an
	existing document does not re-fetch.

	Latency (each undone by ``legacy(name)``): the adapter has already run ``set_missing_values`` on the
	cart, so the one ``validate`` runs again is skipped (``smv``, about 0.45 s); every link is either the
	profile's or validated by the build, so link validation is skipped (``links``, about 0.2 s); the insert
	runs as the session user, not Administrator, unless the sale touches loyalty or a coupon (``elevation``;
	``debit_to`` is already set so no native helper asks for Account permission, review N7). ``actor`` is the user the ledger rows are stamped to."""
	doc.flags.ignore_permissions = True
	opt = optimisations(doc)
	if opt["smv"]:
		doc.set_missing_values = lambda *a, **k: None
		_fill_what_validate_would(doc)
	if opt["links"]:
		doc.flags.ignore_links = True
	# the insert as the cashier is only safe together with the skipped validate-time set_missing_values (which asks
	# for Account permission): the legacy smv path therefore also inserts elevated (review D3)
	elevate = legacy("elevation") or legacy("smv") or needs_elevation(doc)
	ctx = elevated if elevate else _nothing
	if loyalty_provider() == "erpnext_native":
		if (opt["smv"] or opt["links"]) and not doc.get("loyalty_program") and doc.get("customer"):
			# the customer's programme is copied by the validate-time set_missing_values and by link validation (fetch_from),
			# both skipped by an optimisation; native earn, and the native return hook (redeemed points back, re-earn), key on it
			doc.loyalty_program = frappe.db.get_value("Customer", doc.customer, "loyalty_program") or None
		doc.docstatus = 1
		with ctx(), trace_hooks(doc):
			doc.insert()
	else:
		doc.docstatus = 0
		with ctx(), trace_hooks(doc):
			doc.insert()
			_clear_loyalty_fields(doc)
			frappe.db.set_value(doc.doctype, doc.name, {"loyalty_program": "", "dont_create_loyalty_points": 1,
				"redeem_loyalty_points": 0, "loyalty_points": 0, "loyalty_amount": 0}, update_modified=False)
			doc.flags.ignore_permissions = True
			doc.submit()
	# a submitted return/credit note keeps the status validate computed before submit ("Draft"); the native
	# on_submit recomputes it only for some flows, so recompute it once here from the stored document
	doc.set_status(update=True, update_modified=False)
	if opt["smv"]:
		_link_pricing_rule_rows(doc)
	if actor and (elevate or frappe.session.user != actor):
		stamp_ledgers(doc.doctype, doc.name, actor)


def _row_rules(row) -> list:
	"""The rule names a document row carries in ``pricing_rules`` (a JSON list, or a bare name in older data)."""
	raw = row.get("pricing_rules")
	if not raw:
		return []
	try:
		v = json.loads(raw) if isinstance(raw, str) else raw
	except ValueError:
		return [str(raw)]
	return [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _link_pricing_rule_rows(doc):
	"""After the insert: the rule rows (created by validate) point at the item row they priced, as the skipped
	validate-time ``set_missing_values`` would have set it. A rule row is matched to an item row by the rule's exact
	name in the row's rule list and by the item code; every item row is used once per rule, so a rule that priced two
	lines links each of its rows to its own line, and ``PRLE-0001`` never matches a row of ``PRLE-00012`` (review D5)."""
	used = set()
	items = doc.get("items") or []
	for pr in doc.get("pricing_rules") or []:
		if pr.get("child_docname") or not pr.get("pricing_rule"):
			continue
		for it in items:
			if (pr.pricing_rule, it.name) in used or pr.pricing_rule not in _row_rules(it):
				continue
			if pr.get("item_code") and it.get("item_code") != pr.item_code:
				continue
			used.add((pr.pricing_rule, it.name))
			pr.child_docname = it.name
			frappe.db.set_value("Pricing Rule Detail", pr.name, "child_docname", it.name, update_modified=False)
			break


def _fill_what_validate_would(doc):
	"""What the skipped validate-time ``set_missing_values`` would still fill on a POS sale and a report or a later
	status check reads: the invoice's due date (``get_due_date``, the customer's terms). Empty-vs-null text fields (row
	image, description, tax_category) differ only in being NULL and are treated as equal by the parity corpus."""
	if not doc.get("due_date") and doc.get("customer"):
		from erpnext.accounts.party import get_due_date

		doc.due_date = get_due_date(doc.posting_date, "Customer", doc.customer, doc.company, template_name=doc.get("payment_terms_template"))


def needs_elevation(doc) -> bool:
	"""Does inserting this invoice touch something the cashier has no permission on? Native loyalty earn, redemption
	and reversal read and write Customer and Loyalty documents as the session user, and a coupon updates the Coupon
	Code. Those sales (an enrolled customer, a coupon, a return of such a sale) are inserted as Administrator and
	stamped to the cashier afterwards; every other sale, the walk-in majority, runs as the cashier (review N7)."""
	return bool(doc.get("loyalty_program") or doc.get("coupon_code") or cint(doc.get("redeem_loyalty_points"))
		or frappe.db.get_value("Customer", doc.customer, "loyalty_program") or foreign_hooks(doc.doctype))


CORE_APPS = ("erpnext.", "frappe.", "daybox_adapter.")


def foreign_hooks(doctype: str = "Sales Invoice") -> list:
	"""Dotted paths of the ``doc_events`` handlers of apps other than Frappe, ERPNext and this adapter that fire on
	``doctype`` (or on ``*``). Their code is unknown to the adapter: it runs them as the legacy path did (elevated, then
	stamped to the cashier), keeps link validation when they could rely on ``fetch_from`` and guards the totals around
	them (review D1, D3)."""
	return cached(("foreign_hooks", doctype), lambda: _foreign_hooks(doctype))


OVERRIDE_PREFIX = "override_doctype_class:"


def class_overridden(doctype: str = "Sales Invoice") -> list:
	"""Dotted paths of classes another app registers for ``doctype`` through ``override_doctype_class`` (review R4-3).
	The controller is then not ERPNext's: its ``set_missing_values``, ``validate`` and permission calls are unknown."""
	return cached(("class_overridden", doctype), lambda: _class_overridden(doctype))


def _class_overridden(doctype):
	out = []
	for h in (frappe.get_hooks("override_doctype_class") or {}).get(doctype) or []:
		if isinstance(h, str) and not h.startswith(CORE_APPS) and h not in out:
			out.append(h)
	return out


def optimisations(doc) -> dict:
	"""Which latency optimisations apply to this insert: ``smv`` (skip the second ``set_missing_values``) and ``links`` (skip
	link validation). An app that overrides the document's class keeps both off (review R4-3)."""
	own = not class_overridden(doc.doctype)
	return {"smv": own and not legacy("smv"), "links": own and not legacy("links") and links_skippable(doc)}


def _foreign_hooks(doctype):
	out = [OVERRIDE_PREFIX + h for h in class_overridden(doctype)]
	events = frappe.get_doc_hooks()
	for dt in (doctype, "*"):
		for handlers in (events.get(dt) or {}).values():
			for h in handlers:
				if isinstance(h, str) and not h.startswith(CORE_APPS) and h not in out:
					out.append(h)
	return out


FETCH_DOCTYPES = ("Sales Invoice", "Sales Invoice Item", "Sales Invoice Payment", "Sales Taxes and Charges")


def links_skippable(doc=None) -> bool:
	"""May link validation be skipped on the insert? Frappe's ``_validate_links`` also fills ``fetch_from`` fields, and the
	first ``set_missing_values`` of the build knows only ERPNext's own. A Custom Field, or a Property Setter, with ``fetch_from`` on the invoice
	or one of its child tables (another app's) keeps link validation on (review D3)."""
	return cached(("links_skippable",), lambda: not (
		frappe.db.exists("Custom Field", {"dt": ["in", list(FETCH_DOCTYPES)], "fetch_from": ["is", "set"]})
		or frappe.db.exists("Property Setter", {"doc_type": ["in", list(FETCH_DOCTYPES)], "property": "fetch_from", "value": ["is", "set"]})))


def _total_state(doc):
	rows = tuple((r.get("item_code"), r.get("qty"), r.get("rate"), r.get("price_list_rate"), r.get("discount_percentage"), r.get("amount"))
		for r in doc.get("items") or [])
	return (doc.get("grand_total"), doc.get("rounded_total"), doc.get("net_total"), doc.get("discount_amount"), rows)


_tracing = False


@contextmanager
def trace_hooks(doc):
	"""While the invoice is inserted, remember which other-app ``doc_events`` handler changed the totals or a row price
	(``doc.flags.daybox_hook_changes``, dotted paths). The totals guard names them in its error. Nothing is patched
	when no other app hooks the document."""
	global _tracing
	names = foreign_hooks(doc.doctype)
	if not names:
		yield
		return
	if not _tracing:  # one process-wide wrapper that only acts for a request that asked for it
		real = frappe.get_attr

		def get_attr(method_string):
			fn = real(method_string)
			trace = getattr(frappe.local, "daybox_hook_trace", None)
			if trace is None or method_string not in trace["names"] or not callable(fn):
				return fn

			@functools.wraps(fn)
			def traced(d, *a, **k):
				before = _total_state(d)
				out = fn(d, *a, **k)
				if _total_state(d) != before and method_string not in trace["changes"]:
					trace["changes"].append(method_string)
				return out

			return traced

		frappe.get_attr = get_attr
		_tracing = True
	changes = doc.flags.daybox_hook_changes = []
	frappe.local.daybox_hook_trace = {"names": set(names), "changes": changes}
	try:
		yield
	finally:
		frappe.local.daybox_hook_trace = None


GUARD_STAGES = ("before_save", "before_submit", "after_insert", "on_update", "on_submit")


def row_signature(doc) -> list:
	"""What the till was quoted per row: ``(item_code, qty, is_free_item, uom, warehouse)``, sorted, so a hook that adds,
	removes or changes a row (a free item at rate 0 leaves every total alone) is seen (review R4-1)."""
	return sorted((str(r.get("item_code")), round(flt(r.get("qty")), 6), cint(r.get("is_free_item")), str(r.get("uom") or ""),
		str(r.get("warehouse") or "")) for r in doc.get("items") or [])


def install_guard(doc, check):
	"""Run ``check(doc, stage)`` at the start of ``before_save``, ``before_submit``, ``after_insert``, ``on_update`` and
	``on_submit`` of this one document (Frappe's insert runs them in that order, see DEVIATIONS 61).
	Every other app's ``validate`` hook has run by ``before_save``/``before_submit`` and the hooks of ``before_submit``
	and ``on_submit`` run after the controller method, so the check refuses a total another app changed before any
	of those hooks fires (review D1, D2). Instance attributes: ``run_method`` resolves them first."""
	for stage in GUARD_STAGES:
		def make(stage=stage, orig=getattr(doc, stage, None)):
			def inner(*a, **k):
				check(doc, stage)
				return orig(*a, **k) if orig else None

			return inner

		setattr(doc, stage, make())


def hook_names(doc) -> dict:
	"""For an error body: the handlers seen changing the totals, and every other-app handler of the document."""
	return {"hooks": list(doc.flags.get("daybox_hook_changes") or []), "candidate_hooks": foreign_hooks(doc.doctype)}


PRICING_ENGINES = ("daybox", "erpnext")
REPRICING_APPS_DEFAULT = ("disco",)


def external_pricing_engine(profile) -> str:
	"""Per-profile ``daybox_external_pricing_engine``: ``daybox`` (default, DayBox owns the final total) or ``erpnext``
	(other apps' hooks may price; the totals guard compares after)."""
	v = (profile.get("daybox_external_pricing_engine") if profile else None) or "daybox"
	return v if v in PRICING_ENGINES else "daybox"


def repricing_apps() -> list:
	"""Installed apps known to re-price a Sales Invoice in validate: site config ``daybox_repricing_apps`` (default
	``["disco"]``) plus every app whose hooks carry ``daybox_reprices_sales_invoice``."""
	names = list(frappe.conf.get("daybox_repricing_apps") or REPRICING_APPS_DEFAULT)
	for app in frappe.get_installed_apps():
		if frappe.get_hooks("daybox_reprices_sales_invoice", app_name=app) and app not in names:
			names.append(app)
	return [a for a in names if a in frappe.get_installed_apps()]


def check_pricing_engine(profile):
	"""Bootstrap refusal (``daybox`` engine): an installed app that re-prices Sales Invoices on validate would change
	every sale after the client priced it. Say which app and the two ways out."""
	if external_pricing_engine(profile) != "daybox":
		return
	hooked = [h for h in foreign_hooks("Sales Invoice") if h.split(":")[-1].split(".")[0] in repricing_apps()]
	if hooked:
		fail("ValidationFailed", "An installed app re-prices Sales Invoices on validate, so DayBox cannot own the final total: "
			"set the POS Profile's external_pricing_engine to 'erpnext' or remove the app's Sales Invoice hooks",
			reason="external_pricing_engine", pos_profile=profile.name, apps=sorted({h.split(":")[-1].split(".")[0] for h in hooked}), hooks=hooked,
			external_pricing_engine="daybox")


class _nothing:
	def __enter__(self):
		return self

	def __exit__(self, *exc):
		return False


REQUIRED_DOCTYPES = ("DayBox Return Attempt", "DayBox Payment Attempt", "DayBox Cash Movement", "DayBox Extension Commit", "DayBox Bill Send",
	"DayBox Cashier PIN", "DayBox Session", "DayBox Approval Token", "DayBox Audit Event")
REQUIRED_CUSTOM_FIELDS = (("Sales Invoice", "daybox_request_id"), ("POS Profile", "daybox_naming_series"),
	("POS Opening Entry", "daybox_checklist"), ("POS Closing Entry", "daybox_checklist"), ("Sales Invoice Item", "daybox_line_ref"))


def deploy_gate() -> dict:
	"""Has ``bench migrate`` run for this version of the app? A site that has not migrated lacks DocTypes and columns the
	methods read, and ``find_sale`` and the returns would fail on them. ``health`` reports it (``ok`` is false while
	``migrated`` is false), so a deploy checks it before it sends a till to the site (review D10)."""
	import os

	missing = [d for d in REQUIRED_DOCTYPES if not frappe.db.table_exists(d)]
	fields = [f"{dt}.{f}" for dt, f in REQUIRED_CUSTOM_FIELDS if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": f})]
	pending = []
	path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "patches.txt")
	try:
		with open(path) as fh:
			wanted = [ln.strip() for ln in fh if ln.strip() and not ln.startswith("[") and not ln.startswith("#")]
	except OSError:
		wanted = []
	if wanted:
		done = set(frappe.get_all("Patch Log", filters={"patch": ["in", wanted]}, pluck="patch"))
		pending = [p for p in wanted if p not in done]
	return {"migrated": not (missing or fields or pending), "missing_doctypes": missing, "missing_custom_fields": fields, "pending_patches": pending}


def harden_backups(path: str | None = None) -> int:
	"""``bench backup`` and ERPNext's scheduled backups write ``sites/<site>/private/backups`` with mode 644: the database dump
	and the site config backup (database password, encryption key) readable by every user of the host. Directory 0700, files
	0600; returns how many paths were open. Scheduled every 15 minutes (hooks.py); ``tools/daybox_backup.sh harden`` does the
	same from cron for a site whose scheduler is off (a restore turns it off)."""
	import os
	import stat

	path = path or frappe.get_site_path("private", "backups")
	if not os.path.isdir(path):
		return 0
	opened = 0
	for root, dirs, files in os.walk(path):
		for p, want in [(root, 0o700)] + [(os.path.join(root, f), 0o600) for f in files]:
			try:
				st = os.lstat(p)
				if stat.S_ISLNK(st.st_mode):
					continue
				if st.st_mode & 0o077:
					opened += 1
					os.chmod(p, want)
			except OSError:
				continue  # a backup being written or pruned right now: the next run gets it
	return opened


def ensure_indexes():
	"""tabItem.modified (catalogue_delta and catalogue_reconcile page by it) and Bin lookups, plus the keyset and
	change-detection indexes of the catalogue speed layer (catalogue_delta pages, catalogue_version max(modified))."""
	for dt, cols, name in (("Item", ["modified"], "daybox_item_modified"),
		("POS Opening Entry", ["pos_profile", "status", "docstatus"], "daybox_oe_open"),
		("Sales Invoice", ["pos_profile", "owner", "posting_date", "posting_time"], "daybox_si_recent"),
		("Item Price", ["price_list", "modified", "name"], "daybox_ip_pl_modified"),
		("Bin", ["warehouse", "modified", "name"], "daybox_bin_wh_modified")):
		if not frappe.db.sql(f"show index from `tab{dt}` where Key_name = %s", (name,)):
			frappe.db.add_index(dt, cols, index_name=name)
	for dt, name in (("Deleted Document", "daybox_deldoc_modified"), ("Item Group", "daybox_ig_modified")):
		# Frappe already indexes `modified` on most doctypes: add ours only when no index starts with it
		if not frappe.db.sql(f"show index from `tab{dt}` where Column_name = 'modified' and Seq_in_index = 1"):
			frappe.db.add_index(dt, ["modified"], index_name=name)
	# lookup_item's fast path (lane H1): item name prefixes (code prefixes use the primary key, exact barcodes the unique
	# barcode index)
	if not frappe.db.sql("show index from `tabItem` where Column_name = 'item_name' and Seq_in_index = 1"):
		frappe.db.add_index("Item", ["item_name"], index_name="daybox_item_name")
	# R2-07 one open shift per person: a migrate on a site that held two open shifts of one person skipped it; every
	# later migrate tries again (U1-2)
	from daybox_adapter.patches import add_open_shift_user_guard

	if add_open_shift_user_guard.apply() == "skipped_duplicates":
		print("DAYBOX WARNING: one-open-shift-per-person index still missing: "
			f"{add_open_shift_user_guard.describe(add_open_shift_user_guard.duplicates())}. Fix: {add_open_shift_user_guard.FIX}")


def only_digits(s) -> str:
	return "".join(ch for ch in str(s or "") if ch.isdigit())


def iso(v):
	return get_datetime(v).isoformat() if v else None


def open_shift_for_caller(opening_entry=None, pos_profile=None):
	"""The POS Opening Entry name of an explicit shift or of the caller's open shift (or None)."""
	if opening_entry:
		return opening_entry
	filters = {"status": "Open", "docstatus": 1, "user": frappe.session.user}
	if pos_profile:
		filters["pos_profile"] = pos_profile
	return frappe.db.get_value("POS Opening Entry", filters, "name", order_by="period_start_date desc")


# ---- error wall (review H1, M6) ---------------------------------------------------------------


def plain(exc) -> str:
	from frappe.utils import strip_html

	msg = str(exc)
	if not msg and frappe.local.message_log:
		msg = frappe.local.message_log[-1].get("message", "")
	return strip_html(msg)[:500]


def api(fn):
	"""Wrap a whitelisted method so every failure leaves as a DayBox Error body.

	Deadlock, lock timeout and a lost connection -> Unavailable (503, retryable); permission -> PermissionDenied;
	malformed input while the arguments are read -> ValidationFailed ``reason=malformed``; any other unexpected exception
	-> logged, rolled back, ValidationFailed ``reason=internal`` (not retryable: the same request would fail again); any
	non-DayBox exception after the request committed -> Unavailable ``reason=committed`` (replay to read the outcome;
	review finding 3). Frappe's traceback is switched off for the response (the body would otherwise carry server paths)."""
	from json import JSONDecodeError

	from frappe.exceptions import QueryDeadlockError, QueryTimeoutError

	from daybox_adapter.api.errors import DayBoxError

	# parameters declared as text (``str`` / ``str | None``): a list or an object there would reach SQL as a tuple or a
	# dict and fail inside the driver, which the wall would report as a retryable server error (lane ADAPTER-INPUT)
	text_params = {n for n, p in inspect.signature(fn).parameters.items() if p.annotation in (str, str | None)}

	@functools.wraps(fn)
	def inner(*args, **kwargs):
		loc = frappe.local
		outer_state = (getattr(loc, "daybox_stage", None), getattr(loc, "daybox_committed", False))
		loc.daybox_stage, loc.daybox_committed = "parse", False
		db = frappe.local.db  # the object itself (``frappe.db`` is a proxy)
		own_commit = "commit" in db.__dict__
		prior_commit = db.commit

		def tracked_commit(*a, **k):
			# set before COMMIT (a failure inside it leaves the outcome uncertain). A commit made while an exception is being
			# handled records a refusal (e.g. a return attempt after a rolled-back return), not the request's work
			if sys.exc_info()[0] is None:
				loc.daybox_committed = True
			return prior_commit(*a, **k)

		db.commit = tracked_commit
		try:
			return _walled(*args, **kwargs)
		finally:
			if outer_state[0] is None:
				_release_held_locks()
			if db.__dict__.get("commit") is tracked_commit:
				if own_commit:
					db.commit = prior_commit
				else:
					del db.__dict__["commit"]
			loc.daybox_stage = outer_state[0]
			loc.daybox_committed = outer_state[1] or loc.daybox_committed

	def _walled(*args, **kwargs):
		frappe.local.flags.disable_traceback = True
		frappe.local.daybox_cache = {}  # per-request cache (precision, config_version); never outlives the call
		frappe.local.daybox_session_row = None  # the session is looked up again per call (a revoked token must not linger)
		try:  # what the caller sent, for the wire hash (in-process calls have no form_dict)
			frappe.local.daybox_body = dict(inspect.signature(fn).bind_partial(*args, **kwargs).arguments)
		except TypeError:
			frappe.local.daybox_body = dict(kwargs)
		try:
			if frappe._in_request_or_test():
				# Frappe's own type check of the whitelisted arguments, run inside the wall so a wrong type leaves as a DayBox
				# ValidationFailed body, not a bare FrappeTypeError (``inner`` carries no annotations, so the outer check is a no-op)
				from frappe.exceptions import FrappeTypeError
				from frappe.utils.typing_validations import transform_parameter_types

				try:
					args, kwargs = transform_parameter_types(fn, args, kwargs)
				except FrappeTypeError as e:
					fail("ValidationFailed", "An argument has the wrong type", reason="type", detail=str(e).split(" in '")[0][:200])
			for n in text_params:
				v = kwargs.get(n)
				if v is not None and not isinstance(v, str | int | float) or isinstance(v, bool):
					fail("ValidationFailed", f"{n} must be a string", reason="malformed", field=n)
			from daybox_adapter.api import security

			security.check_request_shape(frappe.local.daybox_body)  # T-DS3 size caps, before any work
			security.throttle(fn.__name__)  # per-user limits on money writes (no-op for other methods)
			with money_write_guard(fn.__name__):  # T-DS1 one money write per till at a time, T-DS2 5 s lock wait
				try:
					return _deadlock_retry(fn, args, kwargs)
				except DayBoxError:
					raise
				except Exception as e:
					if frappe.local.daybox_committed:
						_after_commit(e)
					raise
		except DayBoxError:
			raise
		except (QueryDeadlockError, QueryTimeoutError) as e:
			frappe.db.rollback()
			fail("Unavailable", "The database is busy, retry the same request", reason="lock", native_exc=type(e).__name__)
		except frappe.DuplicateEntryError as e:
			# a document name that already exists (naming series counter behind the table, a fixed name reused): the
			# same request would collide again, so it is not the retryable Unavailable; the Error Log names the fix
			frappe.db.rollback()
			doctype, name = (list(e.args) + [None, None])[:2]
			frappe.log_error(title="daybox_adapter duplicate document name",
				message=f"{doctype} {name} already exists. If it is a naming series, set the series current value past "
				"the highest existing number (Naming Series / Document Naming Settings); retrying will not help.")
			fail("ValidationFailed", "A document with this name already exists; the naming series needs attention",
				reason="duplicate_name", doctype=str(doctype or ""), name=str(name or ""), native_exc=type(e).__name__)
		except frappe.TimestampMismatchError as e:
			# another request saved the same document first: the same request, retried, reads the new version
			frappe.db.rollback()
			fail("Unavailable", "The document changed under this request, retry the same request", reason="conflict",
				native_exc=type(e).__name__)
		except frappe.PermissionError as e:
			frappe.db.rollback()
			fail("PermissionDenied", plain(e) or "Permission denied", native_exc=type(e).__name__)
		except frappe.ValidationError as e:
			frappe.db.rollback()
			fail("ValidationFailed", plain(e), native_exc=type(e).__name__)
		except (KeyError, TypeError, ValueError, AttributeError, IndexError, JSONDecodeError, OverflowError, RecursionError,
				InvalidOperation) as e:
			# input-shaped only while the arguments are being read: past the request lock, or once anything was written, the
			# same exception is a server bug and is not the caller's to fix (review finding 3)
			if frappe.local.daybox_stage != "parse" or frappe.db.transaction_writes:
				_internal(e)
			frappe.db.rollback()
			fail("ValidationFailed", "Malformed request", reason="malformed", native_exc=type(e).__name__,
				detail=str(e)[:200])
		except Exception as e:  # noqa: BLE001
			if _transient_db(e):
				frappe.db.rollback()
				fail("Unavailable", "The database is unreachable, retry the same request", reason="db",
					native_exc=type(e).__name__)
			_internal(e)
		finally:
			frappe.local.daybox_cache = None

	inner.__annotations__ = {}  # see the type check above
	return inner


# ---- per-till concurrency and lock wait on money writes (threat model T-DS1, T-DS2; OPEN_ITEMS OI-03) -------------

MONEY_WRITES = frozenset({"submit_sale", "submit_return", "exchange_submit", "cash_movement", "bill_void", "invoice_cancel",
	"invoice_payment", "shift_open", "shift_close"})
MONEY_LOCK_WAIT_S = 5


def _guard_active() -> bool:
	"""Only a real HTTP call is guarded: there ``frappe.session.user`` is the till's own device user (one per terminal,
	authenticated by its key before the adapter runs). In-process callers (bench console, tests, the harness) run as a
	person or Administrator and keep the server's lock wait; a test opts in with ``frappe.local.daybox_test_guard``."""
	return getattr(frappe.local, "request", None) is not None or bool(getattr(frappe.local, "daybox_test_guard", False))


def terminal_lock_name(user: str) -> str:
	return f"dbx:{frappe.local.site}:term:{user}"


@contextmanager
def money_write_guard(method: str):
	"""One money write per till at a time, and a short InnoDB lock wait for it.

	T-DS1: a named lock on the calling till (its device user) taken with no wait; a second money write of the same till
	while one runs is ``Unavailable reason=terminal_busy`` (503, retryable: the till sends the same request again and the
	request id makes it count once). The same request id already running stays ``DuplicateInFlight``. T-DS2: the
	session's ``innodb_lock_wait_timeout`` is ``daybox_money_lock_wait_s`` (default 5) for the call, so a request stuck
	behind the series or Bin row lock frees its web worker after 5 s with ``Unavailable reason=lock`` instead of 50 s;
	the previous value is put back. ``daybox_terminal_concurrency = 0`` switches the till lock off,
	``daybox_money_lock_wait_s = 0`` keeps the server's lock wait."""
	if method not in MONEY_WRITES or not _guard_active() or frappe.session.user in (None, "Guest"):
		yield  # a caller without a key is refused by require_cashier (AuthRequired); it holds no till to serialise
		return
	conf = frappe.conf
	conc = conf.get("daybox_terminal_concurrency")
	lock = terminal_lock_name(frappe.session.user) if (conc is None or cint(conc) > 0) else None
	rid = (getattr(frappe.local, "daybox_body", None) or {}).get("request_id")
	# the request's own lock first (GET_LOCK is re-entrant per connection, so the endpoint's own request lock still
	# succeeds): the same request sent twice stays DuplicateInFlight, never terminal_busy
	held = []
	if lock and isinstance(rid, str) and rid:
		if cint(frappe.db.sql("select get_lock(%s, 0)", (lock_name(rid),))[0][0]) != 1:
			fail("DuplicateInFlight", "A request with this id is already running", request_id=rid)
		held.append(lock_name(rid))
	if lock:
		if cint(frappe.db.sql("select get_lock(%s, 0)", (lock,))[0][0]) != 1:
			for n in held:
				release_lock(n)
			fail("Unavailable", "This till is already sending a sale or another money write; retry the same request",
				reason="terminal_busy", retry_after_s=1)
		held.append(lock)
	wait = conf.get("daybox_money_lock_wait_s")
	wait = MONEY_LOCK_WAIT_S if wait is None else cint(wait)
	prior = None
	try:
		if wait > 0:
			prior = cint(frappe.db.sql("select @@session.innodb_lock_wait_timeout")[0][0])
			frappe.db.sql(f"set session innodb_lock_wait_timeout = {int(wait)}")
		yield
	finally:
		# never mask the call's own error: a lost connection has dropped the session value and the lock already
		undo = [lambda: frappe.db.sql(f"set session innodb_lock_wait_timeout = {int(prior)}")] if prior is not None else []
		undo += [lambda n=n: release_lock(n) for n in reversed(held)]
		for step in undo:
			try:
				step()
			except Exception:  # noqa: BLE001
				pass


DEADLOCK_RETRIES = 2


def retry_deadlock(fn):
	"""Mark a method whose whole transaction is run again, up to ``DEADLOCK_RETRIES`` times, when InnoDB picks it as a
	deadlock victim, before the wall answers ``Unavailable``. Nothing of the victim survives its rollback, so the rerun
	is the same request from scratch (it takes the request_id lock again and replays a winner that committed meanwhile).
	Only for methods whose effects are all in the database (no gateway or printer call before the commit). Why:
	ERPNext's repost check (``future_sle_exists(for_update=True)``) reads Stock Ledger ranges with ``FOR UPDATE`` and
	the optimiser may walk the ``creation`` index, which locks recent rows of other items, so tills selling different
	items can still deadlock (5-till load test, 2026-12-23)."""
	fn.daybox_retry_deadlock = True
	return fn


def _deadlock_retry(fn, args, kwargs):
	import random
	import time

	from frappe.exceptions import QueryDeadlockError

	tries = DEADLOCK_RETRIES if getattr(fn, "daybox_retry_deadlock", False) else 0
	for n in range(tries + 1):
		try:
			return fn(*args, **kwargs)
		except Exception as e:
			deadlock = isinstance(e, QueryDeadlockError) or (_transient_db(e) and bool(e.args) and e.args[0] == 1213)
			if not deadlock or n == tries or frappe.local.daybox_committed:
				raise
			frappe.db.rollback()
			frappe.local.message_log = []
			frappe.local.daybox_cache = {}
			if hasattr(frappe.local, "future_sle"):
				frappe.local.future_sle = {}  # ERPNext's per-request repost cache: filled by the rolled-back attempt
			frappe.local.daybox_deadlock_retries = n + 1
			time.sleep(random.uniform(0.02, 0.08) * (n + 1))  # the winner commits first


# MariaDB errors that a retry of the same request can get past: deadlock, lock wait, a lost or refused connection, a
# killed query, too many connections, a server shutting down
TRANSIENT_DB_ERRNOS = {1205, 1213, 1040, 1053, 1927, 2002, 2003, 2006, 2013, 2055, 4031}


def _transient_db(e) -> bool:
	import pymysql

	return isinstance(e, pymysql.err.OperationalError | pymysql.err.InterfaceError) and (
		isinstance(e, pymysql.err.InterfaceError) or (e.args and e.args[0] in TRANSIENT_DB_ERRNOS))


def _internal(e):
	"""An unexpected exception before anything was committed: rolled back, logged, and refused for good
	(``ValidationFailed`` ``reason=internal``, not retryable) so a client stops polling a request that fails the same way
	every time (review finding 3)."""
	frappe.db.rollback()
	from daybox_adapter.api import security

	security.log_error("daybox_adapter unexpected error")  # scrubbed (THREAT_MODEL T-LG3)
	fail("ValidationFailed", "Unexpected server error, the request was rolled back and was not saved", reason="internal",
		native_exc=type(e).__name__)


def _after_commit(e):
	"""An exception after the request committed some of its work (an after-commit hook, a later step of an endpoint
	that commits more than once): not a refusal. The answer is the retryable ``Unavailable`` ``reason=committed``:
	the client replays the same request_id and reads the saved outcome (review finding 3)."""
	frappe.db.rollback()
	from daybox_adapter.api import security

	security.log_error("daybox_adapter error after commit")
	fail("Unavailable", "The request was saved but its answer failed; replay the same request to read the outcome",
		reason="committed", native_exc=type(e).__name__)


def profile_customer(profile, customer):
	"""The customer of a sale, validated against the POS Profile (review B2): exists, enabled, and in
	the profile's customer groups (with descendants) when the profile restricts them. Blank -> profile
	default. The profile's price list must also be the customer's (no customer or group default list,
	R1 section 2.3: the server would silently swap it)."""
	customer = customer or profile.customer
	if not customer or not frappe.db.exists("Customer", customer):
		fail("ValidationFailed", "Customer not found", reason="customer", customer=customer)
	row = frappe.db.get_value("Customer", customer, ["disabled", "customer_group", "default_price_list"], as_dict=True)
	if row.disabled:
		fail("ValidationFailed", "Customer is disabled", reason="customer", customer=customer)
	groups = [r.customer_group for r in profile.get("customer_groups") or [] if r.customer_group]
	if groups and customer != profile.customer and row.customer_group not in expand_groups("Customer Group", groups):
		fail("ValidationFailed", "Customer group is not allowed on this POS Profile", reason="customer_group",
			customer=customer, customer_group=row.customer_group)
	lists = {row.default_price_list or frappe.db.get_value("Customer Group", row.customer_group, "default_price_list")}
	lists.discard(None)
	lists.discard("")
	if lists and lists != {profile.selling_price_list}:
		fail("ValidationFailed", "Customer or customer group has its own price list; the till price list is the POS Profile's",
			reason="price_list_mismatch", customer=customer, customer_price_lists=sorted(lists),
			profile_price_list=profile.selling_price_list)
	return customer


def expand_groups(doctype: str, names) -> set:
	"""Nested-set descendants of the named groups (Item Group, Customer Group), the groups included."""
	out = set()
	for n in names:
		lft, rgt = frappe.db.get_value(doctype, n, ["lft", "rgt"]) or (None, None)
		if lft is None:
			out.add(n)
			continue
		out.update(frappe.db.sql_list(f"select name from `tab{doctype}` where lft >= %s and rgt <= %s", (lft, rgt)))
	return out
