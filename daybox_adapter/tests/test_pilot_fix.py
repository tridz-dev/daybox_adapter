# SPDX-License-Identifier: GPL-3.0-only
"""Pilot findings fixed in the adapter: the approval code of a keyed card payment (stored on the payment row, a skipped code
needs a supervisor, never a card number), the card batch summary counts keyed tenders without a code, and an unknown or
unclaimed payment attempt is resolved from the till with a supervisor's PIN (refunded, not charged, or charged on a bill).

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh ~/daybox-adapter-src pf test_pilot_fix

Own shift of cashier 2 (Base6, closed at the end), own attempts ``att-pf-*`` (resolved before the close). Every sale and
resolution is in the suite's shift; nothing is left open.
"""

import json

import frappe

from daybox_adapter.api import cardbatch
from daybox_adapter.api.errors import DayBoxError
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, SUP, conf_override, line, sale, uid
from daybox_adapter.tests.test_phase6 import TERM, Base6, events

ITEM = "DBX-0011"  # 100.00
AUD = "DayBox Audit Event"


def code(e):
	return getattr(e, "code", type(e).__name__)


class TestPilotFix(Base6):
	def setUp(self):
		super().setUp()
		self._req = conf_override(daybox_card_approval_code="required")  # the default policy of a tenant; the legacy suites pin optional
		self._req.__enter__()

	def tearDown(self):
		self._req.__exit__(None, None, None)

	def card_sale(self, tender, **kw):
		self.as_(C2)
		return sale(uid(), self.oe, [line(ITEM)], [{"mode_of_payment": "Card", "amount_minor": 10000, **tender}], 10000, **kw)

	def row(self, invoice):
		frappe.db.rollback()
		return frappe.db.get_value("Sales Invoice Payment", {"parent": invoice, "mode_of_payment": "Card"}, "*", as_dict=True)

	# ---- the approval code of a keyed card ------------------------------------------------------------------------
	def test_a_keyed_card_stores_its_approval_code_last4_and_rrn(self):
		ac, rrn = "a" + uid().replace("-", "")[:5], "41" + str(int(uid()[:8], 16)).zfill(10)[:10]  # fresh: a reused code needs a supervisor
		kw = self.card_sale({"reference_no": "AUTH000041", "approval_code": ac, "card_last4": "4242", "card_rrn": rrn})
		out = self.submit(kw)
		r = self.row(out["invoice"])
		self.assertEqual((r.reference_no, r[cardbatch.ENTRY_FIELD]), (ac.upper(), "manual"), "the approval code is the reference")
		if frappe.get_meta("Sales Invoice Payment").has_field(cardbatch.LAST4_FIELD):
			self.assertEqual((r[cardbatch.LAST4_FIELD], r[cardbatch.RRN_FIELD]), ("4242", rrn))
		ev = frappe.get_all(AUD, filters={"event": "payment.manual_approval", "request_id": kw["request_id"]}, fields=["details"])
		d = json.loads(ev[0].details)
		self.assertEqual((d["approval_code"], d["card_last4"], d["reference_tail"]), (True, "4242", ac.upper()[-4:]))
		self.assertNotIn(rrn, ev[0].details, "the RRN is on the payment row, not in the audit trail")

	def test_a_card_number_or_a_bad_value_is_refused_and_never_echoed(self):
		pan = "4111111111111111"
		for tender, reason in (({"approval_code": pan}, "card_number"), ({"approval_code": "12"}, "approval_code"),
				({"approval_code": "123456", "card_last4": "12345"}, "card_last4"), ({"approval_code": "12-456"}, "approval_code"),
				({"approval_code": "123456", "card_rrn": pan}, "card_number"), ({"approval_code": "123456", "card_no_code": True}, "card_no_code"),
				({"card_no_code": "yes"}, "card_no_code")):
			e = self.error_of(self.submit, self.card_sale({"reference_no": "AUTH000042", **tender}))
			self.assertEqual((code(e), getattr(e, "details", {}).get("reason")), ("ValidationFailed", reason), tender)
			self.assertNotIn(pan, str(e) + json.dumps(getattr(e, "details", {}), default=str))

	def test_a_skipped_code_needs_a_supervisor_bound_to_the_sale_unless_codes_are_optional(self):
		kw = self.card_sale({"reference_no": "AUTH000043", "card_no_code": True})
		e = self.error_of(self.submit, kw)
		self.assertEqual(code(e), "SupervisorRequired")
		self.assertEqual(e.details.get("approval_for"), "card_no_code", e.details)
		tok = self.approve(C2, "sale_override", kw["request_id"], SUP, {"payload_hash": kw["payload_hash"], "opening_entry": self.oe})
		self.as_(C2)
		out = self.submit({**kw, "supervisor_token": tok})
		r = self.row(out["invoice"])
		self.assertEqual((r.reference_no, r[cardbatch.ENTRY_FIELD]), (None, "manual"), "no code: no till number kept as one")
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "daybox_approved_by"), SUP)
		s = next(x for x in cardbatch.summary([out["invoice"]]) if x["mode_of_payment"] == "Card")
		self.assertEqual((s["manual_count"], s["manual_no_code_count"]), (1, 1))
		with conf_override(daybox_card_approval_code="optional"):
			out = self.submit(self.card_sale({"reference_no": "AUTH000044", "card_no_code": True}))
		self.assertTrue(out["invoice"])
		# UPI (Phone) needs no card code
		self.assertFalse(cardbatch.needs_code("Phone"))

	def test_bootstrap_tells_the_till_the_code_policy(self):
		self.assertEqual(cardbatch.code_policy(S.PROFILE), "required", "ASSUMED DEFAULT: required")
		with conf_override(daybox_card_approval_code="optional"):
			self.assertEqual(cardbatch.code_policy(S.PROFILE), "optional")
		with conf_override(daybox_card_approval_code="nonsense"):
			self.assertEqual(cardbatch.code_policy(S.PROFILE), "required", "anything else fails closed")

	# ---- payments to resolve from the till ---------------------------------------------------------------------
	def attempt(self, state, amount=4200, mode="Card"):
		from daybox_adapter.api import payment_attempt_report

		aid = "att-pf-" + uid()[:10]
		self.as_(C2)
		path = {"unknown": ("created", "sent_to_device", "unknown"), "approved": ("created", "sent_to_device", "approved")}[state]
		for st in path:
			extra = {"approval_code": "APF" + uid().replace("-", "")[:5]} if st == "approved" else {}
			payment_attempt_report(attempt={"attempt_id": aid, "state": st, "mode_of_payment": mode, "amount_minor": amount, **extra},
				opening_entry=self.oe)
		return aid

	def resolve_tok(self, aid, amount=4200):
		rid = uid()
		return rid, self.approve(C2, "payment_resolve", rid, SUP, {"amount_minor": amount, "opening_entry": self.oe})

	def test_the_till_lists_and_resolves_with_a_supervisor_pin(self):
		from daybox_adapter.api import payment_attempt_resolve, payment_attempts_open

		unknown, orphan = self.attempt("unknown"), self.attempt("approved")
		self.as_(C2)
		listed = {a["attempt_id"]: a for a in payment_attempts_open(opening_entry=self.oe)["attempts"]}
		self.assertTrue({unknown, orphan} <= set(listed), listed.keys())
		self.assertEqual((listed[unknown]["amount_minor"], listed[unknown]["mode_of_payment"]), (4200, "Card"))
		# the cashier alone cannot; a reason is mandatory; the token is bound to the attempt's amount
		self.as_(C2)
		e = self.error_of(payment_attempt_resolve, attempt_id=unknown, resolution="refunded", evidence="slip 0042")
		self.assertEqual(code(e), "SupervisorRequired")
		rid, tok = self.resolve_tok(unknown)
		self.as_(C2)
		e = self.error_of(payment_attempt_resolve, attempt_id=unknown, resolution="refunded", evidence="  ", supervisor_token=tok,
			request_id=rid, terminal_id=TERM)
		self.assertEqual(code(e), "ValidationFailed")
		rid9, tok9 = self.resolve_tok(unknown, amount=9999)
		self.as_(C2)
		e = self.error_of(payment_attempt_resolve, attempt_id=unknown, resolution="refunded", evidence="slip 0042", supervisor_token=tok9,
			request_id=rid9, terminal_id=TERM)
		self.assertEqual(code(e), "SupervisorTokenInvalid")
		self.as_(C2)
		r = payment_attempt_resolve(attempt_id=unknown, resolution="refunded", evidence="refunded on the machine, slip 0042",
			supervisor_token=tok, request_id=rid, terminal_id=TERM)
		self.assertEqual((r["state"], r["resolution"]), ("refunded", "refunded"))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("DayBox Payment Attempt", unknown, "resolved_by"), SUP)
		self.assertEqual(len(events("payment.resolve", request_id=rid)), 1)
		# not charged
		rid, tok = self.resolve_tok(orphan)
		self.as_(C2)
		r = payment_attempt_resolve(attempt_id=orphan, resolution="not_charged", evidence="machine shows no such payment",
			supervisor_token=tok, request_id=rid, terminal_id=TERM)
		self.assertEqual(r["state"], "voided")
		self.as_(C2)
		left = {a["attempt_id"] for a in payment_attempts_open(opening_entry=self.oe)["attempts"]}
		self.assertFalse({unknown, orphan} & left)

	def test_charged_links_the_attempt_to_its_bill(self):
		from daybox_adapter.api import payment_attempt_resolve

		bill = self.submit(self.card_sale({"approval_code": "LNK1" + uid().replace("-", "")[:5]}))["invoice"]
		other = self.submit(self.card_sale({"approval_code": "LNK2" + uid().replace("-", "")[:5]}))["invoice"]
		aid = self.attempt("unknown", amount=10000)
		rid, tok = self.resolve_tok(aid, amount=10000)
		self.as_(C2)
		e = self.error_of(payment_attempt_resolve, attempt_id=aid, resolution="refunded", evidence="x", invoice=bill,
			supervisor_token=tok, request_id=rid, terminal_id=TERM)
		self.assertEqual((code(e), e.details.get("reason")), ("ValidationFailed", "invoice"), "a bill goes only with charged")
		self.as_(C2)
		e = self.error_of(payment_attempt_resolve, attempt_id=aid, resolution="approved", evidence="x", invoice="SINV-NO-SUCH",
			supervisor_token=tok, request_id=rid, terminal_id=TERM)
		self.assertEqual(code(e), "ValidationFailed")
		self.as_(C2)
		r = payment_attempt_resolve(attempt_id=aid, resolution="approved", evidence="charged, sale saved on " + bill, invoice=bill,
			supervisor_token=tok, request_id=rid, terminal_id=TERM)
		self.assertEqual((r["state"], r["invoice"]), ("applied", bill))
		# the bill is held now: a second attempt cannot claim it
		aid2 = self.attempt("unknown", amount=10000)
		rid, tok = self.resolve_tok(aid2, amount=10000)
		self.as_(C2)
		e = self.error_of(payment_attempt_resolve, attempt_id=aid2, resolution="approved", evidence="x", invoice=bill,
			supervisor_token=tok, request_id=rid, terminal_id=TERM)
		self.assertEqual(code(e), "ValidationFailed")
		rid, tok = self.resolve_tok(aid2, amount=10000)
		self.as_(C2)
		payment_attempt_resolve(attempt_id=aid2, resolution="approved", evidence="charged on " + other, invoice=other,
			supervisor_token=tok, request_id=rid, terminal_id=TERM)

	def test_a_supervisor_cannot_resolve_their_own_attempt(self):
		from daybox_adapter.api import payment_attempt_resolve

		aid = self.attempt("unknown")
		frappe.db.set_value("DayBox Payment Attempt", aid, "owner", SUP, update_modified=False)
		frappe.db.commit()
		rid, tok = self.resolve_tok(aid)
		self.as_(C2)
		e = self.error_of(payment_attempt_resolve, attempt_id=aid, resolution="not_charged", evidence="x", supervisor_token=tok,
			request_id=rid, terminal_id=TERM)
		self.assertEqual(code(e), "SupervisorRequired")
		frappe.db.rollback()
		frappe.set_user(SUP)
		self.assertRaises(DayBoxError, payment_attempt_resolve, attempt_id=aid, resolution="not_charged", evidence="x")
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.db.set_value("DayBox Payment Attempt", aid, "owner", C2, update_modified=False)
		frappe.db.commit()
		rid, tok = self.resolve_tok(aid)
		self.as_(C2)
		payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence=S.TEST_ATTEMPT_EVIDENCE, supervisor_token=tok,
			request_id=rid, terminal_id=TERM)
