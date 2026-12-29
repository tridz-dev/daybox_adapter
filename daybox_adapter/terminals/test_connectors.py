# SPDX-License-Identifier: GPL-3.0-only
"""Connector contract tests with recorded vendor answers. No bench needed:
``python3 -m unittest daybox_adapter.terminals.test_connectors`` from the adapter folder."""

import unittest

from daybox_adapter.terminals import BUILT_IN, config_for, connector_for, registry
from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TransportError)

PL = {"connector": "pinelabs_cloud", "base_url": "https://www.plutuscloudserviceuat.in:8201", "merchant_id": "1234",
	"security_token": "test-token", "store_pos_code": "MP123015", "imei": "TILL-01"}
NG = {"connector": "ngenius_link", "base_url": "https://api-gateway.sandbox.ngenius-payments.com", "api_key": "k",
	"outlet_ref": "out-1"}


class Recorded:
	"""Answers in order; a value that is an exception class is raised (a lost connection)."""

	def __init__(self, *answers):
		self.answers = list(answers)
		self.calls = []

	def _next(self, method, url, headers, body):
		self.calls.append((method, url, headers, body))
		a = self.answers.pop(0)
		if isinstance(a, type) and issubclass(a, Exception):
			raise a("connection reset")
		return a

	def post(self, url, headers=None, body=None):
		return self._next("POST", url, headers, body)

	def get(self, url, headers=None):
		return self._next("GET", url, headers, None)


def charge(amount=100000, cur="INR"):
	return Charge("PA-0001", amount, cur, cashier="RAVI")


APPROVED_PACKET = {"ResponseCode": 0, "ResponseMessage": "TXN APPROVED", "PlutusTransactionReferenceID": 501, "TransactionData": [
	{"Tag": "TID", "Value": "00496219"}, {"Tag": "PaymentMode", "Value": "CARD"}, {"Tag": "ApprovalCode", "Value": "00"},
	{"Tag": "RRN", "Value": "000020"}, {"Tag": "CardNumber", "Value": "************7453"}, {"Tag": "Expiry Date", "Value": "XXXX"}]}


class PineLabsTest(unittest.TestCase):
	def test_upload_then_approved(self):
		http = Recorded((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 501}),
			(200, APPROVED_PACKET))
		c = connector_for(PL, http=http)
		r = c.start(charge())
		self.assertEqual((r.state, r.terminal_ref), (PENDING, "501"))
		body = http.calls[0][3]
		self.assertEqual((body["TransactionNumber"], body["SequenceNumber"], body["Amount"], body["AllowedPaymentMode"]),
			("PA-0001", 1, 100000, "1"))
		self.assertTrue(http.calls[0][1].endswith("/UploadBilledTransaction"))
		s = c.status(charge(), r.terminal_ref)
		self.assertEqual((s.state, s.approval_code), (APPROVED, "00"))
		self.assertEqual(s.evidence["MaskedCardNumber"], "XXXX7453")
		self.assertNotIn("Expiry Date", s.evidence)

	def test_refused_upload_is_declined_and_never_reached_a_terminal(self):
		http = Recorded((200, {"ResponseCode": 1, "ResponseMessage": "INVALID SOURCE IMEI/DEVICE", "PlutusTransactionReferenceID": 0}))
		r = connector_for(PL, http=http).start(charge())
		self.assertEqual((r.state, r.terminal_ref), (DECLINED, None))

	def test_lost_upload_is_unknown(self):
		r = connector_for(PL, http=Recorded(TransportError)).start(charge())
		self.assertEqual(r.state, UNKNOWN)

	def test_status_lost_or_5xx_is_unknown_never_declined(self):
		c = connector_for(PL, http=Recorded(TransportError, (503, {})))
		self.assertEqual(c.status(charge(), "501").state, UNKNOWN)
		self.assertEqual(c.status(charge(), "501").state, UNKNOWN)

	def test_voided_and_pending(self):
		c = connector_for(PL, http=Recorded((200, {"ResponseCode": 0, "ResponseMessage": "TXN VOIDED"}),
			(200, {"ResponseCode": 1001, "ResponseMessage": "TXN UPLOADED"})))
		self.assertEqual(c.status(charge(), "501").state, CANCELLED)
		self.assertEqual(c.status(charge(), "501").state, PENDING)

	def test_cancel_is_only_a_request(self):
		c = connector_for(PL, http=Recorded((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED"})))
		self.assertEqual(c.cancel(charge(), "501").state, PENDING)

	def test_missing_config_and_secret_masked(self):
		with self.assertRaises(ConnectorError):
			connector_for({**PL, "security_token": ""})
		self.assertEqual(connector_for(PL, http=Recorded()).describe()["config"]["security_token"], "***")


def order(state, value=4200, pan="411111******1111"):
	return (200, {"reference": "ord-9", "_embedded": {"payment": [{"state": state, "reference": "pay-1", "amount": {"value": value},
		"authResponse": {"authorizationCode": "AB12"}, "paymentMethod": {"name": "VISA", "pan": pan}}]}})


TOKEN = (200, {"access_token": "t", "expires_in": 300})


class NGeniusTest(unittest.TestCase):
	def test_order_qr_then_paid(self):
		http = Recorded(TOKEN, (201, {"reference": "ord-9", "_links": {"payment": {"href": "https://paypage.sandbox/x"}}}),
			order("STARTED"), order("PURCHASED"))
		c = connector_for(NG, http=http)
		r = c.start(charge(4200, "AED"))
		self.assertEqual((r.state, r.terminal_ref, r.display["qr"]), (PENDING, "ord-9", "https://paypage.sandbox/x"))
		self.assertEqual(http.calls[1][3]["amount"], {"currencyCode": "AED", "value": 4200})
		self.assertEqual(c.status(charge(4200, "AED"), "ord-9").state, PENDING)
		s = c.status(charge(4200, "AED"), "ord-9")
		self.assertEqual((s.state, s.approval_code), (APPROVED, "AB12"))
		self.assertEqual(len([x for x in http.calls if "access-token" in x[1]]), 1, "token is reused while valid")

	def test_wrong_amount_goes_to_review(self):
		c = connector_for(NG, http=Recorded(TOKEN, order("CAPTURED", value=100)))
		r = c.status(charge(4200, "AED"), "ord-9")
		self.assertEqual((r.state, r.evidence["review"]), (UNKNOWN, "amount_mismatch"))

	def test_failed_and_bad_key(self):
		c = connector_for(NG, http=Recorded(TOKEN, order("FAILED")))
		self.assertEqual(c.status(charge(4200, "AED"), "ord-9").state, DECLINED)
		with self.assertRaises(ConnectorError):
			connector_for(NG, http=Recorded((401, {}))).start(charge(4200, "AED"))

	def test_order_lost_is_unknown(self):
		r = connector_for(NG, http=Recorded(TOKEN, TransportError)).start(charge(4200, "AED"))
		self.assertEqual(r.state, UNKNOWN)


class RegistryTest(unittest.TestCase):
	def test_built_ins_and_profiles(self):
		self.assertEqual(set(BUILT_IN), {"fake", "pinelabs_cloud", "ngenius_link"})
		conf = {"profiles": {"Dubai": NG, "Kochi": PL}}
		self.assertEqual(config_for(conf, "Dubai")["connector"], "ngenius_link")
		self.assertIsNone(config_for(conf, "Other"))
		self.assertIsNone(connector_for({}, "Kochi"))

	def test_add_on_connector(self):
		reg = registry(["daybox_adapter.terminals.test_connectors.AddOn"])
		self.assertIn("addon_demo", reg)
		with self.assertRaises(ConnectorError):
			registry(["daybox_adapter.terminals.test_connectors.Clash"])

	def test_fake_flow(self):
		c = connector_for({"connector": "fake"})
		ch = Charge("PA-F1", 1000, "INR")
		r = c.start(ch)
		self.assertEqual(c.status(ch, r.terminal_ref).state, PENDING)
		self.assertEqual(c.status(ch, r.terminal_ref).state, APPROVED)

	def test_result_drops_unknown_evidence(self):
		self.assertEqual(Result(APPROVED, evidence={"PAN": "4111", "RRN": "1"}).evidence, {"RRN": "1"})


class RefundTest(unittest.TestCase):
	def test_pine_labs_linked_refund_needs_the_sale_log_id(self):
		http = Recorded((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 9001}))
		c = connector_for(PL, http=http)
		r = c.refund(Charge("DBXCREFUND", 5000, "INR"), "501", {"TransactionLogId": "4295207237"})
		self.assertEqual((r.state, r.terminal_ref), (PENDING, "9001"))
		self.assertEqual((http.calls[0][3]["TxnType"], http.calls[0][3]["TransactionId"]), (3, "4295207237"))
		with self.assertRaises(ConnectorError):
			c.refund(Charge("DBXCREFUND", 5000, "INR"), "501", {})
		self.assertEqual(connector_for(PL, http=Recorded(TransportError)).refund(Charge("X", 1, "INR"), "1", {"TransactionLogId": "9"}).state, UNKNOWN)

	def test_n_genius_refund_through_the_payment_link(self):
		link = "https://h/refund"
		http = Recorded(TOKEN, (200, {"_embedded": {"payment": [{"state": "PURCHASED", "_links": {"cnp:refund": {"href": link}}}]}}),
			(201, {"_embedded": {"cnp:refund": [{"state": "SUCCESS", "reference": "rf-1"}]}}))
		r = connector_for(NG, http=http).refund(Charge("DBXCR", 4200, "AED"), "ord-9", {})
		self.assertEqual((r.state, r.approval_code, http.calls[2][1]), (APPROVED, "rf-1", link))
		with self.assertRaises(ConnectorError):  # nothing refundable: nothing sent
			connector_for(NG, http=Recorded(TOKEN, (200, {"_embedded": {"payment": [{"state": "STARTED"}]}}))).refund(Charge("X", 1, "AED"), "o", {})
		lost = Recorded(TOKEN, (200, {"_embedded": {"payment": [{"_links": {"cnp:refund": {"href": link}}}]}}), TransportError)
		self.assertEqual(connector_for(NG, http=lost).refund(Charge("X", 1, "AED"), "o", {}).state, UNKNOWN)
		done = Recorded(TOKEN, (200, {"_embedded": {"payment": [{"state": "REFUNDED"}]}}))
		self.assertEqual(connector_for(NG, http=done).refund_status(Charge("X", 1, "AED"), "o", "o").state, APPROVED)


class AddOn(Connector):
	name = "addon_demo"


class Clash(Connector):
	name = "fake"


if __name__ == "__main__":
	unittest.main()
