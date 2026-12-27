# SPDX-License-Identifier: GPL-3.0-only
"""Extension hold confirmation (docs/research/ui-framework/EXTENSION_SYSTEM_REVIEW.md D1).

A provider hold (points, voucher) is confirmed **inside** the ``submit_sale`` transaction: either the
provider joins the transaction (``mode=in_transaction``, a failure rolls the sale back with
``ExtensionUnavailable``) or an outbox row (``DayBox Extension Commit``, unique per request_id and
hold_id) is written in the same transaction and delivered later, idempotently, by the scheduler. A
provider must never expire a hold for which ``hold_is_referenced`` is true. The client never releases
holds; a release happens server-side only for an abandoned request id.

Providers are registered in site config::

    "daybox_extension_providers": {"<ext>": {"confirm": "dotted.path.fn", "mode": "outbox"|"in_transaction"}}

``fn(hold_id=, request_id=, invoice=)`` must be idempotent. An ``in_transaction`` provider may also name ``"release"`` (same
signature, idempotent): it is called after a rollback of a sale whose hold it already confirmed; without one the orphan
confirmation is written to the Error Log.

Policy and timeout (review N12). A provider call inside the sale holds Bin, series and opening-entry locks, so:

* ``daybox_extension_policy`` (site config, default ``none``): while it is ``none`` no provider may be configured. A
  site with ``daybox_extension_providers`` set and the policy still ``none`` is refused (``check_config``: ``ValidationFailed``
  ``reason=extension_policy``) at ``bootstrap`` and at the confirmation of a hold, and ``health.ok`` is false. Enabling a
  provider is two deliberate steps: set the policy to ``providers``, then register the provider.
* ``daybox_extension_timeout_s`` (default 3, between 0.1 and 30): a hard limit on one in-transaction provider call
  (``SIGALRM``, so it also ends a blocked socket read). Over it the sale is refused and rolled back as
  ``ExtensionUnavailable`` ``reason=provider_timeout``. The limit needs the main thread of the worker (gunicorn ``sync``
  workers); on another thread the call is refused (``reason=no_hard_timeout``) rather than made without a limit.
"""

import functools
import json
import signal
import threading

import frappe
from frappe.utils import cint, flt

from daybox_adapter.api.errors import fail

DT = "DayBox Extension Commit"


POLICIES = ("none", "providers")
TIMEOUT_DEFAULT_S, TIMEOUT_MIN_S, TIMEOUT_MAX_S = 3.0, 0.1, 30.0


def providers() -> dict:
	return frappe.conf.get("daybox_extension_providers") or {}


def policy() -> str:
	v = frappe.conf.get("daybox_extension_policy") or "none"
	return v if v in POLICIES else "none"


def config_problem() -> str | None:
	"""Why the extension configuration is not allowed, or None. A configured provider needs the policy ``providers``."""
	if providers() and policy() == "none":
		return "daybox_extension_providers is set while daybox_extension_policy is 'none'"
	return None


def check_config():
	problem = config_problem()
	if problem:
		fail("ValidationFailed", f"{problem}: set daybox_extension_policy to 'providers' on purpose, or remove the providers",
			reason="extension_policy", providers=sorted(providers()), policy=policy())


def timeout_s() -> float:
	return min(max(flt(frappe.conf.get("daybox_extension_timeout_s") or TIMEOUT_DEFAULT_S), TIMEOUT_MIN_S), TIMEOUT_MAX_S)


class _ProviderTimeout(Exception):
	pass


def call_with_timeout(fn, seconds: float, **kwargs):
	"""Call ``fn(**kwargs)`` and give up after ``seconds`` (``SIGALRM``). Raises ``_ProviderTimeout``."""
	if threading.current_thread() is not threading.main_thread():
		raise _ProviderTimeout("no_hard_timeout")

	def on_alarm(signum, frame):
		raise _ProviderTimeout("provider_timeout")

	old = signal.signal(signal.SIGALRM, on_alarm)
	signal.setitimer(signal.ITIMER_REAL, seconds)
	try:
		return fn(**kwargs)
	finally:
		signal.setitimer(signal.ITIMER_REAL, 0)
		signal.signal(signal.SIGALRM, old)


def _entries(hold_ids):
	for h in hold_ids:
		if isinstance(h, str):
			yield h, frappe.conf.get("daybox_default_extension") or "default"
		elif isinstance(h, dict) and h.get("hold_id"):
			yield str(h["hold_id"]), h.get("ext") or frappe.conf.get("daybox_default_extension") or "default"
		else:
			fail("ValidationFailed", "hold_ids entries are strings or {hold_id, ext}", reason="hold_ids")


def confirm_holds(request_id, hold_ids, invoice):
	"""Called inside submit_sale after the invoice insert, before commit."""
	check_config()
	for hold_id, ext in _entries(hold_ids):
		key = f"{request_id}:{hold_id}"
		if frappe.db.exists(DT, key):
			continue  # same request replayed through the unique-index path
		spec = providers().get(ext) or {}
		mode = spec.get("mode") or "outbox"
		doc = frappe.new_doc(DT)
		doc.update({"commit_key": key, "request_id": request_id, "hold_id": hold_id, "provider": ext, "invoice": invoice,
			"status": "Pending", "attempts": 0, "payload": json.dumps({"hold_id": hold_id, "ext": ext})})
		if mode == "in_transaction" and spec.get("confirm"):
			try:
				call_with_timeout(frappe.get_attr(spec["confirm"]), timeout_s(), hold_id=hold_id, request_id=request_id, invoice=invoice)
			except _ProviderTimeout as e:
				frappe.db.rollback()
				fail("ExtensionUnavailable", "The provider did not answer in time; nothing was committed",
					hold_id=hold_id, ext=ext, reason=str(e), timeout_s=timeout_s())
			except Exception as e:  # noqa: BLE001  the sale must not commit with a hold that is not confirmed
				fail("ExtensionUnavailable", "The provider could not confirm the hold; nothing was committed",
					hold_id=hold_id, ext=ext, error=str(e)[:200])
			# confirmed at the provider, but the sale can still roll back (a later hold, the commit itself): then the
			# confirmation is taken back (review finding 3). A commit drops this callback.
			frappe.db.after_rollback.add(functools.partial(_compensate, spec, ext, hold_id, request_id, invoice))
			doc.status = "Delivered"
		doc.flags.ignore_permissions = True
		doc.insert()


def _compensate(spec, ext, hold_id, request_id, invoice):
	"""After the rollback of a sale whose hold an ``in_transaction`` provider already confirmed: call the provider's
	``release`` (same signature as ``confirm``, must be idempotent; a hard timeout as for confirm). With no ``release``
	configured, or when it fails, the orphan confirmation is logged for an operator (the invoice does not exist)."""
	err = "no release configured"
	if spec.get("release"):
		try:
			call_with_timeout(frappe.get_attr(spec["release"]), timeout_s(), hold_id=hold_id, request_id=request_id, invoice=invoice)
			return
		except Exception as e:  # noqa: BLE001  a callback must not raise; _ProviderTimeout included
			err = f"{type(e).__name__}: {str(e)[:200]}"
	frappe.log_error(title="daybox_adapter extension hold confirmed for a rolled-back sale",
		message=f"provider={ext} hold_id={hold_id} request_id={request_id} invoice={invoice} (not saved): {err}", defer_insert=True)


def hold_is_referenced(hold_id: str) -> bool:
	"""A provider asks before it expires or releases a hold: true when an outbox row or a committed
	invoice references it."""
	return bool(frappe.db.exists(DT, {"hold_id": hold_id}))


def deliver_pending_commits(limit: int = 50):
	"""Scheduler job: deliver Pending outbox rows, idempotently. A failure keeps the row Pending."""
	if config_problem():
		return 0
	rows = frappe.get_all(DT, filters={"status": "Pending"}, fields=["name", "provider", "hold_id", "request_id", "invoice"],
		order_by="creation", limit=limit)
	done = 0
	for r in rows:
		spec = providers().get(r.provider) or {}
		if not spec.get("confirm"):
			continue
		try:
			frappe.get_attr(spec["confirm"])(hold_id=r.hold_id, request_id=r.request_id, invoice=r.invoice)
			frappe.db.set_value(DT, r.name, {"status": "Delivered", "last_error": None}, update_modified=True)
			done += 1
		except Exception as e:  # noqa: BLE001
			attempts = cint(frappe.db.get_value(DT, r.name, "attempts")) + 1
			frappe.db.set_value(DT, r.name, {"attempts": attempts, "last_error": str(e)[:500]})
		frappe.db.commit()
	return done
