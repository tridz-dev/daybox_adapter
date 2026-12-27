# SPDX-License-Identifier: GPL-3.0-only
"""OI-96 (review R5 L4): on the running card basis the running total is the batch since the card machine's last settlement,
whatever the calendar day. A settlement is a boundary row in the terminal's card-batch chain (``shift.card_settled``), recorded
by the close that says so (``shift_close`` ``terminal_settled``, API level 7) or by a supervisor (``card_batch_settled``). A
till that does not send ``terminal_settled`` is chained by opening date, as before.

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh ~/daybox-adapter-src oi96 test_oi96_settlement

The shift of cashier 2 on T-9 (test_money_f1) without the f1 tests: each test closes it and opens the next one."""

import unittest
import uuid
from unittest import mock

import frappe

from daybox_adapter.api import cardbatch, common
from daybox_adapter.tests import support as S
from daybox_adapter.tests import test_money_f1 as F1
from daybox_adapter.tests.support import conf_override, uid
from daybox_adapter.tests.test_phase6 import S1

OE = "POS Opening Entry"


class OI96(F1.TestF1Money):
	"""Settlement boundaries in the running card-batch chain."""

	def profile(self):
		return frappe.db.get_value(OE, self.oe, "pos_profile")

	def head(self, day=None):
		"""The verified cumulative and the uncounted tenders the next count of the terminal chains from (``day`` None: the
		boundary chain; a date: an older till's chain of that opening date)."""
		frappe.db.rollback()
		p = self.profile()
		return cardbatch._previous_running(F1.TERM, day, p), cardbatch.pending_unverified(F1.TERM, day, p)

	def counts(self, settled=False, card_delta=0, card_abs=None, card_not_counted=False, day=None):
		"""Each non-cash count is the machine's cumulative since its last settlement: what the batch already holds plus this
		shift's expectation (nothing before it when the machine was just settled)."""
		prev, pend = ({}, {}) if settled else self.head(day)
		out = []
		for r in S.expected_rows(self.oe):
			m, exp = r["mode_of_payment"], max(0, r["expected_minor"])
			v = exp if cardbatch.is_cash(m) else prev.get(m, 0) + pend.get(m, {}).get("minor", 0) + exp
			if m == "Card":
				if card_not_counted:
					out.append({"mode_of_payment": m, "not_counted": True})
					continue
				v = card_abs if card_abs is not None else v + card_delta
			out.append({"mode_of_payment": m, "counted_minor": v})
		return out

	def close(self, settled=False, batch_no=None, rid=None, who=None, counts=None, **kw):
		from daybox_adapter.api import shift_close, shift_close_prepare

		who = who or F1.C2
		self.as_(who)
		shift_close_prepare(opening_entry=self.oe)
		counts = counts if counts is not None else self.counts(settled=bool(settled))
		args = dict(opening_entry=self.oe, request_id=rid or uid(), counts=counts, checklist=S.checklist_done("close"), **kw)
		if settled is not None:
			args["terminal_settled"] = settled
		if batch_no is not None:
			args["terminal_batch_no"] = batch_no
		self.as_(who)
		return shift_close(**args)

	def refused(self, fn, *a, **kw):
		e = self.error_of(fn, *a, **kw)
		if (F1.code(e), F1.reason(e)) != ("VarianceApprovalRequired", None):
			self.as_(F1.C2)
			self.abort_close()
		return e

	def next_shift(self):
		type(self).oe = S.open_shift(F1.C2)
		frappe.db.commit()

	def card_sales(self, n=1):
		for _ in range(n):
			self.submit(self.pay("Card", {"approval_code": "S" + F1.tag()}, 10000))
		return self.card_expected()

	def card_of(self, out, key):
		return next(r[key] for r in out["rows"] if r["mode_of_payment"] == "Card")

	def batch(self, oe=None):
		return self.audit(cardbatch.BATCH_EVENT, opening_entry=oe or self.oe)

	def settled_rows(self, **flt):
		return self.audit(cardbatch.SETTLED_EVENT, **flt)

	# ---- a settlement in the middle of the day --------------------------------------------------------------
	def test_oi_96_a_mid_day_settlement_starts_a_new_batch_from_the_next_close(self):
		from daybox_adapter.api import z_report

		with conf_override(daybox_card_batch_basis="running"):
			self.card_sales(2)
			out = self.close(settled=False)
			self.assertEqual(self.card_of(out, "difference_minor"), 0)
			running_a = self.batch()[0]["running_minor"]["Card"]
			self.assertEqual(self.batch()[0]["chain"], "boundary")
			self.next_shift()
			# the machine was settled after shift A: its total is B's sales only, below what A counted
			exp_b = self.card_sales(1)
			self.assertLess(exp_b, running_a)
			e = self.refused(self.close, settled=False, counts=self.counts(settled=True))
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", "batch_below_previous"))
			self.assertEqual((e.details["previous_minor"], e.details["chain"]), (running_a, "boundary"))
			self.assertTrue(e.details["previous_at"], "the refusal says when the figure it compares with was counted")
			self.assertFalse(self.settled_rows(opening_entry=self.oe), "a refused close records no settlement")
			# the close says the machine was settled: B's count is the new batch, no difference, no approval
			out = self.close(settled=True, batch_no=" 000123 ")
			self.assertEqual((self.card_of(out, "difference_minor"), self.card_of(out, "counted_minor")), (0, exp_b))
			self.assertIsNone(out["variance_approved_by"])
			self.assertEqual(out["card_settled"], {"batch_no": "000123"})
			s = self.settled_rows(opening_entry=self.oe)
			self.assertEqual(len(s), 1)
			self.assertEqual((s[0]["source"], s[0]["batch_no"], s[0]["ended_running_minor"]["Card"], s[0]["after_kind"]),
				("close", "000123", running_a, "close"))
			d = self.batch()[0]
			self.assertEqual((d["running_minor"]["Card"], d["settled"], d["chain"], d["after"]), (exp_b, True, "boundary", None))
			frappe.set_user(F1.SUP)
			z = z_report(closing_entry=out["closing_entry"])
			self.assertEqual((z["card_batch_settled"], z["card_batch_running_minor"]["Card"]), ({"batch_no": "000123"}, exp_b))
			self.next_shift()
			# shift C chains from B's count (the new batch), not from A's
			exp_c = self.card_sales(1)
			self.assertEqual(self.head()[0]["Card"], exp_b)
			out = self.close(settled=False)
			self.assertEqual((self.card_of(out, "difference_minor"), self.card_of(out, "counted_minor")), (0, exp_c))
			self.assertEqual(self.batch()[0]["running_minor"]["Card"], exp_b + exp_c)
			self.assertIsNone(out["card_settled"])
			self.next_shift()

	# ---- a shift across midnight ----------------------------------------------------------------------------
	def test_oi_96_a_shift_across_midnight_chains_by_settlement_not_by_date(self):
		import json

		today = frappe.utils.getdate(frappe.utils.nowdate())
		yesterday = frappe.utils.add_days(today, -1)
		with conf_override(daybox_card_batch_basis="running"):
			self.card_sales(1)
			out = self.close(settled=False)
			self.assertEqual(self.card_of(out, "difference_minor"), 0)
			# shift A opened yesterday evening and closed after midnight: its close row carries yesterday's opening date
			name = frappe.db.get_value(F1.AUD, {"event": cardbatch.BATCH_EVENT, "opening_entry": self.oe}, "name")
			a = json.loads(frappe.db.get_value(F1.AUD, name, "details"))
			a["business_date"] = str(yesterday)
			frappe.db.set_value(F1.AUD, name, "details", json.dumps(a, sort_keys=True), update_modified=False)
			frappe.db.commit()
			running_a = a["running_minor"]["Card"]
			self.next_shift()
			exp_b = self.card_sales(1)
			p = self.profile()
			# the old chain (by opening date) does not see A; the boundary chain does
			self.assertNotEqual(cardbatch.chain_head(F1.TERM, today, p).get("name"), name)
			self.assertEqual(cardbatch.chain_head(F1.TERM, None, p).get("name"), name)
			self.assertEqual(cardbatch._previous_running(F1.TERM, None, p)["Card"], running_a)
			# the machine was not settled at midnight: B keys A's total plus its own, and has no difference
			out = self.close(settled=False)
			self.assertEqual((self.card_of(out, "difference_minor"), self.card_of(out, "counted_minor")), (0, exp_b))
			d = self.batch()[0]
			self.assertEqual((d["running_minor"]["Card"], d["business_date"], d["after"]), (running_a + exp_b, str(today), name))
			self.next_shift()

	def test_oi_96_an_older_till_is_still_chained_by_opening_date(self):
		with conf_override(daybox_card_batch_basis="running"):
			self.card_sales(1)
			today = frappe.utils.getdate(frappe.utils.nowdate())
			# a till below API level 7 sends no terminal_settled: the day chain, no settlement row
			out = self.close(settled=None, counts=self.counts(day=today))
			self.assertEqual(self.card_of(out, "difference_minor"), 0, out["rows"])
			d = self.batch()[0]
			self.assertEqual((d["chain"], d["settled"]), ("day", False))
			self.assertFalse(self.settled_rows(opening_entry=self.oe))
			self.next_shift()

	# ---- two settlements, one by a supervisor ---------------------------------------------------------------
	def test_oi_96_two_settlements_in_a_day_one_at_a_close_one_by_a_supervisor(self):
		from daybox_adapter.api import card_batch_settled

		with conf_override(daybox_card_batch_basis="running"):
			exp_a = self.card_sales(1)
			out = self.close(settled=True, batch_no="41")
			self.assertEqual(self.card_of(out, "difference_minor"), 0)
			self.assertEqual(self.batch()[0]["running_minor"]["Card"], exp_a)
			self.next_shift()
			p = self.profile()
			# the machine settles again mid-day: a supervisor records it from the till
			rid = uid()
			# a batch number of this run only: rows other runs left on the shared site do not count (OI-109)
			bno = "42" + str(uuid.uuid4().int % 10**8)
			args = dict(request_id=rid, terminal_id=F1.TERM, pos_profile=p, batch_no=bno)
			self.as_(F1.C2)
			e = self.error_of(card_batch_settled, **args)
			self.assertEqual(F1.code(e), "PermissionDenied", "a cashier cannot move the chain")
			self.as_(F1.SUP)
			e = self.error_of(card_batch_settled, **dict(args, batch_no="x" * 21))
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", "terminal_batch_no"))
			self.as_(F1.SUP)
			r = card_batch_settled(**args)
			self.assertEqual((r["replayed"], r["batch_no"]), (False, bno))
			self.as_(F1.SUP)
			self.assertTrue(card_batch_settled(**args)["replayed"], "the same request again is the same settlement")
			self.as_(F1.SUP)
			e = self.error_of(card_batch_settled, **dict(args, batch_no="43"))
			self.assertEqual(F1.code(e), "IdempotencyKeyReused")
			rows = self.settled_rows(terminal_id=F1.TERM)
			sup = [x for x in rows if x.get("source") == "supervisor" and x.get("batch_no") == bno]
			self.assertEqual(len(sup), 1, "recorded once")
			self.assertEqual((sup[0]["ended_running_minor"]["Card"], sup[0]["after_kind"]), (exp_a, "close"))
			self.assertEqual(self.head(), ({}, {}), "the next count starts a new batch")
			# shift B sold after the supervisor's settlement: its count is the new batch, and the close need not say it again
			exp_b = self.card_sales(1)
			out = self.close(settled=False)
			self.assertEqual((self.card_of(out, "difference_minor"), self.card_of(out, "counted_minor")), (0, exp_b))
			d = self.batch()[0]
			self.assertEqual((d["running_minor"]["Card"], d["settled"]), (exp_b, False))
			self.next_shift()

	# ---- a forced close and the uncounted tenders a settlement takes to the bank ----------------------------
	def test_oi_96_a_forced_close_then_a_settlement_drops_the_uncounted_tenders_into_the_audit(self):
		from daybox_adapter.api import shift_close, shift_close_prepare

		with conf_override(daybox_card_batch_basis="running"):
			exp_a = self.card_sales(1)
			# a supervisor force-closes A without reading the machine (R4-03): a second supervisor approves the card figure
			self.as_(F1.SUP)
			shift_close_prepare(opening_entry=self.oe)
			rid = uid()
			args = dict(opening_entry=self.oe, request_id=rid, counts=self.counts(card_not_counted=True), checklist=S.checklist_done("close"),
				terminal_settled=False)
			self.as_(F1.SUP)
			e = self.error_of(shift_close, **args)
			self.assertEqual(F1.code(e), "VarianceApprovalRequired", e)
			amount = e.details["approval"]["scope"]["amount_minor"]
			tok = self.approve(F1.SUP, "variance_approval", rid, S1, {"amount_minor": amount, "opening_entry": self.oe})
			self.as_(F1.SUP)
			out = shift_close(**args, supervisor_token=tok, variance_reason="forced close, card machine not read")
			self.assertEqual(out["card_unverified"]["not_counted"], {"Card": exp_a})
			oe_a = self.oe
			pend = self.head()[1]
			self.assertIn(oe_a, pend["Card"]["from"])
			self.next_shift()
			# the machine was settled before anyone read it: A's card sales went to the bank with that batch. B's count is the
			# new batch; the settlement row keeps A's uncounted tenders so the audit still names them
			exp_b = self.card_sales(1)
			out = self.close(settled=True)
			self.assertEqual((self.card_of(out, "difference_minor"), self.card_of(out, "counted_minor")), (0, exp_b))
			self.assertFalse(out["card_unverified"]["carried"])
			s = self.settled_rows(opening_entry=self.oe)[0]
			self.assertEqual(s["dropped_unverified"]["Card"]["minor"], pend["Card"]["minor"])
			self.assertIn(oe_a, s["dropped_unverified"]["Card"]["from"])
			self.assertIsNone(self.batch()[0].get("pending_unverified"))
			self.next_shift()

	def test_oi_96_a_forced_close_that_says_settled_needs_the_same_approval_and_records_once(self):
		with conf_override(daybox_card_batch_basis="running"):
			self.card_sales(1)
			rid = uid()
			# a supervisor's close of the cashier's shift, keyed 1.00 short after a settlement: the difference needs a second
			# supervisor exactly as before; the refused attempt records nothing
			e = self.refused(self.close, settled=True, batch_no="77", rid=rid, who=F1.SUP, counts=self.counts(settled=True, card_delta=-100))
			self.assertEqual(F1.code(e), "VarianceApprovalRequired", e)
			self.assertEqual(e.details["differences_minor"], {"Card": -100})
			self.assertFalse(self.settled_rows(opening_entry=self.oe))
			tok = self.approve(F1.SUP, "variance_approval", rid, S1, {"amount_minor": e.details["approval"]["scope"]["amount_minor"],
				"opening_entry": self.oe})
			counts = self.counts(settled=True, card_delta=-100)
			out = self.close(settled=True, batch_no="77", rid=rid, who=F1.SUP, counts=counts, supervisor_token=tok,
				variance_reason="slip 1.00 short")
			self.assertEqual(self.card_of(out, "difference_minor"), -100)
			s = self.settled_rows(opening_entry=self.oe)
			self.assertEqual(len(s), 1)
			self.assertEqual(s[0]["batch_no"], "77")
			self.next_shift()

	# ---- double submit -----------------------------------------------------------------------------------------
	def test_oi_96_a_double_submit_of_a_settled_close_is_one_close_and_one_settlement(self):
		from daybox_adapter.api import shift_close

		with conf_override(daybox_card_batch_basis="running"):
			self.card_sales(1)
			rid = uid()
			counts = self.counts(settled=True)
			out = self.close(settled=True, batch_no="9", rid=rid, counts=counts)
			self.as_(F1.C2)
			again = shift_close(opening_entry=self.oe, request_id=rid, counts=counts, checklist=S.checklist_done("close"),
				terminal_settled=True, terminal_batch_no="9")
			self.assertTrue(again["replayed"])
			self.assertEqual((again["closing_entry"], again["card_settled"]), (out["closing_entry"], {"batch_no": "9"}))
			self.assertEqual((len(self.settled_rows(opening_entry=self.oe)), len(self.batch())), (1, 1))
			# the same request while the first is still running
			with mock.patch.object(common, "acquire_lock", return_value=False):
				self.as_(F1.C2)
				e = self.error_of(shift_close, opening_entry=self.oe, request_id=rid, counts=counts, checklist=S.checklist_done("close"),
					terminal_settled=True)
			self.assertEqual(F1.code(e), "DuplicateInFlight")
			self.next_shift()

	# ---- the request ------------------------------------------------------------------------------------------
	def test_oi_96_the_fields_are_checked_and_the_shift_basis_ignores_them(self):
		from daybox_adapter.api import shift_close, shift_close_prepare

		self.card_sales(1)
		self.as_(F1.C2)
		shift_close_prepare(opening_entry=self.oe)
		base = dict(opening_entry=self.oe, counts=self.counts(settled=True), checklist=S.checklist_done("close"))
		for extra, why in ((dict(terminal_settled="yes"), "terminal_settled"), (dict(terminal_settled=False, terminal_batch_no="1"), "terminal_batch_no"),
				(dict(terminal_settled=True, terminal_batch_no="1" * 21), "terminal_batch_no"), (dict(terminal_settled=True, terminal_batch_no="1\n2"), "terminal_batch_no")):
			self.as_(F1.C2)
			e = self.error_of(shift_close, request_id=uid(), **base, **extra)
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", why), extra)
		# the shift basis: the counts are this shift's batch; a settlement says nothing about them and is not recorded
		counts = [{"mode_of_payment": r["mode_of_payment"], "counted_minor": max(0, r["expected_minor"])} for r in S.expected_rows(self.oe)]
		self.as_(F1.C2)
		out = shift_close(opening_entry=self.oe, request_id=uid(), counts=counts, checklist=S.checklist_done("close"), terminal_settled=True,
			terminal_batch_no="5")
		self.assertEqual(self.card_of(out, "difference_minor"), 0)
		self.assertIsNone(out["card_settled"])
		self.assertFalse(self.settled_rows(opening_entry=self.oe))
		self.next_shift()

	def test_oi_96_health_and_capability(self):
		from daybox_adapter import API_LEVEL, CAPABILITIES
		from daybox_adapter.api import health

		self.assertGreaterEqual(API_LEVEL, 7)
		self.assertIn("card_batch_settled", CAPABILITIES)
		with conf_override(daybox_card_batch_basis="running"):
			self.as_(F1.SUP)
			warn = [w for w in health()["config_warnings"] if w["kind"] == "card_batch_running"]
		self.assertTrue(warn and all("settlement" in w["limits"][0] and "API level 7" in w["limits"][0] for w in warn), warn)


for _n in dir(F1.TestF1Money):  # the f1 tests are run by their own module
	if _n.startswith("test") and _n not in OI96.__dict__:
		setattr(OI96, _n, None)

if __name__ == "__main__":
	unittest.main()
