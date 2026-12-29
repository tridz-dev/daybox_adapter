# SPDX-License-Identifier: GPL-3.0-only
"""Tap pay-by-QR: the shared conformance suite and the provider's own cases, with recorded answers."""

import unittest

from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, Charge, ConnectorError
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_tap import TapCheckout

CFG = {"connector": "tap_checkout", "secret_key": "sk_test_abc"}
CREATED = (200, {"id": "chg_1", "status": "INITIATED", "transaction": {"url": "https://checkout.tap.company/?mode=page&token=x"}})
PAID = (200, {"id": "chg_1", "status": "CAPTURED", "amount": 125.0, "reference": {"payment": "PAY1"}, "card": {"brand": "MADA", "last_four": "1234"}})


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = TapCheckout
	CFG = CFG
	CHARGE = Charge("DBXC0001", 12500, "SAR")
	APPROVED = [CREATED, (200, {"status": "INITIATED"}), PAID]


class TapTest(unittest.TestCase):
	def test_charge_qr_status_refund(self):
		c = TapCheckout(CFG, http=Recorded(CREATED, PAID))
		r = c.start(Charge("DBXC1", 12500, "SAR"))
		b = c.http.calls[0][3]
		self.assertEqual((r.display["qr"], b["amount"], b["source"]["id"], b["reference"]["transaction"]),
			(CREATED[1]["transaction"]["url"], 125.0, "src_all", "DBXC1"))
		s = c.status(Charge("DBXC1", 12500, "SAR"), "chg_1")
		self.assertEqual((s.state, s.approval_code, s.evidence["MaskedCardNumber"]), (APPROVED, "PAY1", "XXXX1234"))
		self.assertEqual(TapCheckout(CFG, http=Recorded((200, {"status": "DECLINED"}))).status(Charge("X", 1, "SAR"), "c").state, DECLINED)
		self.assertEqual(TapCheckout(CFG, http=Recorded((200, {"status": "ABANDONED"}))).status(Charge("X", 1, "SAR"), "c").state, CANCELLED)
		r = TapCheckout(CFG, http=Recorded((200, {"id": "re_1", "status": "PENDING"}))).refund(Charge("DBXCR", 12500, "SAR"), "chg_1", {})
		self.assertEqual(r.state, PENDING)
		with self.assertRaises(ConnectorError):
			TapCheckout(CFG, http=Recorded()).start(Charge("X", 1000, "KWD"))


if __name__ == "__main__":
	unittest.main()
