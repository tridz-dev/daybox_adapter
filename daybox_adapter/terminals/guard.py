# SPDX-License-Identifier: GPL-3.0-only
"""CT-07: no manual approval-code entry while a connected-terminal attempt is unresolved (pure, no Frappe).

A card sent to a connected terminal may have been charged even when the answer never came back (``unknown``) or has not come
yet (``sent_to_device``). Keying the approval code from a standalone machine then charges the customer twice. The till says
"check the terminal slip"; the attempt is resolved through the provider's status or a supervisor, never by charging again.

An attempt blocks a manual card tender when all of these hold: it is a payment (not a refund), it was sent (state
``sent_to_device`` or ``unknown``), no bill claimed it, and it belongs to this shift and till. Attempts the provider never
received end ``declined`` (a refused start), so they never block: that is the one case manual entry stays open.
"""

from __future__ import annotations

import json

UNRESOLVED = ("sent_to_device", "unknown")
REASON = "card_attempt_unresolved"
MESSAGE = ("A card payment sent to the terminal has no answer yet: check the terminal slip. Manual approval-code entry is "
	"closed until that attempt is resolved (refresh its status, or a supervisor resolves it). Never charge the card again.")


def _evidence(row) -> dict:
	ev = row.get("evidence")
	if isinstance(ev, str):
		try:
			ev = json.loads(ev or "{}")
		except ValueError:
			ev = {}
	return ev if isinstance(ev, dict) else {}


def blocking(attempts, terminal_id=None, invoice=None, claimed_by_this_sale=()) -> list:
	"""The names of ``attempts`` (dicts with ``name``, ``state``, ``invoice``, ``evidence``) that block manual entry."""
	out = []
	for a in attempts or []:
		if a.get("state") not in UNRESOLVED or a.get("invoice") or a.get("name") in claimed_by_this_sale:
			continue
		ev = _evidence(a)
		if ev.get("kind") == "refund":
			continue
		there = ev.get("terminal_id")
		if terminal_id and there and there != terminal_id:
			continue
		out.append(a["name"])
	return out


def match_vendor_ref(rows, provider, ref, open_states=("sent_to_device",)):
	"""The name of the attempt in ``rows`` (dicts with ``name``, ``state``, ``evidence``) that ``provider`` issued ``ref`` for, in
	any state. An attempt still open wins over a finished one. ``None`` when no attempt holds the reference (an orphan)."""
	hits = [r for r in rows or [] if _evidence(r).get("provider") == provider and str(_evidence(r).get("vendor_ref")) == str(ref)]
	hits.sort(key=lambda r: r.get("state") not in open_states)
	return hits[0]["name"] if hits else None
