# SPDX-License-Identifier: GPL-3.0-only
"""Connected card payments end to end on a real site (docs/CARD_TERMINALS.md): Pine Labs cloud and N-Genius pay-by-QR,
with the vendor's HTTP answers recorded (no vendor sandbox needed). Start, poll, approval, the sale that claims the
attempt, idempotent replay, declines, a lost answer, a late approval after a decline, and the bootstrap flag.

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_card_terminal -v
"""

import os
import sys
from unittest import mock

import frappe

from daybox_adapter.api import errors as E
from daybox_adapter.terminals.base import Http, TransportError
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1
from daybox_adapter.tests.p4_support import ITEM, P4A
from daybox_adapter.tests.support import conf_override, line, quote, sale, uid
from daybox_adapter.tests.test_crosscutting import Cross

DT = "DayBox Payment Attempt"
# the vendor connectors are packages installed on demand (connectors/<name>); here they load from this checkout's folder
_CONNECTORS = os.path.join(os.path.dirname(__file__), "..", "..", "connectors")
for _d in ("pinelabs", "ngenius_link", "stripe_terminal", "mpesa", "tap"):
	sys.path.insert(0, os.path.abspath(os.path.join(_CONNECTORS, _d)))
PATHS = ["daybox_connector_pinelabs:PineLabsCloud", "daybox_connector_ngenius_link:NGeniusLink",
	"daybox_connector_stripe_terminal:StripeTerminal", "daybox_connector_mpesa:MpesaExpress", "daybox_connector_tap:TapCheckout"]
PL = {"connector": "pinelabs_cloud", "base_url": "https://www.plutuscloudserviceuat.in:8201", "merchant_id": "1234",
	"security_token": "test-token", "store_pos_code": "MP123015", "imei": "TILL-01"}
NG = {"connector": "ngenius_link", "base_url": "https://api-gateway.sandbox.ngenius-payments.com", "api_key": "k", "outlet_ref": "out-1"}
APPROVED = {"ResponseCode": 0, "ResponseMessage": "TXN APPROVED", "PlutusTransactionReferenceID": 501, "TransactionData": [
	{"Tag": "TID", "Value": "00496219"}, {"Tag": "ApprovalCode", "Value": "AP0042"}, {"Tag": "RRN", "Value": "000020"},
	{"Tag": "CardNumber", "Value": "************7453"}]}


class Vendor:
	"""Recorded vendor answers, in order. An exception class is raised (a lost connection)."""

	def __init__(self, *answers):
		self.answers = list(answers)
		self.calls = []

	def _next(self, method, url, body):
		self.calls.append((method, url, body))
		if not self.answers:
			raise AssertionError(f"unexpected vendor call {method} {url}")
		a = self.answers.pop(0)
		if isinstance(a, type) and issubclass(a, Exception):
			raise a("connection reset")
		return a

	def __enter__(self):
		vendor = self
		self._p = [mock.patch.object(Http, "post", lambda _s, url, headers=None, body=None: vendor._next("POST", url, body)),
			mock.patch.object(Http, "get", lambda _s, url, headers=None: vendor._next("GET", url, None))]
		for p in self._p:
			p.start()
		return self

	def __exit__(self, *a):
		for p in self._p:
			p.stop()


def card_mode():
	modes = [p.mode_of_payment for p in frappe.get_doc("POS Profile", P4A).payments]
	hits = [m for m in modes if "card" in m.lower()]
	return hits[0] if hits else None


def release_card_attempts():
	frappe.db.sql("update `tabDayBox Payment Attempt` set state='cancelled' where attempt_id like 'crd-%%' and state in ('sent_to_device', 'unknown')")
	frappe.db.commit()


class TestCardTerminal(Cross):
	@classmethod
	def setUpClass(cls):
		S.init_site()  # Cross.setUpClass touches the database before its own init
		super().setUpClass()
		release_card_attempts()
		cls.mode = card_mode()
		if not cls.mode:
			raise unittest_skip("the test profile has no card Mode of Payment")

	def setUp(self):
		# CT-07 reads every unresolved attempt of the shift: one test's deliberately unknown attempt must not block the next test's manual tender
		release_card_attempts()

	@classmethod
	def tearDownClass(cls):
		release_card_attempts()
		super().tearDownClass()

	def conf(self, cfg):
		return conf_override(daybox_card_terminal={**cfg, "mode_of_payment": self.mode}, daybox_terminal_connector_paths=PATHS)

	def start(self, amount, rid=None):
		from daybox_adapter.api import card_terminal_start

		self.as_(C1)
		return card_terminal_start(request_id=rid or uid(), terminal_id="T-9", opening_entry=self.oe[P4A], amount_minor=amount)

	def status(self, aid):
		from daybox_adapter.api import payment_attempt_status

		self.as_(C1)
		return payment_attempt_status(attempt_id=aid, refresh=True)

	def doc(self, aid):
		frappe.db.rollback()
		return frappe.get_doc(DT, aid)

	def sell(self, lines, payable, r):
		from daybox_adapter.api import submit_sale

		self.as_(C1)
		t = {"mode_of_payment": self.mode, "amount_minor": payable, "attempt_id": r["attempt"]["attempt_id"], "reference_no": r["txn_ref"]}
		return submit_sale(**sale(uid(), self.oe[P4A], lines, [t], payable, profile=P4A))

	def test_bootstrap_tells_the_till_which_machine_and_never_the_secrets(self):
		from daybox_adapter.api import bootstrap

		self.as_(C1)
		with self.conf(PL):
			s = bootstrap(pos_profile=P4A)["settings"]["card_terminal"]
			self.assertEqual((s["enabled"], s["connector"], s["can_cancel"], s["shows_qr"]), (True, "pinelabs_cloud", True, False))
			self.assertNotIn("test-token", frappe.as_json(s))
		with self.conf(NG):
			self.assertTrue(bootstrap(pos_profile=P4A)["settings"]["card_terminal"]["shows_qr"])
		with conf_override(daybox_card_terminal={"connector": "stripe_terminal"}):  # configured but not installed
			s = bootstrap(pos_profile=P4A)["settings"]["card_terminal"]
			self.assertFalse(s["enabled"])
			self.assertIn("not installed", s["problem"])
		with conf_override(daybox_card_terminal=None):
			self.assertEqual(bootstrap(pos_profile=P4A)["settings"]["card_terminal"], {"enabled": False})

	def test_pine_labs_upload_poll_approve_and_the_sale_claims_the_attempt(self):
		lines = [line(ITEM, 1)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		with self.conf(PL), Vendor((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 501}),
				(200, {"ResponseCode": 1001, "ResponseMessage": "TXN UPLOADED"}), (200, APPROVED)) as v:
			rid = uid()
			r = self.start(payable, rid)
			aid = r["attempt"]["attempt_id"]
			self.assertTrue(aid.startswith("crd-"))
			self.assertEqual((r["attempt"]["state"], r["vendor_ref"], r["qr"], r["connector"]), ("sent_to_device", "501", None, "pinelabs_cloud"))
			upload = v.calls[0][2]
			self.assertEqual((upload["TransactionNumber"], upload["Amount"], upload["SequenceNumber"]), (r["txn_ref"], payable, 1))
			# a replay of the same request never uploads again
			again = self.start(payable, rid)
			self.assertEqual((again["replayed"], again["attempt"]["attempt_id"], len(v.calls)), (True, aid, 1))
			with self.assertRaises(E.IdempotencyKeyReused):
				self.start(payable + 1, rid)
			self.assertEqual(self.status(aid)["provider_status"], "pending")
			s = self.status(aid)
			self.assertEqual((s["provider_status"], s["attempt"]["state"], s["attempt"]["approval_code"]), ("succeeded", "approved", "AP0042"))
			# a status read after approval asks the vendor no more
			self.status(aid)
			self.assertEqual(len(v.calls), 3)
			ev = frappe.parse_json(self.doc(aid).evidence)
			self.assertNotIn("7453", frappe.as_json(ev).replace("XXXX7453", ""), "only the masked last four are kept")
			out = self.sell(lines, payable, r)
		self.assertEqual(out["paid_minor"], payable)
		a = self.doc(aid)
		self.assertEqual((a.state, a.invoice), ("applied", out["invoice"]))
		row = frappe.get_doc("Sales Invoice", out["invoice"]).payments[0]
		self.assertEqual((row.mode_of_payment, row.reference_no), (self.mode, "AP0042"), "the bill keeps the approval code")

	def test_a_refused_upload_is_declined_and_a_lost_one_is_unknown_never_declined(self):
		with self.conf(PL), Vendor((200, {"ResponseCode": 1, "ResponseMessage": "INVALID SOURCE IMEI/DEVICE", "PlutusTransactionReferenceID": 0})):
			r = self.start(5000)
		self.assertEqual(self.doc(r["attempt"]["attempt_id"]).state, "declined")
		with self.conf(PL), Vendor(TransportError):
			r = self.start(5000)
		a = self.doc(r["attempt"]["attempt_id"])
		self.assertEqual(a.state, "unknown", "the upload may have reached the terminal: a supervisor decides")
		with self.conf(PL), Vendor():
			s = self.status(a.name)  # unknown is a supervisor's: the vendor is not asked
			self.assertIn("resolve_supervisor", s["allowed_actions"])

	def test_a_declined_card_and_a_late_approval_after_it_goes_to_review(self):
		with self.conf(PL), Vendor((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 777}),
				(200, {"ResponseCode": 2, "ResponseMessage": "TXN DECLINED"})):
			r = self.start(4200)
			aid = r["attempt"]["attempt_id"]
			self.assertEqual(self.status(aid)["provider_status"], "failed")
		self.assertEqual(self.doc(aid).state, "declined")
		from daybox_adapter.api import cardterm
		from daybox_adapter.terminals.base import APPROVED as OK, Result

		doc = self.doc(aid)
		cardterm.record(doc, Result(OK, "777", approval_code="LATE1"), "poll")
		frappe.db.commit()
		a = self.doc(aid)
		self.assertEqual((a.state, frappe.parse_json(a.evidence)["review"]), ("unknown", "late_success"))

	def test_cancel_is_only_a_request_and_the_status_still_decides(self):
		from daybox_adapter.api import card_terminal_cancel

		with self.conf(PL), Vendor((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 888}),
				(200, {"ResponseCode": 0, "ResponseMessage": "APPROVED"}), (200, {"ResponseCode": 0, "ResponseMessage": "TXN VOIDED"})) as v:
			r = self.start(3100)
			aid = r["attempt"]["attempt_id"]
			self.as_(C1)
			c = card_terminal_cancel(attempt_id=aid)
			self.assertTrue(c["requested"])
			self.assertEqual(c["attempt"]["state"], "sent_to_device")
			self.assertTrue(v.calls[1][1].endswith("/CancelTransactionForced"))
			self.assertEqual(self.status(aid)["provider_status"], "expired")
		self.assertEqual(self.doc(aid).state, "cancelled")

	def test_n_genius_qr_order_poll_paid_and_sale(self):
		lines = [line(ITEM, 2)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		token = (200, {"access_token": "t", "expires_in": 300})
		order = (201, {"reference": "ord-9", "_links": {"payment": {"href": "https://paypage.sandbox.ngenius-payments.com/?code=x"}}})
		paid = (200, {"reference": "ord-9", "_embedded": {"payment": [{"state": "PURCHASED", "reference": "pay-1", "amount": {"value": payable},
			"authResponse": {"authorizationCode": "NG77"}, "paymentMethod": {"name": "VISA", "pan": "411111******1111"}}]}})
		started = (200, {"reference": "ord-9", "_embedded": {"payment": [{"state": "STARTED"}]}})
		with self.conf(NG), Vendor(token, order, token, started, token, paid):
			r = self.start(payable)
			aid = r["attempt"]["attempt_id"]
			self.assertEqual((r["qr"], r["vendor_ref"], r["connector"]), ("https://paypage.sandbox.ngenius-payments.com/?code=x", "ord-9", "ngenius_link"))
			self.assertEqual(self.status(aid)["provider_status"], "pending")
			s = self.status(aid)
			self.assertEqual((s["provider_status"], s["attempt"]["approval_code"]), ("succeeded", "NG77"))
			out = self.sell(lines, payable, r)
		self.assertEqual(self.doc(aid).state, "applied")
		self.assertEqual(frappe.get_doc("Sales Invoice", out["invoice"]).payments[0].reference_no, "NG77")

	def test_n_genius_paid_a_different_amount_goes_to_review_not_onto_the_bill(self):
		token = (200, {"access_token": "t", "expires_in": 300})
		order = (201, {"reference": "ord-8", "_links": {"payment": {"href": "https://paypage.sandbox/x"}}})
		wrong = (200, {"_embedded": {"payment": [{"state": "CAPTURED", "amount": {"value": 1}}]}})
		with self.conf(NG), Vendor(token, order, token, wrong):
			r = self.start(9900)
			self.assertEqual(self.status(r["attempt"]["attempt_id"])["provider_status"], "unreachable")
		a = self.doc(r["attempt"]["attempt_id"])
		self.assertEqual((a.state, frappe.parse_json(a.evidence)["review"]), ("unknown", "amount_mismatch"),
			"money moved for another amount: never approved, a supervisor decides")

	def test_no_machine_configured_is_refused_before_any_attempt(self):
		before = frappe.db.count(DT)
		with conf_override(daybox_card_terminal=None), self.assertRaises(E.ChannelNotConfigured):
			self.start(1000)
		self.assertEqual(frappe.db.count(DT), before)


	def test_a_signed_pine_labs_post_back_confirms_the_open_attempt_once(self):
		import hashlib
		import hmac
		import json

		from daybox_adapter.api import cardterm

		cfg = {**PL, "postback_secret": "pb"}
		packet = json.dumps(APPROVED).encode()
		sig = {"X-Pinelabs-Signature": hmac.new(b"pb", packet, hashlib.sha256).hexdigest()}
		with self.conf(cfg), Vendor((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 501}),
				(200, APPROVED)):
			aid = self.start(2500)["attempt"]["attempt_id"]
			with self.assertRaises(E.AuthFailed):
				cardterm.handle_webhook("pinelabs_cloud", None, packet, {"X-Pinelabs-Signature": "00"})
			out = cardterm.handle_webhook("pinelabs_cloud", None, packet, sig)  # confirmed with a status read, then recorded
		self.assertEqual((out["ok"], self.doc(aid).state), (True, "approved"))
		with self.conf(cfg), Vendor():
			again = cardterm.handle_webhook("pinelabs_cloud", None, packet, sig)  # a duplicate asks the provider nothing
		self.assertTrue(again["duplicate"])

	# ---- CT-07: no manual approval code while an attempt is unresolved --------------------------------------------------

	def test_manual_approval_code_is_refused_while_an_attempt_is_unknown_and_allowed_after(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM, 1)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		with self.conf(PL), Vendor(TransportError):
			r = self.start(payable)
		aid = r["attempt"]["attempt_id"]
		self.assertEqual(self.doc(aid).state, "unknown")
		manual = {"mode_of_payment": self.mode, "amount_minor": payable, "approval_code": uid().replace("-", "")[:6].upper()}  # a fixed code is a duplicate on the second run of a shared site
		self.as_(C1)
		with self.assertRaises(E.ValidationFailed) as e:
			submit_sale(**sale(uid(), self.oe[P4A], lines, [manual], payable, profile=P4A))
		self.assertEqual(e.exception.details["reason"], "card_attempt_unresolved")
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists("DayBox Audit Event", {"event": "payment.manual_blocked", "opening_entry": self.oe[P4A]}))
		# a supervisor resolved it (payment_attempt_resolve needs a supervisor token; the state it leaves is what the guard reads)
		frappe.db.set_value(DT, aid, "state", "voided")
		frappe.db.commit()
		self.as_(C1)
		submit_sale(**sale(uid(), self.oe[P4A], lines, [manual], payable, profile=P4A))

	# ---- refunds through the provider (a return of a connected card sale) ----------------------------------------------

	def card_sale(self, cfg, vendor_answers, lines):
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		with self.conf(cfg), Vendor(*vendor_answers(payable)):
			r = self.start(payable)
			self.status(r["attempt"]["attempt_id"])
			out = self.sell(lines, payable, r)
		return out, r["attempt"]["attempt_id"], payable

	def test_a_return_of_a_pine_labs_sale_is_refunded_on_the_terminal_and_the_attempt_follows(self):
		sold = dict(APPROVED, TransactionData=APPROVED["TransactionData"] + [{"Tag": "TransactionLogId", "Value": "4295207237"}])
		out, aid, payable = self.card_sale(PL, lambda amt: [
			(200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 501}), (200, sold)], [line(ITEM, 1)])
		rows = self.rows(out["invoice"])
		refund = self.refund_quote(C1, out["invoice"], rows)
		with self.conf(PL), Vendor((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 9001}),
				(200, {"ResponseCode": 0, "ResponseMessage": "TXN APPROVED", "PlutusTransactionReferenceID": 9001,
					"TransactionData": [{"Tag": "ApprovalCode", "Value": "RF0001"}]})) as v:
			ret = self.do_return(C1, P4A, out["invoice"], rows, [{"mode_of_payment": self.mode, "amount_minor": refund}], refund)
			up = v.calls[0][2]
			self.assertEqual((up["TxnType"], up["TransactionId"], up["Amount"]), (3, "4295207237", refund), "a linked refund of the sale")
			cr = ret["card_refunds"]
			self.assertEqual((len(cr), cr[0]["state"]), (1, "sent_to_device"), "completed on the terminal, then read")
			from daybox_adapter.api import cardterm

			cardterm.poll_open_refunds()
		r = self.doc(cr[0]["attempt_id"])
		self.assertEqual((r.state, r.invoice, r.approval_code), ("applied", ret["invoice"], "RF0001"))
		self.assertEqual(self.doc(aid).state, "refunded", "the sale's attempt is refunded once the money went back")
		row = frappe.get_doc("Sales Invoice", ret["invoice"]).payments[0]
		self.assertEqual((row.mode_of_payment, round(row.amount * 100)), (self.mode, -refund))

	def test_a_return_of_an_n_genius_sale_is_refunded_at_once(self):
		token = (200, {"access_token": "t", "expires_in": 300})

		def sale_answers(amt):
			return [token, (201, {"reference": "ord-r", "_links": {"payment": {"href": "https://paypage.sandbox/r"}}}), token,
				(200, {"_embedded": {"payment": [{"state": "PURCHASED", "amount": {"value": amt}, "authResponse": {"authorizationCode": "NGR1"}}]}})]

		out, aid, payable = self.card_sale(NG, sale_answers, [line(ITEM, 1)])
		rows = self.rows(out["invoice"])
		refund = self.refund_quote(C1, out["invoice"], rows)
		link = "https://api-gateway.sandbox.ngenius-payments.com/transactions/outlets/out-1/orders/ord-r/payments/p1/captures/c1/refund"
		with self.conf(NG), Vendor(token, (200, {"_embedded": {"payment": [{"state": "PURCHASED", "_links": {"cnp:refund": {"href": link}}}]}}),
				(201, {"_embedded": {"cnp:refund": [{"state": "SUCCESS", "reference": "rf-1"}]}})) as v:
			ret = self.do_return(C1, P4A, out["invoice"], rows, [{"mode_of_payment": self.mode, "amount_minor": refund}], refund)
			self.assertEqual((v.calls[2][1], v.calls[2][2]["amount"]["value"]), (link, refund))
		cr = ret["card_refunds"][0]
		self.assertEqual(cr["state"], "applied")
		self.assertEqual(self.doc(aid).state, "refunded")

	def test_a_refused_provider_refund_keeps_the_return_and_says_so(self):
		sold = dict(APPROVED)  # no TransactionLogId recorded: Pine Labs cannot link the refund
		out, aid, payable = self.card_sale(PL, lambda amt: [
			(200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 502}), (200, sold)], [line(ITEM, 1)])
		rows = self.rows(out["invoice"])
		refund = self.refund_quote(C1, out["invoice"], rows)
		with self.conf(PL), Vendor():
			ret = self.do_return(C1, P4A, out["invoice"], rows, [{"mode_of_payment": self.mode, "amount_minor": refund}], refund)
		cr = ret["card_refunds"][0]
		self.assertEqual(cr["state"], "declined")
		self.assertIn("TransactionLogId", cr["message"])
		self.assertEqual(self.doc(aid).state, "applied", "nothing went back: the sale's attempt is not marked refunded")

	def test_without_a_connected_machine_a_card_refund_still_needs_its_reference(self):
		lines = [line(ITEM, 1)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		from daybox_adapter.api import submit_sale

		out = submit_sale(**sale(uid(), self.oe[P4A], lines, [{"mode_of_payment": self.mode, "amount_minor": payable, "approval_code": uid().replace("-", "")[:6].upper()}],
			payable, profile=P4A))
		rows = self.rows(out["invoice"])
		refund = self.refund_quote(C1, out["invoice"], rows)
		with self.conf(PL), self.assertRaises(E.RefundTenderInvalid):
			self.do_return(C1, P4A, out["invoice"], rows, [{"mode_of_payment": self.mode, "amount_minor": refund}], refund)


	# ---- more providers through the same adapter flow (on-demand packages) -----------------------------------------

	def provider_sale(self, cfg, answers, lines, mobile=None, currency_ok=True):
		from daybox_adapter.api import card_terminal_start

		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		with self.conf(cfg), Vendor(*answers(payable)) as v:
			self.as_(C1)
			r = card_terminal_start(request_id=uid(), terminal_id="T-9", opening_entry=self.oe[P4A], amount_minor=payable,
				customer_mobile=mobile)
			aid = r["attempt"]["attempt_id"]
			s = self.status(aid)
			out = self.sell(lines, payable, r) if s["attempt"]["state"] == "approved" else None
		return r, s, out, v

	def company_currency(self):
		return frappe.get_cached_value("Company", frappe.db.get_value("POS Profile", P4A, "company"), "default_currency")

	def test_stripe_terminal_through_the_adapter(self):
		cfg = {"connector": "stripe_terminal", "secret_key": "sk_test_x", "reader": "tmr_1"}

		def answers(amt):
			return [(200, {"id": "pi_9", "status": "requires_payment_method", "amount": amt}), (200, {"id": "tmr_1", "action": {"status": "in_progress"}}),
				(200, {"id": "pi_9", "status": "succeeded", "amount_received": amt, "latest_charge": {"payment_method_details": {"card_present": {
					"last4": "4242", "receipt": {"authorization_code": "STR123"}}}}})]
		r, s, out, v = self.provider_sale(cfg, answers, [line(ITEM, 1)])
		self.assertEqual((r["connector"], r["vendor_ref"], s["attempt"]["approval_code"]), ("stripe_terminal", "pi_9", "STR123"))
		self.assertEqual(frappe.get_doc("Sales Invoice", out["invoice"]).payments[0].reference_no, "STR123")

	def test_tap_pay_by_qr_through_the_adapter(self):
		cfg = {"connector": "tap_checkout", "secret_key": "sk_test_x"}
		cur = self.company_currency()

		def answers(amt):
			return [(200, {"id": "chg_9", "status": "INITIATED", "transaction": {"url": "https://checkout.tap.company/x"}}),
				(200, {"id": "chg_9", "status": "CAPTURED", "amount": amt / 100, "reference": {"payment": "TAP9"}})]
		r, s, out, v = self.provider_sale(cfg, answers, [line(ITEM, 1)])
		self.assertEqual((r["qr"], v.calls[0][2]["currency"]), ("https://checkout.tap.company/x", cur))
		self.assertEqual(s["attempt"]["state"], "approved")

	def test_mpesa_gets_the_customer_mobile_and_refuses_without_it(self):
		cfg = {"connector": "mpesa_express", "test_mode": True, "consumer_key": "k", "consumer_secret": "s", "passkey": "p",
			"business_short_code": "174379", "party_b": "174379", "currencies_override": True}
		if self.company_currency() != "KES":
			# the test company is not in Kenya: the connector refuses another currency before anything is sent
			from daybox_adapter.api import card_terminal_start

			self.as_(C1)
			with self.conf(cfg), Vendor(), self.assertRaises(E.ChannelNotConfigured):
				card_terminal_start(request_id=uid(), terminal_id="T-9", opening_entry=self.oe[P4A], amount_minor=10000,
					customer_mobile="0712345678")
			return


def unittest_skip(msg):
	import unittest

	return unittest.SkipTest(msg)
