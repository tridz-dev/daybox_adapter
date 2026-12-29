# SPDX-License-Identifier: GPL-3.0-only
"""Card-terminal connectors: registry and configuration (docs/CARD_TERMINALS.md).

Built in, off until configured: ``fake`` (tests and demo shop), ``pinelabs_cloud`` (India), ``ngenius_link`` (UAE).

More connectors install on demand as their own Frappe app, so a shop installs only the vendor it uses and a vendor SDK never
ships with the adapter. Such an app declares in its ``hooks.py``::

    daybox_terminal_connectors = ["daybox_pay_geidea.connector.GeideaEcr"]

and the class (a ``daybox_adapter.terminals.base.Connector``) becomes selectable by its ``name``. See
``examples/terminals/daybox_pay_example`` for a complete add-on app.

Configuration is site config ``daybox_card_terminal``: one connector for the site, or one per POS Profile::

    {"connector": "pinelabs_cloud", ...}
    {"profiles": {"Dubai Mall": {"connector": "ngenius_link", ...}, "Kochi": {"connector": "pinelabs_cloud", ...}}}
"""

from __future__ import annotations

import importlib

from daybox_adapter.terminals.base import Connector, ConnectorError
from daybox_adapter.terminals.fake import FakeTerminal
from daybox_adapter.terminals.ngenius_link import NGeniusLink
from daybox_adapter.terminals.pinelabs_cloud import PineLabsCloud

BUILT_IN = {c.name: c for c in (FakeTerminal, PineLabsCloud, NGeniusLink)}


def _load(path):
	mod, _, attr = path.rpartition(".")
	cls = getattr(importlib.import_module(mod), attr)
	if not (isinstance(cls, type) and issubclass(cls, Connector) and cls.name):
		raise ConnectorError(f"{path} is not a named Connector")
	return cls


def registry(extra_paths=None) -> dict:
	"""Every selectable connector by name. ``extra_paths`` defaults to the ``daybox_terminal_connectors`` hook of installed apps."""
	if extra_paths is None:
		try:
			import frappe

			extra_paths = frappe.get_hooks("daybox_terminal_connectors") or []
		except Exception:  # outside a site (unit tests): built-ins only
			extra_paths = []
	reg = dict(BUILT_IN)
	for p in extra_paths:
		cls = _load(p)
		if cls.name in BUILT_IN:
			raise ConnectorError(f"{p} reuses the built-in name {cls.name!r}")
		reg[cls.name] = cls
	return reg


def config_for(site_conf: dict | None, profile: str | None = None) -> dict | None:
	"""The ``daybox_card_terminal`` block that applies to ``profile``; ``None`` when card payments stay manual."""
	conf = site_conf or {}
	per = conf.get("profiles") or {}
	if profile and profile in per:
		return per[profile]
	return conf if conf.get("connector") else None


def connector_for(site_conf: dict | None, profile: str | None = None, http=None, extra_paths=None) -> Connector | None:
	cfg = config_for(site_conf, profile)
	if not cfg:
		return None
	cls = registry(extra_paths).get(cfg.get("connector"))
	if not cls:
		raise ConnectorError(f"unknown card terminal connector {cfg.get('connector')!r} (is its app installed?)")
	return cls(cfg, http=http)
