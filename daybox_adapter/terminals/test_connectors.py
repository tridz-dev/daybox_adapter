# SPDX-License-Identifier: GPL-3.0-only
"""The connector registry and the demo machine. Vendor connectors have their own tests in connectors/<name>/tests.
``python3 -m unittest daybox_adapter.terminals.test_connectors`` from the adapter folder."""

import unittest

from daybox_adapter.terminals import BUILT_IN, config_for, connector_for, registry
from daybox_adapter.terminals.base import APPROVED, PENDING, Charge, Connector, ConnectorError, Result

class RegistryTest(unittest.TestCase):
	def test_built_ins_and_profiles(self):
		self.assertEqual(set(BUILT_IN), {"fake"}, "every vendor connector is a package installed on demand")
		conf = {"profiles": {"Dubai": {"connector": "ngenius_link"}, "Kochi": {"connector": "pinelabs_cloud"}}}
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


	def test_a_connector_that_is_not_installed_says_how_to_get_it(self):
		with self.assertRaises(ConnectorError) as e:
			connector_for({"connector": "stripe_terminal"})
		self.assertIn("pip install", str(e.exception))


class AddOn(Connector):
	name = "addon_demo"


class Clash(Connector):
	name = "fake"


if __name__ == "__main__":
	unittest.main()
