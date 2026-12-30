# SPDX-License-Identifier: GPL-3.0-only
"""Phase 6: ADAPTER_REQUESTS 9, 10, 11, the mixed refund (DBX-24) and the identity layer (SESSION_CONTRACT, THREAT_MODEL P0-1 to P0-6).

Plain ``unittest`` on the supertester site, in-process (the HTTP side is in ``test_phase4_http``). The identity tests run with the
session layer on and the role-approval compatibility switch OFF: the supervisor token is the only way to approve. A user's calls carry
the terminal-agnostic test session unless a test installs a real token (``frappe.local.daybox_session_token``; ``""`` is "no token").

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_phase6
"""

import hashlib
import json
import time
import unittest
from unittest import mock

import frappe

from daybox_adapter.api import identity
from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, PROFILE, SUP, conf_override, line, quote, sale, uid
from daybox_adapter.tests.test_returns import Ret

S1, S2 = P.S1, P.S2
C3 = "daybox.cashier3@dbxr.test"
PINS = {C1: "271846", C2: "482913", C3: "904317", SUP: "739105", S1: "615204", S2: "358046"}
TERM = "T-9"
AUD = "DayBox Audit Event"


def events(event=None, **filters):
	frappe.db.rollback()
	f = dict(filters)
	if event:
		f["event"] = event
	return frappe.get_all(AUD, filters=f, fields=["event", "user", "approver", "request_id", "amount_minor", "details", "terminal_id"], order_by="creation")


class Base6(Ret):
	"""The session layer is on, the role approval is off."""

	@classmethod
	def setUpClass(cls):
		cls._compat = dict(identity.COMPAT_OVERRIDE)
		identity.COMPAT_OVERRIDE["session"] = False
		identity.COMPAT_OVERRIDE["role_approval"] = True  # the clean-up of earlier runs' shifts is the legacy supervisor close
		super().setUpClass()
		identity.COMPAT_OVERRIDE["role_approval"] = False
		frappe.set_user("Administrator")
		if not frappe.db.exists("User", C3):  # a third cashier for the lockout tests (the earlier suites never had one on every site)
			d = frappe.get_doc({"doctype": "User", "email": C3, "first_name": "cashier3", "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "roles": [{"role": "DayBox Cashier"}]})
			d.flags.ignore_permissions = True
			d.insert()
			frappe.db.commit()
		P.ensure_p3()
		with conf_override(daybox_pin_iterations=2000):
			for u, pin in PINS.items():
				if frappe.db.exists("User", u):
					identity.set_pin(u, pin)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		clear_token()
		try:
			identity.COMPAT_OVERRIDE["role_approval"] = True  # a drawer that paid out refunds closes with a variance: legacy supervisor close
			super().tearDownClass()
		finally:
			identity.COMPAT_OVERRIDE.clear()
			identity.COMPAT_OVERRIDE.update(cls._compat)
			clear_token()

	def setUp(self):
		clear_token()

	# helpers -------------------------------------------------------------------------------------------------
	def start(self, user, pin=None, terminal=TERM, profile=PROFILE):
		from daybox_adapter.api import session_start

		self.as_(user)
		frappe.local.daybox_session_token = ""
		return session_start(terminal_id=terminal, pos_profile=profile, pin=PINS[user] if pin is None else pin)

	@staticmethod
	def fresh_terminal():
		"""A terminal name no earlier run has used: the per-terminal lockout counts an hour of failures, so a test that fails PINs
		on a shared name would lock it for the next run (and its neighbours)."""
		return "T-F-" + uid()[:8]

	def approve(self, session_user, action, rid, sup, scope, pin=None, terminal=TERM):
		from daybox_adapter.api import supervisor_approve

		self.as_(session_user)
		return supervisor_approve(action=action, terminal_id=terminal, request_id=rid, supervisor_user=sup,
			supervisor_pin=PINS[sup] if pin is None else pin, scope=scope)["supervisor_token"]

	def row(self, token):
		frappe.db.rollback()
		return frappe.db.get_value("DayBox Approval Token", {"token_hash": hashlib.sha256(token.encode()).hexdigest()}, "*", as_dict=True)

	def error_of(self, fn, *a, **kw):
		try:
			fn(*a, **kw)
		except Exception as e:  # noqa: BLE001
			frappe.db.rollback()
			return e
		self.fail("no error raised")


def clear_token():
	if getattr(frappe.local, "daybox_session_token", None) is not None:
		del frappe.local.daybox_session_token


# ---- ADAPTER_REQUESTS 9, 10, 11 ---------------------------------------------------------------------------------


class TestRequests9To11(Base6):
	def test_9_blind_count_cashier_gets_no_figures_supervisor_does(self):
		from daybox_adapter.api import shift_close, shift_close_abort, shift_close_prepare

		self.as_(C2)
		prep = shift_close_prepare(opening_entry=self.oe)
		for k in ("expected", "invoice_count", "net_sales_minor", "taxes"):
			self.assertNotIn(k, prep)
		self.assertEqual(prep["shift"]["status"], "Closing")
		self.assertIn("Cash", {m["mode_of_payment"]: m["is_cash"] for m in prep["modes"]})
		self.assertTrue({m["mode_of_payment"] for m in prep["modes"]} >= {"Cash", "Card"})
		self.assertIn("unconfirmed_attempts", prep)
		self.as_(SUP)
		fig = shift_close_prepare(opening_entry=self.oe)  # a supervisor keeps the figures (the drain, S31)
		self.assertTrue(fig["expected"] and "invoice_count" in fig and "net_sales_minor" in fig and "taxes" in fig)
		self.as_(C2)
		shift_close_abort(opening_entry=self.oe)

	def test_9_the_close_result_carries_the_expected_figures_after_the_count(self):
		from daybox_adapter.api import shift_close, shift_close_prepare

		S.close_stale(S.PROFILE2)
		self.as_(C1)
		oe = S.open_shift(C1, terminal="T-6C", profile=S.PROFILE2, cash=5000)
		shift_close_prepare(opening_entry=oe)
		out = shift_close(opening_entry=oe, request_id=uid(), counts=[{"mode_of_payment": m, "counted_minor": 5000 if m == "Cash" else 0}
			for m in ("Cash", "Card")][:1] + [{"mode_of_payment": e["mode_of_payment"], "counted_minor": 0} for e in S.expected_rows(oe) if e["mode_of_payment"] != "Cash"])
		cash = [r for r in out["rows"] if r["mode_of_payment"] == "Cash"][0]
		self.assertEqual((cash["expected_minor"], cash["counted_minor"], cash["difference_minor"]), (5000, 5000, 0))

	def test_10_bill_send_status_follows_the_email_queue(self):
		from daybox_adapter.api import bill_send_status
		from daybox_adapter.api.bill import on_email_queue_update

		self.as_(C2)
		inv = self.submit(sale(uid(), self.oe, [line("DBX-0012")], self.card(quote([line("DBX-0012")])[0]), quote([line("DBX-0012")])[0]))["invoice"]
		frappe.set_user("Administrator")
		for how in ("read", "hook"):
			eq = frappe.get_doc({"doctype": "Email Queue", "sender": "bill@dbxr.test", "message": "m", "status": "Not Sent", "reference_doctype": "Sales Invoice",
				"reference_name": inv, "recipients": [{"recipient": f"{how}@dbxr.test"}]})
			eq.flags.ignore_permissions = True
			eq.insert(ignore_permissions=True)
			bs = frappe.get_doc({"doctype": "DayBox Bill Send", "send_id": f"BS-{uid()}", "request_id": uid(), "invoice": inv, "channel": "email",
				"recipient": f"{how}@dbxr.test", "source": "manual", "status": "queued", "provider_ref": eq.name})
			bs.flags.ignore_permissions = True
			bs.insert(ignore_permissions=True)
			frappe.db.commit()
			frappe.db.set_value("Email Queue", eq.name, "status", "Sent")
			frappe.db.commit()
			if how == "hook":
				on_email_queue_update(frappe.get_doc("Email Queue", eq.name))  # what doc_events Email Queue on_update calls
				frappe.db.commit()
				self.assertEqual(frappe.db.get_value("DayBox Bill Send", bs.name, "status"), "sent")
			else:
				self.assertEqual(frappe.db.get_value("DayBox Bill Send", bs.name, "status"), "queued")  # nothing synced yet
				self.as_(C2)
				rows = [r for r in bill_send_status(invoice=inv)["sends"] if r["provider_ref"] == eq.name]
				self.assertEqual(rows[0]["status"], "sent")
				frappe.db.rollback()
				self.assertEqual(frappe.db.get_value("DayBox Bill Send", bs.name, "status"), "sent")  # update on read: the stored row follows
				frappe.set_user("Administrator")
		from daybox_adapter import hooks

		self.assertEqual(hooks.doc_events["Email Queue"]["on_update"], "daybox_adapter.api.bill.on_email_queue_update")

	def test_11_the_client_wire_hash_of_shift_open_and_close_is_accepted_the_old_object_hash_is_not(self):
		from daybox_adapter.api import shift_close, shift_close_prepare, shift_open
		from daybox_adapter.api.errors import ValidationFailed

		def independent(body):  # doc 22 1.1 written out again: no adapter code
			def norm(x):  # an integral float is written as an integer (doc 22 1.1)
				if isinstance(x, dict):
					return {k: norm(v) for k, v in x.items() if k != "supervisor_token"}
				if isinstance(x, list):
					return [norm(v) for v in x]
				return int(x) if isinstance(x, float) and x == int(x) else x

			b = norm({k: v for k, v in body.items() if k not in ("request_id", "payload_hash")})
			return "sha256:" + hashlib.sha256(json.dumps(b, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()

		self.as_(C1)
		S.close_stale(S.PROFILE2)
		self.as_(C1)
		body = {"terminal_id": "T-6H", "pos_profile": S.PROFILE2, "request_id": uid(),
			"balance_details": [{"mode_of_payment": "Cash", "amount_minor": 2500}, {"mode_of_payment": "Card", "amount_minor": 0}]}
		# the old client hash: the sha256 of the core request object (a different shape: terminal, cashier, opening list)
		core = {"cashier": C1, "opening": [["Cash", 2500]], "request_id": body["request_id"], "terminal": "T-6H"}
		old = "sha256:" + hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
		e = self.error_of(shift_open, **body, payload_hash=old)
		self.assertIsInstance(e, ValidationFailed)
		self.assertEqual(e.details["reason"], "payload_hash_mismatch")
		self.assertEqual(e.details["server_payload_hash"], independent(body))  # the answer carries the hash to send
		out = shift_open(**body, payload_hash=independent(body))
		oe = out["shift"]["opening_entry"]
		self.assertFalse(out["replayed"])
		# close: the wire body has opening_entry, counts, variance_reason ...; supervisor_token is excluded at any depth
		shift_close_prepare(opening_entry=oe)
		cbody = {"opening_entry": oe, "request_id": uid(), "counts": [{"mode_of_payment": "Cash", "counted_minor": 2500}, {"mode_of_payment": "Card", "counted_minor": 0}]}
		e = self.error_of(shift_close, **cbody, payload_hash=old)
		self.assertEqual(e.details["reason"], "payload_hash_mismatch")
		shift_close_prepare(opening_entry=oe)
		h = independent(cbody)
		self.assertEqual(h, independent({**cbody, "supervisor_token": "x"}))
		res = shift_close(**cbody, payload_hash=h)
		self.assertEqual(res["total_difference_minor"], 0)


# ---- mixed refund (DBX-24) ---------------------------------------------------------------------------------------


class TestMixedRefund(Base6):
	def sold_cash(self, lines=None):
		cust = S.new_customer("DBX T Mixed")
		self.as_(C2)
		lines = lines or [line("DBX-0009", 2)]
		out = self.sell(lines, mode_split=[("Cash", quote(lines, customer=cust)[0])], customer=cust)
		return cust, out, out["totals"]["payable_minor"], self.row_names(out["invoice"])

	def refund_of(self, invoice, rows):
		"""The refund the server quotes for ``rows`` (a partial return of a taxed sale is not a plain fraction of the total)."""
		from daybox_adapter.api import return_prepare

		self.as_(C2)
		return return_prepare(invoice=invoice, rows=rows)["quote"]["refund_minor"]

	def test_cash_plus_credit_note_in_one_return(self):
		from daybox_adapter.api import customer_search

		cust, sold, pay, rows = self.sold_cash()
		cash_part = pay // 2
		refunds = [{"mode": "Cash", "amount_minor": cash_part}, {"mode": "credit_note", "amount_minor": pay - cash_part}]
		rid = uid()
		out = self.ret(sold["invoice"], [{"row": rows[0], "qty": 2}], refunds, pay, rid=rid)
		self.assertEqual((out["refunded_minor"], out["credit_note"]["balance_minor"]), (cash_part, pay - cash_part))
		self.assertEqual(out["refund_mode"], "original_tender")
		frappe.db.rollback()
		doc = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual([(p.mode_of_payment, round(p.amount * 100)) for p in doc.payments], [("Cash", -cash_part)])
		self.as_(C2)
		c = customer_search(term=cust, include_balances=True)["customers"][0]
		self.assertEqual(c["credit_balance_minor"], pay - cash_part)
		again = self.ret(sold["invoice"], [{"row": rows[0], "qty": 2}], refunds, pay, rid=rid)  # same request: the committed return
		self.assertTrue(again["replayed"])
		self.assertEqual(again["invoice"], out["invoice"])

	def test_the_older_mode_of_payment_spelling_and_the_single_mode_forms_still_work(self):
		cust, sold, pay, rows = self.sold_cash()
		one = [{"row": rows[0], "qty": 1}]
		r1 = self.refund_of(sold["invoice"], one)
		out = self.ret(sold["invoice"], one, [{"mode_of_payment": "Cash", "amount_minor": r1}], r1)
		self.assertEqual((out["refunded_minor"], "credit_note" in out), (r1, False))
		r2 = self.refund_of(sold["invoice"], one)
		out = self.ret(sold["invoice"], one, [], r2, mode="credit_note")
		self.assertEqual(out["credit_note"]["balance_minor"], r2)

	def test_rows_are_checked_against_the_original_tenders_and_the_sum(self):
		from daybox_adapter.api.errors import RefundTenderInvalid, ReturnNotAllowed

		cust, sold, pay, rows = self.sold_cash()
		whole = [{"row": rows[0], "qty": 2}]
		for refunds, why in (
			([{"mode": "Cash", "amount_minor": 100}, {"mode": "credit_note", "amount_minor": pay - 99}], "sum"),
			([{"mode": "Cash", "amount_minor": pay + 1000}, {"mode": "credit_note", "amount_minor": 1}], "sum"),
			([{"mode": "credit_note", "amount_minor": 100}, {"mode": "credit_note", "amount_minor": pay - 100}], "credit_note_rows"),
			([{"mode": "Card", "amount_minor": 100, "reference_no": "REF0001"}, {"mode": "credit_note", "amount_minor": pay - 100}], "not_original"),
			([{"mode": "Cash", "amount_minor": 100}, {"mode": "credit_note", "amount_minor": pay - 100, "reference_no": "R1"}], "credit_note_row"),
		):
			with self.assertRaises(RefundTenderInvalid) as cm:
				self.ret(sold["invoice"], whole, refunds, pay)
			self.assertEqual(cm.exception.details["reason"], why, refunds)
		# cash above what the sale took in cash, net of change and earlier refunds
		one = [{"row": rows[0], "qty": 1}]
		r1 = self.refund_of(sold["invoice"], one)
		part = self.ret(sold["invoice"], one, [{"mode": "Cash", "amount_minor": r1}], r1)
		self.assertEqual(part["refunded_minor"], r1)
		# a sale paid 1000 in cash and the rest by card: a cash row for more than the 1000 is above what the mode paid
		cust2 = S.new_customer("DBX T Mixed")
		self.as_(C2)
		lines = [line("DBX-0009", 2)]
		due = quote(lines, customer=cust2)[0]
		split = self.sell(lines, mode_split=[("Cash", 1000), ("Card", due - 1000)], customer=cust2)
		srows = self.row_names(split["invoice"])
		with self.assertRaises(RefundTenderInvalid) as cm:
			self.ret(split["invoice"], [{"row": srows[0], "qty": 2}], [{"mode": "Cash", "amount_minor": 1500}, {"mode": "credit_note", "amount_minor": due - 1500}], due)
		self.assertEqual(cm.exception.details["reason"], "exceeds_paid")
		ok = self.ret(split["invoice"], [{"row": srows[0], "qty": 2}], [{"mode": "Cash", "amount_minor": 1000},
			{"mode": "Card", "amount_minor": 500, "reference_no": "RRNX001"}, {"mode": "credit_note", "amount_minor": due - 1500}], due)
		self.assertEqual((ok["refunded_minor"], ok["credit_note"]["balance_minor"]), (1500, due - 1500))
		# a walk-in sale cannot take a credit note row
		w = self.sell([line("DBX-0012", 1)], mode_split=[("Cash", quote([line("DBX-0012", 1)])[0])])
		wp = w["totals"]["payable_minor"]
		with self.assertRaises(ReturnNotAllowed) as cm:
			self.ret(w["invoice"], [{"row": self.row_names(w["invoice"])[0], "qty": 1}],
				[{"mode": "Cash", "amount_minor": 1}, {"mode": "credit_note", "amount_minor": wp - 1}], wp)
		self.assertEqual(cm.exception.details["reason"], "credit_note_customer")

	def test_another_tender_in_a_mixed_return_needs_the_supervisor_token(self):
		from daybox_adapter.api.errors import SupervisorRequired, SupervisorTokenInvalid

		cust, sold, pay, rows = self.sold_cash()
		refunds = [{"mode": "Card", "amount_minor": 100, "reference_no": "RRN0001"}, {"mode": "credit_note", "amount_minor": pay - 100}]
		with self.assertRaises(SupervisorRequired) as cm:
			self.ret(sold["invoice"], [{"row": rows[0], "qty": 2}], refunds, pay, mode="other_tender")
		self.assertEqual(cm.exception.details["approval"]["action"], "return_approval")
		self.assertEqual(cm.exception.details["approval"]["scope"]["amount_minor"], pay)
		from daybox_adapter.api import submit_return

		rid = uid()
		tok = self.approve(C2, "return_approval", rid, SUP, {"amount_minor": pay, "opening_entry": self.oe})
		self.as_(C2)
		kw = dict(request_id=rid, terminal_id=TERM, opening_entry=self.oe, return_against=sold["invoice"], rows=[{"row": rows[0], "qty": 2}], refunds=refunds,
			expected_refund_minor=pay, reason_code="damaged", remarks=None, refund_mode="other_tender")
		out = submit_return(**kw, payload_hash=S.wire_hash(kw), supervisor_token=tok)
		self.assertEqual((out["refunded_minor"], out["credit_note"]["balance_minor"]), (100, pay - 100))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "daybox_approved_by"), SUP)


# ---- identity: PINs, sessions --------------------------------------------------------------------------------------


class TestSessions(Base6):
	def test_session_start_checks_the_pin_server_side_and_mints_an_opaque_bound_token(self):
		out = self.start(C1)
		sess = out["session"]
		self.assertTrue(sess["token"].startswith("dbxs_") and len(sess["token"]) >= 48)
		self.assertEqual((sess["absolute_timeout_s"], sess["idle_timeout_s"]), (50400, 3600))
		self.assertEqual(out["expires_at"], sess["expires_at"])
		frappe.db.rollback()
		row = frappe.db.get_value("DayBox Session", {"session_id": sess["session_id"]}, "*", as_dict=True)
		self.assertEqual((row.user, row.terminal_id, row.pos_profile), (C1, TERM, PROFILE))
		self.assertEqual(row.token_hash, hashlib.sha256(sess["token"].encode()).hexdigest())
		self.assertNotIn(sess["token"], json.dumps(row, default=str))  # only the digest is stored
		hours = (frappe.utils.get_datetime(row.expires_at) - frappe.utils.get_datetime(row.issued_at)).total_seconds() / 3600
		self.assertAlmostEqual(hours, 14, places=2)
		self.assertTrue(events("auth.session_start", user=C1))
		# the token works with its user, terminal and profile ...
		from daybox_adapter.api import bootstrap, shift_status

		frappe.local.daybox_session_token = sess["token"]
		self.assertIn("shift", shift_status(pos_profile=PROFILE))
		self.assertEqual(bootstrap(terminal_id=TERM, pos_profile=PROFILE)["profile"]["name"], PROFILE)

	def test_wrong_pin_unknown_pin_and_a_locked_user_are_one_uniform_failure(self):
		from daybox_adapter.api.errors import AuthFailed

		seen = []
		term = self.fresh_terminal()
		for user, pin in ((C3, "000111"), (C3, "abc"), (C3, None)):
			e = self.error_of(self.start, user, pin=pin if pin is not None else "", terminal=term)
			self.assertIsInstance(e, AuthFailed)
			seen.append((str(e), {k: v for k, v in e.details.items() if k != "attempts_remaining"}, e.http_status_code))
		self.assertEqual(len(set(map(str, seen))), 1)
		self.assertEqual(seen[0][2], 401)
		# a user with no PIN at all is the same answer
		frappe.set_user("Administrator")
		frappe.db.delete("DayBox Cashier PIN", {"name": C3})
		frappe.db.commit()
		e = self.error_of(self.start, C3, pin="904317", terminal=term)
		self.assertEqual((str(e), {k: v for k, v in e.details.items() if k != "attempts_remaining"}), seen[0][:2])
		with conf_override(daybox_pin_iterations=2000):
			frappe.set_user("Administrator")
			identity.set_pin(C3, PINS[C3])
			frappe.db.commit()

	def test_per_user_lockout_even_the_right_pin_fails_then_the_window_passes(self):
		from daybox_adapter.api.errors import AuthFailed

		term = self.fresh_terminal()
		with conf_override(daybox_pin_max_failures=3, daybox_pin_window_s=3):
			for _ in range(3):
				self.assertIsInstance(self.error_of(self.start, C3, pin="000111", terminal=term), AuthFailed)
			self.assertIsInstance(self.error_of(self.start, C3, terminal=term), AuthFailed)  # the right PIN: refused while locked
			self.assertTrue(events("auth.pin_failed", user=C3))
			self.assertTrue(events("auth.locked", user=C3))
			self.assertTrue(identity._failures(user=C3, terminal_id=term) >= 3)
			time.sleep(3.3)
			self.assertEqual(self.start(C3, terminal=term)["user"], C3)  # the failures aged out
			self.assertEqual(identity._failures(user=C3, terminal_id=term), 0)  # and a success resets the tally

	def test_per_terminal_lockout_covers_every_user_of_the_terminal(self):
		from daybox_adapter.api.errors import AuthFailed

		lock = self.fresh_terminal()
		with conf_override(daybox_terminal_max_failures=3, daybox_terminal_window_s=3, daybox_pin_max_failures=50):
			for u in (C1, C2, C1):
				self.assertIsInstance(self.error_of(self.start, u, pin="000111", terminal=lock), AuthFailed)
			self.assertIsInstance(self.error_of(self.start, C2, terminal=lock), AuthFailed)
			self.assertEqual(self.start(C2, terminal=TERM)["user"], C2)  # another terminal is not locked
			time.sleep(3.3)
			self.assertEqual(self.start(C2, terminal=lock)["user"], C2)

	def test_the_pin_is_stored_hashed_with_the_configured_cost_and_compared_in_constant_time(self):
		frappe.db.rollback()
		row = frappe.db.get_value("DayBox Cashier PIN", C2, "*", as_dict=True)
		self.assertNotIn(PINS[C2], json.dumps(row, default=str))
		self.assertEqual((row.iterations, len(row.pin_hash), len(row.pin_salt)), (2000, 64, 32))
		self.assertEqual(row.pin_hash, hashlib.pbkdf2_hmac("sha256", PINS[C2].encode(), bytes.fromhex(row.pin_salt), 2000).hex())
		with conf_override(daybox_pin_iterations=3000):
			frappe.set_user("Administrator")
			identity.set_pin(C3, PINS[C3])
			frappe.db.commit()
			self.assertEqual(frappe.db.get_value("DayBox Cashier PIN", C3, "iterations"), 3000)
		with mock.patch.object(identity.hmac, "compare_digest", wraps=identity.hmac.compare_digest) as cd:
			self.start(C3)
			self.assertTrue(cd.called)

	def test_pin_policy_and_who_may_set_a_pin(self):
		from daybox_adapter.api import pin_set
		from daybox_adapter.api.errors import PermissionDenied, ValidationFailed

		self.as_("Administrator")
		for bad in ("123456", "111111", "12345", "12ab56", "000000", ""):
			with self.assertRaises(ValidationFailed) as cm:
				pin_set(user=C3, pin=bad)
			self.assertEqual(cm.exception.details["reason"], "pin_policy")
		self.as_(C1)
		with self.assertRaises(PermissionDenied):
			pin_set(user=C3, pin="904317")  # a cashier cannot
		with conf_override(daybox_pin_iterations=2000):
			self.as_(SUP)
			self.assertTrue(pin_set(user=C3, pin="904317")["pin_set"])
			with self.assertRaises(PermissionDenied):
				pin_set(user=S1, pin="615204")  # a supervisor PIN is reset by a System Manager
			self.as_("Administrator")
			self.assertTrue(pin_set(user=S1, pin="615204")["pin_set"])
		self.assertTrue(events("pin.set", user=C3))

	def test_binding_to_user_terminal_and_profile(self):
		from daybox_adapter.api import bootstrap, shift_open, shift_status
		from daybox_adapter.api.errors import SessionInvalid

		tok = self.start(C1)["session"]["token"]
		frappe.local.daybox_session_token = tok
		cases = (
			(lambda: shift_open(terminal_id="T-OTHER", pos_profile=PROFILE, request_id=uid(), balance_details=[]), "terminal_mismatch"),
			(lambda: bootstrap(terminal_id=TERM, pos_profile=S.PROFILE2), "profile_mismatch"),
		)
		for fn, reason in cases:
			e = self.error_of(fn)
			self.assertIsInstance(e, SessionInvalid)
			self.assertEqual(e.details["reason"], reason)
			frappe.local.daybox_session_token = tok
		self.as_(C2)  # C1's token under C2's credential
		frappe.local.daybox_session_token = tok
		self.assertEqual(self.error_of(shift_status).details["reason"], "user_mismatch")

	def test_every_method_needs_a_live_session(self):
		from daybox_adapter import api
		from daybox_adapter.api.errors import SessionInvalid

		calls = {
			"submit_sale": dict(request_id=uid(), payload_hash="sha256:" + "0" * 64, terminal_id=TERM, opening_entry=self.oe, cart={}, tenders=[], expected_total_minor=0),
			"submit_return": dict(request_id=uid(), payload_hash="sha256:" + "0" * 64, terminal_id=TERM, opening_entry=self.oe, return_against="X", rows=[], expected_refund_minor=0),
			"cash_movement": dict(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, kind="pay_in", mode_of_payment="Cash", amount_minor=1, reason_code="float"),
			"shift_open": dict(terminal_id=TERM, pos_profile=PROFILE, request_id=uid()),
			"shift_close": dict(opening_entry=self.oe, request_id=uid()),
			"shift_close_prepare": dict(opening_entry=self.oe),
			"shift_close_abort": dict(opening_entry=self.oe),
			"shift_status": dict(),
			"price_preview": dict(lines=[], pos_profile=PROFILE),
			"bootstrap": dict(),
			"find_sale": dict(request_id=uid()),
			"return_prepare": dict(invoice="X"),
			"recent_sales": dict(),
			"customer_search": dict(term="x"),
			"payment_attempt_report": dict(),
			"supervisor_approve": dict(action="sale_override", terminal_id=TERM, request_id=uid(), supervisor_user=SUP, supervisor_pin="1"),
			"session_end": dict(),
		}
		self.as_(C2)
		for name, kw in calls.items():
			frappe.local.daybox_session_token = ""
			e = self.error_of(getattr(api, name), **kw)
			self.assertIsInstance(e, SessionInvalid, name)
			self.assertEqual(e.details["reason"], "missing", name)
			frappe.local.daybox_session_token = "dbxs_" + "x" * 43
			self.assertEqual(self.error_of(getattr(api, name), **kw).details["reason"], "unknown", name)

	def test_expiry_absolute_idle_and_a_call_refreshes_last_seen(self):
		from daybox_adapter.api import shift_status
		from daybox_adapter.api.errors import SessionInvalid

		identity.revoke_user(C2, "locked")  # R2-08: C2 sits at the till with an open shift; C1 signs in after C2 locked it
		frappe.db.commit()
		sess = self.start(C1)["session"]
		frappe.local.daybox_session_token = sess["token"]
		n = lambda: frappe.utils.now_datetime()  # noqa: E731
		frappe.db.set_value("DayBox Session", {"session_id": sess["session_id"]}, "last_seen", n() - frappe.utils.datetime.timedelta(minutes=40))
		frappe.db.commit()
		shift_status()
		frappe.db.commit()
		self.assertLess((n() - frappe.utils.get_datetime(frappe.db.get_value("DayBox Session", {"session_id": sess["session_id"]}, "last_seen"))).total_seconds(), 60)
		frappe.db.set_value("DayBox Session", {"session_id": sess["session_id"]}, "last_seen", n() - frappe.utils.datetime.timedelta(minutes=61))
		frappe.db.commit()
		e = self.error_of(shift_status)
		self.assertIsInstance(e, SessionInvalid)
		self.assertEqual(e.details["reason"], "expired_idle")
		sess = self.start(C1)["session"]
		frappe.local.daybox_session_token = sess["token"]
		frappe.db.set_value("DayBox Session", {"session_id": sess["session_id"]}, "expires_at", n() - frappe.utils.datetime.timedelta(seconds=1))
		frappe.db.commit()
		self.assertEqual(self.error_of(shift_status).details["reason"], "expired_absolute")

	def test_revoked_at_logout_lock_supersede_and_shift_close(self):
		from daybox_adapter.api import session_end, session_lock, shift_close, shift_close_prepare, shift_open, shift_status

		def reason_of(tok, user):
			self.as_(user)
			frappe.local.daybox_session_token = tok
			return self.error_of(shift_status).details["reason"]

		a = self.start(C1)["session"]["token"]
		frappe.local.daybox_session_token = a
		session_end()
		self.assertEqual(reason_of(a, C1), "logout")
		b = self.start(C1)["session"]["token"]
		frappe.local.daybox_session_token = b
		session_lock()
		self.assertEqual(reason_of(b, C1), "locked")
		self.assertTrue(events("auth.session_lock", user=C1) and events("auth.session_end", user=C1))
		c = self.start(C1)["session"]["token"]  # the unlock is a new session_start with the PIN
		d = self.start(C1)["session"]["token"]
		self.assertEqual(reason_of(c, C1), "superseded")
		self.assertTrue(events("auth.superseded", user=C1))
		# shift close revokes the cashier's session on that terminal
		e1 = self.start(C2, terminal="T-9")["session"]["token"]
		frappe.local.daybox_session_token = e1
		shift_close_prepare(opening_entry=self.oe)
		shift_close(opening_entry=self.oe, request_id=uid(), counts=[{"mode_of_payment": r["mode_of_payment"], "counted_minor": r["expected_minor"]} for r in S.expected_rows(self.oe)])
		self.assertEqual(reason_of(e1, C2), "shift_closed")
		self.assertTrue(events("auth.token_revoked", user=C2))
		clear_token()
		self.__class__.oe = S.open_shift(C2)  # the class's shift again

	def test_compatibility_switches_are_labelled_default_off_and_visible_in_health(self):
		from daybox_adapter.api import health, shift_status

		self.assertEqual(identity.status(), {"session_required": True, "session_compat": False, "role_approval_compat": False})
		self.as_(SUP)  # R4-12: the posture is a supervisor's view
		self.assertEqual(health()["identity"]["session_required"], True)
		self.as_(C2)
		self.assertNotIn("identity", health(), "a cashier sees liveness only (R4-12)")
		identity.COMPAT_OVERRIDE["session"] = True
		try:
			frappe.local.daybox_session_token = ""
			self.assertIn("shift", shift_status())  # static tokens: no session needed
			with conf_override(daybox_production=1):
				self.assertFalse(health()["ok"])  # never in production
				self.as_(SUP)
				self.assertTrue(health()["identity"]["session_compat"])
				self.as_(C2)
		finally:
			identity.COMPAT_OVERRIDE["session"] = False
		health_session = None
		sess = self.start(C2)["session"]
		frappe.local.daybox_session_token = sess["token"]
		health_session = health()["session"]
		self.assertTrue(health_session["valid"])
		self.assertTrue(health_session["idle_expires_at"] and health_session["expires_at"])


# ---- identity: supervisor approvals ----------------------------------------------------------------------------------


class TestApprovals(Base6):
	def override_sale(self, rid=None, rate=10000):
		lines = [line("DBX-0006", rate_minor=rate)]
		due = quote([line("DBX-0006")])[0]  # an ordinary quote just to size the tender: the override quote follows
		return rid or uid(), lines

	def test_sale_override_needs_a_token_bound_to_the_request_hash_single_use(self):
		from daybox_adapter.api.errors import RateNotAllowed, SupervisorTokenInvalid

		self.as_(C2)
		lines = [line("DBX-0006", rate_minor=10000)]
		with self.assertRaises(RateNotAllowed):
			self.submit(sale(uid(), self.oe, lines, self.card(11800), 11800))  # a cashier cannot override
		kw = sale(uid(), self.oe, lines, self.card(11800), 11800)
		tok = self.approve(C2, "sale_override", kw["request_id"], SUP, {"payload_hash": kw["payload_hash"], "opening_entry": self.oe})
		row = self.row(tok)
		self.assertEqual((row.action, row.supervisor, row.cashier, row.terminal_id), ("sale_override", SUP, C2, TERM))
		self.assertLessEqual((frappe.utils.get_datetime(row.expires_at) - frappe.utils.now_datetime()).total_seconds(), 120)
		self.as_(C2)
		# another request id, and another hash, with this token: refused, and the token is not spent by the refusals
		other = sale(uid(), self.oe, lines, self.card(11800), 11800)
		e = self.error_of(self.submit, {**other, "supervisor_token": tok})
		self.assertIsInstance(e, (SupervisorTokenInvalid, RateNotAllowed))
		self.as_(C2)
		e = self.error_of(self.submit, {**kw, "supervisor_token": tok, "note": "changed"})  # the hash no longer matches
		self.assertEqual(type(e).__name__, "ValidationFailed")
		self.as_(C2)
		out = self.submit({**kw, "supervisor_token": tok})
		self.assertEqual(out["totals"]["payable_minor"], 11800)
		frappe.db.rollback()
		inv = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((inv.owner, inv.daybox_approved_by), (C2, SUP))
		self.assertTrue(self.row(tok).used_at)
		# a second use on a new request is refused: single use
		kw2 = sale(uid(), self.oe, lines, self.card(11800), 11800)
		self.as_(C2)
		e = self.error_of(self.submit, {**kw2, "supervisor_token": tok})
		self.assertIsInstance(e, SupervisorTokenInvalid)
		self.assertEqual(e.details["reason"], "used")
		for ev in ("supervisor.approve", "supervisor.approval_used", "sale.override"):
			self.assertTrue(events(ev, request_id=kw["request_id"]), ev)
		# the replay of the committed request needs no token and does not fail
		self.as_(C2)
		self.assertTrue(self.submit(kw)["replayed"])

	def test_a_request_that_rolls_back_leaves_the_token_usable_and_one_that_needs_none_does_not_spend_it(self):
		self.as_(C2)
		lines = [line("DBX-0006", rate_minor=10000)]
		kw = sale(uid(), self.oe, lines, self.card(1000), 11800)  # tenders short: refused after the approval was taken
		tok = self.approve(C2, "sale_override", kw["request_id"], SUP, {"payload_hash": kw["payload_hash"], "opening_entry": self.oe})
		self.as_(C2)
		from daybox_adapter.api.errors import TenderShort

		with self.assertRaises(TenderShort):
			self.submit({**kw, "supervisor_token": tok})
		frappe.db.rollback()
		self.assertFalse(self.row(tok).used_at)
		plain = sale(uid(), self.oe, [line("DBX-0012")], self.card(quote([line("DBX-0012")])[0]), quote([line("DBX-0012")])[0])
		tok2 = self.approve(C2, "sale_override", plain["request_id"], SUP, {"payload_hash": plain["payload_hash"], "opening_entry": self.oe})
		self.as_(C2)
		self.submit({**plain, "supervisor_token": tok2})
		self.assertFalse(self.row(tok2).used_at)  # no override in the sale: not consumed

	def test_scope_action_cashier_terminal_expiry_and_self_approval(self):
		from daybox_adapter import api
		from daybox_adapter.api.errors import AuthFailed, SupervisorRequired, SupervisorTokenInvalid

		rid = uid()
		kw = dict(request_id=rid, terminal_id=TERM, opening_entry=self.oe, kind="pay_in", mode_of_payment="Cash", amount_minor=700,
			reason_code="float", remarks=None)
		with conf_override(daybox_cash_movement_supervisor_over_minor=100):
			self.as_(C2)
			e = self.error_of(api.cash_movement, **kw)
			self.assertIsInstance(e, SupervisorRequired)
			self.assertEqual(e.details["approval"], {"action": "cash_movement", "scope": {"opening_entry": self.oe, "amount_minor": 700}})
			scope = {"amount_minor": 700, "opening_entry": self.oe}

			def refused(tok, reason, **over):
				self.as_(over.pop("user", C2))
				e = self.error_of(api.cash_movement, **{**kw, **over}, supervisor_token=tok)
				self.assertIsInstance(e, SupervisorTokenInvalid)
				self.assertEqual(e.details["reason"], reason)
				return e

			tok = self.approve(C2, "cash_movement", rid, SUP, scope)
			refused(tok, "scope", amount_minor=701).details["field"] == "amount_minor"
			refused(tok, "request_id", request_id=uid())
			self.as_(C1)  # another cashier cannot spend it (checked on the token itself: C1 has no shift on this terminal)
			e = self.error_of(identity.use_approval, tok, "cash_movement", rid, terminal_id=TERM, opening_entry=self.oe, shift_user=C2,
				amount_minor=700, consume=False)
			self.assertEqual((type(e), e.details["reason"]), (SupervisorTokenInvalid, "cashier"))
			tok_wrong_action = self.approve(C2, "return_approval", rid, SUP, scope)
			refused(tok_wrong_action, "action")
			tok_term = self.approve(C2, "cash_movement", rid, SUP, scope, terminal="T-OTHER")
			refused(tok_term, "terminal")
			frappe.db.set_value("DayBox Approval Token", self.row(tok).name, "expires_at", frappe.utils.now_datetime() - frappe.utils.datetime.timedelta(seconds=1))
			frappe.db.commit()
			refused(tok, "expired")
			refused("dbxa_nonsense", "unknown")
			good = self.approve(C2, "cash_movement", rid, SUP, scope)
			self.as_(C2)
			out = api.cash_movement(**kw, supervisor_token=good)
			self.assertEqual(frappe.db.get_value("DayBox Cash Movement", {"request_id": rid}, "approved_by"), SUP)
			self.assertTrue(self.row(good).used_at)
			self.as_(C2)
			self.assertTrue(api.cash_movement(**kw, supervisor_token=good)["replayed"])  # the committed request replays without the token
		# approvals: a non-supervisor and a wrong PIN are one AuthFailed, and a wrong PIN is an audit event
		before = len(events("auth.pin_failed", user=SUP))
		self.as_(C2)
		from daybox_adapter.api import supervisor_approve

		for who, pin in ((SUP, "000111"), (C1, PINS[C1])):
			e = self.error_of(supervisor_approve, action="cash_movement", terminal_id=self.fresh_terminal(), request_id=uid(), supervisor_user=who, supervisor_pin=pin,
				scope={"amount_minor": 1, "opening_entry": self.oe})
			self.assertIsInstance(e, AuthFailed)
			self.as_(C2)
		self.assertEqual(len(events("auth.pin_failed", user=SUP)), before + 1)
		self.assertTrue(events("supervisor.denied", approver=C1))
		# no self-approval: not for the session user's own session, nor for the supervisor who owns the shift
		sup_oe = S.open_shift(SUP, terminal="T-SUP6", profile=S.PROFILE2)
		for sess_user, shift in ((SUP, sup_oe), (C2, sup_oe)):
			self.as_(sess_user)
			e = self.error_of(supervisor_approve, action="cash_movement", terminal_id=TERM, request_id=uid(), supervisor_user=SUP,
				supervisor_pin=PINS[SUP], scope={"amount_minor": 1, "opening_entry": shift})
			self.assertIsInstance(e, SupervisorRequired, sess_user)
			self.assertEqual(e.details["reason"], "self_approval")
		self.assertTrue(self.approve(SUP, "cash_movement", uid(), S1, {"amount_minor": 1, "opening_entry": sup_oe}))  # another supervisor can
		S.close_shift(sup_oe, S1)

	def test_return_over_the_threshold_and_the_window_take_a_token_with_the_exact_refund(self):
		from daybox_adapter.api import submit_return
		from daybox_adapter.api.errors import SupervisorRequired, SupervisorTokenInvalid

		sold = self.sell([line("DBX-0009", 2)])
		pay = sold["totals"]["payable_minor"]
		rows = self.row_names(sold["invoice"])
		with conf_override(daybox_return_supervisor_over_minor=1):
			refunds = self.card(pay)
			refunds[0]["reference_no"] = "RRN0006"
			rid = uid()
			kw = dict(request_id=rid, terminal_id=TERM, opening_entry=self.oe, return_against=sold["invoice"], rows=[{"row": rows[0], "qty": 2}], refunds=refunds,
				expected_refund_minor=pay, reason_code="damaged", remarks=None, refund_mode="original_tender")
			self.as_(C2)
			e = self.error_of(submit_return, **kw, payload_hash=S.wire_hash(kw))
			self.assertIsInstance(e, SupervisorRequired)
			self.assertEqual(e.details["approval"]["action"], "return_approval")
			wrong = self.approve(C2, "return_approval", rid, SUP, {"amount_minor": pay - 1, "opening_entry": self.oe})
			self.as_(C2)
			e = self.error_of(submit_return, **kw, payload_hash=S.wire_hash(kw), supervisor_token=wrong)
			self.assertEqual((type(e), e.details["reason"], e.details["field"]), (SupervisorTokenInvalid, "scope", "amount_minor"))
			tok = self.approve(C2, "return_approval", rid, SUP, {"amount_minor": pay, "opening_entry": self.oe})
			self.as_(C2)
			out = submit_return(**kw, payload_hash=S.wire_hash(kw), supervisor_token=tok)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "daybox_approved_by"), SUP)
		self.assertTrue(events("return.created", request_id=rid) and events("supervisor.approval_used", request_id=rid))
		# outside the return window: the token is the way (the cashier alone is refused)
		old = self.sell([line("DBX-0012", 1)])
		frappe.db.set_value("Sales Invoice", old["invoice"], "posting_date", frappe.utils.add_days(frappe.utils.nowdate(), -400), update_modified=False)
		frappe.db.commit()
		op = old["totals"]["payable_minor"]
		rid2 = uid()
		kw2 = dict(request_id=rid2, terminal_id=TERM, opening_entry=self.oe, return_against=old["invoice"], rows=[{"row": self.row_names(old["invoice"])[0], "qty": 1}],
			refunds=[{"mode": "Card", "amount_minor": op, "reference_no": "RRN0007"}], expected_refund_minor=op, reason_code="damaged", remarks=None, refund_mode="original_tender")
		self.as_(C2)
		e = self.error_of(submit_return, **kw2, payload_hash=S.wire_hash(kw2))
		self.assertIsInstance(e, SupervisorRequired)
		self.assertEqual(e.details["approval_for"], "window")
		tok2 = self.approve(C2, "return_approval", rid2, SUP, {"amount_minor": op, "opening_entry": self.oe})
		self.as_(C2)
		self.assertTrue(submit_return(**kw2, payload_hash=S.wire_hash(kw2), supervisor_token=tok2)["invoice"])

	def test_close_variance_needs_a_variance_token_for_the_exact_difference(self):
		from daybox_adapter.api import shift_close, shift_close_prepare
		from daybox_adapter.api.errors import SupervisorTokenInvalid, VarianceApprovalRequired

		oe = S.open_shift(C1, terminal="T-6V", profile=S.PROFILE2, cash=10000)
		self.as_(C1)
		shift_close_prepare(opening_entry=oe)
		exp = {r["mode_of_payment"]: r["expected_minor"] for r in S.expected_rows(oe)}
		counts = [{"mode_of_payment": m, "counted_minor": a - (300 if m == "Cash" else 0)} for m, a in exp.items()]
		rid = uid()
		e = self.error_of(shift_close, opening_entry=oe, request_id=rid, counts=counts, variance_reason="short")
		self.assertIsInstance(e, VarianceApprovalRequired)
		self.assertEqual(e.details["approval"], {"action": "variance_approval", "scope": {"opening_entry": oe, "amount_minor": 300}})
		self.as_(C1)
		wrong = self.approve(C1, "variance_approval", rid, SUP, {"amount_minor": 299, "opening_entry": oe}, terminal="T-6V")
		self.as_(C1)
		e = self.error_of(shift_close, opening_entry=oe, request_id=rid, counts=counts, variance_reason="short", supervisor_token=wrong)
		self.assertEqual((type(e), e.details["reason"]), (SupervisorTokenInvalid, "scope"))
		tok = self.approve(C1, "variance_approval", rid, SUP, {"amount_minor": 300, "opening_entry": oe}, terminal="T-6V")
		self.as_(C1)
		out = shift_close(opening_entry=oe, request_id=rid, counts=counts, variance_reason="short", supervisor_token=tok)
		self.assertEqual((out["total_difference_minor"], out["variance_approved_by"]), (-300, SUP))
		self.assertTrue(events("shift.variance", request_id=rid))

	def test_the_role_alone_approves_nothing_and_the_compat_switch_restores_it(self):
		from daybox_adapter import api
		from daybox_adapter.api.errors import PermissionDenied

		rid = uid()
		kw = dict(request_id=rid, terminal_id=TERM, opening_entry=self.oe, kind="pay_in", mode_of_payment="Cash", amount_minor=700, reason_code="float")
		with conf_override(daybox_cash_movement_supervisor_over_minor=100):
			self.as_(SUP)  # a supervisor's own session on the cashier's shift: no second person, no approval by role
			with self.assertRaises(PermissionDenied):
				api.cash_movement(**kw)
			identity.COMPAT_OVERRIDE["role_approval"] = True
			try:
				self.as_(SUP)
				api.cash_movement(**kw)
				self.assertEqual(frappe.db.get_value("DayBox Cash Movement", {"request_id": rid}, "approved_by"), SUP)
			finally:
				identity.COMPAT_OVERRIDE["role_approval"] = False

	def test_the_audit_trail_is_append_only(self):
		ev = frappe.get_all(AUD, limit=1, pluck="name")
		self.assertTrue(ev)
		frappe.set_user("Administrator")
		d = frappe.get_doc(AUD, ev[0])
		d.details = "tampered"
		with self.assertRaises(frappe.PermissionError):
			d.save()
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(AUD, ev[0], force=True)
		with self.assertRaises(frappe.PermissionError):
			frappe.rename_doc(AUD, ev[0], "x" + ev[0], force=True)
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists(AUD, ev[0]))
		self.assertNotEqual(frappe.db.get_value(AUD, ev[0], "details"), "tampered")

	def test_a_payment_void_is_audited(self):
		from daybox_adapter.api import payment_attempt_report, payment_attempt_resolve

		aid = "att-" + uid()[:12]
		self.as_(C2)
		for state in ("created", "sent_to_device", "unknown"):
			payment_attempt_report(attempt={"attempt_id": aid, "state": state, "mode_of_payment": "Card", "amount_minor": 10000}, opening_entry=self.oe)
		self.as_(SUP)
		self.assertEqual(payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence="terminal shows no charge")["state"], "voided")
		ev = [e for e in events("payment.void") if json.loads(e.details or "{}").get("attempt") == aid]
		self.assertEqual((len(ev), ev[0].approver), (1, SUP))


# ---- downstream review R4: bootstrap.pos, label re-parse, price_check, loyalty_preview, bill_void, discount shares -------------------------------


def gs1(data):
	"""GS1 check digit written out again (weights 3,1 from the right): no adapter code."""
	t = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(reversed(data)))
	return str((10 - t % 10) % 10)


RULES = [
	{"prefix": "21", "item_digits": 5, "value_digits": 5, "inner_check_weights": None, "final_check": True, "kind": "quantity", "multiplier": 1},
	{"prefix": "22", "item_digits": 5, "value_digits": 5, "inner_check_weights": None, "final_check": True, "kind": "price", "multiplier": 1},
]
WEIGHED, PRICED = "DBX-6KG", "DBX-0012"  # a weighed item in a UOM that takes fractions, a price-label item
W_KEY = "21" + "70009" + "00000"
W_KEY += gs1(W_KEY)
P_KEY = "22" + "70012" + "00000"
P_KEY += gs1(P_KEY)


def label(prefix, item5, value):
	body = f"{prefix}{item5}{value:05d}"
	return body + gs1(body)


class TestPosAndLabels(Base6):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		if not frappe.db.exists("UOM", "DBX Kg"):
			u = frappe.get_doc({"doctype": "UOM", "uom_name": "DBX Kg", "must_be_whole_number": 0})
			u.flags.ignore_permissions = True
			u.insert()
		if not frappe.db.exists("Item", WEIGHED):
			it = frappe.get_doc({"doctype": "Item", "item_code": WEIGHED, "item_name": "DBX weighed", "item_group": "Grocery", "stock_uom": "DBX Kg",
				"is_stock_item": 1, "is_sales_item": 1})
			it.flags.ignore_permissions = True
			it.insert()
			ip = frappe.get_doc({"doctype": "Item Price", "item_code": WEIGHED, "price_list": "Standard Selling", "price_list_rate": 80, "selling": 1})
			ip.insert()
		S.set_stock(WEIGHED, 500)
		frappe.db.sql("delete from `tabItem Barcode` where barcode in (%s, %s) and parent not in (%s, %s)", (W_KEY, P_KEY, WEIGHED, PRICED))  # an earlier layout
		for code, key in ((WEIGHED, W_KEY), (PRICED, P_KEY)):
			if not frappe.db.exists("Item Barcode", {"parent": code, "barcode": key}):
				it = frappe.get_doc("Item", code)
				it.append("barcodes", {"barcode": key})
				it.flags.ignore_permissions = True
				it.flags.ignore_validate = True
				it.save()
		frappe.db.commit()

	def test_bootstrap_settings_say_what_the_card_count_at_close_is(self):
		"""G11: the till asks for the day's running batch only when the site counts it that way, so the close form can say so."""
		from daybox_adapter.api import bootstrap

		self.as_(C2)
		self.assertEqual(bootstrap(terminal_id=TERM, pos_profile=PROFILE)["settings"]["card_batch_basis"], "shift")
		with conf_override(daybox_card_batch_basis="running"):
			self.assertEqual(bootstrap(terminal_id=TERM, pos_profile=PROFILE)["settings"]["card_batch_basis"], "running")
		with conf_override(daybox_card_batch_basis="nonsense"):  # an unknown value is the shift basis
			self.assertEqual(bootstrap(terminal_id=TERM, pos_profile=PROFILE)["settings"]["card_batch_basis"], "shift")

	def test_bootstrap_pos_carries_the_core_settings(self):
		from daybox_adapter.api import bootstrap

		self.as_(C2)
		with conf_override(daybox_barcode_rules=RULES, daybox_void_approval_over_minor=5000, daybox_min_embedded_price=100,
			daybox_min_embedded_ratio_bp=2500, daybox_duplicate_label="allow", daybox_void_reasons=["a", "b"]):
			pos = bootstrap(terminal_id=TERM, pos_profile=PROFILE)["pos"]
		self.assertEqual((pos["bill_discount_max_bp"], pos["bill_discount_hard_cap_bp"]), (1000, 5000))  # the 10 % and 50 % defaults, in basis points
		self.assertEqual((pos["void_reasons"], pos["void_approval_over_minor"], pos["min_embedded_price"], pos["min_embedded_ratio_bp"],
			pos["duplicate_label"], pos["allow_ean8_rules"], pos["require_server_approval"]), (["a", "b"], 5000, 100, 2500, "allow", False, True))
		self.assertEqual(pos["barcode_rules"], RULES)
		self.assertIsNone(pos["rules_problem"])
		# the bill discount basis is the profile's (the one submit_sale enforces), Grand Total when the profile leaves it empty
		basis = frappe.db.get_value("POS Profile", PROFILE, "apply_discount_on") or "Grand Total"
		self.assertEqual(bootstrap(terminal_id=TERM, pos_profile=PROFILE)["profile"]["apply_discount_on"], basis)
		defaults = bootstrap(terminal_id=TERM, pos_profile=PROFILE)["pos"]
		self.assertEqual((defaults["barcode_rules"], defaults["void_approval_over_minor"], defaults["duplicate_label"], defaults["min_embedded_price"]), ([], None, "refuse", 0))
		self.assertTrue(defaults["void_reasons"])
		with conf_override(daybox_barcode_rules=[{**RULES[0], "item_digits": 3, "value_digits": 3, "final_check": False}]):  # an 8-digit rule
			self.assertIn("EAN-8", bootstrap(terminal_id=TERM, pos_profile=PROFILE)["pos"]["rules_problem"])

	def sell(self, lines, **kw):
		self.as_(C2)
		payable, _ = quote(lines)  # the preview re-parses the labels too
		return self.submit(sale(uid(), self.oe, lines, self.card(payable), payable, **kw))

	def test_a_weighed_label_is_reparsed_and_its_quantity_enforced(self):
		from daybox_adapter.api.errors import ValidationFailed

		code = label("21", "70009", 1250)  # 1250 g of the weighed item
		with conf_override(daybox_barcode_rules=RULES):
			out = self.sell([line(WEIGHED, 1.25, barcode=code)])
			self.assertTrue(out["invoice"])
			frappe.db.rollback()
			self.assertEqual(frappe.get_doc("Sales Invoice", out["invoice"]).items[0].qty, 1.25)
			for ln, reason in (
				(line(WEIGHED, 2, barcode=code), "barcode_qty"),
				(line(PRICED, 1.25, barcode=code), "barcode_item"),
				(line(WEIGHED, 1.25, barcode=code[:-1] + str((int(code[-1]) + 1) % 10)), "barcode_check_digit"),
				(line(WEIGHED, 1, barcode=label("21", "70009", 0)), "barcode_zero"),
				(line(WEIGHED, 1, barcode="9" * 13), "barcode_item"),  # no rule: an ordinary code that is not this item's
			):
				self.as_(C2)
				with self.assertRaises(ValidationFailed) as cm:
					payable = quote([line(WEIGHED, 1)])[0]
					self.submit(sale(uid(), self.oe, [ln], self.card(payable), payable))
				self.assertEqual(cm.exception.details["reason"], reason, ln)
			dup = [line(WEIGHED, 1.25, lid="L1", barcode=code), line(WEIGHED, 1.25, lid="L2", barcode=code)]
			self.as_(C2)
			with self.assertRaises(ValidationFailed) as cm:
				self.submit(sale(uid(), self.oe, dup, self.card(10000), 10000))
			self.assertEqual(cm.exception.details["reason"], "duplicate_label")
			with conf_override(daybox_duplicate_label="allow"):
				self.assertTrue(self.sell(dup)["invoice"])

	def test_a_price_label_is_sold_at_its_price_without_a_supervisor_and_floors_apply(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		list_minor = quote([line(PRICED, 1)])[0]
		price = max(100, list_minor * 6 // 10)
		code = label("22", "70012", price)
		with conf_override(daybox_barcode_rules=RULES):
			self.as_(C2)
			out = self.sell([line(PRICED, 1, barcode=code, rate_minor=price)])  # no supervisor_token: the rule authorises the price
			self.assertTrue(out["invoice"])
			frappe.db.rollback()
			self.assertEqual(frappe.get_doc("Sales Invoice", out["invoice"]).daybox_approved_by, None)
			cases = [
				(dict(qty=2, rate_minor=price), "barcode_qty", {}),
				(dict(qty=1, rate_minor=price + 1), "barcode_price", {}),
				(dict(qty=1), "barcode_price", {}),
				(dict(qty=1, rate_minor=price), "barcode_price_floor", {"daybox_min_embedded_price": price + 1}),
				(dict(qty=1, rate_minor=price), "barcode_price_ratio", {"daybox_min_embedded_ratio_bp": 9000}),
			]
			for kw, reason, extra in cases:
				self.as_(C2)
				ln = line(PRICED, kw.pop("qty"), barcode=code, **kw)
				with conf_override(**extra):
					with self.assertRaises(ValidationFailed) as cm:
						self.submit(sale(uid(), self.oe, [ln], self.card(price), price))
				self.assertEqual(cm.exception.details["reason"], reason, kw)
			with self.assertRaises(ValidationFailed) as cm:  # a price of zero in the code
				self.submit(sale(uid(), self.oe, [line(PRICED, 1, barcode=label("22", "70012", 0), rate_minor=0)], self.card(1), 1))
			self.assertEqual(cm.exception.details["reason"], "barcode_zero")
		# a plain rate override on a line with no label still needs the supervisor token
		from daybox_adapter.api.errors import RateNotAllowed

		with self.assertRaises(RateNotAllowed):
			self.as_(C2)
			self.submit(sale(uid(), self.oe, [line(PRICED, 1, rate_minor=price)], self.card(price), price))

	def test_price_check_reads_a_code_a_label_and_an_item(self):
		from daybox_adapter.api import price_check
		from daybox_adapter.api.errors import ItemNotFound

		self.as_(C2)
		with conf_override(daybox_barcode_rules=RULES):
			plain = price_check(code=PRICED)
			self.assertEqual(plain["item_code"], PRICED)
			self.assertGreater(plain["price_minor"], 0)
			self.assertEqual({"item_name", "uom", "uom_factor_milli", "offer", "stock", "stock_qty", "price_minor"} - set(plain), set())
			self.assertIn(plain["stock"], ("in_stock", "low", "out"))
			self.assertEqual(plain["uom_factor_milli"], 1000)
			w = price_check(code=label("21", "70009", 750))
			self.assertEqual((w["item_code"], w["measure"]), (WEIGHED, {"kind": "quantity", "qty_milli": 750}))
			p = price_check(code=label("22", "70012", 321), customer="DBX T Plain")
			self.assertEqual((p["item_code"], p["measure"]), (PRICED, {"kind": "price", "price_minor": 321}))
			self.assertEqual(price_check(code=WEIGHED)["item_code"], WEIGHED)
			with self.assertRaises(ItemNotFound):
				price_check(code="no-such-code")

	def test_loyalty_preview_values_a_redemption_and_an_earn(self):
		from daybox_adapter.api import loyalty_preview
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		out = loyalty_preview(customer="DBX T Loyal", payable_minor=7100, redeem_points=10)
		self.assertEqual(set(out) - {"meta"}, {"balance_points", "redeem_points", "redeem_value_minor", "max_redeem_points", "earn_points"})
		self.assertGreaterEqual(out["balance_points"], 100)
		self.assertEqual(out["redeem_points"], 10)
		self.assertGreater(out["redeem_value_minor"], 0)
		self.assertLessEqual(out["max_redeem_points"], out["balance_points"])
		self.assertEqual(loyalty_preview(customer="DBX T Loyal", payable_minor=7100, redeem_points=0)["redeem_value_minor"], 0)
		with self.assertRaises(ValidationFailed) as cm:
			loyalty_preview(customer="DBX T Loyal", payable_minor=7100, redeem_points=10**7)
		self.assertEqual(cm.exception.details["reason"], "loyalty_redeem")
		with self.assertRaises(ValidationFailed) as cm:
			loyalty_preview(customer="DBX T Plain", payable_minor=7100)
		self.assertEqual(cm.exception.details["reason"], "no_loyalty_program")


class TestBillVoid(Base6):
	def void(self, rid=None, amount=9000, lines_hash="sha256:" + "ab" * 32, reason="wrong_item", token=None, user=C2):
		from daybox_adapter.api import bill_void

		self.as_(user)
		return bill_void(request_id=rid or uid(), terminal_id=TERM, opening_entry=self.oe, amount_minor=amount, lines_hash=lines_hash,
			reason_code=reason, supervisor_token=token)

	def test_a_void_is_audited_idempotent_and_needs_an_approval_above_the_threshold(self):
		from daybox_adapter.api.errors import IdempotencyKeyReused, SupervisorRequired, SupervisorTokenInvalid, ValidationFailed

		rid = uid()
		out = self.void(rid)  # no threshold configured: any cashier may void
		self.assertEqual((out["voided"], out["replayed"], out["approved_by"]), (True, False, None))
		self.assertTrue(self.void(rid)["replayed"])
		self.assertTrue(events("bill.void", request_id=rid))
		with self.assertRaises(IdempotencyKeyReused):
			self.void(rid, amount=1)
		with self.assertRaises(ValidationFailed) as cm:
			self.void(reason="because")
		self.assertEqual(cm.exception.details["reason"], "void_reason")
		with conf_override(daybox_void_approval_over_minor=5000):
			self.void(amount=5000)  # not above the threshold
			rid2 = uid()
			e = self.error_of(self.void, rid2)
			self.assertIsInstance(e, SupervisorRequired)
			self.assertEqual(e.details["approval"], {"action": "bill_void", "scope": {"opening_entry": self.oe, "amount_minor": 9000, "lines_hash": "sha256:" + "ab" * 32}})
			wrong = self.approve(C2, "bill_void", rid2, SUP, {"amount_minor": 8999, "lines_hash": "sha256:" + "ab" * 32, "opening_entry": self.oe})
			e = self.error_of(self.void, rid2, token=wrong)
			self.assertEqual((type(e), e.details["field"]), (SupervisorTokenInvalid, "amount_minor"))
			other = self.approve(C2, "bill_void", rid2, SUP, {"amount_minor": 9000, "lines_hash": "sha256:" + "cd" * 32, "opening_entry": self.oe})
			e = self.error_of(self.void, rid2, token=other)  # bound to the lines it was approved for
			self.assertEqual((type(e), e.details["field"]), (SupervisorTokenInvalid, "payload_hash"))
			tok = self.approve(C2, "bill_void", rid2, SUP, {"amount_minor": 9000, "lines_hash": "sha256:" + "ab" * 32, "opening_entry": self.oe})
			out = self.void(rid2, token=tok)
			self.assertEqual(out["approved_by"], SUP)
			self.assertTrue(events("supervisor.approval_used", request_id=rid2))
			e = self.error_of(self.void, uid(), token=tok)
			self.assertEqual(e.details["reason"], "used")


class TestDiscountShares(Base6):
	"""ADAPTER (f): the bill discount is shared over the lines with the rounding carried across them, the way ``daybox-core``'s engine does
	it (cumulative target ``round(cum * discount / total)`` minus what the earlier lines took, the last line closes the sum)."""

	@staticmethod
	def core_shares(amounts, discount):
		total, given, cum, out = sum(amounts), 0, 0, []
		for i, a in enumerate(amounts):
			cum += a
			target = discount if i + 1 == len(amounts) else (2 * cum * discount + total) // (2 * total)  # half up
			out.append(target - given)
			given = target
		return out

	def native(self, lines, discount):
		from daybox_adapter.api import cartbuild
		from daybox_adapter.api import common as cm

		self.as_(C2)
		profile = cm.profile_for_user(PROFILE)
		doc = cartbuild.build_invoice({"lines": lines, "additional_discount_amount_minor": discount}, profile, {"customer": None}, True, for_preview=True)
		shares = [cm.to_minor(r.amount) - cm.to_minor(r.net_amount) for r in doc.items]
		frappe.db.rollback()
		return [cm.to_minor(r.amount) for r in doc.items], shares, doc

	def test_the_native_allocation_equals_the_cores_cumulative_carry_on_a_net_total_basis(self):
		lines = [line("DBX-0002", 3, lid="A"), line("DBX-0003", 7, lid="B"), line("DBX-0006", 1, lid="C"), line("DBX-0007", 2, lid="D")]
		old = S.set_profile(PROFILE, apply_discount_on="Net Total")
		try:
			for discount in (1, 7, 33, 100, 333, 999, 1234, 5000):
				amounts, shares, doc = self.native(lines, discount)
				self.assertEqual(doc.apply_discount_on, "Net Total")
				self.assertFalse(any(t.included_in_print_rate for t in doc.get("taxes")))
				self.assertEqual(sum(shares), discount)
				self.assertEqual(shares, self.core_shares(amounts, discount), (discount, amounts))
		finally:
			S.set_profile(PROFILE, **old)

	def test_on_a_grand_total_basis_the_discount_is_shared_over_the_net_amounts_by_erpnext_not_by_the_core(self):
		"""Documented difference (DEVIATIONS 53): a profile whose discount basis is Grand Total takes the discount off the grand total, so the
		share of each line's net amount is the native ``distributed_discount_amount``; the core's cumulative carry applies to the net-total model."""
		lines = [line("DBX-0002", 3, lid="A"), line("DBX-0003", 7, lid="B")]
		amounts, shares, doc = self.native(lines, 500)
		self.assertEqual(doc.apply_discount_on, "Grand Total")
		self.assertLess(sum(shares), 500)  # grossed down by the 18 % tax: the discount is on the grand total
		self.assertAlmostEqual(doc.discount_amount, 5.0)


if __name__ == "__main__":
	unittest.main()
