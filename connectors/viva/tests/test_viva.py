# SPDX-License-Identifier: GPL-3.0-only
"""Viva.com Cloud Terminal API: the shared conformance suite and the provider's own cases, with recorded answers."""

import unittest

from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError, TransportError
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_viva import VivaCloudTerminal, session_id

TOKEN = (200, {"access_token": "t", "expires_in": 3600})
CFG = {"connector": "viva_terminal", "test_mode": True, "client_id": "cid", "client_secret": "csecret", "terminal_id": "16000123",
	"cash_register_id": "DAYBOX01"}
PAID = (200, {"success": True, "eventId": 0, "transactionId": "a1b2", "authorizationId": "546615", "amount": 12500,
	"primaryAccountNumberMasked": "414746******0042", "applicationLabel": "VISA"})


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = VivaCloudTerminal
	CFG = CFG
	SIGN_IN = [TOKEN]
	STATUS_PREFIX = [TOKEN]
	APPROVED = [TOKEN, (200, {}), (404, {"detail": "not found"}), PAID]


class VivaTest(unittest.TestCase):
	def test_sale_body_and_session_poll(self):
		c = VivaCloudTerminal(CFG, http=Recorded(TOKEN, (200, {}), (404, {}), PAID))
		ch = Charge("DBXC1", 12500, "EUR")
		r = c.start(ch)
		self.assertEqual(r.terminal_ref, session_id("DBXC1"))
		body = c.http.calls[1][3]
		self.assertEqual((body["terminalId"], body["cashRegisterId"], body["amount"], body["currencyCode"], body["preauth"]),
			("16000123", "DAYBOX01", 12500, "978", False))
		self.assertTrue(c.http.calls[1][1].endswith("/ecr/v1/transactions:sale"))
		self.assertEqual(c.status(ch, r.terminal_ref).state, PENDING)
		s = c.status(ch, r.terminal_ref)
		self.assertEqual((s.state, s.approval_code, s.evidence["MaskedCardNumber"]), (APPROVED, "546615", "XXXX0042"))

	def test_declined_aborted_cancel_refund(self):
		ch = Charge("DBXC1", 12500, "EUR")
		self.assertEqual(VivaCloudTerminal(CFG, http=Recorded(TOKEN, (200, {"success": False, "eventId": 1006, "message": "declined"}))).status(ch, "s").state, DECLINED)
		self.assertEqual(VivaCloudTerminal(CFG, http=Recorded(TOKEN, (200, {"success": False, "abortOperation": True}))).status(ch, "s").state, CANCELLED)
		c = VivaCloudTerminal(CFG, http=Recorded(TOKEN, (200, {})))
		self.assertEqual(c.cancel(ch, "s").state, PENDING)
		self.assertEqual(c.http.calls[1][0], "DELETE")
		c = VivaCloudTerminal(CFG, http=Recorded(TOKEN, (200, {})))
		r = c.refund(Charge("DBXCR", 12500, "EUR"), "parent-session", {})
		self.assertEqual((r.state, c.http.calls[1][3]["parentSessionId"]), (PENDING, "parent-session"))


if __name__ == "__main__":
	unittest.main()
