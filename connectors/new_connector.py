#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Start a connector package, the one standard shape for every provider:

    python3 connectors/new_connector.py <folder> <module> <Class> <name> "<summary>"
    python3 connectors/new_connector.py viva daybox_connector_viva VivaCloudTerminal viva_terminal "Viva.com Cloud Terminal API"

It writes (never overwriting a file that exists):

    connectors/<folder>/pyproject.toml          the entry point that makes the connector installable on demand
    connectors/<folder>/<module>/__init__.py    a connector on the shared contract and helpers, to fill in
    connectors/<folder>/tests/test_<folder>.py  the conformance suite wired in, plus a place for provider tests
    connectors/<folder>/README.md               install and site config

Then fill in the four methods, record the provider's answers in the tests, and run
``PYTHONPATH=../..:. python3 -m unittest discover -s tests`` from the package folder.
"""
import pathlib
import sys

TEMPLATE = '''# SPDX-License-Identifier: GPL-3.0-only
"""{summary}

Provider API (cite the vendor's documentation and version here):

    sign-in  ...
    start    ...
    status   ...
    cancel   ...
    refund   ...

Site config ``daybox_card_terminal``::

    {{"connector": "{name}", "api_key": "...", "test_mode": true}}
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TokenCache, TransportError, masked, stable_id)

__version__ = "0.1.0"


class {cls}(Connector):
	name = "{name}"
	label = "{summary}"
	countries = ()
	can_cancel = False
	can_refund = False
	shows_qr = False
	required = ("api_key",)
	secret_keys = ("api_key",)

	def start(self, charge: Charge) -> Result:
		"""Hand the charge to the provider. Refused before sending: raise ConnectorError. Lost after sending: UNKNOWN.
		Accepted: PENDING with the provider's reference (and ``display`` text or a ``qr`` link for the till)."""
		raise NotImplementedError

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		"""Read-only. APPROVED (with approval_code, masked evidence), DECLINED, CANCELLED, PENDING, or UNKNOWN when the read
		failed. Paid another amount: UNKNOWN with evidence={{"review": "amount_mismatch"}}."""
		raise NotImplementedError
'''

TEST = '''# SPDX-License-Identifier: GPL-3.0-only
"""{summary}: the shared conformance suite and the provider's own cases, with recorded answers."""

import unittest

from daybox_adapter.terminals.base import APPROVED, DECLINED, PENDING, UNKNOWN, Charge, ConnectorError, TransportError
from daybox_adapter.terminals.conformance import ConnectorConformance
from daybox_adapter.terminals.testing import Recorded
from {module} import {cls}


class Conformance(ConnectorConformance, unittest.TestCase):
	CLS = {cls}
	CFG = {{"connector": "{name}", "api_key": "test-key"}}
	CHARGE = Charge("DBXC00000000000000000001", 12500, "EUR")
	SIGN_IN = []        # answers before the first real call (a token)
	STATUS_PREFIX = []  # answers a status call needs before its own request
	APPROVED = []       # answers from start through the status that says approved


if __name__ == "__main__":
	unittest.main()
'''


def write(path: pathlib.Path, text: str):
	if not path.exists():
		path.write_text(text)


def main(folder, module, cls, name, summary):
	root = pathlib.Path(__file__).parent / folder
	(root / module).mkdir(parents=True, exist_ok=True)
	(root / "tests").mkdir(exist_ok=True)
	write(root / "pyproject.toml", f'''# SPDX-License-Identifier: GPL-3.0-only
[project]
name = "{module.replace("_", "-")}"
version = "0.1.0"
description = "DayBox card terminal connector: {summary}"
requires-python = ">=3.10"
license = {{ text = "GPL-3.0-only" }}
# daybox_adapter (the contract) is already installed on the bench; it is not a pip dependency
dependencies = []

[project.entry-points."daybox.terminal_connectors"]
{name} = "{module}:{cls}"

[build-system]
requires = ["flit_core >=3.4,<4"]
build-backend = "flit_core.buildapi"

[tool.flit.module]
name = "{module}"
''')
	write(root / module / "__init__.py", TEMPLATE.format(summary=summary, name=name, cls=cls))
	write(root / "tests" / f"test_{folder}.py", TEST.format(summary=summary, name=name, cls=cls, module=module))
	write(root / "README.md", f'''# {summary}

DayBox card terminal connector `{name}`. Install it only on the benches that use it:

```sh
cd ~/frappe-bench
./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<release tag>#subdirectory=connectors/{folder}"
bench restart
bench --site <site> set-config -p daybox_card_terminal '{{"connector": "{name}", ...}}'
```

The site configuration keys are in the module's docstring. Tests (no site needed):
`PYTHONPATH=../..:. python3 -m unittest discover -s tests`.
''')
	print(root)


if __name__ == "__main__":
	main(*sys.argv[1:6])
