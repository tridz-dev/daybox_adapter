# SPDX-License-Identifier: GPL-3.0-only
"""Adyen Terminal API connector, recorded answers (message shapes from the Terminal API reference)."""

import unittest

from daybox_adapter.terminals.conformance import ConnectorConformance

from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError, TransportError
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_adyen_terminal import AdyenTerminal, service_id

CFG = {"connector": "adyen_terminal", "api_key": "k", "poiid": "V400m-123456789", "test_mode": True}


def conn(*a):
	return AdyenTerminal(CFG, http=Recorded(*a))


def status_resp(result, condition=None, body=None):
	r = {"Response": {"Result": result}}
	if condition:
		r["Response"]["ErrorCondition"] = condition
	if body:
		r["RepeatedMessageResponse"] = {"RepeatedResponseMessageBody": {"PaymentResponse": body}}
	return (200, {"SaleToPOIResponse": {"TransactionStatusResponse": r}})


PAID = {"Response": {"Result": "Success"}, "POIData": {"POITransactionID": {"TransactionID": "oLkO001517998574000.8815179986", "TimeStamp": "2026-12-29T10:00:00Z"}},
	"PaymentResult": {"AmountsResp": {"AuthorizedAmount": 12.5, "Currency": "EUR"}, "PaymentAcquirerData": {"ApprovalCode": "123456"},
		"PaymentInstrumentData": {"CardData": {"PaymentBrand": "mc", "MaskedPan": "541333 **** 9999"}}}}


class AdyenTest(unittest.TestCase):
	def test_async_payment_then_status(self):
		c = conn((200, "ok"), status_resp("Failure", "InProgress"), status_resp("Success", body=PAID))
		ch = Charge("DBXC1", 1250, "EUR")
		r = c.start(ch)
		self.assertEqual((r.state, r.terminal_ref), (PENDING, service_id("DBXC1", "pay")))
		url, body = c.http.calls[0][1], c.http.calls[0][3]["SaleToPOIRequest"]
		self.assertEqual(url, "https://terminal-api-test.adyen.com/async")
		self.assertEqual(body["MessageHeader"]["POIID"], "V400m-123456789")
		self.assertEqual(body["PaymentRequest"]["PaymentTransaction"]["AmountsReq"], {"Currency": "EUR", "RequestedAmount": 12.5})
		self.assertEqual(c.status(ch, r.terminal_ref).state, PENDING)
		s = c.status(ch, r.terminal_ref)
		self.assertEqual((s.state, s.approval_code, s.evidence["MaskedCardNumber"]), (APPROVED, "123456", "XXXX9999"))
		self.assertEqual(c.http.calls[2][3]["SaleToPOIRequest"]["TransactionStatusRequest"]["MessageReference"]["ServiceID"], r.terminal_ref)

	def test_refused_aborted_lost(self):
		self.assertEqual(conn(status_resp("Success", body={"Response": {"Result": "Failure", "ErrorCondition": "Refusal"}})).status(Charge("X", 1, "EUR"), "s").state, DECLINED)
		self.assertEqual(conn(status_resp("Success", body={"Response": {"Result": "Failure", "ErrorCondition": "Aborted"}})).status(Charge("X", 1, "EUR"), "s").state, CANCELLED)
		self.assertEqual(conn(TransportError).status(Charge("X", 1, "EUR"), "s").state, UNKNOWN)
		self.assertEqual(conn(TransportError).start(Charge("X", 1, "EUR")).state, UNKNOWN)
		with self.assertRaises(ConnectorError):
			conn().start(Charge("X", 1, "KWD"))

	def test_abort_and_reversal(self):
		c = conn((200, "ok"))
		self.assertEqual(c.cancel(Charge("X", 1, "EUR"), "sid").state, PENDING)
		self.assertEqual(c.http.calls[0][3]["SaleToPOIRequest"]["AbortRequest"]["MessageReference"]["ServiceID"], "sid")
		c = conn((200, {"SaleToPOIResponse": {"ReversalResponse": {"Response": {"Result": "Success"}}}}))
		r = c.refund(Charge("DBXCR", 1250, "EUR"), "sid", {"TransactionLogId": "oLkO001517998574000.8815179986", "TransactionDate": "2026-12-29T10:00:00Z"})
		self.assertEqual(r.state, APPROVED)
		self.assertEqual(c.http.calls[0][3]["SaleToPOIRequest"]["ReversalRequest"]["OriginalPOITransaction"]["POITransactionID"]["TransactionID"], "oLkO001517998574000.8815179986")
		with self.assertRaises(ConnectorError):
			conn().refund(Charge("DBXCR", 1, "EUR"), "sid", {})


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = AdyenTerminal
	CFG = CFG
	CHARGE = Charge("DBXC0001", 1250, "EUR")
	SIGN_IN = []
	STATUS_PREFIX = []
	APPROVED = [(200, "ok"), status_resp("Success", body=PAID)]


if __name__ == "__main__":
	unittest.main()
