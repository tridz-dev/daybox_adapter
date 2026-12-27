# SPDX-License-Identifier: GPL-3.0-only
"""Per-POS-Profile supervisor limits and approval thresholds.

A tenant sets each limit site-wide in site config (``daybox_<key>``); a store may override any of them on its POS Profile in
the ``daybox_limits`` JSON field (custom field, fixtures/custom_field.json), e.g. ``{"supervisor_max_discount_pct": 30,
"return_supervisor_over_minor": 500000}``. Precedence: profile override, then site config, then the documented default.
A key that is absent or null in the profile JSON falls back; ``0`` is a real override."""

import json

import frappe

FIELD = "daybox_limits"

# key -> (site config key, default). Defaults here are None where the caller owns the default.
KEYS = {
	"max_line_discount_pct": "daybox_max_line_discount_pct",
	"max_bill_discount_pct": "daybox_max_bill_discount_pct",
	"supervisor_max_discount_pct": "daybox_supervisor_max_discount_pct",
	"return_supervisor_over_minor": "daybox_return_supervisor_over_minor",
	"cash_movement_supervisor_over_minor": "daybox_cash_movement_supervisor_over_minor",
	"cash_variance_tolerance_minor": "daybox_cash_variance_tolerance_minor",
	"write_off_limit_minor": "daybox_write_off_limit_minor",
	"void_approval_over_minor": "daybox_void_approval_over_minor",
	"cashier_sees_expected_cash": "daybox_cashier_sees_expected_cash",
	"cashier_sees_figures": "daybox_cashier_sees_figures",
	"held_bills_warn_at": "daybox_held_bills_warn_at",
	"cash_drop_limit_minor": "daybox_cash_drop_limit_minor",
	"card_approval_code": "daybox_card_approval_code",
	"card_batch_basis": "daybox_card_batch_basis",
	"card_batch_mode_basis": "daybox_card_batch_mode_basis",
}


def profile_overrides(profile) -> dict:
	"""The profile's parsed ``daybox_limits`` (``profile`` is a name or a POS Profile doc); ``{}`` when unset or malformed."""
	if not profile:
		return {}
	if isinstance(profile, str):
		raw = frappe.db.get_value("POS Profile", profile, FIELD) if frappe.get_meta("POS Profile").has_field(FIELD) else None
	else:
		raw = profile.get(FIELD)
	if not raw:
		return {}
	if isinstance(raw, str):
		try:
			raw = json.loads(raw)
		except ValueError:
			return {}
	return {k: v for k, v in raw.items() if k in KEYS and v not in (None, "")} if isinstance(raw, dict) else {}


def get(key, default=None, profile=None):
	"""Resolved value of ``key``: profile override, else site config, else ``default`` (raw, the caller casts)."""
	if key not in KEYS:
		raise KeyError(key)
	ov = profile_overrides(profile)
	if key in ov:
		return ov[key]
	v = frappe.conf.get(KEYS[key])
	return default if v in (None, "") else v


# P0-7 fail-closed supervisor thresholds (THREAT_MODEL T-CF1). An unset knob is NOT "no limit": a cash movement of any amount
# needs a supervisor and a refund above RETURN_THRESHOLD_DEFAULT_MINOR does. A tenant that wants "never" says so with an
# explicit 0 (or "never") in site config or the profile override. ASSUMED DEFAULT (owner may change):
# docs/research/parity/OWNER_DECISIONS.md.
RETURN_THRESHOLD_DEFAULT_MINOR = 50000
CLOSED_DEFAULTS = {"cash_movement_supervisor_over_minor": 0, "return_supervisor_over_minor": RETURN_THRESHOLD_DEFAULT_MINOR}
ALWAYS = 0  # "above 0": every amount


def threshold(key, profile=None):
	"""Supervisor threshold in minor units: ``None`` = never needs a supervisor (explicit 0 or "never"), an int = needs a
	supervisor above it (0 = always). Unset -> the fail-closed default; a malformed value -> always."""
	ov = profile_overrides(profile)
	raw = ov[key] if key in ov else frappe.conf.get(KEYS[key])
	if raw in (None, ""):
		return CLOSED_DEFAULTS[key]
	if isinstance(raw, str) and raw.strip().lower() == "never":
		return None
	try:
		v = int(raw)
	except (TypeError, ValueError):
		return ALWAYS
	return None if v == 0 else max(ALWAYS, v)
