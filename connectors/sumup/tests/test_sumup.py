# SPDX-License-Identifier: GPL-3.0-only
"""SumUp readers: the shared conformance suite and the provider's own cases, with recorded answers."""

import unittest

from daybox_adapter.terminals.base import APPROVED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError, TransportError
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_sumup import SumUpReader

CFG = {"connector": "sumup_reader", "api_key": "sup_sk_test", "merchant_code": "MC1", "reader_id": "rdr_1"}
STARTED = (201, {"data": {"client_transaction_id": "ctid-1", "checkout_id": "co_1"}})


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = SumUpReader
	CFG = CFG
	APPROVED = [STARTED, (200, {"data": {"status": "pending"}}), (200, {"data": {"status": "successful", "client_transaction_id": "ctid-1"}})]


class SumUpTest(unittest.TestCase):
	def test_checkout_body_status_cancel_refund(self):
		c = SumUpReader(CFG, http=Recorded(STARTED, (200, {"data": {"status": "failed"}})))
		r = c.start(Charge("DBXC1", 4250, "GBP"))
		self.assertEqual((r.state, r.terminal_ref), (PENDING, "co_1"))
		self.assertEqual(c.http.calls[0][3]["total_amount"], {"currency": "GBP", "minor_unit": 2, "value": 4250})
		self.assertTrue(c.http.calls[0][1].endswith("/v0.1/merchants/MC1/readers/rdr_1/checkout"))
		self.assertEqual(c.status(Charge("DBXC1", 4250, "GBP"), "co_1").state, DECLINED)
		c = SumUpReader(CFG, http=Recorded((200, {"id": "tx_9"}), (204, None)))
		r = c.refund(Charge("DBXCR", 4250, "GBP"), "co_1", {"TransactionLogId": "ctid-1"})
		self.assertEqual((r.state, c.http.calls[1][3]["amount"]), (APPROVED, 42.5))
		with self.assertRaises(ConnectorError):
			SumUpReader(CFG, http=Recorded()).refund(Charge("DBXCR", 1, "GBP"), "co_1", {})


if __name__ == "__main__":
	unittest.main()
