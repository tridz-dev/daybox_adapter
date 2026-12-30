# SPDX-License-Identifier: GPL-3.0-only
"""Contract scenarios any connector runs (docs/CARD_TERMINAL_SDK.md). Extends ``conformance.ConnectorConformance``.

The base suite checks single calls. This one plays whole stories against a provider and checks the money rules at every
step. A connector's tests name the provider side of each story by overriding ``provider(scenario)``, which returns the
transport the connector will talk to, set up to behave as the story says::

    class Kit(ScenarioConformance, unittest.TestCase):
        CLS = MyConnector
        CFG = {...}
        def provider(self, scenario):                  # a stateful fake provider, or recorded answers
            return MyFakeProvider().script(scenario)   # or: Recorded(*ANSWERS[scenario])

or, with recorded vendor answers only, fill ``SCENARIOS = {"approve": [...answers...], ...}``. A story with no provider is
skipped (and shows as skipped, so a listing page can say what was not covered). A story the connector does not claim
(``can_cancel``, ``can_refund``, ``can_void``, ``has_batch_total``) is skipped too.

Stories: approve, decline, lost_reply (then status), cancel_race, late_approval, wrong_amount, refund, void, batch_total,
plus webhook (``WEBHOOK`` and ``WEBHOOK_BAD`` fixtures) and the contract checks (version, capabilities, safe defaults).
"""

from __future__ import annotations

import re

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, CONNECTOR_CONTRACT, DECLINED, EVIDENCE_KEYS, PENDING, UNKNOWN,
	BatchTotal, Charge, Connector, ConnectorError, Result, TransportError, WebhookEvent)
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded

PAN_LIKE = re.compile(r"(?<!\d)\d{13,19}(?!\d)")
FINAL = (APPROVED, DECLINED, CANCELLED)


class ContractChecks:
	"""The structural checks alone (no provider, no valid config needed); ``ScenarioConformance`` includes them."""

	CLS: type = Connector

	def _bare(self) -> Connector:
		c = object.__new__(self.CLS)  # no validate(): these checks read class flags and the default refusals only
		c.cfg = {}
		return c

	# ---- the contract itself -------------------------------------------------------------------------------------------
	def test_contract_version_is_declared_and_supported(self):
		self.assertIsInstance(self.CLS.contract, int)
		self.assertGreaterEqual(self.CLS.contract, self.CLS.min_contract)
		self.assertLessEqual(self.CLS.min_contract, CONNECTOR_CONTRACT, "this adapter cannot run the connector")
		self.assertEqual(self._bare().capabilities()["contract"], self.CLS.contract)

	def test_contract_capabilities_match_the_code(self):
		"""A flag without its method (or a method without its flag) is a half-built feature the till would trust."""
		for flag, method in (("can_cancel", "cancel"), ("can_refund", "refund"), ("can_void", "void"),
			("has_batch_total", "batch_total"), ("has_webhook", "parse_webhook"), ("has_ping", "ping")):
			overridden = getattr(self.CLS, method) is not getattr(Connector, method)
			self.assertEqual(bool(getattr(self.CLS, flag)), overridden, f"{flag} and {method}() disagree")

	def test_contract_unsupported_calls_are_refusals(self):
		c = self._bare()
		ch = Charge("DBXC00000000000000000001", 1000, "INR")
		calls = {"can_void": lambda: c.void(ch, "R", {}), "has_batch_total": lambda: c.batch_total("INR"),
			"has_webhook": lambda: c.parse_webhook({}, b"{}"), "has_ping": c.ping}
		for flag, call in calls.items():
			if not getattr(self.CLS, flag):
				with self.assertRaises(ConnectorError, msg=f"{flag} is off: ConnectorError, not NotImplementedError"):
					call()


class ScenarioConformance(ContractChecks, ConnectorConformance):
	SCENARIOS: dict = {}  # scenario name -> recorded answers, when ``provider`` is not overridden
	WEBHOOK: tuple | None = None  # (headers, body, expected state): a genuine signed callback
	WEBHOOK_BAD: tuple | None = None  # (headers, body): the same callback with a wrong or missing signature
	POLLS = 8

	# ---- hooks a connector's tests provide -----------------------------------------------------------------------------
	def provider(self, scenario: str):
		"""The transport set up for ``scenario``; ``None`` skips the story."""
		answers = self.SCENARIOS.get(scenario)
		return Recorded(*answers) if answers is not None else None

	def connector(self, scenario: str) -> Connector:
		http = self.provider(scenario)
		if http is None:
			self.skipTest(f"no provider for the {scenario!r} scenario")
		return self.CLS(dict(self.CFG), http=http)

	def other_charge(self, suffix: str) -> Charge:
		c = self.CHARGE
		return Charge(f"{c.attempt_id[:-len(suffix)]}{suffix}", c.amount_minor, c.currency, c.cashier, c.mode_hint, c.phone)

	# ---- helpers -------------------------------------------------------------------------------------------------------
	def _poll(self, c, charge, ref, until=FINAL):
		r = c.status(charge, ref)
		for _ in range(self.POLLS):
			if r.state in until:
				break
			r = c.status(charge, ref)
		return r

	def _safe_evidence(self, r: Result):
		self.assertTrue(set(r.evidence) <= set(EVIDENCE_KEYS), "only allowed evidence keys")
		blob = " ".join(str(v) for v in [*r.evidence.values(), r.message or "", r.approval_code or ""])
		self.assertFalse(PAN_LIKE.search(blob), "a card-number-like string reached the evidence or message")
		pan = r.evidence.get("MaskedCardNumber")
		if pan:
			self.assertRegex(pan, r"^XXXX\d{4}$", "only the last four digits are kept")

	def _started(self, c, charge) -> Result:
		r = c.start(charge)
		self.assertIn(r.state, (PENDING, APPROVED), "a started payment is pending or already approved")
		self.assertTrue(r.terminal_ref, "a started payment carries the provider's reference")
		return r

	# ---- stories -------------------------------------------------------------------------------------------------------
	def test_scenario_approve(self):
		c, ch = self.connector("approve"), self.CHARGE
		r = self._poll(c, ch, self._started(c, ch).terminal_ref)
		self.assertEqual(r.state, APPROVED)
		self.assertTrue(r.approval_code, "an approval carries a code or reference for the bill")
		self._safe_evidence(r)

	def test_scenario_decline(self):
		c, ch = self.connector("decline"), self.CHARGE
		r = self._poll(c, ch, self._started(c, ch).terminal_ref)
		self.assertEqual(r.state, DECLINED)
		self.assertFalse(r.approval_code, "a decline has no approval code")

	def test_scenario_lost_reply_then_status(self):
		"""The request reached the provider, the answer never came back. Start is unknown (or refused before sending), never
		declined; the connector is not asked to start again; status then finds the payment."""
		c, ch = self.connector("lost_reply"), self.CHARGE
		try:
			r = c.start(ch)
		except ConnectorError:
			self.skipTest("refused before sending: the lost reply cannot happen")
		self.assertEqual(r.state, UNKNOWN, "a lost reply is unknown, never declined")
		ref = r.terminal_ref or ch.attempt_id  # the till keeps its own transaction number when start returned none
		final = self._poll(c, ch, ref, until=FINAL)
		self.assertIn(final.state, (APPROVED, DECLINED, CANCELLED), "status resolves the lost reply")
		self._safe_evidence(final)

	def test_scenario_cancel_race(self):
		"""The cashier cancels while the customer taps. Cancel is only a request: its own answer is never final, and the final
		answer comes from status, which may well be approved."""
		if not self.CLS.can_cancel:
			self.skipTest("no cancel")
		c, ch = self.connector("cancel_race"), self.CHARGE
		ref = self._started(c, ch).terminal_ref
		r = c.cancel(ch, ref)
		self.assertIn(r.state, (PENDING, UNKNOWN, CANCELLED), "cancel never decides the payment (never approved or declined)")
		final = self._poll(c, ch, ref)
		self.assertIn(final.state, (APPROVED, CANCELLED), "the card tapped in the same second is found, not lost")
		self._safe_evidence(final)

	def test_scenario_late_approval(self):
		"""The provider says cancelled, then the card is approved after all. The connector reports what the provider says now;
		the adapter turns an approval after a cancel into a supervisor review."""
		if not self.CLS.can_cancel:
			self.skipTest("no cancel")
		c, ch = self.connector("late_approval"), self.CHARGE
		ref = self._started(c, ch).terminal_ref
		c.cancel(ch, ref)
		seen = [c.status(ch, ref).state for _ in range(self.POLLS)]
		self.assertEqual(seen[-1], APPROVED, f"a late approval is reported, not hidden (saw {seen})")
		self.assertNotIn(DECLINED, seen)

	def test_scenario_wrong_amount(self):
		"""Money moved, but not the amount of the bill: never approved, always for a supervisor."""
		c, ch = self.connector("wrong_amount"), self.CHARGE
		r = self._poll(c, ch, self._started(c, ch).terminal_ref, until=(APPROVED, DECLINED, CANCELLED, UNKNOWN))
		self.assertEqual(r.state, UNKNOWN, "an approval of another amount is unknown, never approved")
		self.assertEqual(r.evidence.get("review"), "amount_mismatch")
		self._safe_evidence(r)

	def test_scenario_refund(self):
		if not self.CLS.can_refund:
			self.skipTest("no refunds")
		c = self.connector("refund")
		sale, back = self.CHARGE, self.other_charge("REFUND0001")
		ref = self._poll(c, sale, self._started(c, sale).terminal_ref).terminal_ref
		r = c.refund(back, ref, dict(self.REFUND_ORIGINAL, reference=ref))
		self.assertIn(r.state, (APPROVED, PENDING), "a refund of an approved sale is approved or waiting on the terminal")
		self.assertTrue(r.terminal_ref, "a refund carries its own reference")
		self._safe_evidence(r)

	def test_scenario_void(self):
		if not self.CLS.can_void:
			self.skipTest("no void")
		c = self.connector("void")
		sale, undo = self.CHARGE, self.other_charge("VOID000001")
		ref = self._poll(c, sale, self._started(c, sale).terminal_ref).terminal_ref
		r = c.void(undo, ref, dict(self.REFUND_ORIGINAL, reference=ref))
		self.assertIn(r.state, (APPROVED, PENDING), "a void of an unsettled sale is approved or waiting")
		self._safe_evidence(r)

	def test_scenario_batch_total(self):
		if not self.CLS.has_batch_total:
			self.skipTest("no batch total")
		c = self.connector("batch_total")
		b = c.batch_total(self.CHARGE.currency)
		self.assertIsInstance(b, BatchTotal)
		self.assertTrue(isinstance(b.count, int) and isinstance(b.amount_minor, int) and b.count >= 0 and b.amount_minor >= 0)
		self.assertEqual(b.currency, self.CHARGE.currency)

	def test_scenario_batch_total_lost_is_not_zero(self):
		if not self.CLS.has_batch_total:
			self.skipTest("no batch total")
		c = self.CLS(dict(self.CFG), http=Recorded(*self.SIGN_IN, TransportError, TransportError))
		with self.assertRaises((TransportError, ConnectorError), msg="a lost answer is never a total of zero"):
			c.batch_total(self.CHARGE.currency)

	def test_scenario_webhook(self):
		if not self.CLS.has_webhook:
			self.skipTest("no webhook")
		if not (self.WEBHOOK and self.WEBHOOK_BAD):
			self.skipTest("no WEBHOOK and WEBHOOK_BAD fixtures")
		c = self.CLS(dict(self.CFG), http=Recorded())
		headers, body, state = self.WEBHOOK
		ev = c.parse_webhook(headers, body)
		self.assertIsInstance(ev, WebhookEvent)
		self.assertEqual(ev.result.state, state)
		self.assertTrue(ev.terminal_ref)
		with self.assertRaises(ConnectorError, msg="a bad signature is refused, not ignored"):
			c.parse_webhook(*self.WEBHOOK_BAD)
		with self.assertRaises(ConnectorError, msg="a missing signature is refused"):
			c.parse_webhook({}, body)

	def test_scenario_ping(self):
		if not self.CLS.has_ping:
			self.skipTest("no ping")
		http = self.provider("approve")
		if http is None:
			self.skipTest("no provider")
		r = self.CLS(dict(self.CFG), http=http).ping()
		self.assertIn("ok", r)
		self.assertIsInstance(r["ok"], bool)
		down = self.CLS(dict(self.CFG), http=Recorded(TransportError, TransportError)).ping()  # ping's own first call fails
		self.assertFalse(down["ok"], "an unreachable provider is ok False, not an exception")
