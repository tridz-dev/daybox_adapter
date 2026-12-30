# SPDX-License-Identifier: GPL-3.0-only
"""DBX-19 submit_sale, DBX-20 find_sale, DBX-21 receipt_data.

One request is one transaction (doc 22 section 4.3): named lock, READ COMMITTED transaction,
idempotency lookup, shift fence (shared row lock), Bin row locks, caps, totals guard, insert with
docstatus=1, hold confirmation, one commit, release.
"""

import json

import frappe
from frappe.exceptions import UniqueValidationError
from frappe.utils import cint, flt, get_datetime, getdate

from daybox_adapter.api import barcode, cartbuild, common, identity
from daybox_adapter.api.errors import DayBoxError, fail
from daybox_adapter.api.shift import OE, _clear_unique_message, _is_request_id_collision, _lock_opening

SI = "Sales Invoice"


# ---- result shaping ---------------------------------------------------------------------------


def totals_dict(doc) -> dict:
	rounded = flt(doc.rounded_total)
	loyalty = common.to_minor(doc.get("loyalty_amount")) if cint(doc.get("redeem_loyalty_points")) else 0
	payable = common.to_minor(rounded or doc.grand_total)
	return {
		"total_minor": common.to_minor(doc.total),
		"net_total_minor": common.to_minor(doc.net_total),
		"discount_amount_minor": common.to_minor(doc.discount_amount),
		"total_taxes_minor": common.to_minor(doc.total_taxes_and_charges),
		"grand_total_minor": common.to_minor(doc.grand_total),
		"rounding_adjustment_minor": common.to_minor(doc.rounding_adjustment),
		"rounded_total_minor": common.to_minor(rounded) if rounded else None,
		"payable_minor": payable,
		"loyalty_amount_minor": loyalty,
		"tender_due_minor": payable - loyalty,
	}


def receipt_dict(doc) -> dict:
	company = frappe.get_cached_doc("Company", doc.company)
	taxes = [
		{"description": t.description, "rate": flt(t.rate),
		 # after-discount amount: the tax actually charged when a bill discount applies (review B5)
		 "amount_minor": common.to_minor(t.tax_amount_after_discount_amount if t.get("tax_amount_after_discount_amount") is not None else t.tax_amount)}
		for t in doc.taxes
	]
	credit = common.to_minor(doc.get("daybox_credit_applied"))
	out = {
		"invoice": doc.name,
		"is_return": bool(doc.is_return),
		"return_against": doc.return_against,
		"company": {"name": company.name, "address": doc.company_address_display, "tax_id": company.tax_id},
		"terminal_id": doc.get("daybox_terminal_id"),
		"cashier": doc.get("daybox_cashier") or doc.owner,
		"customer": doc.customer,
		"posting_datetime": get_datetime(f"{doc.posting_date} {doc.posting_time}").isoformat(),
		"currency": doc.currency,
		"lines": [
			{
				"item_code": i.item_code, "item_name": i.item_name, "qty": flt(i.qty), "uom": i.uom,
				"rate_minor": common.to_minor(i.rate), "amount_minor": common.to_minor(i.amount),
				"discount_minor": common.to_minor(flt(i.price_list_rate) * flt(i.qty) - flt(i.amount)),
			}
			for i in doc.items
		],
		"taxes": taxes,
		"totals": totals_dict(doc),
		"tenders": [
			{"mode_of_payment": p.mode_of_payment, "amount_minor": common.to_minor(p.amount),
			 "reference_no": p.reference_no or None}
			for p in doc.payments
		],
		"change_minor": common.to_minor(doc.change_amount),
		"coupon_code": doc.get("coupon_code"),
		"remarks": doc.get("remarks"),
	}
	if cint(doc.get("redeem_loyalty_points")):
		out["loyalty"] = {"program": doc.get("loyalty_program"), "points_redeemed": cint(doc.loyalty_points),
			"loyalty_amount_minor": common.to_minor(doc.loyalty_amount)}
	if credit:
		out["credit_applied_minor"] = credit
	from daybox_adapter.api import tax

	out["tax"] = tax.core(doc)  # country-independent; labels come from the tax rows
	reg = tax.regional(doc, out["tax"])  # optional regional providers (India, GCC, EU, US/CA, extra lines); absent when none apply
	if reg:
		out["regional"] = reg
	return out


def sale_result(doc, replayed: bool) -> dict:
	return {
		"meta": common.meta(),
		"invoice": doc.name,
		"doctype": doc.doctype,
		"docstatus": doc.docstatus,
		"request_id": doc.get("daybox_request_id"),
		"replayed": replayed,
		"totals": totals_dict(doc),
		"paid_minor": common.to_minor(doc.paid_amount),
		"change_minor": common.to_minor(doc.change_amount),
		"outstanding_minor": common.to_minor(doc.outstanding_amount),
		"posting_datetime": get_datetime(f"{doc.posting_date} {doc.posting_time}").isoformat(),
		"receipt": receipt_dict(doc),
		"effects": cartbuild.server_effects(doc),
	}


def may_read_invoice(doc) -> bool:
	"""M2: a cashier reads their own invoices; a supervisor any invoice of a profile they may use."""
	return doc.owner == frappe.session.user or common.is_supervisor()


def _replay(name: str, payload_hash: str, request_id: str) -> dict:
	doc = frappe.get_doc(SI, name)
	if not may_read_invoice(doc):
		fail("IdempotencyKeyReused", "request_id belongs to another cashier", request_id=request_id)
	if doc.get("daybox_payload_hash") != payload_hash:
		fail("IdempotencyKeyReused", "request_id was used for a different payload",
			request_id=request_id, invoice=name)
	return sale_result(doc, True)


# ---- tenders ----------------------------------------------------------------------------------


def _apply_tenders(doc, tenders, profile, opening_entry=None, actor=None, pay_later=False, write_off_minor=0):
	"""Payment rows from the tenders. Returns {credit: [...], attempts: [...]} to settle after insert."""
	if not isinstance(tenders, list):
		fail("ValidationFailed", "tenders must be a list", reason="malformed")
	from daybox_adapter.api import payment

	allowed = {p.mode_of_payment for p in profile.get("payments")}
	payable = common.to_minor(doc.rounded_total or doc.grand_total)
	loyalty = common.to_minor(doc.loyalty_amount) if cint(doc.get("redeem_loyalty_points")) else 0
	due = payable - loyalty
	max_change = cint(frappe.conf.get("daybox_max_change_minor") or 500000)
	applied, seen, credit, attempts, change = 0, set(), [], [], 0
	for t in tenders:
		if not isinstance(t, dict):
			fail("ValidationFailed", "tender must be an object", reason="malformed")
		amt = common.minor(t.get("amount_minor"), "amount_minor", minimum=1)
		if t.get("credit_note"):
			if t["credit_note"] in {c["credit_note"] for c in credit}:
				fail("TenderInvalid", "Credit note used twice", credit_note=t["credit_note"])
			credit.append({"credit_note": t["credit_note"], "amount_minor": amt})
			applied += amt
			continue
		mode = t.get("mode_of_payment")
		if mode not in allowed or mode in seen:
			fail("TenderInvalid", f"Invalid tender {mode}", mode=mode)
		seen.add(mode)
		mop = frappe.get_cached_doc("Mode of Payment", mode)
		account = frappe.db.get_value("Mode of Payment Account", {"parent": mode, "company": doc.company}, "default_account")
		if not account:
			fail("ModeNotMapped", f"Mode of Payment {mode} has no account", mode=mode)
		tendered = t.get("tendered_minor")
		row_amount = amt
		if tendered is not None:
			tendered = common.minor(tendered, "tendered_minor", minimum=1)
			if tendered != amt:
				if mop.type != "Cash" or tendered < amt:
					fail("TenderInvalid", "Only cash can be tendered above the applied amount", mode=mode)
				if tendered - amt > max_change:
					fail("TenderInvalid", "Change above the configured ceiling", mode=mode, max_change_minor=max_change)
				row_amount = tendered
				change += tendered - amt
		ref = t.get("reference_no")
		if ref is not None and (not isinstance(ref, str) or len(ref) > 140):
			fail("ValidationFailed", "reference_no must be a string of at most 140 characters", reason="reference_no")
		if t.get("attempt_id"):
			att = payment.claim_for_tender(t["attempt_id"], mode, amt, opening_entry, actor)
			attempts.append(att.name)
			# a connected card names its attempt by our transaction number: the bill keeps the approval code instead
			ref = (att.approval_code or ref) if att.name.startswith("crd-") else (ref or att.approval_code)
		applied += amt
		row = {"mode_of_payment": mode, "account": account, "type": mop.type, "amount": common.to_money(row_amount), "reference_no": ref}
		from daybox_adapter.api import cardbatch

		cardbatch.mark_tender(doc, row, mop.type, t)  # OI-06 / T-HW1: integrated or manual, decided here, never by the client
		doc.append("payments", row)
	if credit:
		from daybox_adapter.api import credit as credit_mod

		credit_mod.validate(doc, credit, profile)
	outstanding = 0
	if applied < due and (pay_later or write_off_minor):
		# pay later and write-off (W6): a shortfall is a write-off (up to the amount asked for) and, when the tenant allows it
		# and the customer is named, an outstanding amount left on the invoice. Both are explicit in the request.
		short = due - applied
		if change:
			# cash handed back while the bill is short: ERPNext gives change only above the grand total, so it would book
			# the cash over its applied amount as paid and leave the invoice overpaid (negative outstanding)
			fail("TenderInvalid", "No cash change on a bill that is paid short", reason="change_with_shortfall", shortfall_minor=short,
				change_minor=change)
		if write_off_minor > short:
			fail("TenderInvalid", "write_off_minor is above the shortfall", reason="write_off_exceeds", shortfall_minor=short)
		outstanding = short - write_off_minor
		if outstanding:
			payment.check_pay_later(doc, profile, outstanding)
		if write_off_minor:
			payment.apply_write_off(doc, profile, write_off_minor)
	elif applied < due:
		fail("TenderShort", "Tenders do not cover the total", payable_minor=payable, loyalty_minor=loyalty,
			due_minor=due, applied_minor=applied, outstanding_minor=due - applied)
	if not doc.get("payments"):
		# native wants one payment row on a POS invoice: a sale paid wholly by credit notes, or left wholly to pay later,
		# gets a zero row on the profile's default mode
		default = next((p for p in profile.get("payments") if p.get("default")), None) or profile.get("payments")[0]
		zero_account = frappe.db.get_value("Mode of Payment Account", {"parent": default.mode_of_payment, "company": doc.company}, "default_account")
		if not zero_account:
			fail("ModeNotMapped", f"Mode of Payment {default.mode_of_payment} has no account", mode=default.mode_of_payment)
		doc.append("payments", {"mode_of_payment": default.mode_of_payment, "account": zero_account, "amount": 0,
			"type": _cardbatch().mode_type(default.mode_of_payment)})
	if applied > due:
		fail("TenderInvalid", "Tenders exceed the total; only cash change is allowed via tendered_minor",
			payable_minor=payable, due_minor=due, applied_minor=applied)
	if credit and change:
		# ERPNext gives change only when the payments exceed the grand total; with credit notes (reconciled after the
		# insert, not payment rows) they never do, so the cash over the applied amount would be booked as paid and the
		# invoice overpaid once the notes are allocated. The change is the cash tendered over what it applies.
		doc.flags.keep_change_amount = True
		doc.change_amount = doc.base_change_amount = common.to_money(change)
	doc.calculate_taxes_and_totals()  # recompute paid_amount, change_amount, outstanding
	return {"credit": credit, "attempts": attempts, "write_off_minor": write_off_minor if outstanding or write_off_minor else 0,
		"outstanding_minor": outstanding}


_NATIVE_MAP = (
	("NegativeStockError", "StockInsufficient"),
	("PartialPaymentValidationError", "TenderShort"),
)


def map_native(exc):
	name = type(exc).__name__
	if isinstance(exc, frappe.TimestampMismatchError):  # a concurrent save of the same document: the same request, retried, wins
		frappe.db.rollback()
		fail("Unavailable", "The document changed under this request, retry the same request", reason="conflict", native_exc=name)
	for native, code in _NATIVE_MAP:
		if name == native:
			fail(code, common.plain(exc), native_exc=name)
	msg = common.plain(exc)
	if "Maximum discount for Item" in msg:
		fail("DiscountCapExceeded", msg, native_exc=name)
	if "is outdated" in msg:
		fail("ShiftStale", msg, native_exc=name)
	fail("ValidationFailed", msg, native_exc=name)


_map_native = map_native


# ---- operations -------------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
@common.retry_deadlock
def submit_sale(request_id: str, payload_hash: str, terminal_id: str, opening_entry: str, cart=None, tenders=None,
	expected_total_minor: int | None = None, allow_total_drift_minor: int = 0, customer: str | None = None,
	hold_ids=None, note: str | None = None, effects=None, ext_refs=None, supervisor_token: str | None = None,
	pay_later: bool = False, write_off_minor: int = 0, invoice_fields=None, remarks: str | None = None):
	is_sup = common.require_cashier()
	common.require_sales_invoice_mode()
	request_id = common.check_request_id(request_id)
	cart, tenders = common.parse(cart) or {}, common.parse(tenders) or []
	effects, ext_refs, hold_ids = common.parse(effects) or [], common.parse(ext_refs) or {}, common.parse(hold_ids) or []
	if not isinstance(cart, dict) or not isinstance(tenders, list) or not isinstance(effects, list) \
		or not isinstance(ext_refs, dict) or not isinstance(hold_ids, list):
		fail("ValidationFailed", "cart, tenders, effects, ext_refs and hold_ids have the wrong type", reason="malformed")
	if remarks is not None and (not isinstance(remarks, str) or len(remarks) > 500):
		fail("ValidationFailed", "remarks must be a string of at most 500 characters", reason="remarks")
	if note is not None and (not isinstance(note, str) or len(note) > 500):  # the same field as remarks, the same cap
		fail("ValidationFailed", "note must be a string of at most 500 characters", reason="remarks")
	note = note or remarks or None  # the till sends the bill remarks as `remarks`; `note` wins when both are set
	if expected_total_minor is None:
		fail("ValidationFailed", "expected_total_minor is required", reason="expected_total_minor")
	expected_total_minor = common.minor(expected_total_minor, "expected_total_minor", minimum=0)
	write_off_req = common.minor(write_off_minor or 0, "write_off_minor", minimum=0)
	pay_later = _strict_bool(pay_later, "pay_later")
	drift_req = common.minor(allow_total_drift_minor or 0, "allow_total_drift_minor", minimum=0)
	if drift_req > cint(frappe.conf.get("daybox_max_total_drift_minor") or 1000):
		fail("ValidationFailed", "allow_total_drift_minor above the configured ceiling", reason="drift_ceiling")
	profile_name = frappe.db.get_value(OE, opening_entry, "pos_profile")
	if not profile_name:
		fail("ShiftNotOpen", f"POS Opening Entry {opening_entry} not found", opening_entry=opening_entry)
	profile = common.profile_for_user(profile_name)
	sent_hash = common.strip_hash_prefix(payload_hash)
	server_hash = common.request_hash()  # the wire hash (doc 22 section 1.1): the body as received
	if sent_hash != server_hash:
		explain_as_sup = (is_sup and identity.role_approval_compat()) or bool(supervisor_token or cart.get("supervisor_token"))
		_explain_hash_mismatch(cart, profile, customer, explain_as_sup, expected_total_minor, server_hash, terminal_id)

	name = common.lock_name(request_id)
	skip_lock = bool(frappe.flags.get("daybox_skip_lock"))  # test hook: exercise the unique-index backstop
	if not skip_lock and not common.acquire_lock(name):
		fail("DuplicateInFlight", "A submit with this request_id is already running", request_id=request_id)
	try:
		common.begin_read_committed()  # fresh view: the winner may have committed after auth reads
		existing = frappe.db.get_value(SI, {"daybox_request_id": request_id}, "name")
		if existing:
			return _replay(existing, server_hash, request_id)

		oe = _lock_opening(opening_entry, exclusive=False)  # shared fence, held to commit
		if oe.status != "Open" or oe.docstatus != 1:
			fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
		if oe.daybox_state == "Closing":
			fail("ShiftClosing", "The shift is being closed", opening_entry=opening_entry)
		if (oe.daybox_terminal_id or terminal_id) != terminal_id:
			fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
		actor = frappe.session.user
		approver = common.approval(oe.user, is_sup)  # compat only: a supervisor on another cashier's shift
		if oe.user != actor:
			# Invoices are matched to the shift by owner (native closing), so only the shift's cashier sells (a supervisor
			# completes an override sale through a supervisor token on the cashier's own session; the role path is compat).
			if not approver:
				fail("PermissionDenied", "The shift belongs to another cashier")
			actor = oe.user
		token = supervisor_token or (cart.get("supervisor_token") if isinstance(cart.get("supervisor_token"), str) else None)
		appr = identity.Approval(token, "sale_override", request_id, terminal_id, opening_entry, oe.user, is_sup=is_sup,
			role_user=approver, payload_hash=server_hash)
		if getdate(oe.period_start_date) != getdate():
			fail("ShiftStale", "The shift was opened on an earlier day; close it and open a new one",
				opening_entry=opening_entry)
		profile = common.profile_for_user(oe.pos_profile)
		if frappe.flags.get("daybox_test_hold_s"):  # test hook: hold the shift fence to exercise close ordering
			import time

			time.sleep(frappe.flags.daybox_test_hold_s)

		req = {"request_id": request_id, "payload_hash": server_hash, "terminal_id": terminal_id,
			"customer": customer or cart.get("customer"), "note": note,
			"cashier": oe.user}
		from daybox_adapter.api import posfields

		# POS Settings invoice fields (parity 01): checked before the build, so a bad or non-settable field never builds a bill
		extra_fields = posfields.check_invoice_fields(invoice_fields)
		try:
			doc = cartbuild.build_invoice(cart, profile, req, is_sup=(is_sup and identity.role_approval_compat()) or bool(appr.peek()))
		except DayBoxError:
			raise
		except frappe.ValidationError as e:
			map_native(e)
		for name, v in extra_fields.items():  # cashier-settable fields only (custom or SAFE_STANDARD): no money, stock or accounts
			doc.set(name, v)
		override = _has_override(cart, drift_req, barcode.verify_cart(cart.get("lines"))) or bool(getattr(doc, "daybox_discount_override", False))
		if approver and not override:
			fail("PermissionDenied", "The shift belongs to another cashier")
		if override:
			approver = appr.need("This sale needs a supervisor's approval (rate override, discount above the cap or total drift)")
			identity.audit("sale.override", user=actor, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
				request_id=request_id, approver=approver, details={"rate_override": any(ln.get("rate_minor") is not None for ln in cart.get("lines") or []),
					"discount_override": bool(getattr(doc, "daybox_discount_override", False)), "drift_minor": drift_req})
		if approver:
			doc.daybox_approved_by = approver
		# The client's total is checked before its tenders: a stale preview is a TotalsMismatch, not a TenderShort
		payable = common.to_minor(doc.rounded_total or doc.grand_total)
		drift = drift_req if approver else 0
		if getattr(doc, "daybox_price_drift", None):
			fail("TotalsMismatch", "A list price changed since the client's catalogue", reason="price_drift",
				expected_minor=expected_total_minor, payable_minor=payable, totals=totals_dict(doc), price_drift=doc.daybox_price_drift)
		if abs(payable - expected_total_minor) > drift:
			fail("TotalsMismatch", "Server total differs from the client preview", reason="totals_changed",
				expected_minor=expected_total_minor, payable_minor=payable, totals=totals_dict(doc))
		_check_effects(doc, effects)
		try:
			settle = _apply_tenders(doc, tenders, profile, opening_entry, actor, pay_later=pay_later, write_off_minor=write_off_req)
		except DayBoxError:
			raise
		except frappe.ValidationError as e:
			map_native(e)
		if settle["write_off_minor"]:
			from daybox_adapter.api import payment as payment_mod

			if settle["write_off_minor"] > payment_mod.write_off_limit(profile):
				approver = appr.need("This write-off is above the tenant limit and needs a supervisor",
					threshold_minor=payment_mod.write_off_limit(profile), write_off_minor=settle["write_off_minor"], approval_for="write_off")
				doc.daybox_approved_by = approver
			identity.audit("sale.write_off", user=actor, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
				request_id=request_id, approver=approver, amount_minor=settle["write_off_minor"],
				details={"outstanding_minor": settle["outstanding_minor"]})
		from daybox_adapter.api import cardbatch

		cardbatch.refuse_manual_while_unresolved(doc, actor, terminal_id, oe.pos_profile, opening_entry, request_id,
			attempts_claimed=settle["attempts"])  # CT-07: never key a code over an unresolved attempt
		no_code_by = cardbatch.no_code_approval(doc, appr, profile)  # a keyed card without its approval code
		if no_code_by:
			approver = no_code_by
			doc.daybox_approved_by = approver
		dup_by = cardbatch.duplicate_approval(doc, appr, terminal_id, actor, oe.pos_profile, opening_entry, request_id)  # M4
		if dup_by:
			approver = dup_by
			doc.daybox_approved_by = approver
		cardbatch.audit_manual(doc, actor, terminal_id, oe.pos_profile, opening_entry, request_id)
		prices = [flt(r.price_list_rate) for r in doc.items if not r.get("is_free_item")]
		rows_sig = common.row_signature(doc)

		# Bin rows are locked as late as possible (just before the insert, where the stock validation runs), so
		# the lock is held for the posting only, not for the whole request (DEVIATIONS 29)
		cartbuild.lock_bins(cart.get("lines") or [], profile)
		cartbuild.recheck_after_lock(cart.get("lines") or [], profile)
		common.stamp(doc, actor)
		partial = bool(settle["credit"]) or bool(settle["outstanding_minor"])
		try:
			if partial:
				# Native refuses a Sales Invoice paid short unless the profile allows it. That is lifted on this
				# document only, never by writing the POS Profile row (an X lock on it, held to commit, made every
				# credit sale and every shift_open of the profile queue, review N6). Short tenders without a
				# credit note never reach here: _apply_tenders refuses them first.
				doc.validate_full_payment = lambda: None
			# the totals and prices are checked at before_save/before_submit/on_submit too: every other app's validate has
			# run by then and none of their before_submit or on_submit hooks has (review D1)
			guard = lambda d, stage: _check_totals(d, payable, prices, rows_sig, profile, stage)  # noqa: E731
			common.install_guard(doc, guard)
			common.insert_submitted(doc, actor)
			if common.legacy("reload"):
				doc.reload()
		except UniqueValidationError as e:
			if not _is_request_id_collision(e):
				if "Bin" in str(e):  # two first sales of an item inserted its Bin row at once (review N13)
					frappe.db.rollback()
					fail("Unavailable", "The stock record of an item was created at the same moment, retry the same request",
						reason="bin_race")
				raise
			_clear_unique_message()
			frappe.db.rollback()  # a fresh view is needed to see the winner
			existing = frappe.db.get_value(SI, {"daybox_request_id": request_id}, "name")
			if not existing:
				raise
			return _replay(existing, server_hash, request_id)
		except DayBoxError:
			raise
		except frappe.ValidationError as e:
			map_native(e)
		guard(doc, "post_submit")
		if settle["credit"]:
			from daybox_adapter.api import credit

			credit.apply_to_invoice(doc, settle["credit"], actor)
			doc.reload()
		if settle["attempts"]:
			from daybox_adapter.api import payment

			payment.mark_applied(settle["attempts"], doc.name)
		if hold_ids:
			from daybox_adapter.api import extension

			extension.confirm_holds(request_id, hold_ids, doc.name)
		result = sale_result(doc, False)
		frappe.db.commit()  # one commit, then the lock is released in finally
		return result
	except BaseException:
		# roll back BEFORE the lock goes (like common.request_lock): a replay of this request_id that takes the lock in
		# between must not see, or wait on, the uncommitted rows of this failed attempt
		frappe.db.rollback()
		raise
	finally:
		if not skip_lock:
			common.release_lock(name)


def _check_totals(doc, payable, prices, rows_sig, profile, stage):
	"""The invoice must still carry the total, the prices and the rows the client was quoted. When another app's hook changed
	them, say so with the hook names (``hooks``: seen changing them, ``candidate_hooks``: every other-app handler on the
	document), and the profile's ``external_pricing_engine`` (review D1, R4-1)."""
	now = common.to_minor(doc.rounded_total or doc.grand_total)
	price_changed = doc.selling_price_list != profile.selling_price_list or [
		flt(r.price_list_rate) for r in doc.items if not r.get("is_free_item")] != prices
	rows_changed = common.row_signature(doc) != rows_sig
	if now == payable and not price_changed and not rows_changed:
		return
	frappe.db.rollback()
	names = common.hook_names(doc)
	if names["hooks"] or names["candidate_hooks"]:
		if stage in ("before_save", "before_submit"):
			msg = "A hook of another app changed the total, a price or a row of the sale; the sale was rolled back before the submit hooks ran"
		elif stage in ("after_insert", "on_update"):
			msg = ("A hook of another app changed the total, a price or a row of the sale; the sale was rolled back before the "
				f"{stage} hooks of other apps ran")
		else:
			msg = "A hook of another app changed the total, a price or a row of the sale"
		reason = "hook_changed_total" if now != payable else "hook_changed_price" if price_changed else "hook_changed_rows"
		fail("TotalsMismatch", msg, reason=reason, expected_minor=payable, got_minor=now, stage=stage,
			external_pricing_engine=common.external_pricing_engine(profile), **names)
	if now != payable:
		fail("TotalsMismatch", "Totals changed during submit", expected_minor=payable)
	if rows_changed and not price_changed:
		fail("TotalsMismatch", "The server changed the rows of the sale during submit", reason="rows_changed")
	fail("TotalsMismatch", "The server changed the price list or a price during submit", reason="price_list_changed")


def _explain_hash_mismatch(cart, profile, customer, is_sup, expected_total_minor, server_hash, terminal_id):
	"""A hash that differs usually means the client priced from another state than the server's: an item
	that is gone, a price that moved, a total that is stale. Say which, before saying "hash mismatch"."""
	for ln in cart.get("lines") or []:
		code = ln.get("item_code") if isinstance(ln, dict) else None
		if not code or not isinstance(code, str) or not frappe.db.exists("Item", code):
			fail("ItemNotFound", f"Item {code} not found", item_code=code)
	try:
		doc = cartbuild.build_invoice(cart, profile, {"customer": customer or cart.get("customer"), "terminal_id": terminal_id}, is_sup)
	except DayBoxError:
		raise
	except frappe.ValidationError as e:
		map_native(e)
	payable = common.to_minor(doc.rounded_total or doc.grand_total)
	frappe.db.rollback()
	if payable != expected_total_minor or getattr(doc, "daybox_price_drift", None):
		fail("TotalsMismatch", "Server total differs from the client preview (the client's prices are not the server's)",
			expected_minor=expected_total_minor, payable_minor=payable, totals=totals_dict(doc), reason="price_drift",
			price_drift=getattr(doc, "daybox_price_drift", None))
	fail("ValidationFailed", "payload_hash does not match the request", reason="payload_hash_mismatch",
		server_payload_hash=f"sha256:{server_hash}")


def _has_override(cart, drift, labels=None) -> bool:
	"""Does the request ask for something only a supervisor may approve? A price-embedded label's rate is the tenant rule's, not an override."""
	if drift:
		return True
	labels = labels or {}
	return any(ln.get("rate_minor") is not None and not (i in labels and labels[i]["kind"] == "price")
		for i, ln in enumerate(cart.get("lines") or []))


def _check_effects(doc, effects):
	"""Effects the client lists must equal the server's own (D2); the server's amounts always win."""
	if not effects:
		return
	mine = cartbuild.server_effects(doc)
	key = lambda e: (e.get("ext"), e.get("ref_id"), e.get("kind"), cint(e.get("amount_minor")))  # noqa: E731
	if sorted(map(key, effects)) != sorted(map(key, mine)):
		fail("TotalsMismatch", "Effects differ from what the server computed", reason="effects",
			server_effects=mine, sent_effects=effects)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def find_sale(request_id: str):
	"""Query-before-retry. in_flight: lock held; committed: row present; not_yours: present, another cashier's sale (no
	details); absent: neither."""
	is_sup = common.require_cashier()
	request_id = common.check_request_id(request_id)
	if common.lock_in_use(common.lock_name(request_id)):
		return {"meta": common.meta(), "found": False, "state": "in_flight"}
	common.end_snapshot()  # fresh transaction
	name = frappe.db.get_value(SI, {"daybox_request_id": request_id}, "name")
	if not name:
		from daybox_adapter.api import returns

		other = returns.committed_elsewhere(request_id)
		if other:
			return {"meta": common.meta(), "found": True, "state": "committed_elsewhere", "elsewhere": other}
		return {"meta": common.meta(), "found": False, "state": "absent"}
	doc = frappe.get_doc(SI, name)
	if not may_read_invoice(doc):
		# M2: another cashier's sale stays unreadable (no totals, no receipt, no name). R5 H2: but it is not "absent":
		# a till restarted under another cashier read that as "never saved" and offered the bill again as unpaid.
		return {"meta": common.meta(), "found": True, "state": "not_yours"}
	state = "committed" if doc.docstatus == 1 else "cancelled"
	return {"meta": common.meta(), "found": True, "state": state, "sale": sale_result(doc, False),
		"payload_hash": doc.get("daybox_payload_hash")}


def _strict_bool(v, field):
	"""A real bool or 0/1 (also as int-like text); the strings "false"/"0" must not read as True."""
	if v is None:
		return False
	if isinstance(v, bool):
		return v
	if isinstance(v, (int, float)) and v in (0, 1):
		return bool(v)
	if isinstance(v, str) and v.strip().lower() in ("0", "1", "true", "false"):
		return v.strip().lower() in ("1", "true")
	fail("ValidationFailed", f"{field} must be a boolean", reason=field)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def receipt_data(invoice: str | None = None, request_id: str | None = None):
	common.require_cashier()
	if request_id and not invoice:
		invoice = frappe.db.get_value(SI, {"daybox_request_id": request_id}, "name")
	if not invoice or not frappe.db.exists(SI, invoice):
		fail("ItemNotFound", "Invoice not found", invoice=invoice)
	doc = frappe.get_doc(SI, invoice)
	if not doc.is_created_using_pos:
		fail("ProfileAccessDenied", "Not a POS invoice", invoice=invoice)
	common.profile_for_user(doc.pos_profile)
	if not may_read_invoice(doc):
		fail("ProfileAccessDenied", "Invoice belongs to another cashier", invoice=invoice)
	return {"meta": common.meta(), **receipt_dict(doc)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def bill_void(request_id: str, terminal_id: str, opening_entry: str, amount_minor: int, lines_hash: str, reason_code: str,
	remarks: str | None = None, supervisor_token: str | None = None):
	"""A whole-bill void before any tender (the cart is dropped): audited, idempotent by ``request_id``. Above
	``bootstrap.pos.void_approval_over_minor`` it needs a ``bill_void`` supervisor token bound to the bill's payable and the hash of its
	lines (SESSION_CONTRACT 3.3); the reason must be one of ``bootstrap.pos.void_reasons`` (any non-blank text when that list is empty)."""
	is_sup = common.require_cashier()
	request_id = common.check_request_id(request_id)
	amount = common.minor(amount_minor, "amount_minor", minimum=0)
	if not isinstance(lines_hash, str) or not lines_hash.strip() or len(lines_hash) > 80:
		fail("ValidationFailed", "lines_hash is required", reason="lines_hash")
	cfg = barcode.pos_settings(frappe.db.get_value("POS Opening Entry", opening_entry, "pos_profile") if isinstance(opening_entry, str) else None)
	if not isinstance(reason_code, str) or not reason_code.strip() or len(reason_code) > 140 or (cfg["void_reasons"] and reason_code not in cfg["void_reasons"]):
		fail("ValidationFailed", "reason_code must be one of the configured void reasons", reason="void_reason", allowed=cfg["void_reasons"])
	if remarks is not None and (not isinstance(remarks, str) or len(remarks) > 500):
		fail("ValidationFailed", "remarks must be a string of at most 500 characters", reason="remarks")
	with common.request_lock(request_id):
		common.begin_read_committed()
		vhash = common.payload_hash({"terminal_id": terminal_id, "shift_id": opening_entry, "amount_minor": amount,
			"lines_hash": common.strip_hash_prefix(lines_hash), "reason_code": reason_code})
		prior = frappe.db.get_value(identity.AUDIT_DT, {"event": "bill.void", "request_id": request_id},
			["name", "approver", "amount_minor", "details", "user"], as_dict=True)
		oe = _lock_opening(opening_entry, exclusive=False)
		# auth and scope checks come before any replay answer: a replay is not a way to read another shift's void
		if (oe.daybox_terminal_id or terminal_id) != terminal_id:
			fail("TerminalNotRegistered", "Shift belongs to another terminal", opening_entry=opening_entry)
		role_user = common.approval(oe.user, is_sup)
		if oe.user != frappe.session.user and not role_user:
			fail("PermissionDenied", "The shift belongs to another cashier")
		if prior:
			try:
				pd = json.loads(prior.details or "{}")
			except ValueError:
				pd = {}
			if pd.get("payload_hash") != vhash or cint(prior.amount_minor) != amount:
				fail("IdempotencyKeyReused", "request_id was used for another void", request_id=request_id)
			if prior.user != frappe.session.user and not is_sup:
				fail("PermissionDenied", "This void was made by another user", request_id=request_id)
			return {"meta": common.meta(), "request_id": request_id, "voided": True, "replayed": True, "approved_by": prior.approver}
		if oe.status != "Open" or oe.docstatus != 1:
			fail("ShiftNotOpen", f"{opening_entry} is not open", opening_entry=opening_entry)
		approver = role_user
		over = cfg["void_approval_over_minor"]
		# A token that is supplied is always spent by the void it was issued for (single use, bound to this request, bill and lines);
		# without a token one is demanded only above the threshold.
		if not approver and (supervisor_token or (over is not None and amount > over)):
			approver = identity.Approval(supervisor_token, "bill_void", request_id, terminal_id, opening_entry, oe.user, is_sup=is_sup,
				amount_minor=amount, payload_hash=common.strip_hash_prefix(lines_hash)).need("This void needs a supervisor",
				threshold_minor=over, amount_minor=amount)
		identity.audit("bill.void", user=frappe.session.user, terminal_id=terminal_id, pos_profile=oe.pos_profile, opening_entry=opening_entry,
			request_id=request_id, approver=approver, amount_minor=amount, details={"reason_code": reason_code, "remarks": remarks,
				"lines_hash": lines_hash, "payload_hash": vhash, "shift_user": oe.user})
		frappe.db.commit()
		return {"meta": common.meta(), "request_id": request_id, "voided": True, "replayed": False, "approved_by": approver}


def _cardbatch():
	from daybox_adapter.api import cardbatch

	return cardbatch
