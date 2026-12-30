# SPDX-License-Identifier: GPL-3.0-only
"""Connector contract v2: new optional methods, the version check, and v1 connectors still working.
``python3 -m unittest daybox_adapter.terminals.test_contract_v2`` from the adapter folder (no site needed)."""

import importlib
import pathlib
import sys
import tomllib
import unittest

from daybox_adapter.terminals import CONNECTOR_CONTRACT, registry
from daybox_adapter.terminals.base import Charge, Connector, ConnectorError, Result
from daybox_adapter.terminals.fake import FakeTerminal
from daybox_adapter.terminals.scenarios import ContractChecks
from daybox_adapter.terminals.testing import Recorded

CHARGE = Charge("DBXC00000000000000000001", 1000, "INR")
CONNECTORS = pathlib.Path(__file__).resolve().parents[2] / "connectors"


class V1Only(Connector):
	name = "v1_only"
	can_cancel = True


class NeedsV3(Connector):
	name = "needs_v3"
	contract = 3
	min_contract = 3


class V2Optional(Connector):
	"""Written for v2 but runs on v1 adapters too: the new methods are extras."""

	name = "v2_optional"
	contract = 2
	min_contract = 1


class ContractTest(unittest.TestCase):
	def test_adapter_speaks_contract_2(self):
		self.assertEqual(CONNECTOR_CONTRACT, 2)

	def test_a_v1_connector_reports_no_v2_capabilities_and_refuses_them_by_name(self):
		c = V1Only({}, http=Recorded())
		self.assertEqual(c.capabilities(), {"contract": 1, "cancel": True, "refund": False, "void": False, "batch_total": False,
			"webhook": False, "ping": False, "qr": False})
		for call in (lambda: c.void(CHARGE, "R", {}), lambda: c.batch_total("INR"), lambda: c.parse_webhook({}, b""), c.ping):
			with self.assertRaises(ConnectorError) as e:
				call()
			self.assertIn("v1_only", str(e.exception))

	def test_a_connector_needing_a_newer_contract_is_refused_with_a_named_message(self):
		with self.assertRaises(ConnectorError) as e:
			registry(["daybox_adapter.terminals.test_contract_v2.NeedsV3"])
		msg = str(e.exception)
		self.assertIn("needs_v3", msg)
		self.assertIn("contract 3", msg)
		self.assertIn(f"contract {CONNECTOR_CONTRACT}", msg)

	def test_older_and_optional_contracts_load(self):
		reg = registry(["daybox_adapter.terminals.test_contract_v2.V1Only", "daybox_adapter.terminals.test_contract_v2.V2Optional"])
		self.assertIn("v1_only", reg)
		self.assertIn("v2_optional", reg)

	def test_the_demo_machine_is_unchanged(self):
		c = FakeTerminal({})
		self.assertEqual(c.capabilities()["contract"], 1)
		r = c.start(CHARGE)
		self.assertIsInstance(r, Result)


class DemoMachineKit(ContractChecks, unittest.TestCase):
	"""The contract checks run on the demo machine."""

	CLS = FakeTerminal
	CFG = {"connector": "fake"}


def _packages():
	for pyproject in sorted(CONNECTORS.glob("*/pyproject.toml")):
		data = tomllib.loads(pyproject.read_text())
		module = data.get("tool", {}).get("flit", {}).get("module", {}).get("name")
		for _name, target in data.get("project", {}).get("entry-points", {}).get("daybox.terminal_connectors", {}).items():
			yield pyproject.parent, module, target


def _suite_for(pkg_dir, target):
	mod, _, attr = target.partition(":")
	sys.path.insert(0, str(pkg_dir))
	try:
		cls = getattr(importlib.import_module(mod), attr)
	finally:
		sys.path.remove(str(pkg_dir))
	return type(f"Contract_{attr}", (ContractChecks, unittest.TestCase), {"CLS": cls})


# Every shipped connector package runs the contract checks (version, capability flags match the code, unsupported calls are
# named refusals). The stories need each connector's recorded answers, which live in its own tests.
for _dir, _module, _target in _packages():
	try:
		_suite = _suite_for(_dir, _target)
	except Exception:  # a package whose own dependencies are missing here is covered by connectors/run_tests.sh
		continue
	globals()[_suite.__name__] = _suite

if __name__ == "__main__":
	unittest.main()
