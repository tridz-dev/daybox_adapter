# SPDX-License-Identifier: GPL-3.0-only
"""Razorpay POS: the shared conformance suite and the provider's own cases, with recorded answers."""

import unittest

from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, Charge, ConnectorError
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_razorpay_pos import RazorpayPos

CFG = {"connector": "razorpay_pos", "test_mode": True, "username": "9999999999", "app_key": "app-key-1", "device_id": "1490001234"}
DONE = (200, {"success": True, "status": "AUTHORIZED", "messageCode": "P2P_DEVICE_TXN_DONE", "authCode": "ABC123", "txnId": "TX1",
	"cardLastFourDigit": "4242", "amount": 125.0})


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = RazorpayPos
	CFG = CFG
	CHARGE = Charge("DBXC0001", 12500, "INR")
	APPROVED = [(200, {"success": True, "p2pRequestId": "P2P1"}), (200, {"success": True, "messageCode": "P2P_DEVICE_SENT"}), DONE]


class RazorpayTest(unittest.TestCase):
	def test_push_body_status_cancel_refund(self):
		c = RazorpayPos(CFG, http=Recorded((200, {"success": True, "p2pRequestId": 77}), (200, {"success": True, "messageCode": "P2P_DEVICE_CANCELED"})))
		r = c.start(Charge("DBXC1", 12500, "INR"))
		b = c.http.calls[0][3]
		self.assertEqual((r.terminal_ref, b["pushTo"]["deviceId"], b["amount"], b["mode"]), ("77", "1490001234|ezetap_android", 125.0, "ALL"))
		self.assertTrue(c.http.calls[0][1].startswith("https://demo.ezetap.com/api/3.0/p2padapter/pay"))
		self.assertEqual(c.status(Charge("DBXC1", 12500, "INR"), "77").state, CANCELLED)
		self.assertEqual(RazorpayPos(CFG, http=Recorded((200, {"success": True, "status": "FAILED"}))).status(Charge("X", 1, "INR"), "1").state, DECLINED)
		c = RazorpayPos(CFG, http=Recorded((200, {"success": True, "txnId": "R1", "authCode": "RF"})))
		self.assertEqual(c.refund(Charge("DBXCR", 12500, "INR"), "77", {"TransactionLogId": "TX1"}).state, APPROVED)
		self.assertEqual(c.http.calls[0][3]["originalTransactionId"], "TX1")
		with self.assertRaises(ConnectorError):
			RazorpayPos(CFG, http=Recorded()).start(Charge("X", 1, "USD"))


if __name__ == "__main__":
	unittest.main()
