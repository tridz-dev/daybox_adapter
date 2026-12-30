# SPDX-License-Identifier: GPL-3.0-only
"""Xendit QRIS: the shared conformance suite and the provider's own cases, with recorded answers."""

import unittest

from daybox_adapter.terminals.base import APPROVED, PENDING, UNKNOWN, Charge, ConnectorError
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_xendit_qris import XenditQris

CFG = {"connector": "xendit_qris", "secret_key": "xnd_development_abc"}
QR = (200, {"id": "qr_1", "qr_string": "00020101021226660014ID.LINKAJA.WWW", "status": "ACTIVE"})
PAID = (200, {"data": [{"id": "qrpy_1", "status": "SUCCEEDED", "amount": 75000, "payment_detail": {"receipt_id": "RCPT1", "source": "OVO"}}]})


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = XenditQris
	CFG = CFG
	CHARGE = Charge("DBXC0001", 7500000, "IDR")
	APPROVED = [QR, (200, {"data": []}), PAID]


class XenditTest(unittest.TestCase):
	def test_dynamic_qr_and_paid(self):
		c = XenditQris(CFG, http=Recorded(QR, PAID))
		r = c.start(Charge("DBXC1", 7500000, "IDR"))
		self.assertEqual((r.state, r.display["qr"]), (PENDING, QR[1]["qr_string"]))
		b, h = c.http.calls[0][3], c.http.calls[0][2]
		self.assertEqual((b["type"], b["amount"], b["channel_code"], h["api-version"]), ("DYNAMIC", 75000, "QRIS", "2022-07-31"))
		self.assertEqual(c.status(Charge("DBXC1", 7500000, "IDR"), "qr_1").approval_code, "RCPT1")
		self.assertEqual(XenditQris(CFG, http=Recorded(PAID)).status(Charge("X", 100, "IDR"), "qr_1").state, UNKNOWN)
		for ch in (Charge("X", 150, "IDR"), Charge("X", 100, "USD")):
			with self.assertRaises(ConnectorError):
				XenditQris(CFG, http=Recorded()).start(ch)


if __name__ == "__main__":
	unittest.main()
