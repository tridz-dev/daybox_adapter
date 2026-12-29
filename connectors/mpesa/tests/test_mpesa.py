# SPDX-License-Identifier: GPL-3.0-only
"""M-Pesa Express connector, recorded answers."""

import base64
import unittest

from daybox_adapter.terminals.conformance import ConnectorConformance
from datetime import datetime

from daybox_adapter.terminals import registry
from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError, TransportError
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_mpesa import MpesaExpress, kenyan_msisdn

PATHS = ["daybox_connector_mpesa:MpesaExpress"]
CFG = {"connector": "mpesa_express", "test_mode": True, "consumer_key": "k", "consumer_secret": "s",
	"passkey": "bfb279f9aa9bdbcf158e97dd71a467cd2e0c893059b10f78e6b72ada1ed2c919", "business_short_code": "174379", "party_b": "174379"}
TOKEN = (200, {"access_token": "t", "expires_in": "3599"})
NOW = datetime(2026, 12, 29, 10, 0, 0)


def conn(*answers, cfg=CFG):
	return MpesaExpress(cfg, http=Recorded(*answers), now=lambda: NOW)


class MpesaTest(unittest.TestCase):
	def test_registered_through_its_entry_point_path(self):
		self.assertIs(registry(PATHS)["mpesa_express"], MpesaExpress)

	def test_push_poll_paid(self):
		c = conn(TOKEN, (200, {"ResponseCode": "0", "CheckoutRequestID": "ws_CO_29122026100000", "CustomerMessage": "Success"}),
			(500, {"errorCode": "500.001.1001", "errorMessage": "The transaction is being processed"}), (200, {"ResultCode": "0", "ResultDesc": "ok"}))
		ch = Charge("DBXC0001", 25000, "KES", phone="0712 345 678")
		r = c.start(ch)
		self.assertEqual((r.state, r.terminal_ref), (PENDING, "ws_CO_29122026100000"))
		body = c.http.calls[1][3]
		self.assertEqual((body["Amount"], body["PartyA"], body["Timestamp"], body["TransactionType"]), (250, "254712345678", "20261229100000", "CustomerBuyGoodsOnline"))
		self.assertEqual(base64.b64decode(body["Password"]).decode(), "174379" + CFG["passkey"] + "20261229100000")
		self.assertEqual(c.status(ch, r.terminal_ref).state, PENDING)
		self.assertEqual(c.status(ch, r.terminal_ref).state, APPROVED)

	def test_customer_cancels_or_ignores(self):
		self.assertEqual(conn(TOKEN, (200, {"ResultCode": "1032"})).status(Charge("X", 100, "KES"), "id").state, CANCELLED)
		self.assertEqual(conn(TOKEN, (200, {"ResultCode": "1037"})).status(Charge("X", 100, "KES"), "id").state, CANCELLED)
		self.assertEqual(conn(TOKEN, (200, {"ResultCode": "1", "ResultDesc": "insufficient"})).status(Charge("X", 100, "KES"), "id").state, DECLINED)
		self.assertEqual(conn(TOKEN, TransportError).status(Charge("X", 100, "KES"), "id").state, UNKNOWN)

	def test_refused_before_anything_is_sent(self):
		for ch in (Charge("X", 100, "KES"), Charge("X", 150, "KES", phone="0712345678"), Charge("X", 100, "USD", phone="0712345678")):
			with self.assertRaises(ConnectorError):
				conn().start(ch)
		self.assertEqual(conn(TOKEN, TransportError).start(Charge("X", 100, "KES", phone="254712345678")).state, UNKNOWN)

	def test_msisdn(self):
		self.assertEqual([kenyan_msisdn(p) for p in ("0712345678", "+254 712 345 678", "112345678", "12345")],
			["254712345678", "254712345678", "254112345678", None])


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = MpesaExpress
	CFG = CFG
	CHARGE = Charge("DBXC0001", 25000, "KES", phone="0712345678")
	SIGN_IN = [TOKEN]
	STATUS_PREFIX = [TOKEN]
	APPROVED = [TOKEN, (200, {"ResponseCode": "0", "CheckoutRequestID": "ws_CO_1"}), TOKEN, (200, {"ResultCode": "0"})]


if __name__ == "__main__":
	unittest.main()
