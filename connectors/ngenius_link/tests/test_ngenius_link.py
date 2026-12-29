# SPDX-License-Identifier: GPL-3.0-only
"""N-Genius pay-by-QR connector. Recorded vendor answers, no site needed:
``PYTHONPATH=<daybox-adapter>:<this package> python3 -m unittest discover -s tests`` from the package folder."""

import unittest

from daybox_adapter.terminals.conformance import ConnectorConformance

from daybox_adapter.terminals import connector_for
from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError,
	TransportError)
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_ngenius_link import NGeniusLink

PATHS = ["daybox_connector_ngenius_link:NGeniusLink"]
NG = {"connector": "ngenius_link", "base_url": "https://api-gateway.sandbox.ngenius-payments.com", "api_key": "k",
	"outlet_ref": "out-1"}


def charge(amount=100000, cur="INR"):
	return Charge("PA-0001", amount, cur, cashier="RAVI")


def order(state, value=4200, pan="411111******1111"):
	return (200, {"reference": "ord-9", "_embedded": {"payment": [{"state": state, "reference": "pay-1", "amount": {"value": value},
		"authResponse": {"authorizationCode": "AB12"}, "paymentMethod": {"name": "VISA", "pan": pan}}]}})


TOKEN = (200, {"access_token": "t", "expires_in": 300})


class NGeniusTest(unittest.TestCase):
	def test_order_qr_then_paid(self):
		http = Recorded(TOKEN, (201, {"reference": "ord-9", "_links": {"payment": {"href": "https://paypage.sandbox/x"}}}),
			order("STARTED"), order("PURCHASED"))
		c = connector_for(NG, extra_paths=PATHS, http=http)
		r = c.start(charge(4200, "AED"))
		self.assertEqual((r.state, r.terminal_ref, r.display["qr"]), (PENDING, "ord-9", "https://paypage.sandbox/x"))
		self.assertEqual(http.calls[1][3]["amount"], {"currencyCode": "AED", "value": 4200})
		self.assertEqual(c.status(charge(4200, "AED"), "ord-9").state, PENDING)
		s = c.status(charge(4200, "AED"), "ord-9")
		self.assertEqual((s.state, s.approval_code), (APPROVED, "AB12"))
		self.assertEqual(len([x for x in http.calls if "access-token" in x[1]]), 1, "token is reused while valid")

	def test_wrong_amount_goes_to_review(self):
		c = connector_for(NG, extra_paths=PATHS, http=Recorded(TOKEN, order("CAPTURED", value=100)))
		r = c.status(charge(4200, "AED"), "ord-9")
		self.assertEqual((r.state, r.evidence["review"]), (UNKNOWN, "amount_mismatch"))

	def test_failed_and_bad_key(self):
		c = connector_for(NG, extra_paths=PATHS, http=Recorded(TOKEN, order("FAILED")))
		self.assertEqual(c.status(charge(4200, "AED"), "ord-9").state, DECLINED)
		with self.assertRaises(ConnectorError):
			connector_for(NG, extra_paths=PATHS, http=Recorded((401, {}))).start(charge(4200, "AED"))

	def test_order_lost_is_unknown(self):
		r = connector_for(NG, extra_paths=PATHS, http=Recorded(TOKEN, TransportError)).start(charge(4200, "AED"))
		self.assertEqual(r.state, UNKNOWN)



class NGeniusRefundTest(unittest.TestCase):
	def test_n_genius_refund_through_the_payment_link(self):
		link = "https://h/refund"
		http = Recorded(TOKEN, (200, {"_embedded": {"payment": [{"state": "PURCHASED", "_links": {"cnp:refund": {"href": link}}}]}}),
			(201, {"_embedded": {"cnp:refund": [{"state": "SUCCESS", "reference": "rf-1"}]}}))
		r = connector_for(NG, extra_paths=PATHS, http=http).refund(Charge("DBXCR", 4200, "AED"), "ord-9", {})
		self.assertEqual((r.state, r.approval_code, http.calls[2][1]), (APPROVED, "rf-1", link))
		with self.assertRaises(ConnectorError):  # nothing refundable: nothing sent
			connector_for(NG, extra_paths=PATHS, http=Recorded(TOKEN, (200, {"_embedded": {"payment": [{"state": "STARTED"}]}}))).refund(Charge("X", 1, "AED"), "o", {})
		lost = Recorded(TOKEN, (200, {"_embedded": {"payment": [{"_links": {"cnp:refund": {"href": link}}}]}}), TransportError)
		self.assertEqual(connector_for(NG, extra_paths=PATHS, http=lost).refund(Charge("X", 1, "AED"), "o", {}).state, UNKNOWN)
		done = Recorded(TOKEN, (200, {"_embedded": {"payment": [{"state": "REFUNDED"}]}}))
		self.assertEqual(connector_for(NG, extra_paths=PATHS, http=done).refund_status(Charge("X", 1, "AED"), "o", "o").state, APPROVED)


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = NGeniusLink
	CFG = NG
	CHARGE = Charge("DBXC0001", 12500, "AED")
	SIGN_IN = [TOKEN]
	STATUS_PREFIX = [TOKEN]
	APPROVED = [TOKEN, (201, {"reference": "ord-9", "_links": {"payment": {"href": "https://pay/x"}}}), TOKEN, order("PURCHASED", value=12500)]


if __name__ == "__main__":
	unittest.main()
