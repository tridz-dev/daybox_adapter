# SPDX-License-Identifier: GPL-3.0-only
"""DBX-01 session_start, DBX-03 bootstrap, DBX-26 health."""

import time
from datetime import timedelta

import frappe
from frappe.utils import cint, flt, get_datetime, now_datetime

from daybox_adapter import API_LEVEL, CAPABILITIES, MIN_CLIENT_API_LEVEL, __version__
from daybox_adapter.api import attribution, barcode, cardbatch, cartbuild, common, credential, desk, identity, limits
from daybox_adapter.api.errors import fail


def _terminal(terminal_id, pos_profile):
	return {"terminal_id": terminal_id, "pos_profile": pos_profile, "label": terminal_id}


def _permissions(is_sup, profile=None):
	return {
		"roles": sorted(r for r in common.roles() if r.startswith("DayBox")),
		"can_open_shift": True,
		"can_sell": True,
		"can_return": True,
		"can_override_price": bool(is_sup),
		"max_line_discount_pct": cartbuild.max_line_pct(profile),
		"max_bill_discount_pct": cartbuild.max_bill_pct(profile),
		"supervisor_max_discount_pct": cartbuild.supervisor_pct(profile),
		"return_supervisor_over_minor": limits.threshold("return_supervisor_over_minor", profile),  # None = never, 0 = always
		"cash_movement_supervisor_over_minor": limits.threshold("cash_movement_supervisor_over_minor", profile),
		"supervisor_is_second_person": True,  # an override, a supervisor-only return branch or cash movement needs another supervisor
		"can_close_shift": True,
		"can_approve_variance": bool(is_sup),
		"can_edit_customer": True,
		"can_cash_movement": True,
		"can_return_without_invoice": False,
		"can_send_bill": True,
	}


def _named_cashier(cashier, user, till, pos_profile, pin=None, terminal_id=None):
	"""The person signing in on an enrolled till (required: the ERPNext user is the identity, the till key only proves the device),
	or None for a personal login on a site where enrolment is optional. The person must be an enabled user who is not a till
	and holds a DayBox role."""
	if cashier in (None, "", user):
		if till:
			fail("ValidationFailed", "Sign in with your ERPNext username and PIN", reason="cashier")
		return None
	if not isinstance(cashier, str) or len(cashier) > 140:
		fail("ValidationFailed", "cashier must be a user id", reason="cashier")
	if not till:
		fail("ValidationFailed", "Only an enrolled till can name a cashier", reason="cashier")
	canon = frappe.db.get_value("User", cashier, "name")  # R2-10: the id as ERPNext spells it, whatever case was typed
	if canon:
		cashier = canon
	row = frappe.db.get_value("User", cashier, ["enabled", "user_type"], as_dict=True)
	is_till = frappe.db.exists("DayBox Terminal", {"till_user": cashier})
	roles = set(frappe.get_roles(cashier)) if row else set()
	if (not row or not row.enabled or is_till or cashier in ("Administrator", "Guest")
		or not ({common.CASHIER, common.SUPERVISOR} & roles) or "System Manager" in roles):
		# one body for every cause: the same hashing, tally, audit and tries-left as a wrong PIN, so the name proves nothing
		identity.verify_pin(cashier, pin, terminal_id, pos_profile, force_fail=True)
		fail("AuthFailed", "PIN check failed")
	return cashier


def _pin_policy(person, pin, new_pin, terminal_id):
	"""A PIN shorter than the site minimum (set before the policy, or before the minimum was raised) is right but no longer
	enough: no session starts until the person sets a new one, in the same call (``new_pin``). Checked after the PIN proved who
	they are, so it never tells a stranger anything."""
	forced = identity.must_change(person)  # R2-06: set by somebody else (it is known to them)
	weak = identity.pin_problem(pin, person) if isinstance(pin, str) else None  # a legacy PIN the policy would refuse today
	if isinstance(pin, str) and len(pin) >= identity.pin_min() and not forced and not weak:
		return
	if new_pin in (None, ""):
		fail("ValidationFailed", f"Your PIN is shorter than {identity.pin_min()} digits or was set by someone else; choose a new one",
			reason="pin_change_required", min_length=identity.pin_min(), max_length=identity.PIN_MAX)
	if new_pin == pin:
		fail("ValidationFailed", "Choose a different PIN", reason="pin_policy", problem="same")
	identity.set_pin(person, new_pin, by=person)  # applies the whole policy; audited as pin.set


def _audit_handover(terminal_id, pos_profile, person):
	"""Who had this till last, and how it ended: the same person after a lock is an unlock, another person is a switch (their
	held bills stay on their own shift; the server lets nobody recall them, shift rules apply to the new person)."""
	prev = frappe.db.get_value("DayBox Session", {"terminal_id": terminal_id, "revoked_reason": ["in", ["locked", "logout"]]},
		["cashier", "user", "revoked_reason", "revoked_at"], order_by="revoked_at desc", as_dict=True)
	if not prev:
		return
	last = frappe.db.get_value("DayBox Session", {"terminal_id": terminal_id}, "issued_at", order_by="issued_at desc")
	if last and prev.revoked_at and prev.revoked_at < last:
		return  # a later session already followed that lock
	was = prev.cashier or prev.user
	if was == person:
		if prev.revoked_reason == "locked":
			identity.audit("auth.session_unlock", user=person, terminal_id=terminal_id, pos_profile=pos_profile)
		return
	held = frappe.db.count("DayBox Parked Bill", {"status": "parked", "owner": was}) if frappe.db.table_exists("DayBox Parked Bill") else 0
	identity.audit("auth.session_switch", user=person, terminal_id=terminal_id, pos_profile=pos_profile,
		details={"from": was, "to": person, "ended_by": prev.revoked_reason, "held_bills_of_previous": held})


def _guard_sitting_cashier(terminal_id, pos_profile, person):
	"""R2-08: another person's sign-in must not end the sitting cashier's session mid-sale. When a different person has a live,
	unlocked session on this till and holds an Open shift here, the new sign-in is allowed only (a) after that session is locked or
	idle (the idle lock; the till parks the cart before it locks), which is a switch, or (b) by a supervisor, a takeover that is
	audited as ``auth.session_takeover``. In both cases the shift stays open under its own cashier (never closed, never handed
	over): the newcomer can neither sell on it nor close it unless they are a supervisor. Otherwise ``PermissionDenied``
	(``reason`` ``till_in_use``)."""
	idle = cint(frappe.conf.get("daybox_session_idle_s") or 3600)
	now = now_datetime()
	rows = frappe.get_all(identity.SESSION_DT, filters={"terminal_id": terminal_id, "revoked_at": ["is", "not set"],
		"expires_at": [">", now], "last_seen": [">", now - timedelta(seconds=idle)]}, fields=["name", "user", "cashier"])
	for r in rows:
		sitting = r.cashier or r.user
		if sitting == person:
			continue
		oe = frappe.db.get_value("POS Opening Entry", {"user": sitting, "status": "Open", "docstatus": 1, "daybox_terminal_id": terminal_id}, "name")
		if not oe:
			continue
		if common.SUPERVISOR in set(frappe.get_roles(person)):
			identity.audit("auth.session_takeover", user=person, terminal_id=terminal_id, pos_profile=pos_profile, opening_entry=oe,
				details={"from": sitting, "shift_stays_open": True})
			return
		fail("PermissionDenied", "Another cashier is signed in on this till with a shift open. They must lock it first, or a supervisor "
			"signs in", reason="till_in_use", opening_entry=oe)


def _profile_roster(pos_profile, cashier):
	"""The person must be on the till profile's user list (the roster the manager keeps)."""
	users = frappe.get_cached_doc("POS Profile", pos_profile).get("applicable_for_users") or []
	if cashier not in [r.user for r in users]:
		fail("ProfileAccessDenied", "This person is not assigned to this till's POS Profile", pos_profile=pos_profile, reason="roster")


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def session_start(terminal_id: str, pos_profile: str, pin: str | None = None, device_info=None, cashier: str | None = None,
	credential_kind: str = "pin", new_pin: str | None = None):
	"""Bind the authenticated user to a terminal and POS Profile after a server-side PIN check and mint the session token
	(SESSION_CONTRACT 3.1). A wrong PIN, no PIN set and a locked user or terminal all answer the same ``AuthFailed``.

	An enrolled till signs in as its till user; ``cashier`` names the person at it (a user listed on the till's POS Profile with
	a DayBox role) and the PIN is that person's, so every shift and bill is attributable to a person, not only to the till key."""
	is_sup = common.require_cashier(session=False)
	if not isinstance(terminal_id, str) or not terminal_id.strip() or len(terminal_id) > 140:
		fail("ValidationFailed", "terminal_id is required", reason="terminal_id")
	if not isinstance(pos_profile, str) or not pos_profile.strip():
		fail("ValidationFailed", "pos_profile is required", reason="pos_profile")
	user = frappe.session.user
	from daybox_adapter.api import security

	till = security.check_terminal(user, terminal_id, pos_profile)  # OI-01: enrolled, Active, this till's own id and profile
	kind = credential.normalise(credential_kind)  # R4-01: once, here; every rule below reads ``kind``, never the raw argument
	cred = credential.KINDS[kind]
	if cred.claim_is_user:
		named = _named_cashier(cashier, user, till, pos_profile, pin, terminal_id)
		cred.resolve(named or user, pin, terminal_id, pos_profile)
	else:  # a credential that names the person itself (a card tap): eligibility is checked on the user it resolved to
		named = _named_cashier(cred.resolve(cashier, pin, terminal_id, pos_profile), user, till, pos_profile)
	common.profile_for_user(pos_profile)
	if named:
		_profile_roster(pos_profile, named)
	if cred.kind == "pin":
		_pin_policy(named or user, pin, new_pin, terminal_id)
	security.touch_terminal(till)
	info = common.parse(device_info) if device_info else None
	_guard_sitting_cashier(terminal_id, pos_profile, named or user)
	_audit_handover(terminal_id, pos_profile, named or user)
	sess = identity.issue_session(user, terminal_id, pos_profile, info if isinstance(info, (dict, list)) else None, cashier=named)
	identity.audit("auth.session_start", user=named or user, terminal_id=terminal_id, pos_profile=pos_profile,
		details={"session": sess["session_id"], **({"till_user": user} if named else {})})
	frappe.db.commit()
	u = frappe.get_cached_doc("User", named or user)
	if named:
		is_sup = common.SUPERVISOR in set(frappe.get_roles(named))
	return {
		"meta": common.meta(),
		"user": u.name,
		"till_user": user,
		"full_name": u.full_name,
		"terminal": _terminal(terminal_id, pos_profile),
		"roles": sorted(r for r in (frappe.get_roles(named) if named else common.roles()) if r.startswith("DayBox")),
		"expires_at": sess["expires_at"],
		"session": sess,
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def session_lock():
	"""The idle lock (T-SS1): revoke the token with reason ``locked``. The unlock is ``session_start`` with the PIN."""
	common.require_cashier()
	row = identity.require_session()
	if row is not None and identity.revoke(row.name, "locked", audit_event=None):
		identity.audit("auth.session_lock", terminal_id=row.terminal_id, pos_profile=row.pos_profile, details={"session": row.name})
	frappe.db.commit()
	return {"meta": common.meta(), "locked": True}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def supervisor_approve(action: str, terminal_id: str, request_id: str, supervisor_user: str, supervisor_pin: str, scope=None,
	reason: str | None = None):
	"""A second person's approval for exactly one operation (SESSION_CONTRACT 3.3): single use, 120 s, bound to the
	request, the cashier, the terminal and the amount or payload hash."""
	common.require_cashier()
	row = identity.require_session()
	if row is None:  # session compat: there is no session to bind the approval to
		fail("ValidationFailed", "supervisor_approve needs a session token", reason="session")
	return {"meta": common.meta(), **identity.issue_approval(row, action, terminal_id, request_id, supervisor_user, supervisor_pin,
		common.parse(scope) or {}, reason)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def supervisors_available(terminal_id: str, opening_entry: str | None = None):
	"""U14: the supervisors who may approve on this till now, for the approval's pick list (names only; the approver still
	types their own PIN, and ``supervisor_approve`` decides). ``opening_entry``: the shift the approval is for (its owner
	cannot approve it; a shift of another profile needs an approver on that roster too)."""
	common.require_cashier()
	row = identity.require_session()
	if row is None:  # session compat: there is no till session to scope the list to
		fail("ValidationFailed", "supervisors_available needs a session token", reason="session")
	return {"meta": common.meta(), "supervisors": identity.approvers(row, terminal_id, opening_entry or None)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def pin_set(user: str, pin: str):
	"""Set or reset a PIN (SESSION_CONTRACT 3.4): a System Manager, or a DayBox Supervisor for a user who is not a supervisor and
	works on a POS Profile the supervisor is on. A supervisor signs in at a till as a named person, so the call is made under their
	session (R2-06); a PIN set for someone else must be replaced by them at their next sign-in, ends their live sessions and is
	audited (``pin.set`` with the setter as approver)."""
	caller = frappe.session.user
	if caller in (None, "Guest"):
		fail("AuthRequired", "Authentication required")
	if not isinstance(user, str) or not frappe.db.exists("User", user):
		fail("ValidationFailed", "Unknown user", reason="user")
	user = frappe.db.get_value("User", user, "name")
	r = common.roles()
	if "System Manager" in r or caller == "Administrator":
		pass
	else:
		if frappe.db.exists("DayBox Terminal", {"till_user": caller}):  # the till key: the supervisor is the named session
			common.require_cashier()
		else:
			identity.require_session()
		caller = frappe.session.user
		r = common.roles()
		if common.SUPERVISOR not in r:
			fail("PermissionDenied", "System Manager or DayBox Supervisor role required")
		if common.SUPERVISOR in set(frappe.get_roles(user)):
			fail("PermissionDenied", "A supervisor PIN is reset by a System Manager")
		if frappe.db.exists("DayBox Terminal", {"till_user": user}):  # R4-08: a till's own user is no person to reset
			fail("PermissionDenied", "A till's own user has no PIN a supervisor sets", reason="till_user")
		if user != caller:
			shared = frappe.db.sql("select 1 from `tabPOS Profile User` a join `tabPOS Profile User` b on a.parent=b.parent "
				"where a.parenttype='POS Profile' and b.parenttype='POS Profile' and a.user=%s and b.user=%s limit 1", (caller, user))
			if not shared:
				identity.audit("pin.set_refused", user=user, approver=caller, details={"why": "no_shared_profile"}, commit=True)
				fail("PermissionDenied", "The person works on no POS Profile you are on", reason="profile_scope")
	identity.set_pin(user, pin, by=caller, forced=user != caller)
	frappe.db.commit()
	return {"meta": common.meta(), "user": user, "pin_set": True, "must_change": user != caller}


def _item_tax_templates(company):
	"""Item Tax Template rates the till prices with (ERPNext ``_get_item_tax_map``): the company's templates that are not
	disabled, account -> rate in percent, ``None`` = not applicable; only accounts of the company count."""
	rows = frappe.db.sql(
		"""select d.parent, d.tax_type, d.tax_rate, d.not_applicable from `tabItem Tax Template Detail` d
		join `tabItem Tax Template` t on t.name = d.parent join `tabAccount` a on a.name = d.tax_type
		where d.parenttype = 'Item Tax Template' and t.company = %s and ifnull(t.disabled, 0) = 0 and a.company = %s
		order by d.parent, d.idx""",
		(company, company),
		as_dict=True,
	)
	out = {}
	for r in rows:
		out.setdefault(r.parent, {})[r.tax_type] = None if cint(r.not_applicable) else flt(r.tax_rate)
	for name in frappe.get_all("Item Tax Template", filters={"company": company, "disabled": 0}, pluck="name"):
		out.setdefault(name, {})  # a template with no rows still applies (it overrides nothing)
	return out


def _item_tax_template_accounts(templates):
	"""Each template's accounts in row order (``_item_tax_templates`` keeps it; JSON objects lose it in the till): the order
	"Add Taxes from Item Tax Template" appends rows in (``cartbuild.append_template_taxes``)."""
	return {name: list(rows) for name, rows in templates.items()}


def _tax_rows(template):
	if not template:
		return []
	rows = frappe.get_all(
		"Sales Taxes and Charges",
		filters={"parent": template, "parenttype": "Sales Taxes and Charges Template"},
		fields=["charge_type", "account_head", "rate", "included_in_print_rate", "row_id", "tax_amount", "idx"],
		order_by="idx",
	)
	return [
		{
			"charge_type": r.charge_type,
			"account_head": r.account_head,
			"rate": flt(r.rate),
			"included_in_print_rate": bool(r.included_in_print_rate),
			"row_id": cint(r.row_id) or None,
			"tax_amount": flt(r.tax_amount) if r.charge_type == "Actual" else None,
			"template": template,
		}
		for r in rows
	]


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def session_end():
	"""DBX-02: end the terminal session: the session token is revoked (reason ``logout``). It never closes a shift
	(``shift_open`` is reported)."""
	common.require_cashier()
	row = identity.require_session()
	if row is not None and identity.revoke(row.name, "logout", audit_event=None):
		identity.audit("auth.session_end", terminal_id=row.terminal_id, pos_profile=row.pos_profile, details={"session": row.name})
	shift = frappe.db.get_value("POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "name")
	logged_out = False
	try:
		req = frappe.local.request
		if req is not None and not (req.headers.get("Authorization") or "").strip() and getattr(frappe.local, "login_manager", None):
			frappe.local.login_manager.logout()
			logged_out = True
	except Exception:  # noqa: BLE001  no request context (in-process call)
		pass
	frappe.db.commit()
	return {"meta": common.meta(), "ended": True, "logged_out": logged_out, "shift_open": bool(shift), "opening_entry": shift}


def return_reasons():
	"""Return reason codes (site config ``daybox_return_reasons`` overrides the defaults)."""
	conf = frappe.conf.get("daybox_return_reasons")
	if conf:
		return conf
	return [
		{"code": "damaged", "label": "Damaged or faulty", "requires_note": False},
		{"code": "wrong_item", "label": "Wrong item", "requires_note": False},
		{"code": "changed_mind", "label": "Customer changed mind", "requires_note": False},
		{"code": "price_dispute", "label": "Price dispute", "requires_note": True},
		{"code": "other", "label": "Other", "requires_note": True},
	]


def shift_checklist():
	"""Site conf ``daybox_shift_checklist`` normalised (see shift.checklist_config)."""
	from daybox_adapter.api.shift import checklist_config

	return checklist_config()


def cash_reasons():
	return frappe.conf.get("daybox_cash_reasons") or [
		{"code": "float", "label": "Change float"}, {"code": "bank_deposit", "label": "Bank deposit"},
		{"code": "expense", "label": "Petty expense"}, {"code": "safe_drop", "label": "Safe drop"},
		{"code": "correction", "label": "Correction"}, {"code": "other", "label": "Other"},
	]


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def bootstrap(terminal_id: str | None = None, pos_profile: str | None = None):
	"""One-call configuration: profile, modes, taxes, rounding, settings, current shift."""
	from daybox_adapter.api.shift import current_shift

	is_sup = common.require_cashier()
	from daybox_adapter.api import posfields

	if not pos_profile:
		pos_profile = frappe.db.get_value(
			"POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "pos_profile"
		) or posfields.default_profile()  # else the profile flagged default for this user (applicable_for_users.default)
	profile = common.profile_for_user(pos_profile)
	common.check_pricing_engine(profile)
	cartbuild.require_company_currency(profile)  # multi-currency selling is parked: refused before a till prices anything
	from daybox_adapter.api import extension

	extension.check_config()
	modes = []
	classified = {c["mode_of_payment"]: c for c in cardbatch.profile_modes(profile)}  # OI-96/97: ERPNext's type and the profile row
	for row in profile.get("payments"):
		mop = frappe.get_cached_doc("Mode of Payment", row.mode_of_payment)
		c = classified.get(mop.name) or {}
		account = frappe.db.get_value(
			"Mode of Payment Account", {"parent": mop.name, "company": profile.company}, "default_account"
		)
		if not account:
			fail("ModeNotMapped", f"Mode of Payment {mop.name} has no account for {profile.company}", mode=mop.name)
		modes.append(
			{
				"mode_of_payment": mop.name,
				"type": mop.type or "General",
				"account": account,
				"default": bool(row.default),
				"allow_in_returns": bool(row.allow_in_returns),
				"is_cash": cardbatch.is_cash(mop.name),
				# API level 6 (OI-97): the class DayBox gives the mode (cash, card, phone, other: from the ERPNext type), whether
				# the Mode of Payment is enabled, and whether its count at close is the day's running total
				"class": c.get("class") or cardbatch.mode_class(mop.name),
				"enabled": c.get("enabled", True),
				"card_batch_running": bool(c.get("card_batch_running")),
			}
		)
	fraction = frappe.db.get_value("Currency", profile.currency, "smallest_currency_fraction_value")
	return {
		"meta": common.meta(),
		"api_level": API_LEVEL,
		"min_client_api_level": MIN_CLIENT_API_LEVEL,
		"capabilities": list(CAPABILITIES),
		"desk": desk.status(),  # API level 10: one-click desk sign-in on or off (api/desk.py)
		"terminal": _terminal(terminal_id, profile.name),
		"profile": {
			"name": profile.name,
			"company": profile.company,
			"currency": profile.currency,
			"warehouse": profile.warehouse,
			"price_list": profile.selling_price_list,
			"selling_price_list": profile.selling_price_list,
			# R5 M2: a list whose prices are not UOM dependent prices a Box with its unit row as it is (ERPNext
			# get_price_list_rate_for); the till's catalogue follows it
			"price_not_uom_dependent": bool(cint(frappe.get_cached_value("Price List", profile.selling_price_list,
				"price_not_uom_dependent"))) if profile.selling_price_list else False,
			"customer": profile.customer,
			"update_stock": bool(profile.update_stock),
			"ignore_pricing_rule": bool(profile.ignore_pricing_rule),
			"allow_rate_change": bool(profile.allow_rate_change),
			"allow_discount_change": bool(profile.allow_discount_change),
			# the base a bill percentage is taken from; submit_sale refuses any other value (cartbuild)
			"apply_discount_on": profile.apply_discount_on or "Grand Total",
			"tax_category": profile.get("tax_category") or None,
			"allow_negative_stock": bool(frappe.db.get_single_value("Stock Settings", "allow_negative_stock")),
			"item_groups": [r.item_group for r in profile.get("item_groups") or []],
			"customer_groups": [r.customer_group for r in profile.get("customer_groups") or []],
			"tax_template": profile.taxes_and_charges,
			"write_off_account": profile.write_off_account,
			"account_for_change_amount": profile.account_for_change_amount,
			"cost_center": profile.cost_center,
			"print_format": profile.print_format,
			"letter_head": profile.get("letter_head"),
			"select_print_heading": profile.get("select_print_heading"),
			"tc_name": profile.get("tc_name"),
			"allow_partial_payment": bool(profile.get("allow_partial_payment")),
			"write_off_limit_minor": common.to_minor(flt(profile.get("write_off_limit"))),
			"is_user_default": posfields.default_profile() == profile.name,
			"hide_images": bool(profile.get("hide_images")),
			"hide_unavailable_items": bool(profile.get("hide_unavailable_items")),
			"auto_add_item_to_cart": bool(profile.get("auto_add_item_to_cart")),
			"set_grand_total_to_default_mop": bool(profile.get("set_grand_total_to_default_mop")),
			"print_receipt_on_order_complete": bool(profile.get("print_receipt_on_order_complete")),
			"action_on_new_invoice": profile.get("action_on_new_invoice") or "Always Ask",
		},
		"modes": modes,
		"taxes": _tax_rows(profile.taxes_and_charges),
		"item_tax_templates": (templates := _item_tax_templates(profile.company)),
		"item_tax_template_accounts": _item_tax_template_accounts(templates),
		"rounding": {
			"currency": profile.currency,
			"currency_precision": common.precision(profile.currency),
			"rounding_method": frappe.db.get_single_value("System Settings", "rounding_method")
			or "Banker's Rounding (legacy)",
			"smallest_currency_fraction_minor": common.to_minor(fraction) if fraction else 0,
			"disable_rounded_total": bool(profile.disable_rounded_total),
			"round_row_wise_tax": bool(cint(frappe.db.get_single_value("Accounts Settings", "round_row_wise_tax"))),
			"add_taxes_from_item_tax_template": cartbuild.add_taxes_from_item_tax_template(),
			"tax_rate_precision": 3,
		},
		"settings": {
			"invoice_type": frappe.db.get_single_value("POS Settings", "invoice_type"),
			"submit_timeout_ms": 15000,
			"stock_uom_editing": False,
			"cash_variance_tolerance_minor": cint(limits.get("cash_variance_tolerance_minor", 0, profile) or 0),
			# effective values: the profile, unless the tenant site config overrides it (posfields)
			"partial_payment_allowed": posfields.pay_later_allowed(profile),
			"write_off_limit_minor": posfields.write_off_limit_minor(profile),
			# a keyed card payment's approval code: required (default; skipping it needs a supervisor) or optional
			"card_approval_code": cardbatch.code_policy(profile),
			# what the card count at close is: this shift's batch, or the terminal's running total of the business day
			"card_batch_basis": cardbatch.batch_basis(profile),
			# OI-97 (API level 6): on the running basis, the modes whose count is the day's running total (card modes by ERPNext
			# type Bank, or card_batch_mode_basis); every other mode is this shift's own figure. [] on the shift basis
			"card_batch_running_modes": cardbatch.running_modes(profile),
			"invoice_fields": posfields.invoice_fields(),  # POS Settings.invoice_fields (POS Field)
			"extensions": [],  # reserved for the parked extension system, always empty
			"search_fields": posfields.search_fields(),  # POS Settings.pos_search_fields
			"return_reasons": return_reasons(),
			"cash_movement": {"kinds": ["pay_in", "pay_out", "drop"], "reasons": cash_reasons(),
				"supervisor_required_over_minor": limits.threshold("cash_movement_supervisor_over_minor", profile),
				"posts_journal": bool(frappe.conf.get("daybox_cash_movement_accounts") or frappe.conf.get("daybox_cash_movement_account"))},
			"shift_checklist": shift_checklist(),
			"upi": _upi_settings(),
			# connected card terminal or pay-by-QR for Card (docs/CARD_TERMINALS.md); off: the cashier keys the slip's approval code
			"card_terminal": _card_terminal_settings(profile.name),
			# the second screen turned to the customer (bill, UPI QR); a tenant without one turns it off
			"customer_display": bool(cint(frappe.conf.get("daybox_customer_display", 1))),
			# what that screen shows of the customer: none | first_name | masked_phone (never a full number); a terminal's
			# own setting beats it
			"customer_display_name_mode": _display_name_mode(),
			# appearance (ACCENT_THEMES.md): the store's default theme and accent for a terminal with no choice of its own,
			# and an optional lock that enforces them (a store's brand colour)
			**_appearance(),
			"fractional_uoms": frappe.get_all("UOM", filters={"must_be_whole_number": 0}, pluck="name"),
			"loyalty_provider": common.loyalty_provider(),
			"price_list_policy": "profile",
			"external_pricing_engine": common.external_pricing_engine(profile),
			# carts a selling Pricing Rule may change: the till prices those on the server (it does not evaluate rules)
			"pricing_rule_scope": cartbuild.rule_scope(profile),
		},
		"permissions": _permissions(is_sup, profile),
		"pos": barcode.pos_settings(profile),
		"selling": attribution.selling_options(profile),
		"shift": current_shift(profile.name),
	}


def _display_name_mode():
	m = str(frappe.conf.get("daybox_customer_display_name_mode") or "first_name").strip().lower()
	return m if m in ("none", "first_name", "masked_phone") else "first_name"


def _appearance():
	theme = str(frappe.conf.get("daybox_theme_default") or "").strip().lower()
	accent = str(frappe.conf.get("daybox_accent_default") or "").strip().lower()
	out = {}
	if theme in ("system", "light", "dark"):
		out["theme_default"] = theme
	if accent in ("blue", "violet", "berry", "graphite"):
		out["accent_default"] = accent
	out["appearance_locked"] = bool(cint(frappe.conf.get("daybox_appearance_locked", 0))) and bool(out)
	# the sell layout the store prefers (`daybox_sell_layout_default`) and whether it is enforced (`daybox_sell_layout_locked`)
	layout = str(frappe.conf.get("daybox_sell_layout_default") or "").strip().lower()
	if layout in ("classic", "express", "board"):
		out["sell_layout_default"] = layout
	out["sell_layout_locked"] = bool(cint(frappe.conf.get("daybox_sell_layout_locked", 0))) and "sell_layout_default" in out
	return out


def _card_terminal_settings(profile_name):
	from daybox_adapter.api import cardterm

	return cardterm.settings(profile_name)


def _upi_settings():
	from daybox_adapter.api import upi  # upi imports shift, which imports this module

	return upi.settings()


DEVELOPER_MODE_FIX = "bench --site <site> set-config developer_mode 0, then restart the bench (PILOT_SITE_SETUP 1)"


def log_problems() -> list:
	"""OI-89: what could put a PIN or a payment reference in the site's logs. ``developer_mode`` on: Frappe logs every
	failed request with its form dict and the locals of every frame (the adapter masks the rows, but a pilot site must not
	depend on that); another app's Error Log class in place of the adapter's: the rows are not masked at all."""
	from daybox_adapter.api import logscrub

	out = []
	if cint(frappe.conf.get("developer_mode")):
		out.append({"kind": "developer_mode", "risk": "developer_mode is on: Frappe logs every failed request with its "
			"arguments and the local variables of every frame (the adapter masks the Error Log rows and the bench log lines); "
			"a pilot or live site must run with it off", "fix": DEVELOPER_MODE_FIX})
		if not logscrub.request_logs_guarded():
			# OI-92: the bench log line of a failed request would keep a PIN sent to a wrong method or with a bad key
			out.append({"kind": "request_log_unguarded", "risk": "developer_mode is on and the "
				"adapter's bench log filter is not on Frappe's request logger: a failed request's line in logs/frappe.log "
				"keeps its form dict, PINs included", "fix": DEVELOPER_MODE_FIX})
	if problem := logscrub.active():
		out.append({"kind": "error_log_scrub", "risk": f"Error Log rows are not masked by the adapter: {problem}",
			"fix": "remove the other app's override_doctype_class entry for Error Log, or chain it to the adapter's class"})
	return out


@frappe.whitelist(allow_guest=True, methods=["GET"])
@common.api
def health():
	"""Liveness plus versions, scheduler and DB checks."""
	t0 = time.monotonic()
	if frappe.session.user in (None, "Guest"):
		fail("AuthRequired", "Authentication required")
	import erpnext
	from frappe.utils.scheduler import is_scheduler_inactive

	db_ok = True
	try:
		frappe.db.sql("select 1")
	except Exception:
		db_ok = False
	gate = common.deploy_gate() if db_ok else {"migrated": False, "missing_doctypes": [], "pending_patches": [], "missing_custom_fields": []}
	from daybox_adapter.api import extension

	ext_problem = extension.config_problem()
	ident = identity.status()
	from daybox_adapter.api import security

	fail_open = security.fail_open_settings() if db_ok else []  # OI-02: every security switch left open
	from daybox_adapter.patches import add_open_shift_user_guard

	guard_warnings = add_open_shift_user_guard.health_warnings() if db_ok else []  # U1-2: re-tried here until it exists
	compat_in_prod = bool(frappe.conf.get("daybox_production")) and (ident["session_compat"] or ident["role_approval_compat"]
		or any(f["blocks_production"] for f in fail_open))
	from daybox_adapter.api import cardbatch

	from daybox_adapter.api import cash

	config_warnings = ([{"kind": "mode_type", **w} for w in cardbatch.mode_type_problems()]
		+ [{"kind": "cash_movement", **w} for w in cash.setup_problems()]) if db_ok else []  # warns, never blocks
	config_warnings += log_problems()
	config_warnings += [{"kind": "card_batch_running", **w} for w in cardbatch.running_basis_warnings()] if db_ok else []  # OI-96/97
	config_warnings += [{"kind": "card_batch_mode_basis", **w} for w in cardbatch.mode_basis_problems()] if db_ok else []  # OI-97
	out_session = {"session": identity.session_info(identity.request_token())} if identity.request_token() and db_ok and frappe.db.table_exists(identity.SESSION_DT) else {}
	# R4-12: the security posture (switches left open, account setup problems, the deploy gate) is for a supervisor or an
	# administrator; any other signed-in user (a cashier, a till key, a website user) gets liveness and versions only
	user = frappe.session.user
	posture = {
		"credential_kinds": credential.kinds(),
		"identity": ident,
		"config_warnings": config_warnings + guard_warnings,
		"security": {"fail_open": fail_open, "terminal_enrolment_required": security.enrolment_required()},
		"deploy_gate": gate,
		"extension_config": {"policy": extension.policy(), "ok": not ext_problem, "problem": ext_problem},
	} if user == "Administrator" or {"System Manager", common.SUPERVISOR} & set(frappe.get_roles(user)) else {}
	return {
		**out_session,
		**posture,
		"ok": db_ok and gate["migrated"] and not ext_problem and not compat_in_prod,
		"server_time": get_datetime(now_datetime()).isoformat(),
		"adapter_version": __version__,
		"api_level": API_LEVEL,  # the till compares these, not the version (daybox_adapter/__init__.py)
		"min_client_api_level": MIN_CLIENT_API_LEVEL,
		"capabilities": list(CAPABILITIES),
		"desk": desk.status(),  # API level 10 (api/desk.py)
		"erpnext_version": erpnext.__version__,
		"frappe_version": frappe.__version__,
		"scheduler_active": not is_scheduler_inactive(),
		"db_ok": db_ok,
		"config_version": common.config_version(),
		"latency_hint_ms": int((time.monotonic() - t0) * 1000),
		"sync_mode": "online",
	}
