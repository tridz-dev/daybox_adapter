# SPDX-License-Identifier: GPL-3.0-only
"""Paymob pay-by-QR: the shared conformance suite and the provider's own cases, with recorded answers."""

import unittest

from daybox_adapter.terminals.base import APPROVED, CANCELLED, PENDING, Charge, ConnectorError
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_paymob import PaymobCheckout

CFG = {"connector": "paymob_checkout", "host": "accept.paymob.com", "secret_key": "egy_sk_test_1", "public_key": "egy_pk_test_1",
	"api_key": "api-key-1", "integration_ids": [4567]}
INTENT = (201, {"id": "pi_9", "client_secret": "egy_csk_test_9"})
TOKEN = (201, {"token": "tok"})


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = PaymobCheckout
	CFG = CFG
	CHARGE = Charge("DBXC0001", 25000, "EGP")
	STATUS_PREFIX = [TOKEN]
	APPROVED = [INTENT, TOKEN, (200, {"success": True, "pending": False, "amount_cents": 25000, "id": 99})]


class PaymobTest(unittest.TestCase):
	def test_intention_qr_and_inquiry(self):
		c = PaymobCheckout(CFG, http=Recorded(INTENT, TOKEN, (200, {"pending": True}), (200, {"success": False, "pending": False}),
			(200, {"is_refunded": True})))
		r = c.start(Charge("DBXC1", 25000, "EGP"))
		self.assertEqual(r.display["qr"], "https://accept.paymob.com/unifiedcheckout/?publicKey=egy_pk_test_1&clientSecret=egy_csk_test_9")
		self.assertEqual((c.http.calls[0][3]["amount"], c.http.calls[0][3]["payment_methods"], c.http.calls[0][2]["Authorization"]),
			(25000, [4567], "Token egy_sk_test_1"))
		ch = Charge("DBXC1", 25000, "EGP")
		self.assertEqual(c.status(ch, r.terminal_ref).state, PENDING)
		self.assertEqual(c.status(ch, r.terminal_ref).state, PENDING, "a failed card on the page is not final")
		self.assertEqual(c.status(ch, r.terminal_ref).state, CANCELLED)
		with self.assertRaises(ConnectorError):
			PaymobCheckout(CFG, http=Recorded((401, {}))).start(ch)


if __name__ == "__main__":
	unittest.main()
