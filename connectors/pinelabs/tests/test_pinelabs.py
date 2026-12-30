# SPDX-License-Identifier: GPL-3.0-only
"""Pine Labs connector. Recorded vendor answers, no site needed:
``PYTHONPATH=<daybox-adapter>:<this package> python3 -m unittest discover -s tests`` from the package folder."""

import json
import unittest

from daybox_adapter.terminals.scenarios import ScenarioConformance

from daybox_adapter.terminals import connector_for
from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError,
	TransportError)
from daybox_adapter.terminals.testing import Recorded
from daybox_connector_pinelabs import PineLabsCloud

PATHS = ["daybox_connector_pinelabs:PineLabsCloud"]
PL = {"connector": "pinelabs_cloud", "base_url": "https://www.plutuscloudserviceuat.in:8201", "merchant_id": "1234",
	"security_token": "test-token", "store_pos_code": "MP123015", "imei": "TILL-01"}


def charge(amount=100000, cur="INR"):
	return Charge("PA-0001", amount, cur, cashier="RAVI")


APPROVED_PACKET = {"ResponseCode": 0, "ResponseMessage": "TXN APPROVED", "PlutusTransactionReferenceID": 501, "TransactionData": [
	{"Tag": "TID", "Value": "00496219"}, {"Tag": "PaymentMode", "Value": "CARD"}, {"Tag": "ApprovalCode", "Value": "00"},
	{"Tag": "RRN", "Value": "000020"}, {"Tag": "CardNumber", "Value": "************7453"}, {"Tag": "Expiry Date", "Value": "XXXX"}]}


class PineLabsTest(unittest.TestCase):
	def test_upload_then_approved(self):
		http = Recorded((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 501}),
			(200, APPROVED_PACKET))
		c = connector_for(PL, extra_paths=PATHS, http=http)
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
		r = connector_for(PL, extra_paths=PATHS, http=http).start(charge())
		self.assertEqual((r.state, r.terminal_ref), (DECLINED, None))

	def test_lost_upload_is_unknown(self):
		r = connector_for(PL, extra_paths=PATHS, http=Recorded(TransportError)).start(charge())
		self.assertEqual(r.state, UNKNOWN)

	def test_status_lost_or_5xx_is_unknown_never_declined(self):
		c = connector_for(PL, extra_paths=PATHS, http=Recorded(TransportError, (503, {})))
		self.assertEqual(c.status(charge(), "501").state, UNKNOWN)
		self.assertEqual(c.status(charge(), "501").state, UNKNOWN)

	def test_voided_and_pending(self):
		c = connector_for(PL, extra_paths=PATHS, http=Recorded((200, {"ResponseCode": 0, "ResponseMessage": "TXN VOIDED"}),
			(200, {"ResponseCode": 1001, "ResponseMessage": "TXN UPLOADED"})))
		self.assertEqual(c.status(charge(), "501").state, CANCELLED)
		self.assertEqual(c.status(charge(), "501").state, PENDING)

	def test_cancel_is_only_a_request(self):
		c = connector_for(PL, extra_paths=PATHS, http=Recorded((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED"})))
		self.assertEqual(c.cancel(charge(), "501").state, PENDING)

	def test_missing_config_and_secret_masked(self):
		with self.assertRaises(ConnectorError):
			connector_for({**PL, "security_token": ""}, extra_paths=PATHS)
		self.assertEqual(connector_for(PL, extra_paths=PATHS, http=Recorded()).describe()["config"]["security_token"], "***")



class PineLabsRefundTest(unittest.TestCase):
	def test_pine_labs_linked_refund_needs_the_sale_log_id(self):
		http = Recorded((200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 9001}))
		c = connector_for(PL, extra_paths=PATHS, http=http)
		r = c.refund(Charge("DBXCREFUND", 5000, "INR"), "501", {"TransactionLogId": "4295207237"})
		self.assertEqual((r.state, r.terminal_ref), (PENDING, "9001"))
		self.assertEqual((http.calls[0][3]["TxnType"], http.calls[0][3]["TransactionId"]), (3, "4295207237"))
		with self.assertRaises(ConnectorError):
			c.refund(Charge("DBXCREFUND", 5000, "INR"), "501", {})
		self.assertEqual(connector_for(PL, extra_paths=PATHS, http=Recorded(TransportError)).refund(Charge("X", 1, "INR"), "1", {"TransactionLogId": "9"}).state, UNKNOWN)



STATE_APPROVED = APPROVED
SECRET = "postback-secret"
UPLOAD = (200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 501})
WAITING = (200, {"ResponseCode": 1001, "ResponseMessage": "TXN UPLOADED"})
DONE = (200, APPROVED_PACKET)
VOIDED = (200, {"ResponseCode": 0, "ResponseMessage": "TXN VOIDED"})
DECLINED_PACKET = (200, {"ResponseCode": 2, "ResponseMessage": "TXN DECLINED"})
CANCEL_OK = (200, {"ResponseCode": 0, "ResponseMessage": "APPROVED"})
BATCH = (200, {"ResponseCode": 0, "TransactionCount": 14, "TotalAmount": 1250000, "BatchNumber": "000123", "IsClosed": False})


def signed(body: bytes, secret=SECRET):
	import hashlib
	import hmac

	return {"X-Pinelabs-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


POSTBACK = json.dumps(APPROVED_PACKET).encode()


class Conformance(ScenarioConformance, unittest.TestCase):
	CLS = PineLabsCloud
	CFG = dict(PL, postback_secret=SECRET)
	CHARGE = Charge("DBXC0001", 100000, "INR")
	SIGN_IN = []
	STATUS_PREFIX = []
	APPROVED = [UPLOAD, WAITING, DONE]
	# Recorded answers per story (the paths to the vendor are the documented ones; the batch and post-back shapes are UNVERIFIED).
	# No ``wrong_amount``: the status packet carries no amount this connector checks, so that story is skipped, not faked.
	SCENARIOS = {
		"approve": [UPLOAD, WAITING, DONE],
		"decline": [UPLOAD, DECLINED_PACKET],
		"lost_reply": [TransportError, DONE],
		"cancel_race": [UPLOAD, CANCEL_OK, DONE],
		"late_approval": [UPLOAD, CANCEL_OK, VOIDED] + [DONE] * 7,
		"refund": [UPLOAD, DONE, (200, {"ResponseCode": 0, "ResponseMessage": "APPROVED", "PlutusTransactionReferenceID": 601})],
		"batch_total": [BATCH],
	}
	WEBHOOK = (signed(POSTBACK), POSTBACK, STATE_APPROVED)
	WEBHOOK_BAD = (signed(POSTBACK, "wrong-secret"), POSTBACK)


class PostbackAndBatchTest(unittest.TestCase):
	def conn(self, *answers, **cfg):
		return PineLabsCloud(dict(PL, **cfg), http=Recorded(*answers))

	def test_a_post_back_without_a_configured_secret_is_refused(self):
		with self.assertRaises(ConnectorError):
			self.conn().parse_webhook(signed(POSTBACK), POSTBACK)

	def test_a_signed_post_back_maps_like_a_status_packet(self):
		ev = self.conn(postback_secret=SECRET).parse_webhook(signed(POSTBACK), POSTBACK)
		self.assertEqual((ev.terminal_ref, ev.result.state, ev.result.approval_code), ("501", APPROVED, "00"))
		body = json.dumps({"ResponseCode": 1001, "ResponseMessage": "TXN UPLOADED", "PlutusTransactionReferenceID": 502}).encode()
		self.assertEqual(self.conn(postback_secret=SECRET).parse_webhook(signed(body), body).result.state, PENDING)

	def test_a_post_back_without_a_reference_is_ignored_and_a_tampered_body_refused(self):
		c = self.conn(postback_secret=SECRET)
		empty = b"{}"
		self.assertIsNone(c.parse_webhook(signed(empty), empty))
		with self.assertRaises(ConnectorError):
			c.parse_webhook(signed(POSTBACK), POSTBACK.replace(b"501", b"999"))

	def test_the_signature_header_name_and_prefix_are_configurable(self):
		c = self.conn(postback_secret=SECRET, postback_signature_header="X-Sig")
		h = {"x-sig": "sha256=" + signed(POSTBACK)["X-Pinelabs-Signature"]}
		self.assertEqual(c.parse_webhook(h, POSTBACK).terminal_ref, "501")

	def test_batch_total_reads_the_count_and_amount(self):
		b = self.conn(BATCH).batch_total("INR")
		self.assertEqual((b.count, b.amount_minor, b.currency, b.batch_ref, b.closed), (14, 1250000, "INR", "000123", False))

	def test_an_unreadable_or_refused_batch_is_not_a_zero_total(self):
		for answer in ((200, {"ResponseCode": 5, "ResponseMessage": "NO BATCH"}), (200, {}), (503, {})):
			with self.assertRaises(TransportError):
				self.conn(answer).batch_total("INR")
		with self.assertRaises(ConnectorError):
			self.conn().batch_total("AED")


if __name__ == "__main__":
	unittest.main()
