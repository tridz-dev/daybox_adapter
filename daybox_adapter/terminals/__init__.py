# SPDX-License-Identifier: GPL-3.0-only
"""Card-terminal connectors: registry and configuration (docs/CARD_TERMINALS.md).

Only the contract (``base``) and the demo machine (``fake``) ship with the adapter. Every provider is its own small package
under ``connectors/<name>`` in this repository, installed on demand into the bench's Python, straight from git::

    ./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<tag>#subdirectory=connectors/pinelabs"

A package announces its connector class through the Python entry point group ``daybox.terminal_connectors``, so a shop
carries only the one or two providers it uses. Two more ways to add one, for add-on Frappe apps and for development:

    hooks.py of an installed app:   daybox_terminal_connectors = ["daybox_pay_example.connector.LocalBridge"]
    site config:                    "daybox_terminal_connector_paths": ["my_module.MyConnector"]

Configuration is site config ``daybox_card_terminal``: one connector for the site, or one per POS Profile::

    {"connector": "pinelabs_cloud", ...}
    {"profiles": {"Dubai Mall": {"connector": "ngenius_link", ...}, "Kochi": {"connector": "pinelabs_cloud", ...}}}
"""

from __future__ import annotations

import importlib
from importlib import metadata

from daybox_adapter.terminals.base import CONNECTOR_CONTRACT, Connector, ConnectorError
from daybox_adapter.terminals.fake import FakeTerminal

ENTRY_POINT_GROUP = "daybox.terminal_connectors"
BUILT_IN = {FakeTerminal.name: FakeTerminal}


def _load(path):
	mod, sep, attr = path.replace(":", ".").rpartition(".")
	if not sep:
		raise ConnectorError(f"{path} is not a dotted path")
	cls = getattr(importlib.import_module(mod), attr)
	if not (isinstance(cls, type) and issubclass(cls, Connector) and cls.name):
		raise ConnectorError(f"{path} is not a named Connector")
	needs = int(getattr(cls, "min_contract", 1) or 1)
	if needs > CONNECTOR_CONTRACT:
		raise ConnectorError(f"connector {cls.name!r} ({path}) needs connector contract {needs}; this adapter speaks contract "
			f"{CONNECTOR_CONTRACT}. Update the adapter or install an older release of the connector")
	return cls


def installed_paths() -> list:
	"""Dotted paths of the connector packages installed in this Python (entry points), sorted for a stable order."""
	try:
		eps = metadata.entry_points(group=ENTRY_POINT_GROUP)
	except TypeError:  # Python < 3.10
		eps = metadata.entry_points().get(ENTRY_POINT_GROUP, [])
	return sorted(ep.value for ep in eps)


def _site_paths() -> list:
	try:
		import frappe

		return list(frappe.get_hooks("daybox_terminal_connectors") or []) + list(frappe.conf.get("daybox_terminal_connector_paths") or [])
	except Exception:  # outside a site (unit tests)
		return []


def registry(extra_paths=None) -> dict:
	"""Every selectable connector by name: the demo machine, installed packages, app hooks, site config and ``extra_paths``."""
	reg = dict(BUILT_IN)
	for p in installed_paths() + _site_paths() + list(extra_paths or []):
		cls = _load(p)
		if cls.name in BUILT_IN:
			raise ConnectorError(f"{p} reuses the built-in name {cls.name!r}")
		known = reg.get(cls.name)
		if known and known is not cls:
			raise ConnectorError(f"two connectors are named {cls.name!r}: {known.__module__} and {cls.__module__}")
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
		raise ConnectorError(f"connector {cfg.get('connector')!r} is not installed: pip install its package from "
			f"connectors/ in the daybox_adapter repository (docs/CARD_TERMINALS.md)")
	return cls(cfg, http=http)
