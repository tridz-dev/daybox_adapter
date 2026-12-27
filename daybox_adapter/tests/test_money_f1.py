# SPDX-License-Identifier: GPL-3.0-only
"""Fix lane F1, money review R1 (docs/research/parity/REVIEW_R1_MONEY.md): manual card and UPI references, cancel trace, refund
references, the running card batch of two shifts, cash movements without a ledger account, duplicate references, the UTR of an
integrated UPI payment and the day summary figures.

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh ~/daybox-adapter-src f1 test_money_f1

Own shift of cashier 2 (Base6). The running-batch test closes it and opens the next one for the rest of the class.
"""

import json

import frappe

from daybox_adapter.api import cardbatch
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, SUP, conf_override, line, sale, uid
from daybox_adapter.tests.test_phase6 import TERM, Base6

ITEM = "DBX-0011"  # 100.00
AUD = "DayBox Audit Event"


def code(e):
	return getattr(e, "code", type(e).__name__)


def reason(e):
	return getattr(e, "details", {}).get("reason")


class phone_upi:
	"""The test site's UPI mode is Bank type (a card machine's kind); a manual UPI tender is a non-Bank mode (Phone, as the pilot seed
	makes it). Switch the type for the block and put it back."""

	def __enter__(self):
		self.old = frappe.db.get_value("Mode of Payment", "UPI", "type")
		frappe.db.set_value("Mode of Payment", "UPI", "type", "Phone", update_modified=False)
		frappe.db.commit()  # a sale starts a fresh transaction: an uncommitted change would be rolled back under it
		frappe.clear_document_cache("Mode of Payment", "UPI")

	def __exit__(self, *a):
		frappe.db.rollback()
		frappe.db.set_value("Mode of Payment", "UPI", "type", self.old, update_modified=False)
		frappe.clear_document_cache("Mode of Payment", "UPI")
		frappe.db.commit()


def tag():
	return uid().replace("-", "")[:8].upper()


class TestF1Money(Base6):
	def setUp(self):
		super().setUp()
		frappe.db.rollback()
		if frappe.db.get_value("POS Opening Entry", self.oe, "daybox_state") == "Closing":  # a failed close of an earlier test
			self.as_(C2)
			self.abort_close()

	def pay(self, mode, tender, minor=10000, **kw):
		self.as_(C2)
		return sale(uid(), self.oe, [line(ITEM)], [{"mode_of_payment": mode, "amount_minor": minor, **tender}], minor, **kw)

	def pay_row(self, invoice, mode):
		frappe.db.rollback()
		return frappe.db.get_value("Sales Invoice Payment", {"parent": invoice, "mode_of_payment": mode}, "*", as_dict=True)

	def approved(self, kw, action="sale_override", scope=None):
		tok = self.approve(C2, action, kw["request_id"], SUP, scope or {"payload_hash": kw["payload_hash"], "opening_entry": self.oe})
		self.as_(C2)
		return {**kw, "supervisor_token": tok}

	def audit(self, event, **flt):
		frappe.db.rollback()
		return [json.loads(e.details or "{}") for e in frappe.get_all(AUD, filters={"event": event, **flt}, fields=["details"], order_by="creation asc")]

	# ---- H2 ---------------------------------------------------------------------------------------------------------
	def test_h2_a_card_reference_no_is_ignored_and_no_code_runs_the_supervisor_policy(self):
		kw = self.pay("Card", {"reference_no": "AUTH000041"})
		with conf_override(daybox_card_approval_code="required"):  # the legacy suites pin optional
			e = self.error_of(self.submit, kw)
			self.assertEqual((code(e), e.details.get("approval_for")), ("SupervisorRequired", "card_no_code"), e.details)
			out = self.submit(self.approved(kw))
		r = self.pay_row(out["invoice"], "Card")
		self.assertEqual((r.reference_no, r[cardbatch.ENTRY_FIELD]), (None, "manual"), "the client's reference is never stored on a card")
		d = self.audit("payment.manual_approval", request_id=kw["request_id"])[0]
		self.assertEqual((d["approval_code"], d["reference_tail"]), (False, None), "the audit says a code was given only for a validated one")
		with conf_override(daybox_card_approval_code="optional"):
			out = self.submit(self.pay("Card", {"reference_no": "AUTH000042"}))
		self.assertIsNone(self.pay_row(out["invoice"], "Card").reference_no)
		out = self.submit(self.pay("Card", {"reference_no": "AUTH000043", "approval_code": "b" + tag()}))
		self.assertTrue(self.pay_row(out["invoice"], "Card").reference_no.startswith("B"))

	# ---- H1 + L3 ----------------------------------------------------------------------------------------------------
	def test_h1_a_manual_upi_tender_needs_a_validated_reference(self):
		with phone_upi():
			self.h1_body()

	def h1_body(self):
		for tender, why in (({}, "upi_reference"), ({"reference_no": ""}, "upi_reference"), ({"reference_no": "SHORT"}, "upi_reference"),
				({"reference_no": "A" * 23}, "upi_reference"), ({"reference_no": "12 34 56 78"}, "upi_reference"),
				({"reference_no": "UTR-123456"}, "upi_reference"), ({"reference_no": 123456789012}, "reference_no"),
				({"reference_no": "4" * 16}, "card_number")):
			try:
				self.submit(self.pay("UPI", tender))
			except Exception as e:  # noqa: BLE001
				frappe.db.rollback()
				self.assertEqual((code(e), reason(e)), ("ValidationFailed", why), tender)
			else:
				self.fail(f"accepted {tender}")
		ref = "utr" + tag() + "99"
		out = self.submit(self.pay("UPI", {"reference_no": f"  {ref}  "}))
		r = self.pay_row(out["invoice"], "UPI")
		self.assertEqual((r.reference_no, r[cardbatch.ENTRY_FIELD]), (ref.upper(), "manual"))
		self.assertFalse(frappe.db.get_value("Sales Invoice", out["invoice"], "daybox_approved_by"), "no supervisor skip for a UPI reference")
		d = self.audit("payment.manual_approval", request_id=frappe.db.get_value("Sales Invoice", out["invoice"], "daybox_request_id"))[0]
		self.assertEqual((d["approval_code"], d["reference_tail"], d["entry_mode"]), (True, ref.upper()[-4:], "manual"))
		s = next(x for x in cardbatch.summary([out["invoice"]]) if x["mode_of_payment"] == "UPI")
		self.assertEqual(s["manual_tenders"], [{"invoice": out["invoice"], "amount_minor": 10000, "reference_tail": ref.upper()[-4:]}])  # L3

	# ---- H3 ---------------------------------------------------------------------------------------------------------
	def test_h3_cancelling_a_manual_card_sale_shows_the_tender_to_the_supervisor_and_the_audit(self):
		from daybox_adapter.api import xreport
		from daybox_adapter.api.returns import invoice_cancel

		ac = "C" + tag()
		inv = self.submit(self.pay("Card", {"approval_code": ac}))["invoice"]
		payable = 10000
		rid, args = uid(), {}
		args = dict(request_id=rid, terminal_id=TERM, opening_entry=self.oe, invoice=inv, reason_code="wrong_item")
		self.as_(C2)
		e = self.error_of(invoice_cancel, **args)
		self.assertEqual((code(e), e.details.get("approval_for")), ("SupervisorRequired", "invoice_cancel"))
		self.assertEqual(e.details["manual_tenders"], [{"mode_of_payment": "Card", "amount_minor": payable, "reference_tail": ac[-4:], "entry_mode": "manual"}])
		tok = self.approve(C2, "invoice_cancel", rid, SUP, {"amount_minor": payable, "opening_entry": self.oe})
		self.as_(C2)
		self.assertTrue(invoice_cancel(**args, supervisor_token=tok)["cancelled"])
		d = self.audit("invoice.cancel", request_id=rid)[0]
		self.assertEqual(d["manual_tenders"], [{"mode_of_payment": "Card", "amount_minor": payable, "reference_tail": ac[-4:], "entry_mode": "manual"}])
		self.assertEqual(d["note"], "void on terminal")
		self.as_(SUP)
		x = xreport(opening_entry=self.oe)
		self.assertIn(inv, [c["invoice"] for c in x["cancelled_manual_tenders"]])

	# ---- M1 ---------------------------------------------------------------------------------------------------------
	def test_m1_refund_references_are_checked_and_the_return_row_has_an_entry_mode(self):
		inv = self.submit(self.pay("Card", {"approval_code": "R" + tag()}))["invoice"]
		rows = [{"row": self.row_names(inv)[0], "qty": 1}]
		for ref, why in ((12345678, "reference_no"), ("x" * 141, "reference_no"), ("ab", "reference_no"), ("RF 0001", "reference_no"),
				("4" * 16, "card_number")):
			e = self.error_of(self.ret, inv, rows, [{"mode_of_payment": "Card", "amount_minor": 10000, "reference_no": ref}], 10000)
			self.assertEqual((code(e), reason(e)), ("ValidationFailed", why), ref)
		out = self.ret(inv, rows, [{"mode_of_payment": "Card", "amount_minor": 10000, "reference_no": " rf" + tag() + " "}], 10000)
		r = self.pay_row(out["invoice"], "Card")
		self.assertTrue(r.reference_no.startswith("RF") and r.reference_no == r.reference_no.upper() and len(r.reference_no) == 10)
		self.assertEqual(r[cardbatch.ENTRY_FIELD], "manual")

	# ---- M2 ---------------------------------------------------------------------------------------------------------
	def close_as_owner(self, card_delta=0, card_abs=None):
		"""Close as the shift's cashier on the running basis: each non-cash count is the terminal's cumulative batch (what the
		earlier shifts of the day counted plus this shift's expectation)."""
		from daybox_adapter.api import shift_close, shift_close_prepare

		self.as_(C2)
		shift_close_prepare(opening_entry=self.oe)
		prev = cardbatch._previous_running(TERM, frappe.utils.getdate(frappe.utils.nowdate()))
		counts = []
		for r in S.expected_rows(self.oe):
			m, exp = r["mode_of_payment"], max(0, r["expected_minor"])
			v = exp if cardbatch.is_cash(m) else prev.get(m, 0) + exp
			if m == "Card":
				v = card_abs if card_abs is not None else v + card_delta
			counts.append({"mode_of_payment": m, "counted_minor": v})
		return shift_close(opening_entry=self.oe, request_id=uid(), counts=counts, checklist=S.checklist_done("close"))

	def abort_close(self):
		from daybox_adapter.api.shift import shift_close_abort

		frappe.db.rollback()
		shift_close_abort(opening_entry=self.oe)
		frappe.db.commit()

	def card_expected(self):
		return next(r["expected_minor"] for r in S.expected_rows(self.oe) if r["mode_of_payment"] == "Card")

	def test_m2_two_shifts_on_one_terminal_with_a_running_batch(self):
		today = frappe.utils.getdate(frappe.utils.nowdate())
		card = lambda out, k: next(r[k] for r in out["rows"] if r["mode_of_payment"] == "Card")  # noqa: E731
		with conf_override(daybox_card_batch_basis="running"):
			frappe.db.rollback()
			prev0 = cardbatch._previous_running(TERM, today).get("Card", 0)
			self.submit(self.pay("Card", {"approval_code": "M" + tag()}, 10000))
			exp_a = self.card_expected()
			out = self.close_as_owner()  # the terminal's cumulative total at the end of shift A
			self.assertEqual((card(out, "difference_minor"), card(out, "counted_minor")), (0, exp_a), "the shift's own batch is stored")
			self.assertEqual(self.audit("shift.card_batch", opening_entry=self.oe)[0]["running_minor"]["Card"], prev0 + exp_a)
			type(self).oe = S.open_shift(C2)
			frappe.db.commit()
			self.submit(self.pay("Card", {"approval_code": "N" + tag()}, 10000))
			exp_b = self.card_expected()
			# the evening cashier keys the cumulative figure again: 100 short of the terminal's total is a variance
			e = self.error_of(self.close_as_owner, card_delta=-100)
			self.assertEqual(code(e), "VarianceApprovalRequired", getattr(e, "details", e))
			self.assertEqual(e.details["differences_minor"], {"Card": -100})
			self.abort_close()
			e = self.error_of(self.close_as_owner, card_abs=prev0 + exp_a - 1)  # below what shift A already counted
			self.assertEqual((code(e), reason(e)), ("ValidationFailed", "batch_below_previous"))
			self.abort_close()
			out = self.close_as_owner()
			self.assertEqual((card(out, "difference_minor"), card(out, "counted_minor")), (0, exp_b))
			self.assertEqual(self.audit("shift.card_batch", opening_entry=self.oe)[0]["running_minor"]["Card"], prev0 + exp_a + exp_b)
			frappe.set_user(SUP)
			from daybox_adapter.api import z_report

			z = z_report(closing_entry=out["closing_entry"])
			self.assertEqual((z["card_batch_basis"], z["card_batch_running_minor"]["Card"]), ("running", prev0 + exp_a + exp_b))
			type(self).oe = S.open_shift(C2)
			frappe.db.commit()
		# the default basis is the shift's own batch
		self.assertEqual(cardbatch.batch_basis(S.PROFILE), "shift")
		with conf_override(daybox_card_batch_basis="nonsense"):
			self.assertEqual(cardbatch.batch_basis(S.PROFILE), "shift")

	# ---- G1 ---------------------------------------------------------------------------------------------------------
	def test_g1_a_supervisor_forced_close_on_the_running_basis_keys_the_cumulative_like_the_owner(self):
		"""R4-03 (lane F-F) replaced the server-supplied figure: a card count the supervisor types is the terminal's cumulative, so a
		0 typed because they cannot read the machine is a difference (or below the previous count), never "counted = expected".
		Not counting at all is ``not_counted`` with a second supervisor (test_ff_security)."""
		from daybox_adapter.api import shift_close, shift_close_prepare

		with conf_override(daybox_card_batch_basis="running"):
			frappe.db.rollback()
			self.submit(self.pay("Card", {"approval_code": "G" + tag()}, 10000))
			self.as_(SUP)
			shift_close_prepare(opening_entry=self.oe)
			counts = [{"mode_of_payment": r["mode_of_payment"], "counted_minor": max(0, r["expected_minor"]) if cardbatch.is_cash(r["mode_of_payment"]) else 0}
				for r in S.expected_rows(self.oe)]
			e = self.error_of(shift_close, opening_entry=self.oe, request_id=uid(), counts=counts, checklist=S.checklist_done("close"))
			self.assertIn((code(e), reason(e)), (("ValidationFailed", "batch_below_previous"), ("VarianceApprovalRequired", None)), e)
			self.assertFalse(self.audit("shift.card_batch_supplied", opening_entry=self.oe))
			self.as_(C2)
			self.abort_close()

	def test_g1_a_upi_mode_of_the_wrong_type_is_reported_by_health(self):
		from daybox_adapter.api import health

		self.assertEqual([w for w in cardbatch.mode_type_problems() if w["mode_of_payment"] == "UPI"][0]["expected_type"], "Phone")  # the test site's UPI is Bank
		self.as_(SUP)
		warn = [w for w in health()["config_warnings"] if w["kind"] == "mode_type"]
		self.assertTrue(warn and "pilot_seed.py" in warn[0]["fix"] and health()["ok"] is not None)
		with phone_upi():
			self.assertEqual(cardbatch.mode_type_problems(), [])

	def test_g1_a_reference_reused_on_another_till_needs_a_supervisor(self):
		ac = "H" + tag()
		inv = self.submit(self.pay("Card", {"approval_code": ac}))["invoice"]
		frappe.db.set_value("Sales Invoice", inv, "daybox_terminal_id", "T-OTHER-TILL", update_modified=False)
		frappe.db.commit()
		e = self.error_of(self.submit, self.pay("Card", {"approval_code": ac}))
		self.assertEqual((code(e), e.details.get("approval_for")), ("SupervisorRequired", "duplicate_reference"), e.details)
		self.assertTrue(e.details["duplicates"][0]["other_terminal"])

	def test_g1_day_summary_has_a_posting_date_view(self):
		from daybox_adapter.api.day_summary import day_summary

		self.submit(self.pay("Card", {"approval_code": "J" + tag()}))
		frappe.set_user(SUP)
		out = day_summary()
		v = out["by_posting_date"]
		self.assertGreaterEqual(v["sales_count"], 1)
		self.assertIn("Card", {m["mode_of_payment"] for m in v["by_mode"]})
		self.assertIsInstance(v["shift_basis_difference_minor"], int)
		self.assertEqual(v["net_minor"], v["sales_minor"] - v["returns_minor"])


	def test_r5_m6_day_summary_reads_the_business_day_only(self):
		"""A shift opened on D+1 is not read for D (the filter was D 00:00 .. D+1 23:59:59), and is read for D+1."""
		import importlib
		from unittest import mock

		from daybox_adapter.api import common
		from frappe.utils import add_days, getdate

		DS = importlib.import_module("daybox_adapter.api.day_summary")  # the package re-exports the function under this name
		# a quiet day far ahead: today has hundreds of test shifts, and MAX_SHIFTS would hide what the old filter read
		today = getdate("2031-03-14")
		tomorrow = add_days(today, 1)
		real_get_all, read = frappe.get_all, []

		def spy(dt, *a, **k):
			out = real_get_all(dt, *a, **k)
			if dt == "POS Opening Entry":
				read.extend(out)
			return out

		frappe.db.rollback()
		frappe.set_user("Administrator")
		try:
			# in this transaction only: our shift opened tomorrow at 00:30 (the summary's fresh-snapshot rollback is held off)
			frappe.db.set_value("POS Opening Entry", self.oe, "period_start_date", f"{tomorrow} 00:30:00", update_modified=False)
			frappe.set_user(SUP)
			with mock.patch.object(common, "end_snapshot", lambda: None), mock.patch.object(frappe, "get_all", spy):
				d = DS.day_summary(date=str(today))
				self.assertNotIn(self.oe, read, "D+1's shift is not even read for D")
				self.assertNotIn(self.oe, [s["opening_entry"] for s in d["shifts"]])
				n = DS.day_summary(date=str(tomorrow))
				self.assertIn(self.oe, [s["opening_entry"] for s in n["shifts"]], "and it is D+1's")
		finally:
			frappe.db.rollback()
			frappe.set_user("Administrator")
		self.assertNotEqual(str(frappe.db.get_value("POS Opening Entry", self.oe, "period_start_date"))[:10], str(tomorrow))

	def test_r5_l5_references_follow_the_shared_vectors(self):
		"""The till runs the same vectors (daybox-core paymode.rs): one rule on both sides."""
		import os

		with open(os.path.join(os.path.dirname(__file__), "reference_vectors.json")) as fh:
			v = json.load(fh)
		for c in v["cases"]:
			lo, hi = v[c["kind"]]["lo"], v[c["kind"]]["hi"]
			try:
				got = cardbatch.checked_reference(c["in"], "reference_no", lo, hi, "reference_no")
			except Exception as e:  # noqa: BLE001
				self.assertEqual(code(e), "ValidationFailed", c)
				got = None
			self.assertEqual(got, c["out"], c)

	# ---- M3 ---------------------------------------------------------------------------------------------------------
	def movement(self, **kw):
		from daybox_adapter.api import cash_movement
		from daybox_adapter.api.session import cash_reasons

		self.as_(C2)
		return cash_movement(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, kind="pay_in", mode_of_payment="Cash", amount_minor=500,
			reason_code=cash_reasons()[0]["code"], **kw)

	def test_m3_a_movement_without_a_ledger_account(self):
		from daybox_adapter.api import xreport
		from daybox_adapter.api.shift import shift_close_prepare

		with conf_override(daybox_cash_movement_account=None, daybox_cash_movement_accounts=None, daybox_require_movement_account=1):
			e = self.error_of(self.movement)
			self.assertEqual(code(e), "MovementAccountMissing", getattr(e, "details", None))
		with conf_override(daybox_cash_movement_account=None, daybox_cash_movement_accounts=None, daybox_require_movement_account=None):
			m = self.movement()
			self.assertEqual((m["ledger_posted"], bool(m["warning"])), (False, True))
			x = xreport(opening_entry=self.oe)
			self.assertGreaterEqual(x["cash_movements"]["unposted_count"], 1)
			self.as_(C2)
			self.assertGreaterEqual(shift_close_prepare(opening_entry=self.oe)["unposted_movements"], 1)
			self.abort_close()

	# ---- M4 ---------------------------------------------------------------------------------------------------------
	def test_m4_a_reused_approval_code_needs_a_supervisor_and_is_counted(self):
		ac = "D" + tag()
		self.submit(self.pay("Card", {"approval_code": ac}))
		kw = self.pay("Card", {"approval_code": ac})
		e = self.error_of(self.submit, kw)
		self.assertEqual((code(e), e.details.get("approval_for")), ("SupervisorRequired", "duplicate_reference"), e.details)
		self.assertEqual(e.details["duplicates"][0]["reference_tail"], ac[-4:])
		out = self.submit(self.approved(kw))
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "daybox_approved_by"), SUP)
		self.assertGreaterEqual(cardbatch.duplicate_count(self.oe), 1)
		other = self.submit(self.pay("Card", {"approval_code": "E" + tag()}))  # a fresh code is not asked
		self.assertTrue(other["invoice"])
		ref = "utr" + tag() + "11"  # the same holds for a UPI reference
		with phone_upi():
			self.submit(self.pay("UPI", {"reference_no": ref}))
			e = self.error_of(self.submit, self.pay("UPI", {"reference_no": ref}))
		self.assertEqual((code(e), e.details.get("approval_for")), ("SupervisorRequired", "duplicate_reference"))

	# ---- M5 ---------------------------------------------------------------------------------------------------------
	def test_m5_an_integrated_upi_payment_without_a_utr_keeps_no_reference(self):
		from daybox_adapter.api import payment_attempt_resolve, upi, upi_intent_create
		from daybox_adapter.api.payment import attempt_dict
		from daybox_adapter.tests.test_crosscutting import TestUpi

		with conf_override(**TestUpi.CONF):
			self.as_(C2)
			aid = upi_intent_create(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, amount_minor=10000)["attempt"]["attempt_id"]
			upi.apply_event(aid, "succeeded", event_id="f1-" + uid(), utr=None, amount_minor=10000)
			frappe.db.commit()
		a = frappe.get_doc("DayBox Payment Attempt", aid)
		self.assertEqual((a.state, a.approval_code, attempt_dict(a)["needs_utr"]), ("approved", None, True))
		inv = self.submit(self.pay("UPI", {"attempt_id": aid}))["invoice"]
		r = self.pay_row(inv, "UPI")
		self.assertEqual((r.reference_no, r[cardbatch.ENTRY_FIELD]), (None, "integrated"))
		utr = "UTR" + tag() + "42"
		frappe.set_user(SUP)
		e = self.error_of(payment_attempt_resolve, attempt_id=aid, resolution="approved", evidence="statement", utr="12")
		self.assertEqual((code(e), reason(e)), ("ValidationFailed", "utr"))
		out = payment_attempt_resolve(attempt_id=aid, resolution="approved", evidence="bank statement line", utr=utr.lower())
		self.assertEqual((out["approval_code"], out["needs_utr"], out["state"]), (utr, False, "applied"))
		self.assertEqual(self.pay_row(inv, "UPI").reference_no, utr, "the UTR reaches the bill's payment row")
		self.assertEqual(self.audit("payment.utr_added", opening_entry=self.oe)[-1]["reference_tail"], utr[-4:])
		# a UTR that did arrive is the reference; the event id is never one
		with conf_override(**TestUpi.CONF):
			self.as_(C2)
			aid2 = upi_intent_create(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, amount_minor=10000)["attempt"]["attempt_id"]
			upi.apply_event(aid2, "succeeded", event_id="f1b-" + uid(), utr="UTR" + tag() + "77", amount_minor=10000)
			frappe.db.commit()
		a2 = frappe.get_doc("DayBox Payment Attempt", aid2)
		self.assertEqual((a2.approval_code[:3], attempt_dict(a2)["needs_utr"]), ("UTR", False))
		self.submit(self.pay("UPI", {"attempt_id": aid2}))

	# ---- L1, L2, L4 -------------------------------------------------------------------------------------------------
	def test_l1_l2_the_day_summary_separates_rounding_and_open_from_closed(self):
		from daybox_adapter.api import day_summary

		frappe.set_user(SUP)
		d = day_summary(date=frappe.utils.nowdate(), pos_profile=S.PROFILE)
		self.assertIn("rounding_minor", d["totals"])
		self.assertEqual(d["basis"]["label"], "payments")
		self.assertEqual(d["basis"]["ledger_net_minor"], d["totals"]["net_minor"] - d["totals"]["rounding_minor"])
		self.assertIn("abs_difference_minor", d["totals"])
		for m in d["by_mode"]:
			self.assertEqual(m["expected_minor"], m["expected_closed_minor"] + m["expected_open_minor"])
			self.assertEqual(m["expected_closed_minor"] - m["counted_minor"], -m["difference_minor"])
			self.assertGreaterEqual(m["abs_difference_minor"], abs(m["difference_minor"]))

	def test_l4_the_upi_intent_amount_is_formatted_from_integer_minor_units(self):
		from daybox_adapter.api.upi import build_intent

		def am(v):
			return dict(p.split("=") for p in build_intent("a@b", "Shop", v, "TR1").split("?")[1].split("&"))["am"]

		self.assertEqual([am(v) for v in (123.45, 0.1 + 0.2, 5, 12345678901.99, 1000.005, "99.90")], ["123.45", "0.30", "5.00", "12345678901.99", "1000.01", "99.90"])
