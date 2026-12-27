# SPDX-License-Identifier: GPL-3.0-only
"""DBX-31 cash_movement: pay in, pay out and drop during a shift (doc 22 section 4.7).

The DayBox Cash Movement row is the shift record and joins the expected cash of ``shift_close_prepare``,
``shift_close`` and ``cash_reconciliation``. ERPNext has no POS cash in or out. When the site config
``daybox_cash_movement_account`` names the offsetting account, a Journal Entry (Cash Entry) is posted
in the same transaction so the ledger agrees; otherwise ``journal_entry`` is null.

Offset account configuration (site config): ``daybox_cash_movement_accounts`` is a dict ``reason_code -> account`` with an
optional ``"default"`` key; ``daybox_cash_movement_account`` (a single account name) is the fallback. The account must exist, belong
to the company of the POS Profile and not be a group, else ``CashMovementInvalid reason=account_invalid`` before anything is
written. The bootstrap setting ``cash_movement.posts_journal`` tells whether any account is configured, and the X report counts
the movements of the shift that have no Journal Entry (``cash_movements.unposted_count``).
"""

import frappe
from frappe.utils import now_datetime

from daybox_adapter.api import common, identity, limits
from daybox_adapter.api.errors import fail
from daybox_adapter.api.shift import OE, _lock_opening, expected_figures, sees_expected

DT = "DayBox Cash Movement"


def _result(m, replayed, expected_cash=None):
	return {
		"meta": common.meta(), "movement_id": m.movement_id, "request_id": m.request_id, "replayed": replayed, "kind": m.kind,
		"amount_minor": common.to_minor(m.amount), "journal_entry": m.journal_entry, "mode_of_payment": m.mode_of_payment,
		"reason_code": m.reason_code, "expected_cash_minor": expected_cash, "posting_datetime": common.iso(m.posted_at),
		"ledger_posted": bool(m.journal_entry),
		"warning": None if m.journal_entry else "No ledger entry was posted for this movement (no offset account configured)",
	}


def _expected_cash(oe_name, mode):
	fig = expected_figures(frappe.get_doc(OE, oe_name))
	for e in fig["expected"]:
		if e["mode_of_payment"] == mode:
			return e["expected_minor"]
	return 0


def resolve_account(profile, reason_code):
	"""The offset account for ``reason_code`` (None: no journal posting). Refuses an unusable account."""
	account = None
	per = frappe.conf.get("daybox_cash_movement_accounts")
	if isinstance(per, dict):
		account = per.get(reason_code) or per.get("default")
	account = account or frappe.conf.get("daybox_cash_movement_account")
	if not account:
		return None
	row = frappe.db.get_value("Account", account, ["company", "is_group"], as_dict=True) if isinstance(account, str) else None
	if not row or row.company != profile.company or row.is_group:
		fail("CashMovementInvalid", "The cash movement offset account is not usable (missing, other company or a group)",
			reason="account_invalid", account=account if isinstance(account, str) else None)
	return account


def setup_problems() -> list:
	"""Cash movement setup seen by ``health``: no offset account configured, a configured one that does not exist, or the site not
	requiring one (``daybox_require_movement_account``). Each: {key, problem, fix}. Read only; a pay-in, pay-out or drop on such a
	site leaves the ledger behind the drawer (REVIEW_R1 M3). The pilot seed sets both keys."""
	out = []
	acct = frappe.conf.get("daybox_cash_movement_account")
	per = frappe.conf.get("daybox_cash_movement_accounts")
	names = [a for a in ([acct] + (list(per.values()) if isinstance(per, dict) else [])) if a]
	fix = "run tools/seed/pilot_seed.py seed (or set daybox_cash_movement_account in site_config.json to a ledger account of the company)"
	if not names:
		out.append({"key": "daybox_cash_movement_account", "problem": "no cash movement offset account is configured", "fix": fix})
	elif any(not isinstance(a, str) or not frappe.db.exists("Account", a) for a in names):
		out.append({"key": "daybox_cash_movement_account", "problem": "a configured cash movement account does not exist", "fix": fix})
	if names and not frappe.conf.get("daybox_require_movement_account"):
		out.append({"key": "daybox_require_movement_account", "problem": "movements are allowed without a ledger account",
			"fix": "set daybox_require_movement_account to 1 in site_config.json"})
	return out


def _post_journal(m, profile, oe, actor, account):
	if not account:
		return None
	cash = frappe.db.get_value("Mode of Payment Account", {"parent": m.mode_of_payment, "company": profile.company}, "default_account")
	amount = common.to_money(common.to_minor(m.amount))
	je = frappe.new_doc("Journal Entry")
	je.update({"voucher_type": "Cash Entry", "company": profile.company, "posting_date": frappe.utils.nowdate(),
		"user_remark": f"DayBox {m.kind} {m.request_id} ({m.reason_code}) shift {oe} cashier {actor}"})
	debit, credit = (cash, account) if m.kind == "pay_in" else (account, cash)
	je.append("accounts", {"account": debit, "debit_in_account_currency": amount, "cost_center": profile.cost_center})
	je.append("accounts", {"account": credit, "credit_in_account_currency": amount, "cost_center": profile.cost_center})
	je.flags.ignore_permissions = True
	common.stamp(je, actor)
	with common.elevated():
		je.insert()
		je.submit()
	common.stamp_ledgers(je.doctype, je.name, actor)  # the GL rows are the cashier's, not Administrator's (review N7)
	return je.name


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def cash_movement(request_id: str, terminal_id: str, opening_entry: str, kind: str, mode_of_payment: str, amount_minor: int,
	reason_code: str, remarks: str | None = None, supervisor_token: str | None = None):
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	if kind not in ("pay_in", "pay_out", "drop"):
		fail("CashMovementInvalid", "kind must be pay_in, pay_out or drop", reason="kind")
	amount = common.minor(amount_minor, "amount_minor", minimum=1)
	from daybox_adapter.api.session import cash_reasons

	if reason_code not in {r["code"] for r in cash_reasons()}:
		fail("CashMovementInvalid", "Unknown reason_code", reason="reason_code")
	if remarks is not None and (not isinstance(remarks, str) or len(remarks) > 500):
		fail("ValidationFailed", "remarks must be a string of at most 500 characters", reason="remarks")
	payload = common.payload_hash({"shift_id": opening_entry, "terminal_id": terminal_id, "kind": kind, "mode": mode_of_payment,
		"amount_minor": amount, "reason_code": reason_code, "remarks": remarks})  # terminal_id hashed (P0-12, T-ID4)
	with common.request_lock(request_id):
		common.begin_read_committed()
		existing = frappe.db.get_value(DT, {"request_id": request_id}, "name")
		if existing:
			m = frappe.get_doc(DT, existing)
			if m.payload_hash != payload or (m.owner != frappe.session.user and not is_sup):
				fail("IdempotencyKeyReused", "request_id was used for a different movement", request_id=request_id)
			return _result(m, True, _expected_cash(opening_entry, m.mode_of_payment) if sees_expected(is_sup, frappe.db.get_value(OE, opening_entry, "pos_profile")) else None)
		# Pay-outs and drops take the shift row exclusively: two of them would otherwise both read the same expected cash
		# under the shared fence and both pass (review N4). They are rare; sales wait one posting at most.
		oe = _lock_opening(opening_entry, exclusive=(kind != "pay_in"))
		if oe.status != "Open" or oe.docstatus != 1:
			fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
		if oe.daybox_state == "Closing":
			fail("ShiftClosing", "The shift is being closed", opening_entry=opening_entry)
		if (oe.daybox_terminal_id or terminal_id) != terminal_id:
			fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
		# A supervisor on another cashier's shift is a second person: the movement is stamped to the cashier and the
		# supervisor is the approver. On their own shift a supervisor approves nothing (review N2, H4).
		approver = common.approval(oe.user, is_sup)
		if oe.user != frappe.session.user and not approver:
			fail("PermissionDenied", "The shift belongs to another cashier")
		actor = oe.user
		profile = common.profile_for_user(oe.pos_profile)
		modes = {p.mode_of_payment for p in profile.get("payments")}
		if mode_of_payment not in modes:
			fail("ModeNotMapped", f"Mode {mode_of_payment} is not on the POS Profile", mode=mode_of_payment)
		from daybox_adapter.api import cardbatch

		if not cardbatch.is_cash(mode_of_payment):  # ERPNext type Cash (cardbatch: one classification)
			fail("CashMovementInvalid", "Cash movements are for cash-type modes", reason="not_cash", mode=mode_of_payment)
		over = limits.threshold("cash_movement_supervisor_over_minor", profile)  # P0-7: unset means every amount
		if over is not None and amount > over and not approver:
			approver = identity.Approval(supervisor_token, "cash_movement", request_id, terminal_id, opening_entry, oe.user, is_sup=is_sup,
				amount_minor=amount).need("This amount needs a supervisor", threshold_minor=over, amount_minor=amount)
		if kind != "pay_in":
			have = _expected_cash(opening_entry, mode_of_payment)
			if amount > have:
				extra = {"expected_cash_minor": have} if sees_expected(is_sup, oe.pos_profile) else {}
				fail("CashMovementInvalid", "Not enough expected cash in the drawer", reason="insufficient_cash",
					amount_minor=amount, **extra)
		account = resolve_account(profile, reason_code)
		if not account and frappe.conf.get("daybox_require_movement_account"):
			fail("MovementAccountMissing", "No offset account is configured for cash movements; the ledger would not follow the drawer",
				reason="movement_account_missing", reason_code=reason_code)
		m = frappe.new_doc(DT)
		m.update({"movement_id": f"CM-{request_id}", "request_id": request_id, "opening_entry": opening_entry, "terminal_id": terminal_id,
			"kind": kind, "mode_of_payment": mode_of_payment, "amount": common.to_money(amount), "reason_code": reason_code,
			"remarks": remarks, "approved_by": approver, "posted_at": now_datetime(), "payload_hash": payload})
		m.flags.ignore_permissions = True
		common.stamp(m, actor)
		m.insert()
		m.journal_entry = _post_journal(m, profile, opening_entry, actor, account)
		if m.journal_entry:
			m.db_set("journal_entry", m.journal_entry)
		identity.audit("cash.movement", user=actor, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
			request_id=request_id, approver=approver, amount_minor=amount,
			details={"kind": kind, "mode": mode_of_payment, "reason_code": reason_code, "movement": m.name})
		result = _result(m, False, _expected_cash(opening_entry, mode_of_payment) if sees_expected(is_sup, oe.pos_profile) else None)
		frappe.db.commit()
		return result
