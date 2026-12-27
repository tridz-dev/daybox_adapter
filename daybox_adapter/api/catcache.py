# SPDX-License-Identifier: GPL-3.0-only
"""Change detection for the till catalogue: cheap tokens that change when anything a till caches changes.

``bump`` runs from doc_events and moves a per-site counter; ``tokens`` hashes that counter with max(modified) of the
tables a till reads, so a change made without a doc event (raw SQL, a Bin posted by stock entries) still shows."""

import hashlib

import frappe
from frappe.utils import cint, nowdate

COUNTER = "daybox_catalogue_counter"
TOKEN_KEY = "daybox_catalogue_tokens"
CHANNEL = "daybox_catalogue_changed"
TOKENS = ("catalogue", "stock", "rules", "tax")


def _key(raw) -> str:
	return frappe.cache.make_key(raw)


def channel() -> str:
	"""The redis channel a bump is published on (``catalogue_wait`` listens, lane H1)."""
	return _key(CHANNEL)


def _incr():
	try:
		n = frappe.cache.incrby(_key(COUNTER), 1)
		frappe.cache.publish(channel(), n)  # wakes catalogue_wait long-polls at once; nobody listening costs nothing
	except Exception:  # noqa: BLE001
		pass


def bump(doc=None, method=None):
	"""doc_events handler. Never raises: a cache outage must not break saving an Item. It takes effect after the saving
	transaction commits (a till that read the new token earlier could not see the uncommitted row and would never retry).
	The micro-cache key carries the counter, so the increment alone retires every cached token set."""
	try:
		hooks = frappe.db.after_commit
		hooks.add(_incr)
	except Exception:  # noqa: BLE001
		_incr()


def _counter() -> int:
	try:
		return cint(frappe.cache.get(_key(COUNTER)) or 0)
	except Exception:  # noqa: BLE001
		return 0


def _sha(*parts) -> str:
	return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _max_modified(sql, vals=()):
	return frappe.db.sql(sql, vals)[0][0]


def _catalogue_rules(profile, counter, today) -> dict:
	m = _max_modified
	catalogue = _sha(
		counter, m("select max(modified) from `tabItem`"),
		m("select max(modified) from `tabItem Price` where price_list = %s", (profile.selling_price_list,)),
		m("select max(modified) from `tabItem Group`"),
		m("select max(modified) from `tabDeleted Document` where deleted_doctype in ('Item', 'Item Barcode', 'Item Price')"),
		# a Single has no modified column: its stored values stand in for it (the bump covers saves as well)
		sorted(frappe.db.sql("select field, value from tabSingles where doctype = 'POS Settings'")),
		m("select max(modified) from `tabPOS Search Fields` where parent = 'POS Settings'"),
		profile.modified, today)
	rules = _sha(counter, m("select max(modified) from `tabPricing Rule`"), m("select max(modified) from `tabPromotional Scheme`"),
		m("select max(modified) from `tabCoupon Code`"), today)
	return {"catalogue": catalogue, "rules": rules}


def _compute(profile) -> dict:
	out = _catalogue_rules(profile, _counter(), nowdate())
	m = _max_modified
	out["stock"] = _sha(m("select max(modified) from `tabBin` where warehouse = %s", (profile.warehouse,)))
	# what the till's money engine takes from the bootstrap: Item Tax Template rates and the profile's tax table (lane H1).
	# No counter: an item save must not make every till re-read its bootstrap.
	tpl = profile.get("taxes_and_charges") or ""
	out["tax"] = _sha(m("select max(modified) from `tabItem Tax Template`"), m("select max(modified) from `tabItem Tax Template Detail`"),
		tpl and m("select max(modified) from `tabSales Taxes and Charges Template` where name = %s", (tpl,)),
		tpl and m("select max(modified) from `tabSales Taxes and Charges` where parent = %s", (tpl,)), tpl, profile.modified)
	return out


def page_tokens(profile) -> dict:
	"""``{"catalogue", "rules"}`` of this request's own snapshot, uncached: what the compiled page cache keys on (a page
	holds items, prices and tombstones, none of the stock or tax setup). The tax and stock tokens reach the till through
	``catalogue_version`` only, so a loading page pays for neither (lane H1 fix: 5 fewer queries a page)."""
	return _catalogue_rules(profile, _counter(), nowdate())


def tokens(profile, fresh=False) -> dict:
	"""``{"catalogue", "stock", "rules", "tax"}`` (16 hex chars each) for the profile, micro-cached for
	``daybox_catalogue_token_ttl_ms`` (default 2000, 0 = off); a ``bump`` retires the cached entry at once.
	``fresh`` skips the micro-cache (read and write): the tokens of this request's own snapshot."""
	ttl = frappe.conf.get("daybox_catalogue_token_ttl_ms")
	ttl = 0 if fresh else (2000 if ttl is None else cint(ttl))
	key = _key(f"{TOKEN_KEY}:{profile.name}:{_counter()}") if ttl > 0 else None
	if key:
		try:
			hit = frappe.cache.get(key)
			parts = (hit.decode() if isinstance(hit, bytes) else str(hit or "")).split(",")
			if len(parts) == len(TOKENS):
				return dict(zip(TOKENS, parts, strict=True))
		except Exception:  # noqa: BLE001
			pass
	out = _compute(profile)
	if key:
		try:
			frappe.cache.set(key, ",".join(out[k] for k in TOKENS), px=ttl)
		except Exception:  # noqa: BLE001
			pass
	return out
