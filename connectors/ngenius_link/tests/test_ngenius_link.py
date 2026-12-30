# SPDX-License-Identifier: GPL-3.0-only
"""N-Genius pay-by-QR connector. Recorded vendor answers, no site needed:
``PYTHONPATH=<daybox-adapter>:<this package> python3 -m unittest discover -s tests`` from the package folder."""

import unittest

from daybox_adapter.terminals.scenarios import ScenarioConformance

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


CREATE = (201, {"reference": "ord-9", "_links": {"payment": {"href": "https://pay/x"}}})


def with_links(state, links, value=12500):
	"""An order whose payment carries the given ``_links`` (``cnp:refund``, ``cnp:void``)."""
	return (200, {"reference": "ord-9", "_embedded": {"payment": [{"state": state, "reference": "pay-1", "amount": {"value": value},
		"authResponse": {"authorizationCode": "AB12"}, "paymentMethod": {"name": "VISA", "pan": "411111******1111"},
		"_links": {k: {"href": f"https://api/{k.split(':')[1]}"} for k in links}}]}})


class Conformance(ScenarioConformance, unittest.TestCase):
	CLS = NGeniusLink
	CFG = NG
	CHARGE = Charge("DBXC0001", 12500, "AED")
	SIGN_IN = [TOKEN]
	STATUS_PREFIX = [TOKEN]
	APPROVED = [TOKEN, CREATE, TOKEN, order("PURCHASED", value=12500)]
	# Pay by link has no terminal to cancel, so cancel_race and late_approval skip. void is the authorisation-only path (UNVERIFIED).
	SCENARIOS = {
		"approve": [TOKEN, CREATE, order("STARTED", 12500), order("PURCHASED", 12500)],
		"decline": [TOKEN, CREATE, order("FAILED", 12500)],
		"lost_reply": [TOKEN, TransportError, order("PURCHASED", 12500)],
		"wrong_amount": [TOKEN, CREATE, order("CAPTURED", value=100)],
		"refund": [TOKEN, CREATE, with_links("PURCHASED", ["cnp:refund"]), with_links("PURCHASED", ["cnp:refund"]),
			(201, {"state": "SUCCESS", "reference": "rf-1"})],
		"void": [TOKEN, CREATE, with_links("AUTHORISED", ["cnp:void"]), with_links("AUTHORISED", ["cnp:void"]),
			(200, {"state": "REVERSED"})],
	}


class PingAndVoidTest(unittest.TestCase):
	def conn(self, *answers):
		return NGeniusLink(dict(NG), http=Recorded(*answers))

	def test_ping_signs_in_for_real_and_reports_a_bad_key_or_a_dead_host(self):
		self.assertEqual(self.conn(TOKEN).ping(), {"ok": True, "message": "signed in"})
		self.assertFalse(self.conn((401, {})).ping()["ok"])
		self.assertFalse(self.conn(TransportError).ping()["ok"])

	def test_ping_does_not_reuse_a_cached_token(self):
		c = self.conn(TOKEN, TOKEN)
		c.ping()
		self.assertTrue(c.ping()["ok"])

	def test_void_of_a_paid_order_with_no_void_link_says_refund_instead(self):
		with self.assertRaises(ConnectorError) as e:
			self.conn(TOKEN, with_links("PURCHASED", ["cnp:refund"])).void(charge(12500, "AED"), "ord-9", {})
		self.assertIn("refund instead", str(e.exception))

	def test_void_puts_to_the_payment_link_and_a_lost_answer_is_unknown(self):
		http = Recorded(TOKEN, with_links("AUTHORISED", ["cnp:void"]), (200, {"state": "REVERSED"}))
		r = NGeniusLink(dict(NG), http=http).void(charge(12500, "AED"), "ord-9", {})
		self.assertEqual((r.state, http.calls[-1][0], http.calls[-1][1]), (APPROVED, "PUT", "https://api/void"))
		lost = self.conn(TOKEN, with_links("AUTHORISED", ["cnp:void"]), TransportError).void(charge(12500, "AED"), "ord-9", {})
		self.assertEqual(lost.state, UNKNOWN)
		refused = self.conn(TOKEN, with_links("AUTHORISED", ["cnp:void"]), (409, {"message": "settled"})).void(charge(12500, "AED"), "ord-9", {})
		self.assertEqual(refused.state, DECLINED)


if __name__ == "__main__":
	unittest.main()
