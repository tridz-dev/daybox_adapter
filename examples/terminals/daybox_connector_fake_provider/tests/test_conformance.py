# SPDX-License-Identifier: GPL-3.0-only
"""The template runs the whole conformance kit against the in-memory toy provider. Copy this file next to your connector and
replace ``provider`` with your own fake or with recorded answers:
``PYTHONPATH=<daybox-adapter>:<this package> python3 -m unittest discover -s tests`` from the package folder."""

import unittest

from daybox_adapter.terminals import registry
from daybox_adapter.terminals.base import APPROVED, UNKNOWN, Charge, ConnectorError
from daybox_adapter.terminals.scenarios import ScenarioConformance
from daybox_connector_fake_provider import FakeProviderConnector
from daybox_connector_fake_provider.provider import FakeProvider

CFG = {"connector": "fake_provider", "base_url": "https://pay.example", "api_key": "test-key", "webhook_secret": "whsec"}


class Kit(ScenarioConformance, unittest.TestCase):
	CLS = FakeProviderConnector
	CFG = CFG
	CHARGE = Charge("DBXC00000000000000000001", 12500, "AED")

	def provider(self, scenario):
		return FakeProvider().script(scenario)

	# the base suite's recorded fixtures: this connector has none, the stories above cover the approved flow
	def test_conformance_lost_or_failed_status_is_unknown(self):
		from daybox_adapter.terminals.base import TransportError
		from daybox_adapter.terminals.testing import Recorded

		for answer in (TransportError, (503, {})):
			r = self.CLS(dict(CFG), http=Recorded(answer)).status(self.CHARGE, "REF-1")
			self.assertEqual(r.state, UNKNOWN)

	@property
	def WEBHOOK(self):
		h, b = FakeProvider().webhook("whsec", "payment.updated", "DBXC00000000000000000001", "approved")
		return h, b, APPROVED

	@property
	def WEBHOOK_BAD(self):
		h, b = FakeProvider().webhook("wrong-secret", "payment.updated", "DBXC00000000000000000001", "approved")
		return h, b


class TemplateBehaviour(unittest.TestCase):
	def test_a_replayed_start_is_the_same_payment(self):
		p = FakeProvider().script("approve")
		c = FakeProviderConnector(dict(CFG), http=p)
		ch = Charge("DBXC00000000000000000002", 5000, "AED")
		self.assertEqual(c.start(ch).terminal_ref, c.start(ch).terminal_ref)
		self.assertEqual(len(p.payments), 1)

	def test_a_pan_in_the_provider_answer_never_reaches_the_evidence(self):
		p = FakeProvider().script("approve")
		c = FakeProviderConnector(dict(CFG), http=p)
		ch = Charge("DBXC00000000000000000003", 5000, "AED")
		ref = c.start(ch).terminal_ref
		c.status(ch, ref)
		p.payments[ref]["pan"] = "4111111111111111"
		r = c.status(ch, ref)
		self.assertEqual(r.state, APPROVED)
		self.assertNotIn("4111111111111111", str(r.evidence) + str(r.message))

	def test_the_registry_accepts_it_and_reports_capabilities(self):
		reg = registry(["daybox_connector_fake_provider:FakeProviderConnector"])
		caps = reg["fake_provider"](dict(CFG)).capabilities()
		self.assertEqual(caps["contract"], 2)
		self.assertTrue(caps["void"] and caps["batch_total"] and caps["webhook"] and caps["ping"])

	def test_bad_credentials_are_refused_before_a_payment_exists(self):
		c = FakeProviderConnector(dict(CFG, api_key="wrong"), http=FakeProvider())
		with self.assertRaises(ConnectorError):
			c.start(Charge("DBXC00000000000000000004", 5000, "AED"))


if __name__ == "__main__":
	unittest.main()
