# SPDX-License-Identifier: GPL-3.0-only
"""Shift and session lifecycle edge cases (parity matrix 06, adapter side).

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh ~/daybox-adapter-src edge test_shift_edge_cases

Own terminals ``T-EC-*``, own approval rows (reason ``T-EC``) and own payment attempts
(``att-ec-*``). Everything is closed, deleted or rolled back at the end of each test; the committed invoices of the sales stay
(as in every other suite). Role approval compatibility is switched off in the token tests and restored after them.
"""

import json
from datetime import timedelta

import frappe
from frappe.utils import add_days, get_datetime, now_datetime

from daybox_adapter.api import identity
from daybox_adapter.api.errors import (
	DuplicateInFlight,
	IdempotencyKeyReused,
	ParkedBillsOpen,
	PaymentAttemptUnknown,
	SessionInvalid,
	ShiftAlreadyOpen,
	ShiftClosing,
	ShiftNotOpen,
	ShiftStale,
	SupervisorRequired,
	SupervisorTokenInvalid,
	ValidationFailed,
	VarianceApprovalRequired,
)
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import code_of, run_together
from daybox_adapter.tests.support import C1, C2, SUP, conf_override, uid
from daybox_adapter.tests.test_review_fixes import Base

P = S.PROFILE2
TERM = "T-EC-A"
ITEM = "DBX-0011"  # 100.00, rounded
SALE_MINOR = 10000
CART = {"lines": [{"item_code": "DBX-0009", "qty": 1}]}
CHECKLIST = [
	{"id": "float_counted", "label": "Float counted", "required": True, "phase": "open"},
	{"id": "printer_ok", "label": "Printer works", "required": False, "phase": "open"},
	{"id": "drawer_locked", "label": "Drawer locked", "required": True, "phase": "close"},
]


def cash(minor=0):
	return [{"mode_of_payment": "Cash", "amount_minor": minor}]


def counted(minor=0):
	return [{"mode_of_payment": "Cash", "counted_minor": minor}]


class TestShiftEdgeCases(Base):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		try:
			S.close_stale(P)
		except Exception:  # noqa: BLE001  a leftover shift with an unconfirmed attempt: this suite needs the profile free
			frappe.db.rollback()
			frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where pos_profile=%s and status='Open' and docstatus=1", (P,))
			frappe.db.commit()
		cls._drop_own()

	@classmethod
	def tearDownClass(cls):
		cls._drop_own()

	@classmethod
	def _drop_own(cls):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.local.daybox_session_token = None
		frappe.db.sql("delete from `tabDayBox Parked Bill` where terminal_id like 'T-EC-%'")
		frappe.db.sql("delete from `tabDayBox Payment Attempt` where attempt_id like 'att-ec-%'")
		frappe.db.sql("delete from `tabDayBox Approval Token` where reason='T-EC'")
		frappe.db.sql("delete from `tabDayBox Session` where terminal_id like 'T-EC-%'")
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where daybox_terminal_id like 'T-EC-%' "
			"and status='Open' and docstatus=1")
		frappe.db.commit()

	def setUp(self):
		self.addCleanup(self._drop_own)

	# helpers ---------------------------------------------------------------------------------------------
	def open(self, term=TERM, user=C1, checklist=None, balance=None, rid=None):
		from daybox_adapter.api import shift_open

		self.as_(user)
		return shift_open(terminal_id=term, pos_profile=P, request_id=rid or uid(), balance_details=balance or cash(), checklist=checklist)

	def err_open(self, term, user, **kw):
		with self.assertRaises(Exception) as cm:
			self.open(term, user, **kw)
		return cm.exception

	def oe(self, term=TERM, user=C1, **kw):
		return self.open(term, user, **kw)["shift"]["opening_entry"]

	def err(self, fn, user=C1, **kw):
		self.as_(user)
		with self.assertRaises(Exception) as cm:
			fn(**kw)
		return cm.exception

	def sale_kw(self, oe, rid=None, term=TERM, minor=SALE_MINOR, code=ITEM, tenders=None):
		return S.sale(rid or uid(), oe, [S.line(code)], tenders or [{"mode_of_payment": "Cash", "amount_minor": minor}], minor,
			terminal=term, profile=P)

	def sell(self, oe, user=C1, **kw):
		from daybox_adapter.api import submit_sale

		self.as_(user)
		return submit_sale(**self.sale_kw(oe, **kw))

	def invoices_of(self, rid):
		frappe.db.rollback()
		return frappe.get_all("Sales Invoice", filters={"daybox_request_id": rid}, pluck="name")

	def oe_row(self, oe):
		frappe.db.rollback()
		return frappe.db.get_value("POS Opening Entry", oe, ["status", "docstatus", "daybox_state"], as_dict=True)

	def closings_of(self, oe):
		frappe.db.rollback()
		return frappe.get_all("POS Closing Entry", filters={"pos_opening_entry": oe, "docstatus": 1}, pluck="name")

	def close(self, oe, user=C1, rid=None, counts=None, **kw):
		from daybox_adapter.api import shift_close

		self.as_(user)
		if counts is None:
			counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"])} for e in S.expected_rows(oe)]
			self.as_(user)
		return shift_close(opening_entry=oe, request_id=rid or uid(), counts=counts, **kw)

	def age_shift(self, oe, period_start):
		frappe.db.rollback()
		frappe.db.set_value("POS Opening Entry", oe, "period_start_date", period_start, update_modified=False)
		frappe.db.commit()

	def mint(self, action, rid, oe, amount=None, payload=None, terminal=TERM, cashier=C1, sup=SUP, ttl=120):
		"""A supervisor approval row as ``issue_approval`` writes it (no PIN: the PIN path is covered by test_phase6)."""
		frappe.db.rollback()
		token = identity.APPROVAL_PREFIX + "ec" + uid().replace("-", "")
		d = frappe.get_doc({"doctype": identity.APPROVAL_DT, "approval_id": "APR-EC" + uid()[:8], "token_hash": identity._hash_token(token),
			"action": action, "supervisor": sup, "cashier": cashier, "terminal_id": terminal, "request_id": rid, "opening_entry": oe,
			"amount_minor": amount, "payload_hash": payload, "expires_at": now_datetime() + timedelta(seconds=ttl), "reason": "T-EC"})
		d.flags.ignore_permissions = True
		d.insert(ignore_permissions=True)
		frappe.db.commit()
		return token

	def token_row(self, token):
		frappe.db.rollback()
		return frappe.db.get_value(identity.APPROVAL_DT, {"token_hash": identity._hash_token(token)}, ["name", "used_at"], as_dict=True)

	class no_compat:
		def __enter__(self):
			self.old = identity.COMPAT_OVERRIDE.get("role_approval")
			identity.COMPAT_OVERRIDE["role_approval"] = False

		def __exit__(self, *a):
			identity.COMPAT_OVERRIDE["role_approval"] = self.old

	# 1. two tills, one profile ----------------------------------------------------------------------------------
	def test_two_tills_open_concurrently_exactly_one_wins(self):
		from daybox_adapter.api import shift_open

		for _ in range(3):
			frappe.db.rollback()
			res = run_together([
				(C1, lambda: shift_open(terminal_id="T-EC-A", pos_profile=P, request_id=uid(), balance_details=cash())),
				(C2, lambda: shift_open(terminal_id="T-EC-B", pos_profile=P, request_id=uid(), balance_details=cash())),
			])
			self.assertEqual(sorted(code_of(r) for r in res), ["ShiftAlreadyOpen", "ok"])
			frappe.db.rollback()
			open_rows = frappe.get_all("POS Opening Entry", filters={"pos_profile": P, "status": "Open", "docstatus": 1}, pluck="name")
			self.assertEqual(len(open_rows), 1)
			loser = next(r[1] for r in res if r[0] == "err")
			self.assertEqual(loser.details["opening_entry"], open_rows[0])
			self._drop_own()

	def test_second_till_and_second_terminal_of_the_same_cashier_are_refused_the_same_terminal_resumes(self):
		oe = self.oe("T-EC-A")
		e = self.err_open("T-EC-B", C2)
		self.assertIsInstance(e, ShiftAlreadyOpen)
		self.assertEqual(e.details["opening_entry"], oe)
		self.assertIsInstance(self.err_open("T-EC-B", C1), ShiftAlreadyOpen)  # same cashier, other till
		again = self.open("T-EC-A", C1)  # a restarted till (new request id) gets its own shift back
		self.assertEqual((again["replayed"], again["shift"]["opening_entry"]), (True, oe))

	def test_same_open_request_id_replays_and_another_cashiers_key_is_refused(self):
		rid = uid()
		first = self.open(rid=rid)
		self.assertFalse(first["replayed"])
		second = self.open(rid=rid)
		self.assertEqual((second["replayed"], second["shift"]["opening_entry"]), (True, first["shift"]["opening_entry"]))
		self.assertIsInstance(self.err_open(TERM, C2, rid=rid), IdempotencyKeyReused)

	# 2. till crash mid sale --------------------------------------------------------------------------------------
	def test_crash_before_commit_leaves_no_invoice_and_the_same_key_then_sells_once(self):
		from daybox_adapter.api import sale as sale_mod
		from daybox_adapter.api import submit_sale

		oe = self.oe()
		kw = self.sale_kw(oe)
		real = sale_mod.sale_result

		def boom(doc, replayed):
			raise RuntimeError("till power cut")

		sale_mod.sale_result = boom
		try:
			self.as_(C1)
			with self.assertRaises(Exception):
				submit_sale(**kw)
		finally:
			sale_mod.sale_result = real
		self.assertEqual(self.invoices_of(kw["request_id"]), [])  # nothing committed
		self.as_(C1)
		out = submit_sale(**kw)
		self.assertFalse(out["replayed"])
		self.assertEqual(self.invoices_of(kw["request_id"]), [out["invoice"]])
		# the till never saw the reply and retries: same invoice, flagged replayed, no second invoice
		self.as_(C1)
		again = submit_sale(**kw)
		self.assertEqual((again["replayed"], again["invoice"]), (True, out["invoice"]))
		self.assertEqual(self.invoices_of(kw["request_id"]), [out["invoice"]])
		# the same key for another payload is refused, never a second invoice
		self.as_(C1)
		with self.assertRaises(IdempotencyKeyReused):
			submit_sale(**S.rehash(kw, expected_total_minor=SALE_MINOR, tenders=[{"mode_of_payment": "Cash", "amount_minor": SALE_MINOR + 500}]))
		self.assertEqual(len(self.invoices_of(kw["request_id"])), 1)

	def test_parked_bill_survives_a_till_restart_and_is_recalled_once(self):
		from daybox_adapter.api.park import park, park_list, recall

		oe = self.oe()
		self.as_(C1)
		pk = park(request_id=uid(), terminal_id=TERM, opening_entry=oe, cart=CART, label="crash")
		# a restarted till has no memory: a new context lists it from the server and recalls it
		self.as_(C1)
		self.assertEqual([b["park_id"] for b in park_list(terminal_id=TERM, opening_entry=oe)["parked"]], [pk["park_id"]])
		rid = uid()
		self.as_(C1)
		out = recall(request_id=rid, terminal_id=TERM, opening_entry=oe, park_id=pk["park_id"])
		self.assertEqual(out["status"], "recalled")
		self.as_(C1)
		self.assertTrue(recall(request_id=rid, terminal_id=TERM, opening_entry=oe, park_id=pk["park_id"])["replayed"])
		self.as_(C1)
		self.assertEqual(park_list(terminal_id=TERM, opening_entry=oe)["parked"], [])

	def test_crash_between_close_prepare_and_close_is_resumable(self):
		from daybox_adapter.api import shift_close_abort, shift_close_prepare, shift_status

		oe = self.oe()
		self.as_(C1)
		shift_close_prepare(opening_entry=oe)
		# the till died here: the shift stays Closing, sales are fenced, prepare is idempotent, abort resumes selling
		self.as_(C1)
		self.assertEqual(shift_status(opening_entry=oe)["shift"]["status"], "Closing")
		self.assertIsInstance(self.err(self.sell_raw, oe=oe), ShiftClosing)
		self.as_(C1)
		self.assertEqual(shift_close_prepare(opening_entry=oe)["shift"]["status"], "Closing")
		self.as_(C1)
		self.assertEqual(shift_close_abort(opening_entry=oe)["shift"]["status"], "Open")
		self.as_(C1)
		self.assertEqual(shift_close_abort(opening_entry=oe)["shift"]["status"], "Open")  # idempotent
		self.assertTrue(self.sell(oe)["invoice"])

	def sell_raw(self, oe):
		from daybox_adapter.api import submit_sale

		return submit_sale(**self.sale_kw(oe))

	# 3. session expiry mid payment ----------------------------------------------------------------------------------
	def _session(self, user=C1):
		frappe.db.rollback()
		s = identity.issue_session(user, TERM, P, supersede=False)
		frappe.db.commit()
		return s

	def test_session_expiry_mid_payment_keeps_the_attempt_and_the_shift_and_the_new_session_finishes_the_sale(self):
		from daybox_adapter.api import payment_attempt_report, submit_sale

		oe = self.oe(TERM)
		aid = "att-ec-" + uid()[:10]
		self.as_(C1)
		for st, extra in (("created", {}), ("sent_to_device", {}), ("approved", {"approval_code": "AP-EC"})):
			payment_attempt_report(attempt={"attempt_id": aid, "state": st, "mode_of_payment": "Card", "amount_minor": SALE_MINOR, **extra},
				opening_entry=oe)
		kw = self.sale_kw(oe, tenders=[{"mode_of_payment": "Card", "amount_minor": SALE_MINOR, "attempt_id": aid}])
		sess = self._session()
		try:
			frappe.local.daybox_session_token = sess["token"]
			frappe.db.sql("update `tabDayBox Session` set expires_at=%s where session_id=%s", (now_datetime() - timedelta(seconds=5), sess["session_id"]))
			frappe.db.commit()
			self.as_(C1)
			frappe.local.daybox_session_token = sess["token"]
			e = self.err_keep(submit_sale, **kw)
			self.assertIsInstance(e, SessionInvalid)
			self.assertEqual(e.details["reason"], "expired_absolute")
			frappe.local.daybox_session_token = None
			self.assertEqual(self.invoices_of(kw["request_id"]), [])
			self.assertEqual(frappe.db.get_value("DayBox Payment Attempt", aid, "state"), "approved")  # the charge is not lost
			self.assertEqual(self.oe_row(oe).status, "Open")  # the shift outlives the session
			# idle expiry is the same refusal with its own reason
			sess2 = self._session()
			frappe.db.sql("update `tabDayBox Session` set last_seen=%s where session_id=%s", (now_datetime() - timedelta(hours=3), sess2["session_id"]))
			frappe.db.commit()
			self.as_(C1)
			frappe.local.daybox_session_token = sess2["token"]
			e = self.err_keep(submit_sale, **kw)
			self.assertEqual((type(e), e.details["reason"]), (SessionInvalid, "expired_idle"))
			# a fresh session finishes the very same sale, once
			sess3 = self._session()
			self.as_(C1)
			frappe.local.daybox_session_token = sess3["token"]
			out = submit_sale(**kw)
			self.assertFalse(out["replayed"])
		finally:
			frappe.local.daybox_session_token = None
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("DayBox Payment Attempt", aid, ["state", "invoice"]), ("applied", out["invoice"]))

	def err_keep(self, fn, **kw):
		"""Like ``err`` but keeps the session token the test set on the context."""
		with self.assertRaises(Exception) as cm:
			fn(**kw)
		return cm.exception

	def test_shift_expiry_is_the_day_change_not_the_session_a_stale_shift_refuses_sales_and_leaves_no_invoice(self):
		oe = self.oe()
		self.age_shift(oe, add_days(now_datetime(), -1))
		rid = uid()
		e = self.err(self.sell_raw_rid, oe=oe, rid=rid)
		self.assertIsInstance(e, ShiftStale)
		self.assertEqual(self.invoices_of(rid), [])

	def sell_raw_rid(self, oe, rid):
		from daybox_adapter.api import submit_sale

		return submit_sale(**self.sale_kw(oe, rid=rid))

	# 4. supervisor tokens --------------------------------------------------------------------------------------------
	def _variance_close(self, oe, rid, token, amount_counted=20000, **kw):
		from daybox_adapter.api import shift_close

		self.as_(C1)
		return shift_close(opening_entry=oe, request_id=rid, counts=counted(amount_counted), variance_reason="edge", supervisor_token=token, **kw)

	def test_variance_close_needs_a_token_and_every_bad_token_is_refused_without_being_spent(self):
		with self.no_compat():
			oe = self.oe()
			rid = uid()
			e = self.err(self.close, oe=oe, rid=rid, counts=counted(20000), variance_reason="edge")
			self.assertIsInstance(e, VarianceApprovalRequired)
			self.assertEqual(e.details["approval"]["action"], "variance_approval")
			self.assertEqual(e.details["approval"]["scope"], {"opening_entry": oe, "amount_minor": 20000})
			# the till reads the modes that differ (verdict only) instead of guessing from its own totals, which a restart empties
			self.assertEqual(e.details["modes"], sorted(e.details["differences_minor"]))
			self.assertTrue(e.details["modes"])
			cases = {
				"amount": (self.mint("variance_approval", rid, oe, amount=19999), {"scope"}),
				"action": (self.mint("shift_cancel", rid, oe), {"action"}),
				"request": (self.mint("variance_approval", uid(), oe, amount=20000), {"request_id"}),
				"shift": (self.mint("variance_approval", rid, "POS-OE-OTHER", amount=20000), {"scope"}),
				"terminal": (self.mint("variance_approval", rid, oe, amount=20000, terminal="T-EC-OTHER"), {"terminal"}),
				"cashier": (self.mint("variance_approval", rid, oe, amount=20000, cashier=C2), {"cashier"}),
				"self": (self.mint("variance_approval", rid, oe, amount=20000, sup=C1), {"self_approval", "supervisor"}),
				"expired": (self.mint("variance_approval", rid, oe, amount=20000, ttl=-5), {"expired"}),
				"unknown": ("dbxa_not_a_token", {"unknown"}),
			}
			for name, (tok, reasons) in cases.items():
				e = self.err(self._variance_close, oe=oe, rid=rid, token=tok)
				self.assertIsInstance(e, SupervisorTokenInvalid, name)
				self.assertIn(e.details["reason"], reasons, name)
				if tok.startswith("dbxa_ec"):
					self.assertIsNone(self.token_row(tok).used_at, name)
			self.assertEqual(self.closings_of(oe), [])
			# the right token closes, is spent, and cannot close anything again
			good = self.mint("variance_approval", rid, oe, amount=20000)
			self.as_(C1)
			out = self._variance_close(oe, rid, good)
			self.assertEqual((out["total_difference_minor"], out["variance_approved_by"]), (20000, SUP))
			self.assertTrue(self.token_row(good).used_at)
			self.as_(C1)
			self.assertTrue(self._variance_close(oe, rid, good)["replayed"])  # the committed close replays without the token
			oe2 = self.oe("T-EC-B")
			rid2 = uid()
			e = self.err(self._variance_close, oe=oe2, rid=rid2, token=good)
			self.assertEqual((type(e), e.details["reason"]), (SupervisorTokenInvalid, "used"))
			self.assertEqual(self.closings_of(oe2), [])

	def test_cancel_token_for_another_shift_action_or_expired_is_refused_and_the_shift_stays_open(self):
		from daybox_adapter.api import shift_cancel

		with self.no_compat():
			oe, rid = self.oe(), uid()
			other = "POS-OE-OTHER"
			for tok, reason in ((self.mint("shift_cancel", rid, other), "scope"), (self.mint("variance_approval", rid, oe, amount=1), "action"),
				(self.mint("shift_cancel", rid, oe, ttl=-5), "expired")):
				e = self.err(shift_cancel, opening_entry=oe, request_id=rid, reason="edge", supervisor_token=tok)
				self.assertEqual((type(e), e.details["reason"]), (SupervisorTokenInvalid, reason))
			e = self.err(shift_cancel, opening_entry=oe, request_id=rid, reason="edge")
			self.assertIsInstance(e, SupervisorRequired)
			self.assertEqual(self.oe_row(oe).docstatus, 1)
			good = self.mint("shift_cancel", rid, oe)
			self.as_(C1)
			self.assertEqual(shift_cancel(opening_entry=oe, request_id=rid, reason="edge", supervisor_token=good)["shift"]["status"], "Cancelled")
			self.assertTrue(self.token_row(good).used_at)

	def test_sale_override_token_minted_for_another_payload_is_refused_and_no_invoice_is_made(self):
		oe = self.oe()
		with self.no_compat():
			kw = self.sale_kw(oe)
			kw["cart"]["lines"][0]["rate_minor"] = 5000  # a rate override needs a supervisor
			kw = S.rehash(kw)
			other_hash = "f" * 64
			bad = self.mint("sale_override", kw["request_id"], oe, payload=other_hash)
			e = self.err(self.submit, kw=dict(kw, supervisor_token=bad))
			self.assertIn(type(e).__name__, ("SupervisorTokenInvalid", "TotalsMismatch", "RateNotAllowed"))
			if isinstance(e, SupervisorTokenInvalid):
				self.assertEqual(e.details["reason"], "scope")
			self.assertEqual(self.invoices_of(kw["request_id"]), [])

	# 5. close with things still open -----------------------------------------------------------------------------------
	def test_close_with_pending_cash_movements_counts_them_and_refuses_movements_after_the_fence_and_the_close(self):
		from daybox_adapter.api import cash_movement, shift_close_abort, shift_close_prepare
		from daybox_adapter.api.errors import CashMovementInvalid

		oe = self.oe(balance=cash(5000))
		self.as_(C1)
		mv = dict(terminal_id=TERM, opening_entry=oe, kind="pay_in", mode_of_payment="Cash", amount_minor=700, reason_code="float")
		reasons = {r["code"] for r in __import__("daybox_adapter.api.session", fromlist=["cash_reasons"]).cash_reasons()}
		mv["reason_code"] = "float" if "float" in reasons else sorted(reasons)[0]
		cash_movement(request_id=uid(), **mv)
		self.as_(C1)
		cash_movement(request_id=uid(), **{**mv, "kind": "pay_out", "amount_minor": 200})
		self.as_(C1)
		e = self.err(cash_movement, request_id=uid(), **{**mv, "kind": "pay_out", "amount_minor": 999999})
		self.assertEqual((type(e), e.details["reason"]), (CashMovementInvalid, "insufficient_cash"))
		row = S.expected_rows(oe)
		self.assertEqual(next(r for r in row if r["mode_of_payment"] == "Cash")["expected_minor"], 5000 + 700 - 200)
		self.as_(C1)
		shift_close_prepare(opening_entry=oe)
		self.assertIsInstance(self.err(cash_movement, request_id=uid(), **mv), ShiftClosing)  # fenced
		self.as_(C1)
		shift_close_abort(opening_entry=oe)
		# a count that forgets the movements is a variance: it needs a supervisor, it is not silently accepted
		e = self.err(self.close, oe=oe, counts=counted(5000))
		self.assertIsInstance(e, VarianceApprovalRequired)
		self.assertEqual(self.oe_row(oe).status, "Open")
		out = self.close(oe, counts=counted(5500))
		self.assertEqual(out["total_difference_minor"], 0)
		e = self.err(cash_movement, request_id=uid(), **mv)
		self.assertIsInstance(e, ShiftNotOpen)

	def test_close_with_parked_carts_is_refused_unless_carried_and_a_parked_cart_cannot_be_added_after_the_fence(self):
		from daybox_adapter.api.park import park

		oe = self.oe()
		self.as_(C1)
		park(request_id=uid(), terminal_id=TERM, opening_entry=oe, cart=CART)
		e = self.err(self.close, oe=oe, counts=counted(0))
		self.assertIsInstance(e, ParkedBillsOpen)
		self.assertEqual(e.details["parked_count"], 1)
		self.assertEqual(self.closings_of(oe), [])
		self.assertTrue(self.close(oe, counts=counted(0), carry_over_parked=True)["closing_entry"])
		# a shift with a parked bill is not cancelled either
		oe2 = self.oe("T-EC-B")
		self.as_(C1)
		park(request_id=uid(), terminal_id="T-EC-B", opening_entry=oe2, cart=CART)
		from daybox_adapter.api import shift_cancel

		self.assertIsInstance(self.err(shift_cancel, user=SUP, opening_entry=oe2, request_id=uid(), reason="edge"), ParkedBillsOpen)

	def test_close_with_unconfirmed_payment_attempts_is_refused_until_resolved_and_no_attempt_starts_on_a_closing_shift(self):
		from daybox_adapter.api import payment_attempt_report, shift_close_abort, shift_close_prepare

		oe = self.oe()
		aid_unknown, aid_pending, aid_late = ("att-ec-" + uid()[:10] for _ in range(3))

		def report(aid, state, **kw):
			self.as_(C1)
			return payment_attempt_report(attempt={"attempt_id": aid, "state": state, "mode_of_payment": "Card", "amount_minor": 5000, **kw},
				opening_entry=oe)

		report(aid_unknown, "created")
		report(aid_unknown, "sent_to_device")
		report(aid_unknown, "unknown")
		report(aid_pending, "sent_to_device")
		self.as_(C1)
		self.assertEqual(shift_close_prepare(opening_entry=oe)["unconfirmed_attempts"], 2)
		e = self.err(self.close, oe=oe, counts=counted(0))
		self.assertIsInstance(e, PaymentAttemptUnknown)
		self.assertEqual(e.details["unconfirmed_attempts"], 2)
		self.assertEqual(self.closings_of(oe), [])
		self.assertIsInstance(self.err(report, aid=aid_late, state="created"), ShiftClosing)  # nothing new on a Closing shift
		self.as_(C1)
		shift_close_abort(opening_entry=oe)
		report(aid_pending, "cancelled")  # the pending one is cancelled, the unknown one still blocks
		self.assertIsInstance(self.err(self.close, oe=oe, counts=counted(0)), PaymentAttemptUnknown)
		self.as_(SUP)
		from daybox_adapter.api import payment_attempt_resolve

		self.assertEqual(payment_attempt_resolve(attempt_id=aid_unknown, resolution="not_charged", evidence="terminal shows no charge")["state"], "voided")
		self.assertTrue(self.close(oe, counts=counted(0))["closing_entry"])

	# 6. double close, close after cancel -----------------------------------------------------------------------------
	def test_double_close_replays_the_same_key_and_refuses_another_key_with_exactly_one_closing_entry(self):
		oe = self.oe()
		self.sell(oe)
		rid = uid()
		first = self.close(oe, rid=rid)
		self.assertFalse(first["replayed"])
		second = self.close(oe, rid=rid)
		self.assertEqual((second["replayed"], second["closing_entry"]), (True, first["closing_entry"]))
		e = self.err(self.close, oe=oe, rid=uid(), counts=counted(SALE_MINOR))
		self.assertIsInstance(e, ShiftNotOpen)
		self.assertEqual(self.closings_of(oe), [first["closing_entry"]])
		# the key of a close is bound to its shift
		oe2 = self.oe("T-EC-B")
		self.assertIsInstance(self.err(self.close, oe=oe2, rid=rid, counts=counted(0)), IdempotencyKeyReused)

	def test_two_closes_racing_make_one_closing_entry(self):
		from daybox_adapter.api import shift_close

		oe = self.oe()
		self.sell(oe)
		res = run_together([(C1, lambda: shift_close(opening_entry=oe, request_id=uid(), counts=counted(SALE_MINOR))),
			(C1, lambda: shift_close(opening_entry=oe, request_id=uid(), counts=counted(SALE_MINOR)))])
		self.assertEqual(sorted(code_of(r) for r in res), ["ShiftNotOpen", "ok"])
		self.assertEqual(len(self.closings_of(oe)), 1)
		# the same key twice at once: one runs, the other replays or is told it is in flight (retryable), never two entries
		oe2 = self.oe("T-EC-B")
		rid = uid()
		res = run_together([(C1, lambda: shift_close(opening_entry=oe2, request_id=rid, counts=counted(0))),
			(C1, lambda: shift_close(opening_entry=oe2, request_id=rid, counts=counted(0)))])
		self.assertTrue(all(r[0] == "ok" or isinstance(r[1], DuplicateInFlight) for r in res), [code_of(r) for r in res])
		self.assertGreaterEqual(sum(1 for r in res if r[0] == "ok"), 1)
		self.assertEqual(len(self.closings_of(oe2)), 1)

	def test_close_after_cancel_and_cancel_after_close_are_refused_cleanly(self):
		from daybox_adapter.api import shift_cancel, shift_close_prepare

		oe = self.oe()
		self.as_(SUP)
		shift_cancel(opening_entry=oe, request_id=uid(), reason="edge")
		self.assertEqual(self.oe_row(oe).docstatus, 2)
		self.assertIsInstance(self.err(self.close, oe=oe, counts=counted(0)), ShiftNotOpen)
		self.assertIsInstance(self.err(shift_close_prepare, opening_entry=oe), ShiftNotOpen)
		self.assertEqual(self.closings_of(oe), [])
		# the other order: a closed shift cannot be cancelled
		oe2 = self.oe("T-EC-B")
		self.close(oe2, counts=counted(0))
		self.assertIsInstance(self.err(shift_cancel, user=SUP, opening_entry=oe2, request_id=uid(), reason="edge"), ShiftNotOpen)
		self.assertEqual(self.oe_row(oe2).docstatus, 1)

	# 7. stale shifts and midnight -------------------------------------------------------------------------------------
	def test_a_stale_open_entry_blocks_the_profile_for_others_resumes_for_its_till_and_closes_cleanly(self):
		from daybox_adapter.api import shift_status

		oe = self.oe("T-EC-A", C1)
		self.age_shift(oe, add_days(now_datetime(), -1))
		self.as_(C1)
		self.assertTrue(shift_status(opening_entry=oe)["shift"]["stale"])
		e = self.err_open("T-EC-B", C2)  # another till cannot open a new day over it
		self.assertEqual((type(e), e.details["opening_entry"]), (ShiftAlreadyOpen, oe))
		again = self.open("T-EC-A", C1)  # its own till gets it back, flagged stale: the till must close it first
		self.assertEqual((again["replayed"], again["shift"]["stale"]), (True, True))
		self.assertIsInstance(self.err(self.sell_raw, oe=oe), ShiftStale)
		out = self.close(oe)  # closing is allowed on a stale shift (counts: its expectation; a back-dated window also spans this suite's earlier invoices)
		self.assertTrue(out["closing_entry"])
		new = self.open("T-EC-B", C2)
		self.assertFalse(new["replayed"])
		self.assertFalse(new["shift"]["stale"])

	def test_midnight_boundary_decides_staleness_by_calendar_day(self):
		from daybox_adapter.api import shift_status

		oe = self.oe()
		today = get_datetime(frappe.utils.nowdate())
		for start, stale in ((today + timedelta(seconds=1), False), (today - timedelta(seconds=1), True), (today, False),
			(today - timedelta(days=1), True)):
			self.age_shift(oe, start)
			self.as_(C1)
			self.assertEqual(shift_status(opening_entry=oe)["shift"]["stale"], stale, start)
			if stale:
				self.assertIsInstance(self.err(self.sell_raw, oe=oe), ShiftStale)
			else:
				self.assertTrue(self.sell(oe)["invoice"])

	# 8. checklist bypass --------------------------------------------------------------------------------------------
	def test_required_checklist_items_cannot_be_bypassed_on_open_or_close(self):
		from daybox_adapter.api import shift_close_abort, shift_close_prepare

		with conf_override(daybox_shift_checklist=CHECKLIST):
			bad = [None, [], "[]", "null", [{"id": "float_counted", "done": False}], [{"id": "printer_ok", "done": True}],
				[{"id": "float_counted", "done": "true"}], [{"id": "float_counted", "done": 1}], [{"id": "float_counted"}],
				[{"id": "float_counted", "done": True}, {"id": "float_counted", "done": True}], [{"id": "nope", "done": True}],
				[{"id": "float_counted", "done": True, "note": "x" * 501}], {"float_counted": True}, "junk", [None],
				[{"id": "drawer_locked", "done": True}]]  # the close-phase item does not satisfy the open phase
			for ck in bad:
				e = self.err(self.open, checklist=ck)
				self.assertIsInstance(e, ValidationFailed, ck)
			frappe.db.rollback()
			self.assertEqual(frappe.db.count("POS Opening Entry", {"daybox_terminal_id": TERM, "docstatus": 1, "status": "Open"}), 0)
			missing = self.err(self.open, checklist=[{"id": "printer_ok", "done": True}])
			self.assertEqual((missing.details["reason"], missing.details["missing"]), ("checklist_incomplete", ["float_counted"]))
			oe = self.oe(checklist=json.dumps([{"id": "float_counted", "done": True}]))  # a JSON text answer is the same list
			for ck in (None, [], [{"id": "drawer_locked", "done": False}], "{}"):
				e = self.err(self.close, oe=oe, counts=counted(0), checklist=ck)
				self.assertIsInstance(e, ValidationFailed, ck)
				self.assertTrue(e.details["reason"] in ("checklist_incomplete", "checklist"), ck)
				self.assertEqual(self.closings_of(oe), [])
			# a refused close does not release the fence by itself: abort does, and the shift is still sellable
			self.as_(C1)
			shift_close_prepare(opening_entry=oe)
			e = self.err(self.close, oe=oe, counts=counted(0), checklist=[{"id": "drawer_locked", "done": False}])
			self.assertEqual(e.details["reason"], "checklist_incomplete")
			self.as_(C1)
			shift_close_abort(opening_entry=oe)
			self.assertTrue(self.sell(oe)["invoice"])
			out = self.close(oe, counts=counted(SALE_MINOR), checklist=[{"id": "drawer_locked", "done": True}])
			self.assertTrue(out["closing_entry"])

	def test_checklist_gate_also_holds_with_a_supervisor_token_and_a_resumed_open_does_not_ask_again(self):
		with conf_override(daybox_shift_checklist=CHECKLIST), self.no_compat():
			oe = self.oe(checklist=[{"id": "float_counted", "done": True}])
			self.assertEqual(self.open(TERM, C1)["replayed"], True)  # resume: the gate was passed at open
			rid = uid()
			tok = self.mint("variance_approval", rid, oe, amount=20000)
			e = self.err(self._variance_close, oe=oe, rid=rid, token=tok)
			self.assertEqual(e.details["reason"], "checklist_incomplete")  # a token does not waive the checklist
			self.assertIsNone(self.token_row(tok).used_at)

	# 9. cancel racing a sale -----------------------------------------------------------------------------------------
	def test_sale_after_cancel_is_refused_and_leaves_no_invoice(self):
		from daybox_adapter.api import shift_cancel

		oe = self.oe()
		self.as_(SUP)
		shift_cancel(opening_entry=oe, request_id=uid(), reason="edge")
		rid = uid()
		e = self.err(self.sell_raw_rid, oe=oe, rid=rid)
		self.assertIsInstance(e, ShiftNotOpen)
		self.assertEqual(self.invoices_of(rid), [])

	def test_cancel_racing_a_sale_has_one_winner_and_never_an_orphan_invoice(self):
		from daybox_adapter.api import shift_cancel, submit_sale

		seen = set()
		for _ in range(4):
			oe = self.oe()
			kw = self.sale_kw(oe)
			res = run_together([(C1, lambda: submit_sale(**kw)), (SUP, lambda: shift_cancel(opening_entry=oe, request_id=uid(), reason="race"))])
			sale_r, cancel_r = res
			row = self.oe_row(oe)
			inv = self.invoices_of(kw["request_id"])
			if sale_r[0] == "ok":  # the sale got the fence first: the shift has a sale and cannot be cancelled
				seen.add("sale")
				self.assertEqual(len(inv), 1)
				self.assertEqual((cancel_r[0], getattr(cancel_r[1], "details", {}).get("reason")), ("err", "has_sales"))
				self.assertEqual((row.status, row.docstatus), ("Open", 1))
			else:  # the cancel won: the sale is refused and nothing was posted
				seen.add("cancel")
				self.assertEqual(code_of(sale_r), "ShiftNotOpen")
				self.assertEqual(cancel_r[0], "ok")
				self.assertEqual(inv, [])
				self.assertEqual(row.docstatus, 2)
			# whatever happened, no invoice exists for a cancelled shift
			if row.docstatus == 2:
				self.assertEqual(frappe.db.count("POS Closing Entry", {"pos_opening_entry": oe}), 0)
			self._drop_own()
		self.assertTrue(seen)

	def submit(self, kw):
		from daybox_adapter.api import submit_sale

		return submit_sale(**kw)
