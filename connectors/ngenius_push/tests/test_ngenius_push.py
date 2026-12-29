# SPDX-License-Identifier: GPL-3.0-only
"""Network / DPO terminal push connector, recorded answers."""

import unittest

from daybox_adapter.terminals.conformance import ConnectorConformance

from daybox_adapter.terminals import connector_for
from daybox_adapter.terminals.base import APPROVED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError, TransportError
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_ngenius_push import NGeniusPush

PATHS = ["daybox_connector_ngenius_push:NGeniusPush"]
CFG = {"connector": "ngenius_push", "test_mode": True, "client_id": "c", "client_secret": "s", "chain_id": "DPO-DTM-Testing",
	"mid": "123456789012", "tid": "T0001"}
TOKEN = (200, {"access_token": "t", "expires_in": 300})


def conn(*answers):
	http = Recorded(*answers)
	return connector_for(CFG, extra_paths=PATHS, http=http), http


class PushTest(unittest.TestCase):
	def test_push_then_complete_then_result(self):
		c, http = conn(TOKEN, (200, {"responseCode": "00"}), (200, {"inProgress": True}), (200, {"complete": True, "success": True}),
			(200, {"success": True, "authCode": "A1B2C3", "rrn": "000111", "panMasked": "411111******1111", "cardType": "VISA",
				"amount": "150000"}))
		ch = Charge("DBXC0123456789ABCDEF0123", 150000, "KES")
		r = c.start(ch)
		self.assertEqual((r.state, r.terminal_ref), (PENDING, "56789ABCDEF0123"))
		method, url, headers, body = http.calls[1]
		self.assertTrue(url.startswith("https://api-dev.network.global/ngenius-webapi/payments/push/v1/tid:T0001/mid:123456789012/start-transaction"))
		self.assertEqual((headers["Chain-ID"], body["currency"], body["amount"], body["transactionType"]), ("DPO-DTM-Testing", "404", "150000", "pushPaymentSale"))
		self.assertEqual(c.status(ch, r.terminal_ref).state, PENDING)
		s = c.status(ch, r.terminal_ref)
		self.assertEqual((s.state, s.approval_code, s.evidence["MaskedCardNumber"]), (APPROVED, "A1B2C3", "XXXX1111"))

	def test_token_renewed_once_on_expiry(self):
		c, http = conn(TOKEN, (401, {"error_code": "999912"}), TOKEN, (200, {"inProgress": True}))
		self.assertEqual(c.status(Charge("X", 1, "KES"), "SID").state, PENDING)
		self.assertEqual(sum(1 for x in http.calls if "tokenkc" in x[1]), 2)

	def test_refusals_and_losses(self):
		c, _ = conn(TOKEN, (403, {"errorMessage": "Terminal not ready"}))
		self.assertEqual(c.start(Charge("DBXC1", 100, "KES")).state, DECLINED)
		c, _ = conn(TOKEN, TransportError)
		self.assertEqual(c.start(Charge("DBXC1", 100, "KES")).state, UNKNOWN)
		c, _ = conn(TOKEN, (200, {"declined": True, "displayText": "DECLINED"}))
		self.assertEqual(c.status(Charge("X", 1, "KES"), "S").state, DECLINED)
		c, _ = conn(TOKEN, TransportError)
		self.assertEqual(c.status(Charge("X", 1, "KES"), "S").state, UNKNOWN)
		with self.assertRaises(ConnectorError):
			conn()[0].start(Charge("X", 1, "XXX"))

	def test_mobile_money_mode(self):
		c, http = connector_for({**CFG, "payment_mode": "momo"}, extra_paths=PATHS, http=Recorded(TOKEN, (200, {}))), None
		c.start(Charge("DBXC1", 5000, "TZS"))
		body = c.http.calls[1][3]
		self.assertEqual((body["transactionType"], body["currency"]), ("pushPaymentDpoMomoSale", "834"))


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = NGeniusPush
	CFG = CFG
	CHARGE = Charge("DBXC0001", 12500, "KES")
	SIGN_IN = [TOKEN]
	STATUS_PREFIX = [TOKEN]
	APPROVED = [TOKEN, (200, {}), TOKEN, (200, {"complete": True, "success": True}), (200, {"success": True, "authCode": "A1", "panMasked": "411111******1111", "amount": "12500"})]


if __name__ == "__main__":
	unittest.main()
