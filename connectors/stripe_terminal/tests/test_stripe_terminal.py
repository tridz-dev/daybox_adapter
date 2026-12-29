# SPDX-License-Identifier: GPL-3.0-only
"""Stripe Terminal connector, recorded answers (shapes from the Stripe API reference)."""

import unittest

from daybox_adapter.terminals.conformance import ConnectorConformance
from urllib.parse import parse_qs

from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError, TransportError
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_stripe_terminal import StripeTerminal

CFG = {"connector": "stripe_terminal", "secret_key": "sk_test_x", "reader": "tmr_1"}
PI = (200, {"id": "pi_1", "status": "requires_payment_method", "amount": 4250})
READER_OK = (200, {"id": "tmr_1", "action": {"type": "process_payment_intent", "status": "in_progress"}})


def conn(*a, cfg=CFG):
	return StripeTerminal(cfg, http=Recorded(*a))


def form(call):
	return {k: v[0] for k, v in parse_qs(call[3].decode()).items()}


class StripeTest(unittest.TestCase):
	def test_intent_reader_poll_paid(self):
		paid = (200, {"id": "pi_1", "status": "succeeded", "amount_received": 4250, "latest_charge": {"payment_method_details": {
			"card_present": {"brand": "visa", "last4": "4242", "receipt": {"authorization_code": "123456"}}}}})
		c = conn(PI, READER_OK, (200, {"id": "pi_1", "status": "requires_payment_method"}), READER_OK, paid)
		ch = Charge("DBXC1", 4250, "GBP")
		r = c.start(ch)
		self.assertEqual((r.state, r.terminal_ref), (PENDING, "pi_1"))
		f = form(c.http.calls[0])
		self.assertEqual((f["amount"], f["currency"], f["payment_method_types[]"], f["capture_method"]), ("4250", "gbp", "card_present", "automatic"))
		self.assertEqual(c.http.calls[0][2]["Idempotency-Key"], "daybox-DBXC1")
		self.assertTrue(c.http.calls[1][1].endswith("/terminal/readers/tmr_1/process_payment_intent"))
		self.assertEqual(c.status(ch, "pi_1").state, PENDING)
		s = c.status(ch, "pi_1")
		self.assertEqual((s.state, s.approval_code, s.evidence["MaskedCardNumber"]), (APPROVED, "123456", "XXXX4242"))

	def test_manual_capture_regions_are_captured_on_status(self):
		c = conn((200, {"id": "pi_1", "status": "requires_capture", "amount": 100}), (200, {"id": "pi_1", "status": "succeeded", "amount_received": 100}),
			cfg={**CFG, "capture": "manual"})
		self.assertEqual(c.status(Charge("DBXC1", 100, "EUR"), "pi_1").state, APPROVED)
		self.assertTrue(c.http.calls[1][1].endswith("/payment_intents/pi_1/capture"))

	def test_declined_at_the_reader_and_canceled(self):
		failed = (200, {"action": {"status": "failed", "failure_message": "Card declined", "process_payment_intent": {"payment_intent": "pi_1"}}})
		c = conn((200, {"id": "pi_1", "status": "requires_payment_method"}), failed)
		self.assertEqual(c.status(Charge("X", 100, "EUR"), "pi_1").state, DECLINED)
		self.assertEqual(conn((200, {"status": "canceled"})).status(Charge("X", 100, "EUR"), "pi_1").state, CANCELLED)
		self.assertEqual(conn(TransportError).status(Charge("X", 100, "EUR"), "pi_1").state, UNKNOWN)

	def test_reader_busy_cancels_the_intent_and_nothing_is_paid(self):
		c = conn(PI, (409, {"error": {"message": "Reader is busy"}}), (200, {"status": "canceled"}))
		r = c.start(Charge("DBXC1", 4250, "GBP"))
		self.assertEqual((r.state, r.terminal_ref), (DECLINED, None))
		self.assertTrue(c.http.calls[2][1].endswith("/payment_intents/pi_1/cancel"))
		self.assertEqual(conn(PI, TransportError).start(Charge("DBXC1", 4250, "GBP")).state, UNKNOWN)
		with self.assertRaises(ConnectorError):
			conn(TransportError).start(Charge("DBXC1", 4250, "GBP"))

	def test_refund_and_zero_decimal(self):
		c = conn((200, {"id": "re_1", "status": "succeeded"}))
		r = c.refund(Charge("DBXCR", 1000, "EUR"), "pi_1", {})
		self.assertEqual((r.state, form(c.http.calls[0])["payment_intent"]), (APPROVED, "pi_1"))
		c = conn(PI, READER_OK)
		c.start(Charge("DBXC2", 150000, "JPY"))
		self.assertEqual(form(c.http.calls[0])["amount"], "1500")


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = StripeTerminal
	CFG = CFG
	CHARGE = Charge("DBXC0001", 12500, "GBP")
	SIGN_IN = []
	STATUS_PREFIX = []
	APPROVED = [PI, READER_OK, (200, {"id": "pi_1", "status": "succeeded", "amount_received": 12500})]


if __name__ == "__main__":
	unittest.main()
