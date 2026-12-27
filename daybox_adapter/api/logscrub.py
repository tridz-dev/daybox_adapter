# SPDX-License-Identifier: GPL-3.0-only
"""No PIN, token, till key, password or payment reference in the site's logs (OI-89, THREAT_MODEL T-LG3).

Frappe writes an Error Log row for a failed request in two places the adapter does not call: ``handle_exception`` logs
every error of status 500 and above, and under ``developer_mode = 1`` every error of any status, through
``log_error_snapshot``; and any code (ERPNext, a hook) may call ``frappe.log_error`` while a DayBox method runs. Either
row stores the traceback **with the local variables of every frame** when ``developer_mode`` is on (a ``pin`` argument
in clear) and the request's ``form_dict`` in ``metadata`` through ``sanitized_dict``, whose blocklist misses ``pin``,
``supervisor_pin``, ``till_pin``, ``reference_no``, ``utr`` and every nested value.

Three layers, so no error path depends on one:

1. A DayBox refusal (``errors.DayBoxError``) carries ``skip_error_log``: Frappe's handler writes no row for it at all
   (``fail`` writes a scrubbed one for a 5xx, the cases Frappe would log without ``developer_mode``).
2. ``ScrubbedErrorLog`` (``override_doctype_class``) masks every Error Log row before it is queued (``deferred_insert``,
   the path ``log_error_snapshot`` takes: the raw row would otherwise sit in Redis until the scheduler flushes it) and
   before it is inserted: secret-named keys in ``metadata`` (``form_dict``, a job's ``kwargs``), the values the current
   request sent under a secret-named key wherever they appear in the text (any frame, any name), and, for a row that
   belongs to a DayBox request or job, the ``name = value`` and card-number patterns of ``security.scrub_text``.
3. ``Scheduled Job Log`` details get the same text scrub (``scrub_job_log``, a doc event).
4. OI-92, the bench log files: under ``developer_mode`` ``log_error_snapshot`` also writes a line through
   ``frappe.logger(with_more_info=True)``, whose ``SiteContextFilter`` appends ``Form Dict: sanitized_dict(form_dict)``
   to ``logs/frappe.log`` and the site's ``logs/frappe.log`` (the same blocklist, missing ``pin``). It runs for errors
   raised before any adapter method (a bad API key in ``validate_auth``, an unknown method, a wrong HTTP verb), so no
   adapter code is on that path. The ``before_request`` hook ``guard_request_logs`` runs at the end of ``init_request``,
   after the form dict is built and before ``validate_auth`` and the method dispatch, and puts ``FormDictLogFilter``
   on that logger's handlers after Frappe's filter: the appended form dict is rewritten with secret-named keys masked,
   and every secret value the request carried is masked wherever it appears in the line (message, arguments, traceback
   text). Loggers are cached for the worker's life, so the filter stays once attached. Errors raised inside
   ``init_request`` before the hooks have no form dict yet (a body that is not JSON leaves it empty). ``health`` warns
   (``request_log_unguarded``) when ``developer_mode`` is on and the filter is not on the logger.

If masking itself fails the row keeps its title and loses its text, and a log line is withheld (fail closed).
"""

import json
import logging
import re

import frappe
from frappe.core.doctype.error_log.error_log import ErrorLog

from daybox_adapter.api import security

MASK = security.MASK
# what a log never keeps: the redaction keys of the error bodies plus the till key and the card / UPI references (an error
# body may name a reference back to the till; a log row may not)
LOG_KEYS = re.compile(r"(^|_)(pin|pwd|password|passwd|secret|token|api_key|apikey|authorization|auth|cvv|cvc|pan|card_number|"
	r"otp|signature|private_key|webhook_secret|sid|till_key|key_secret|secret_key|reference_no|approval_code|rrn|utr|"
	r"last4|vpa|upi_ref|upi_id|evidence)($|_)", re.I)
_LOG_TEXT = re.compile(r"""(?ix)(["']?\b[\w-]*(?:reference_no|approval_code|rrn|utr|till_key|key_secret|vpa|upi_ref|upi_id|last4)\b["']?
	\s*[:=]\s*)(["']?)[^"'\s,;}&)]+""")
MIN_VALUE_LEN = 4  # a PIN is 4 to 12 digits; shorter values (a flag, "1") would mask half the text
WITHHELD = "(DayBox: the text of this row was withheld because it could not be scrubbed)"


def _maskable(v) -> bool:
	return not isinstance(v, bool) and v not in (None, "") and isinstance(v, (str, int, float, dict, list, tuple))


def _as_json(v):
	"""A form value that holds JSON (Frappe passes nested arguments of a form-encoded call as JSON strings)."""
	if isinstance(v, str) and v[:1] in ("{", "[") and len(v) < 1_000_000:
		try:
			return json.loads(v)
		except ValueError:
			return v
	return v


def scrub(obj, _depth=0):
	"""A copy of ``obj`` with every log-secret key masked (nested, JSON strings included) and free text scrubbed."""
	if _depth > 20:
		return MASK
	obj = _as_json(obj) if _depth else obj
	if isinstance(obj, dict):
		return {k: (MASK if isinstance(k, str) and LOG_KEYS.search(k) and _maskable(v) else scrub(v, _depth + 1))
			for k, v in obj.items()}
	if isinstance(obj, (list, tuple)):
		return [scrub(v, _depth + 1) for v in obj]
	if isinstance(obj, str):
		return scrub_text(obj)
	return obj


def secret_values(obj, out=None, _depth=0, _under=False) -> set:
	"""Every string or number sent under a log-secret key (nested, JSON strings parsed), as text."""
	out = set() if out is None else out
	if _depth > 20:
		return out
	obj = _as_json(obj)
	if isinstance(obj, dict):
		for k, v in obj.items():
			secret_values(v, out, _depth + 1, _under or (isinstance(k, str) and bool(LOG_KEYS.search(k))))
	elif isinstance(obj, (list, tuple)):
		for v in obj:
			secret_values(v, out, _depth + 1, _under)
	elif _under and isinstance(obj, (str, int)) and not isinstance(obj, bool):
		s = str(obj).strip()
		if len(s) >= MIN_VALUE_LEN and s != MASK:
			out.add(s)
	return out


def request_secrets() -> set:
	"""The secret values the request (or the DayBox call) being served carries: ``form_dict``, the JSON body and the
	arguments the error wall bound."""
	out = set()
	loc = frappe.local
	for src in (getattr(loc, "form_dict", None), getattr(loc, "daybox_body", None)):
		if isinstance(src, dict):
			secret_values(dict(src), out)
	req = getattr(loc, "request", None)
	if req is not None:
		try:
			if getattr(req, "mimetype", None) == "application/json":
				secret_values(req.get_json(silent=True), out)
		except Exception:  # noqa: BLE001
			pass
	return out


def mask_values(s, values):
	if not isinstance(s, str) or not s or not values:
		return s
	for v in sorted(values, key=len, reverse=True):
		s = s.replace(v, MASK)
		if v.isdigit():
			continue
		quoted = json.dumps(v)[1:-1]  # the same value as it appears inside a JSON string
		if quoted != v:
			s = s.replace(quoted, MASK)
	return s


def scrub_text(s):
	"""``security.scrub_text`` plus the payment reference and till key patterns."""
	if not isinstance(s, str) or not s:
		return s
	return security.scrub_text(_LOG_TEXT.sub(r"\1\2" + MASK, s))


def _daybox_row(*texts) -> bool:
	if getattr(frappe.local, "daybox_body", None) is not None:
		return True
	return any(isinstance(t, str) and "daybox_adapter" in t for t in texts)


def scrub_fields(doc, text_fields=("error", "method"), meta_field="metadata"):
	"""Mask ``doc``'s log text in place (see the module docstring)."""
	values = request_secrets()
	texts = [doc.get(f) for f in (*text_fields, meta_field)]
	daybox = _daybox_row(*texts)
	if meta_field and doc.get(meta_field):
		raw = doc.get(meta_field)
		try:
			meta = json.loads(raw) if isinstance(raw, str) else raw
			meta = scrub(meta) if daybox else _keys_only(meta)
			doc.set(meta_field, mask_values(json.dumps(meta, default=str), values))
		except ValueError:
			doc.set(meta_field, mask_values(scrub_text(raw) if daybox else raw, values))
	for f in text_fields:
		v = doc.get(f)
		if isinstance(v, str) and v:
			doc.set(f, mask_values(scrub_text(v) if daybox else v, values))


def _keys_only(obj, _depth=0):
	"""Secret-named keys masked, nothing else touched (an Error Log row of another app)."""
	if _depth > 20:
		return obj
	if isinstance(obj, dict):
		return {k: (MASK if isinstance(k, str) and LOG_KEYS.search(k) and _maskable(v) else _keys_only(v, _depth + 1))
			for k, v in obj.items()}
	if isinstance(obj, list):
		return [_keys_only(v, _depth + 1) for v in obj]
	return obj


def _safe(doc, **kw):
	try:
		scrub_fields(doc, **kw)
	except Exception:  # noqa: BLE001  fail closed: a row that could not be masked keeps only its title
		for f in kw.get("text_fields", ("error",)):
			if f != "method":
				doc.set(f, WITHHELD)
		if kw.get("meta_field", "metadata"):
			doc.set(kw.get("meta_field", "metadata"), "{}")


class ScrubbedErrorLog(ErrorLog):
	"""Frappe's Error Log, masked before it is queued or inserted."""

	def deferred_insert(self):
		_safe(self)
		return super().deferred_insert()

	def before_insert(self):
		_safe(self)


def scrub_job_log(doc, method=None):
	"""``Scheduled Job Log`` before_insert and on_change: a failed job's traceback (with locals under developer_mode). Frappe
	writes it with ``db_set``, which saves the value it was given before ``on_change`` runs, so the masked text is written
	over it there."""
	before = doc.get("details")
	_safe(doc, text_fields=("details",), meta_field=None)
	if method == "on_change" and doc.name and doc.get("details") != before:
		frappe.db.set_value(doc.doctype, doc.name, "details", doc.get("details"), update_modified=False)


def active() -> str | None:
	"""Why the Error Log is not masked on this site (another app's class replaced ours), or None."""
	path = (frappe.get_hooks("override_doctype_class") or {}).get("Error Log") or []
	last = path[-1] if isinstance(path, list) and path else path
	ours = f"{__name__}.ScrubbedErrorLog"
	return None if last == ours else f"Error Log class is {last or 'Frappe default'}, not {ours}"


# ---- OI-92: the bench log files ----------------------------------------------------------------------------------

LINE_WITHHELD = "(DayBox: the text of this log line was withheld because it could not be scrubbed)"


class FormDictLogFilter(logging.Filter):
	"""Masks what Frappe's ``SiteContextFilter`` appended to a log line (the request's form dict) and every secret value
	the request carried, wherever it appears in the line. Attached after Frappe's filter, so it sees the finished line."""

	daybox_oi92 = True

	def filter(self, record) -> bool:
		try:
			fd = getattr(frappe.local, "form_dict", None)
			values = request_secrets()
			if record.args:
				record.msg, record.args = record.getMessage(), None
			msg = record.msg if isinstance(record.msg, str) else str(record.msg)
			if isinstance(fd, dict) and fd:
				from frappe.utils.logger import sanitized_dict

				theirs = f"\nForm Dict: {sanitized_dict(fd)}"
				if theirs in msg:
					msg = msg.replace(theirs, f"\nForm Dict: {_keys_only(dict(fd))}")
			record.msg = mask_values(msg, values)
			if getattr(record, "form_dict", None) is not None:  # FRAPPE_LOG_FORMAT=json with FRAPPE_LOG_FORM_DICT
				record.form_dict = json.loads(mask_values(json.dumps(_keys_only(dict(record.form_dict)), default=str), values))
			if record.exc_info and values:
				record.exc_text = mask_values(record.exc_text or logging.Formatter().formatException(record.exc_info), values)
		except Exception:  # noqa: BLE001  fail closed: the line keeps its level and logger, not its text
			record.msg, record.args, record.exc_info, record.exc_text = LINE_WITHHELD, None, None, None
		return True


def _request_logger():
	return frappe.logger(with_more_info=True)


def guard_request_logs():
	"""``before_request`` hook (OI-92): the request logger's handlers carry ``FormDictLogFilter`` (once per handler)."""
	try:
		for h in _request_logger().handlers:
			if not any(getattr(f, "daybox_oi92", False) for f in h.filters):
				h.addFilter(FormDictLogFilter())
	except Exception:  # noqa: BLE001  never fail a request here; health reports an unguarded logger
		pass


def request_logs_guarded() -> bool:
	"""Every handler of the request logger carries the filter, after Frappe's own (it must see the finished line)."""
	try:
		hs = _request_logger().handlers
		if not hs:
			return False
		for h in hs:
			ours = [i for i, f in enumerate(h.filters) if getattr(f, "daybox_oi92", False)]
			theirs = [i for i, f in enumerate(h.filters) if type(f).__name__ == "SiteContextFilter"]
			if not ours or (theirs and max(theirs) > min(ours)):
				return False
		return True
	except Exception:  # noqa: BLE001
		return False
