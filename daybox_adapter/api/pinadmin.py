# SPDX-License-Identifier: GPL-3.0-only
"""Desk PIN management: a System Manager sets or resets a cashier's or supervisor's PIN from the User form
(``public/js/user.js``), with no bench console.

The till's own path is ``session.pin_set``. This is the administrator's desk path: the same PIN rules and the same store and
audit event (``identity.set_pin``), with plain Frappe errors that a desk dialog can show. The person must choose their own PIN
at the next sign-in, because the administrator knows the one they typed. The PIN is never returned, audited or logged: every
refusal skips the Error Log (OI-89)."""

import frappe
from frappe import _

from daybox_adapter.api import common, identity, security


class PinRefused(frappe.ValidationError):
	skip_error_log = True  # no Error Log row for a refusal: the request carries a typed PIN (OI-89)


class PinNotPermitted(frappe.PermissionError):
	skip_error_log = True


def _refuse(message, exc=PinRefused):
	frappe.throw(message, exc, title=_("DayBox PIN"))


def _canonical(user):
	"""The user id as ERPNext spells it, or None."""
	return frappe.db.get_value("User", user, "name") if isinstance(user, str) and user else None


def _require_system_manager(user) -> str:
	caller = frappe.session.user
	if caller != "Administrator" and (caller in (None, "Guest") or "System Manager" not in common.roles()):
		identity.audit("pin.set_refused", user=_canonical(user) or caller, approver=caller,
			details={"why": "not_system_manager", "via": "desk"}, commit=True)
		_refuse(_("Only a System Manager can manage DayBox PINs"), PinNotPermitted)
	return caller


def _target(user) -> str:
	name = _canonical(user)
	if not name:
		_refuse(_("Unknown user"))
	return name


def _ineligible(user):
	"""Why no PIN is set for ``user`` (None when one may be)."""
	roles = set(frappe.get_roles(user))
	if user in ("Administrator", "Guest") or "System Manager" in roles:
		return _("A System Manager cannot work a till. Use a separate user for the cashier or supervisor.")
	if not frappe.db.get_value("User", user, "enabled"):
		return _("This user is disabled.")
	if frappe.db.exists("DayBox Terminal", {"till_user": user}):
		return _("This is a till's own user, not a person. It has no PIN to set here.")
	if not roles & {common.CASHIER, common.SUPERVISOR}:
		return _("Give the user the DayBox Cashier or DayBox Supervisor role, save, then set the PIN.")
	return None


def _problem_message(problem) -> str:
	if problem == "weak":
		return _("Choose a PIN that is harder to guess: no repeated digits, counting runs, repeated blocks or the end of the mobile number.")
	return _("The PIN must be {0} to {1} digits.").format(identity.pin_min(), identity.PIN_MAX)


@frappe.whitelist(methods=["POST"])
def pin_status(user: str):
	"""What the User form's dialog needs before it opens: whether a PIN may be set, whether one exists, and the length rule.
	Never anything derived from the PIN itself."""
	_require_system_manager(user)
	name = _target(user)
	return {"user": name, "reason": _ineligible(name), "has_pin": bool(frappe.db.exists(identity.PIN_DT, name)),
		"min_length": identity.pin_min(), "max_length": identity.PIN_MAX}


@frappe.whitelist(methods=["POST"])
def set_user_pin(user: str, pin: str):
	"""Set or reset the PIN of a cashier or supervisor. Ends their live sessions and clears their lockout tally
	(``identity.set_pin``); audited as ``pin.set`` with the System Manager as approver."""
	caller = _require_system_manager(user)
	over = security.over_limit("set_user_pin", caller)
	if over:
		_refuse(_("Too many PIN changes. Wait {0} seconds and try again.").format(over[2]))
	name = _target(user)
	reason = _ineligible(name)
	if reason:
		_refuse(reason)
	problem = identity.pin_problem(pin, name)
	if problem:
		_refuse(_problem_message(problem))
	identity.set_pin(name, pin, by=caller, forced=True, via="desk")
	return {"user": name, "pin_set": True, "must_change": True}
