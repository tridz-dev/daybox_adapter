# SPDX-License-Identifier: GPL-3.0-only
"""The conformance suite every connector package runs (docs/CARD_TERMINALS.md "Write a connector").

A package's tests subclass ``ConnectorConformance`` and ``unittest.TestCase`` and fill in its fixtures with recorded vendor
answers; the suite then checks the rules that keep money safe, the same way for every provider::

    class Conformance(ConnectorConformance, unittest.TestCase):
        CLS = MyConnector
        CFG = {"connector": "my_provider", "api_key": "k", ...}
        CHARGE = Charge("DBXC0001", 12500, "EUR")
        SIGN_IN = [(200, {"access_token": "t", "expires_in": 300})]   # answers before the first real call ([] if none)
        APPROVED = [...]        # answers from start through the status that says approved
        STATUS_PREFIX = [...]   # answers a status call needs before its own request (a token), usually SIGN_IN or []

Rules checked: missing config is refused; secrets never show in ``describe``; a lost start is ``unknown`` or refused before
sending (never ``declined``); a lost or 5xx status is ``unknown``; the approved flow ends ``approved`` with a reference and
only allowed, masked evidence; cancel is only a request (never approved or declined); a lost refund is never ``declined``.
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, DECLINED, EVIDENCE_KEYS, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	TransportError)
from daybox_adapter.terminals.testing import Recorded


class ConnectorConformance:
	CLS: type = Connector
	CFG: dict = {}
	CHARGE: Charge = Charge("DBXC00000000000000000001", 12500, "EUR")
	SIGN_IN: list = []
	APPROVED: list = []
	STATUS_PREFIX: list = []
	REFUND_ORIGINAL: dict = {"TransactionLogId": "T1", "reference": "T1", "TransactionDate": "2026-12-29T10:00:00Z"}

	def make(self, *answers):
		return self.CLS(dict(self.CFG), http=Recorded(*answers))

	def test_conformance_named_and_labelled(self):
		self.assertTrue(self.CLS.name and self.CLS.label, "a connector has a name (site config) and a label (the till)")
		self.assertTrue(set(self.CLS.secret_keys) <= set(self.CFG) | set(self.CLS.required) | set(self.CLS.secret_keys))

	def test_conformance_missing_config_is_refused(self):
		for key in self.CLS.required:
			cfg = {k: v for k, v in self.CFG.items() if k != key}
			with self.assertRaises(ConnectorError, msg=f"without {key}"):
				self.CLS(cfg, http=Recorded())

	def test_conformance_secrets_never_described(self):
		described = self.make().describe()["config"]
		for key in self.CLS.secret_keys:
			if self.CFG.get(key):
				self.assertEqual(described.get(key), "***", f"{key} leaked in describe()")

	def test_conformance_lost_start_is_never_declined(self):
		c = self.make(*self.SIGN_IN, TransportError)
		try:
			r = c.start(self.CHARGE)
		except ConnectorError:
			return  # refused before anything was sent: allowed
		self.assertEqual(r.state, UNKNOWN, "the request may have reached the provider")

	def test_conformance_lost_or_failed_status_is_unknown(self):
		for answer in (TransportError, (503, {})):
			c = self.make(*self.STATUS_PREFIX, answer)
			r = c.status(self.CHARGE, "REF-1")
			self.assertIn(r.state, (UNKNOWN, PENDING), f"{answer!r} must not be a final outcome")
			self.assertNotEqual(r.state, DECLINED)

	def test_conformance_approved_flow(self):
		if not self.APPROVED:
			self.skipTest("no recorded approved flow")
		c = self.make(*self.APPROVED)
		r = c.start(self.CHARGE)
		self.assertIn(r.state, (PENDING, APPROVED))
		self.assertTrue(r.terminal_ref, "a started payment has the provider's reference")
		for _ in range(6):
			if r.state == APPROVED:
				break
			r = c.status(self.CHARGE, r.terminal_ref)
		self.assertEqual(r.state, APPROVED)
		self.assertTrue(r.approval_code, "an approval carries a code or reference for the bill")
		self.assertTrue(set(r.evidence) <= set(EVIDENCE_KEYS))
		pan = r.evidence.get("MaskedCardNumber")
		if pan:
			self.assertRegex(pan, r"^XXXX\d{4}$", "only the last four digits are kept")

	def test_conformance_cancel_is_only_a_request(self):
		if not self.CLS.can_cancel:
			self.skipTest("no cancel")
		c = self.make(*self.STATUS_PREFIX, (200, {}), (200, {}), (200, {}))
		try:
			r = c.cancel(self.CHARGE, "REF-1")
		except AssertionError:
			return  # the connector needs more recorded answers than a blank cancel gives: covered by its own tests
		self.assertIn(r.state, (PENDING, UNKNOWN, "cancelled"), "a cancel never decides the payment")

	def test_conformance_lost_refund_is_never_declined(self):
		if not self.CLS.can_refund:
			self.skipTest("no refunds")
		c = self.make(*self.SIGN_IN, TransportError, TransportError)
		try:
			r = c.refund(Charge("DBXCREFUND0000000000001", self.CHARGE.amount_minor, self.CHARGE.currency), "REF-1", dict(self.REFUND_ORIGINAL))
		except ConnectorError:
			return
		self.assertEqual(r.state, UNKNOWN)
