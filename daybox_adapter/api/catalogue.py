# SPDX-License-Identifier: GPL-3.0-only
"""DBX-09 catalogue_delta: items, barcodes, UOMs, prices, advisory stock and tombstones.

Cursor is opaque: base64 JSON (one (modified, name) position per stream plus the issue time) and an HMAC that binds it to the
site, the till's POS Profile and the caller (R4-05, ``sign_cursor``); a cursor the server did not issue reloads.
"""

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime

import frappe
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime, nowdate

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail

EPOCH = "1970-01-01 00:00:00.000000"
TOMBSTONE_DOCTYPES = ("Item", "Item Barcode", "Item Price")
STREAMS = ("i", "p", "s", "t", "g")
# Streams read again from the overlap window. Not Item Group: a group in the window re-ships all its items each round
# (a full reload past one page), and a late group commit only delays tax rows the next group edit or reload carries.
OVERLAP_STREAMS = ("i", "p", "s", "t")


_CURSOR_KEY: dict = {}  # site -> HMAC key, per worker process
UNSIGNED = "unsigned"


def _cursor_key() -> bytes:
	"""R4-05: the cursor MAC key, derived from the site's encryption key (never stored or sent)."""
	site = frappe.local.site
	k = _CURSOR_KEY.get(site)
	if k is None:
		from frappe.utils.password import get_encryption_key

		k = _CURSOR_KEY[site] = hashlib.sha256(b"daybox-catalogue-cursor|" + get_encryption_key().encode()).digest()
	return k


def _cursor_owner() -> str:
	"""The till key of this request (the session's own user), not the person signed in at it: a cashier switch on one till keeps
	the till's cursor. The session row is the one ``require_cashier`` looked up for this request; a compatibility site without
	sessions binds to the caller."""
	row = getattr(frappe.local, "daybox_session_row", None)
	return row.user if row is not None else frappe.session.user


def _mac(body: str, profile_name: str, user=None) -> str:
	"""Binds a cursor to this site, the till's POS Profile and the till key: another scope cannot replay it."""
	msg = "\0".join([frappe.local.site, profile_name or "", user or _cursor_owner(), body]).encode()
	return hmac.new(_cursor_key(), msg, hashlib.sha256).hexdigest()[:32]


def sign_cursor(c: dict, profile_name: str, user=None) -> str:
	body = base64.urlsafe_b64encode(json.dumps(c, separators=(",", ":")).encode()).decode()
	return f"{body}.{_mac(body, profile_name, user)}"


def read_cursor(s) -> dict:
	"""The positions of a cursor, MAC not checked (diagnostics and tests only; ``catalogue_delta`` uses ``_dec``)."""
	return json.loads(base64.urlsafe_b64decode(str(s).rpartition(".")[0] or str(s)))


def _dec(s, profile_name):
	"""The positions of a cursor this server issued for this site, profile and caller, None for no cursor, or ``UNSIGNED`` for one
	it did not issue (an older adapter's plain cursor, a forged or edited one): the till then reloads from a null cursor, so
	only server-issued positions ever reach the page cache key or the SQL (R4-05). Undecodable text is ``ValidationFailed``."""
	if not s:
		return None
	if not isinstance(s, str) or len(s) > 4000:
		fail("ValidationFailed", "Malformed cursor", reason="cursor")
	body, dot, mac = s.rpartition(".")
	try:
		c = json.loads(base64.urlsafe_b64decode((body if dot else s).encode()))
	except Exception:
		fail("ValidationFailed", "Malformed cursor", reason="cursor")
	if not isinstance(c, dict):
		fail("ValidationFailed", "Malformed cursor", reason="cursor")
	if not dot or not hmac.compare_digest(mac, _mac(body, profile_name)):
		return UNSIGNED
	return c


def _iso(v):
	return get_datetime(v).isoformat() if v else None


def _ts(v) -> str:
	return get_datetime(v).strftime("%Y-%m-%d %H:%M:%S.%f")


def _page(doctype, fields, pos, limit, extra_where="", extra_vals=()):
	"""Keyset page ordered by (modified, name) strictly after ``pos`` = [modified, name]."""
	m, n = pos
	rows = frappe.db.sql(
		f"select {fields} from `tab{doctype}` where (modified > %s or (modified = %s and name > %s)) "
		f"{extra_where} order by modified, name limit %s",
		(m, m, n, *extra_vals, limit + 1),
		as_dict=True,
	)
	more = len(rows) > limit
	return rows[:limit], more


ITEM_FIELDS = ("name, item_name, item_group, stock_uom, sales_uom, disabled, is_sales_item, has_variants, has_batch_no, "
	"has_serial_no, is_stock_item, allow_negative_stock, max_discount, modified")


def build_item_records(item_rows) -> list:
	"""ItemRecord dicts (barcodes, UOMs, tax templates) for Item rows selected with ITEM_FIELDS."""
	names = [r.name for r in item_rows]
	barcodes, uoms, taxes = {}, {}, {}
	if names:
		for b in frappe.get_all("Item Barcode", filters={"parent": ["in", names]}, fields=["parent", "barcode", "uom"], order_by="idx"):
			barcodes.setdefault(b.parent, []).append({"barcode": b.barcode, "uom": b.uom})
		for u in frappe.get_all("UOM Conversion Detail", filters={"parent": ["in", names]}, fields=["parent", "uom", "conversion_factor"], order_by="idx"):
			uoms.setdefault(u.parent, []).append({"uom": u.uom, "conversion_factor": flt(u.conversion_factor)})
		def tax_row(t, source):
			return {"template": t.item_tax_template, "valid_from": str(t.valid_from) if t.valid_from else None,
				"min_net_rate": flt(t.minimum_net_rate), "max_net_rate": flt(t.maximum_net_rate),
				"tax_category": t.tax_category or "", "source": source}

		fields = ["parent", "item_tax_template", "valid_from", "minimum_net_rate", "maximum_net_rate", "tax_category"]
		for t in frappe.get_all("Item Tax", filters={"parent": ["in", names], "parenttype": "Item"}, fields=fields, order_by="idx"):
			taxes.setdefault(t.parent, []).append(tax_row(t, ""))
		# ERPNext falls back to the item group's rows, nearest group first (_get_item_tax_template_from_item_group) and
		# validates against item and group rows together: ship the chain after the item's own rows
		chains = {}
		for r in item_rows:
			g, chain = r.item_group, []
			while g and g not in chain:
				chain.append(g)
				g = frappe.get_cached_value("Item Group", g, "parent_item_group")
			chains[r.name] = chain
		groups = sorted({g for c in chains.values() for g in c})
		group_rows = {}
		if groups:
			for t in frappe.get_all("Item Tax", filters={"parent": ["in", groups], "parenttype": "Item Group"}, fields=fields, order_by="idx"):
				group_rows.setdefault(t.parent, []).append(t)
		for code, chain in chains.items():
			for g in chain:
				for t in group_rows.get(g, []):
					taxes.setdefault(code, []).append(tax_row(t, g))
	bundles = {}
	if names:
		for b in frappe.get_all("Product Bundle", filters={"new_item_code": ["in", names], "disabled": 0}, fields=["name", "new_item_code"]):
			bundles[b.new_item_code] = b.name
		comps = {}
		if bundles:
			for c in frappe.get_all("Product Bundle Item", filters={"parent": ["in", list(bundles.values())]},
				fields=["parent", "item_code", "qty", "uom", "description"], order_by="idx"):
				comps.setdefault(c.parent, []).append({"item_code": c.item_code, "qty": flt(c.qty), "uom": c.uom, "description": c.description})
		bundles = {k: comps.get(v, []) for k, v in bundles.items()}
	from daybox_adapter.api import posfields

	extra = posfields.search_values(item_rows)  # POS Settings.pos_search_fields, indexed by the client search
	return [
		{
			"search_fields": extra.get(r.name, {}),
			"is_product_bundle": r.name in bundles, "bundle_items": bundles.get(r.name, []),
			"item_code": r.name, "item_name": r.item_name, "item_group": r.item_group,
			"stock_uom": r.stock_uom, "sales_uom": r.sales_uom or r.stock_uom,
			"disabled": bool(r.disabled), "is_sales_item": bool(r.is_sales_item),
			"has_variants": bool(r.has_variants), "has_batch_no": bool(r.has_batch_no),
			"has_serial_no": bool(r.has_serial_no), "is_stock_item": bool(r.is_stock_item),
			"allow_negative_stock": bool(cint(r.get("allow_negative_stock"))),
			"max_discount_pct": flt(r.max_discount),
			"barcodes": barcodes.get(r.name, []), "uoms": uoms.get(r.name, []),
			"item_tax_templates": taxes.get(r.name, []), "modified": _iso(r.modified),
		}
		for r in item_rows
	]


def _scope_hash(profile, groups) -> str:
	"""Everything that decides WHAT a till's catalogue contains (not its content): a cursor from another scope is useless."""
	from daybox_adapter import __version__
	from daybox_adapter.api import posfields

	currency = frappe.get_cached_value("Price List", profile.selling_price_list, "currency")
	return common.sha_hex(json.dumps([profile.name, profile.selling_price_list, groups,
		[f["fieldname"] for f in posfields.search_fields()], __version__, common.precision(currency)]))[:16]


def _last_row(doctype, where="", vals=()):
	"""[modified, name] of the newest row (the EPOCH position when there is none): a fresh load needs nothing older."""
	r = frappe.db.sql(f"select modified, name from `tab{doctype}` where 1=1 {where} order by modified desc, name desc limit 1", vals)
	return [_ts(r[0][0]), r[0][1]] if r else [EPOCH, ""]


def _compile_pages(profile, groups, cur, limit):
	"""The expensive, user independent part of a delta page: items, prices, tombstones, the new positions and the flags."""
	price_list = profile.selling_price_list
	where, vals = "", ()
	if groups:
		where, vals = " and item_group in (" + ",".join(["%s"] * len(groups)) + ")", tuple(groups)
	new = {}
	item_rows, more_i = _page("Item", "name, item_name, item_group, stock_uom, sales_uom, disabled, is_sales_item, "
		"has_variants, has_batch_no, has_serial_no, is_stock_item, allow_negative_stock, max_discount, modified", cur["i"], limit, where, vals)
	new["i"] = [_ts(item_rows[-1].modified), item_rows[-1].name] if item_rows else cur["i"]
	# an Item Group whose Item Tax rows changed re-ships its items (their tax rules come from the group chain)
	full_reload = False
	group_rows, more_g = _page("Item Group", "name, modified", cur["g"], limit)
	new["g"] = [_ts(group_rows[-1].modified), group_rows[-1].name] if group_rows else cur["g"]
	if group_rows:
		touched = sorted(common.expand_groups("Item Group", [g.name for g in group_rows]))
		have = {r.name for r in item_rows}
		extra = frappe.db.sql(
			"select name, item_name, item_group, stock_uom, sales_uom, disabled, is_sales_item, has_variants, has_batch_no, "
			"has_serial_no, is_stock_item, allow_negative_stock, max_discount, modified from `tabItem` "
			f"where item_group in ({','.join(['%s'] * len(touched))}) {where} order by name limit %s",
			(*touched, *vals, limit + 1), as_dict=True)
		if len(extra) > limit:
			full_reload = True  # too many to ship in one page: the till reloads
		else:
			item_rows = item_rows + [r for r in extra if r.name not in have]
	items = build_item_records(item_rows)

	price_rows, more_p = _page("Item Price", "name, item_code, price_list, uom, currency, price_list_rate, valid_from, "
		"valid_upto, customer, batch_no, modified", cur["p"], limit,
		" and price_list = %s and selling = 1 and (customer is null or customer = '')", (price_list,))  # customer prices are not the till's (N14)
	prices = [
		{
			"item_code": r.item_code, "price_list": r.price_list, "uom": r.uom, "currency": r.currency,
			"price_minor": common.to_minor(r.price_list_rate),
			"valid_from": str(r.valid_from) if r.valid_from else None,
			"valid_upto": str(r.valid_upto) if r.valid_upto else None,
			"customer": r.customer, "batch_no": r.batch_no, "modified": _iso(r.modified),
		}
		for r in price_rows
	]
	new["p"] = [_ts(price_rows[-1].modified), price_rows[-1].name] if price_rows else cur["p"]

	tomb_rows, more_t = _page("Deleted Document", "name, deleted_doctype, deleted_name, creation, modified", cur["t"], limit,
		" and deleted_doctype in (%s,%s,%s)", TOMBSTONE_DOCTYPES)
	# an Item that exists again (deleted, then created anew) is not removed: the till applies a page's tombstones after its
	# items, so a stale tombstone re-read with the new item (overlap window, a fresh load) would drop it (lane H1)
	alive = set()
	dead_items = [r.deleted_name for r in tomb_rows if r.deleted_doctype == "Item"]
	if dead_items:
		alive = set(frappe.get_all("Item", filters={"name": ["in", dead_items]}, pluck="name"))
	tombstones = [{"doctype": r.deleted_doctype, "name": r.deleted_name, "deleted_at": _iso(r.creation)} for r in tomb_rows
		if not (r.deleted_doctype == "Item" and r.deleted_name in alive)]
	new["t"] = [_ts(tomb_rows[-1].modified), tomb_rows[-1].name] if tomb_rows else cur["t"]
	return {"items": items, "prices": prices, "tombstones": tombstones, "pos": new, "more_i": bool(more_i), "more_p": bool(more_p),
		"more_t": bool(more_t), "more_g": bool(more_g), "full_reload": full_reload}


def _cache_get(key):
	try:
		hit = frappe.cache.get(key)
		return json.loads(hit) if hit else None
	except Exception:  # noqa: BLE001
		return None


CACHE_LIMITS = (100, 250, 500, 1000, 2000)


def _cache_limits() -> tuple:
	"""Page sizes the page cache stores (``daybox_catalogue_cache_limits``, default 100, 250, 500, 1000, 2000; the till asks 500)."""
	v = frappe.conf.get("daybox_catalogue_cache_limits")
	return tuple(cint(x) for x in v) if isinstance(v, list | tuple) else CACHE_LIMITS


def _cache_put(key, value, scope=None):
	"""Store one compiled page. R4-05: bounded per scope (a profile's catalogue) and TTL window: at most
	``daybox_catalogue_cache_max_entries`` (default 400) pages and ``daybox_catalogue_cache_max_mb`` (default 256) MB; past either the
	page is served but not stored. The security counters do not live in this Redis (``security.counters``), so even a full
	cache cannot evict a lockout or a rate limit."""
	try:
		raw = json.dumps(value, separators=(",", ":"), default=str)
		if len(raw) > cint(frappe.conf.get("daybox_catalogue_cache_max_kb") or 8192) * 1024:
			return
		ttl = max(1, cint(frappe.conf.get("daybox_catalogue_cache_ttl_s") or 600))
		if scope:
			bucket = int(time.time() // ttl)
			nk, bk = (frappe.cache.make_key(f"daybox_catpage_{w}:{scope}:{bucket}") for w in ("n", "b"))
			n = frappe.cache.incrby(nk, 1)
			b = frappe.cache.incrby(bk, len(raw))
			if n == 1:
				frappe.cache.expire(nk, 2 * ttl)
			if b == len(raw):
				frappe.cache.expire(bk, 2 * ttl)
			if n > cint(frappe.conf.get("daybox_catalogue_cache_max_entries") or 400) or b > cint(
					frappe.conf.get("daybox_catalogue_cache_max_mb") or 256) * 1024 * 1024:
				return
		frappe.cache.set(key, raw, ex=ttl)
	except Exception:  # noqa: BLE001
		pass


def _conf_int(key, default):
	v = frappe.conf.get(key)
	return default if v is None else cint(v)


def _respond(out):
	"""The delta, gzip-compressed when the till asks for it (``Accept-Encoding: gzip``), the site allows it
	(``daybox_catalogue_gzip``, default 1) and the JSON is at least ``daybox_catalogue_gzip_min_kb`` (default 16) long
	(lane H1). The body is Frappe's own JSON response, byte for byte, compressed at ``daybox_catalogue_gzip_level``
	(default 1: about 8x smaller at a few ms a page; PERFORMANCE_ARCHITECTURE.md 4.14). A caller that does not ask (or an
	in-process call) gets the plain dict, as before."""
	req = getattr(frappe.local, "request", None)
	if req is None or not _conf_int("daybox_catalogue_gzip", 1):
		return out
	accept = (req.headers.get("Accept-Encoding") or "").lower()
	if "gzip" not in [a.split(";")[0].strip() for a in accept.split(",")]:
		return out
	import gzip

	from frappe.utils.response import as_json

	frappe.local.response["message"] = out
	resp = as_json()  # the response Frappe would send (status, logs, orjson body)
	raw = resp.get_data()
	if len(raw) < _conf_int("daybox_catalogue_gzip_min_kb", 16) * 1024:
		return resp
	resp.set_data(gzip.compress(raw, compresslevel=max(1, min(9, _conf_int("daybox_catalogue_gzip_level", 1))), mtime=0))
	resp.headers["Content-Encoding"] = "gzip"
	resp.headers["Vary"] = "Accept-Encoding"
	return resp


def _high_water(profile) -> str:
	"""The newest ``modified`` of everything a cursor can point into (indexed probes). It never moves back while the site
	lives: a delete adds a Deleted Document row. Only a restore from an older backup takes it back."""
	m = lambda sql, vals=(): frappe.db.sql(sql, vals)[0][0]  # noqa: E731
	vals = [m("select max(modified) from `tabItem`"),
		m("select max(modified) from `tabItem Price` where price_list = %s", (profile.selling_price_list,)),
		m("select max(modified) from `tabBin` where warehouse = %s", (profile.warehouse,)),
		# unfiltered: an upper bound of the tombstone stream on the `modified` index (the doctype filter cost ~4 ms a call)
		m("select max(modified) from `tabDeleted Document`"),
		m("select max(modified) from `tabItem Group`")]
	return max((_ts(v) for v in vals if v), default=EPOCH)


def _restored(cur, profile) -> bool:
	"""A cursor ahead of everything the server has, by more than ``daybox_catalogue_restore_slack_s`` (default 300): the
	site was restored from a backup older than what this till read (lane H1). Its catalogue and snapshot may hold rows the
	server no longer has, so it reloads. The slack absorbs a newest row whose ``modified`` was set back by hand; a restore
	to a backup taken less than the slack before the last change a till saw is not detected (reload by hand, RUNBOOK)."""
	if not _conf_int("daybox_catalogue_restore_check", 1):
		return False
	seen = max((cur[k][0] for k in STREAMS if isinstance(cur.get(k), list) and cur[k] and isinstance(cur[k][0], str)), default=EPOCH)
	slack = _ts(add_to_date(get_datetime(_high_water(profile)), seconds=max(0, _conf_int("daybox_catalogue_restore_slack_s", 300))))
	return seen > slack


def _overlap_from(cur):
	"""Where each stream is read from at the start of a round (lane H1): ``daybox_catalogue_overlap_s`` (default 120)
	before now, or the cursor if that is earlier. A row whose transaction set ``modified`` before the till read past it
	but committed after is read again here, as long as the transaction took less than the window minus the poll interval;
	the till applies a re-sent unchanged row as a no-op."""
	w = _conf_int("daybox_catalogue_overlap_s", 120)
	if w <= 0:
		return dict(cur)
	floor = _ts(add_to_date(now_datetime(), seconds=-w))
	out = dict(cur)
	for k in OVERLAP_STREAMS:
		if isinstance(cur.get(k), list) and cur[k] and floor < cur[k][0]:
			out[k] = [floor, ""]
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def catalogue_delta(cursor: str | None = None, limit: int = 500, price_list: str | None = None,
	pos_profile: str | None = None, terminal_id: str | None = None):
	"""Changed items, prices, stock and tombstones since ``cursor`` (null = first page)."""
	common.require_cashier()
	if limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, str)) or not str(limit).strip().isdigit()
			or not 1 <= int(str(limit).strip()) <= 2000):  # R4-05: a range, not a silent clamp of anything
		fail("ValidationFailed", "limit must be a whole number from 1 to 2000", reason="limit", minimum=1, maximum=2000)
	limit = int(str(limit).strip()) if limit is not None else 500
	if not pos_profile:
		pos_profile = frappe.db.get_value(
			"POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "pos_profile"
		)
	profile = common.profile_for_user(pos_profile)
	if price_list and price_list != profile.selling_price_list:
		fail("ValidationFailed", "Only the POS Profile price list can be read", reason="price_list_mismatch",
			profile_price_list=profile.selling_price_list)
	warehouse = profile.warehouse

	cur = _dec(cursor, profile.name)
	if cur == UNSIGNED:
		return {"meta": common.meta(), "items": [], "prices": [], "stock": [], "tombstones": [], "next_cursor": None,
			"has_more": False, "full_reload_required": True, "reason": "cursor_not_issued"}
	retention = cint(frappe.conf.get("daybox_tombstone_retention_days") or 30)
	if cur:
		age_days = (now_datetime() - datetime.fromisoformat(cur["iat"])).days
		if age_days > retention:
			fail("CursorTooOld", "Cursor is older than the tombstone retention; reload the catalogue",
				retention_days=retention)
	groups = sorted(common.expand_groups("Item Group", [r.item_group for r in profile.get("item_groups") or [] if r.item_group]))  # with descendants, as at sale (M1)
	scope = _scope_hash(profile, groups)
	if cur and cur.get("h") != scope:
		# the profile's scope changed (or the cursor predates the scope hash): the till restarts from a null cursor
		return {"meta": common.meta(), "items": [], "prices": [], "stock": [], "tombstones": [], "next_cursor": cursor,
			"has_more": False, "full_reload_required": True}
	if cur and cur.get("e") and _restored(cur, profile):  # round starts only: a restart from a snapshot, a head poll
		return {"meta": common.meta(), "items": [], "prices": [], "stock": [], "tombstones": [], "next_cursor": None,
			"has_more": False, "full_reload_required": True, "reason": "server_restored"}
	items_total = None
	if not cur:
		# a fresh load: how many items the profile's groups hold, so the till can say "n of N" while it loads (Mac G11)
		gw = (" where item_group in (" + ",".join(["%s"] * len(groups)) + ")") if groups else ""
		items_total = cint(frappe.db.sql(f"select count(*) from `tabItem`{gw}", tuple(groups))[0][0])
		# a fresh load needs no older tombstone (an item deleted and recreated must not be removed again) and no older group change
		cur = {"i": [EPOCH, ""], "p": [EPOCH, ""], "s": [EPOCH, ""], "g": _last_row("Item Group"),
			"t": _last_row("Deleted Document", " and deleted_doctype in (%s,%s,%s)", TOMBSTONE_DOCTYPES)}
		loading = True
	else:
		loading = bool(cur.get("L"))
	new = {"iat": now_datetime().isoformat(), "h": scope}
	# a round starts when the previous answer had nothing more ("e"): read each stream from the overlap window
	read = _overlap_from(cur) if cur.get("e") and not loading else cur

	# R4-05: only the till's usual page sizes are cached (any other size is served, uncached), so a caller cannot multiply the
	# entries by varying ``limit``
	use_cache = loading and bool(frappe.conf.get("daybox_catalogue_cache", 1)) and limit in _cache_limits()
	compiled, key = None, None
	if use_cache:
		from daybox_adapter.api import catcache

		fresh = catcache.page_tokens(profile)  # computed first: never newer than this request's snapshot
		key = frappe.cache.make_key("daybox_catpage:" + common.sha_hex(json.dumps(
			[frappe.local.site, scope, limit, cur["i"], cur["p"], cur["t"], cur["g"], fresh["catalogue"], fresh["rules"]])))
		compiled = _cache_get(key)
	if compiled is None:
		compiled = _compile_pages(profile, groups, read, limit)
		if use_cache and (compiled["more_i"] or not cursor):
			_cache_put(key, compiled, scope)
	new.update(compiled["pos"])

	bin_rows, more_s = _page("Bin", "name, item_code, warehouse, actual_qty, reserved_qty, projected_qty, modified",
		read["s"], limit, " and warehouse = %s", (warehouse,))
	stock = [
		{"item_code": r.item_code, "warehouse": r.warehouse, "actual_qty": flt(r.actual_qty),
		 "reserved_qty": flt(r.reserved_qty), "available_qty": flt(r.actual_qty) - flt(r.reserved_qty),
		 "modified": _iso(r.modified)}
		for r in bin_rows
	]
	new["s"] = [_ts(bin_rows[-1].modified), bin_rows[-1].name] if bin_rows else read["s"]
	more = {"i": compiled["more_i"], "p": compiled["more_p"], "s": more_s, "t": compiled["more_t"], "g": compiled["more_g"]}
	if read is not cur:
		# a finished stream never moves back behind its cursor (the window rows before it were re-sent, not new); one with
		# more continues from its last row, so no row between the window and the cursor is skipped
		for k in STREAMS:
			if not more[k] and isinstance(cur.get(k), list):
				new[k] = max(new[k], cur[k])
	if compiled["more_i"] or more_s:
		new["L"] = 1  # still loading the backlog: the next page may come from the page cache
	has_more = any(more.values())
	if not has_more:
		new["e"] = 1  # the next request starts a new round (overlap window)

	out = {
		"meta": common.meta(),
		"items": compiled["items"],
		"prices": compiled["prices"],
		"stock": stock,
		"tombstones": compiled["tombstones"],
		"next_cursor": sign_cursor(new, profile.name),
		"has_more": bool(has_more),
		"full_reload_required": compiled["full_reload"],
	}
	if items_total is not None:
		out["items_total"] = items_total  # first page of a fresh load only
	return _respond(out)


# ---- lookup_item, stock_availability, catalogue_reconcile -------------------------------------


def _profile_for(pos_profile):
	if not pos_profile:
		pos_profile = frappe.db.get_value(
			"POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "pos_profile"
		)
	return common.profile_for_user(pos_profile)


def _like(term: str) -> str:
	return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# lookup_item's ranking (exact code, exact barcode, code prefix, name prefix, then by name; the code breaks ties so the
# order is the same whatever plan MariaDB picks)
_LOOKUP_RANK = ("group by i.name order by (i.name = %s) desc, max(b.barcode = %s) desc, (i.name like %s) desc, "
	"(i.item_name like %s) desc, i.item_name, i.name limit %s")
# past this many candidates the restricted ranking is no cheaper than the plain query (measured at 45k items: 1,000
# candidates ranked in ~180 ms, the plain query ~170 ms; docs/research/perf/h1/RESULTS.md)
_LOOKUP_MAX_CANDIDATES = 400


def _lookup_ranked(where, vals, term, prefix, cap):
	return frappe.db.sql_list("select i.name from `tabItem` i left join `tabItem Barcode` b on b.parent = i.name where "
		+ where + " " + _LOOKUP_RANK, (*vals, term, term, prefix, prefix, cap))


_TEXT_INDEX: dict = {}  # site -> (version key, [(name, lower-cased text or None)]), per worker process


def _text_index():
	"""Every Item's searchable text for lookup_item (code, name, barcodes; lower-cased, fields joined by NUL), kept in this
	worker's memory and rebuilt when the catalogue counter or the newest Item ``modified`` moves. A row with
	any non-ASCII or non-printable character keeps None: the collation (accent and case folding beyond ASCII) decides
	those in SQL, so the candidates are always a superset of what LIKE matches."""
	from daybox_adapter.api import catcache

	# indexed probes only (a count(*) or the child table's max(modified) is a scan): a delete bumps the counter, a barcode
	# saved with its Item moves the Item's `modified`
	key = (catcache._counter(), frappe.db.sql("select max(modified) from `tabItem`")[0][0])
	site = frappe.local.site
	hit = _TEXT_INDEX.get(site)
	if hit and hit[0] == key:
		_TEXT_INDEX[site] = _TEXT_INDEX.pop(site)  # most recently used last
		return hit[1]
	_TEXT_INDEX.pop(site, None)
	# R4-12: a worker of a multi-site bench keeps the indexes of its last few sites only (least recently used goes first)
	while len(_TEXT_INDEX) >= max(1, _conf_int("daybox_lookup_index_sites", 4)):
		_TEXT_INDEX.pop(next(iter(_TEXT_INDEX)))
	bcs = {}
	for parent, bc in frappe.db.sql("select parent, barcode from `tabItem Barcode` where barcode is not null"):
		bcs.setdefault(parent, []).append(bc)
	rows = []
	for name, item_name in frappe.db.sql("select name, item_name from `tabItem`"):
		text = "\0".join([name or "", item_name or "", *bcs.get(name, [])])
		rows.append((name, text.lower() if text.isascii() and all(c == "\0" or " " <= c <= "~" for c in text) else None))
	_TEXT_INDEX[site] = (key, rows)
	return rows


def _lookup_fast(term, like, prefix, cap):
	"""lookup_item's text search without scanning every Item row in SQL (lane H1, ``daybox_lookup_fast``, default 1).
	Returns exactly what the plain query returns, or None to run it:

	1. Rows with an exact or prefix code, a prefix name or an exact barcode outrank every row that only contains the term.
	   They come from index ranges (primary key, ``item_name``, ``barcode``); when there are ``cap`` of them, the top
	   ``cap`` of the full ranking are among them.
	2. Otherwise, for a printable-ASCII term, the worker's cached text index (``_text_index``) names the candidates: every
	   row whose text holds the term case-insensitively, plus every row the collation must decide (non-ASCII text).

	Either way the final order comes from the same ranking query, restricted to the candidates (a superset of its rows).
	Too many candidates (a one-letter term) runs the plain query."""
	n = _LOOKUP_MAX_CANDIDATES + 1  # past this the plain query runs: no point reading more
	top = set(frappe.db.sql_list("select name from `tabItem` where name like %s limit %s", (prefix, n)))
	top.update(frappe.db.sql_list("select name from `tabItem` where item_name like %s limit %s", (prefix, n)))
	top.update(frappe.db.sql_list("select parent from `tabItem Barcode` where barcode = %s limit %s", (term, n)))
	contains = "(i.name like %s or i.item_name like %s or b.barcode like %s)"
	if len(top) > _LOOKUP_MAX_CANDIDATES:
		return None
	if len(top) >= cap:
		cand = top
	elif all(" " <= c <= "~" for c in term):
		t = term.lower()
		cand = set(top)
		cand.update(name for name, text in _text_index() if text is None or t in text)
	else:
		return None
	if not cand:
		return []
	if len(cand) > _LOOKUP_MAX_CANDIDATES:
		return None
	cand = sorted(cand)
	return _lookup_ranked(f"{contains} and i.name in ({','.join(['%s'] * len(cand))})", (like, like, like, *cand), term, prefix, cap)


def _price_record(item_code, uom, profile):
	today = nowdate()  # the site's date (System Settings time zone), as ERPNext dates an Item Price; never MariaDB's curdate()
	row = frappe.db.sql(
		"select item_code, price_list, uom, currency, price_list_rate, valid_from, valid_upto, customer, batch_no, modified "
		"from `tabItem Price` where item_code=%s and price_list=%s and selling=1 and (uom=%s or uom is null or uom='') "
		"and (valid_from is null or valid_from <= %s) and (valid_upto is null or valid_upto >= %s) "
		"and (customer is null or customer='') order by (uom=%s) desc, valid_from desc, modified desc limit 1",
		(item_code, profile.selling_price_list, uom, today, today, uom), as_dict=True)
	if not row:
		return None
	r = row[0]
	return {"item_code": r.item_code, "price_list": r.price_list, "uom": r.uom, "currency": r.currency,
		"price_minor": common.to_minor(r.price_list_rate), "valid_from": str(r.valid_from) if r.valid_from else None,
		"valid_upto": str(r.valid_upto) if r.valid_upto else None, "customer": r.customer, "batch_no": r.batch_no,
		"modified": _iso(r.modified)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def lookup_item(term: str, kind: str | None = None, limit: int = 20, pos_profile: str | None = None):
	"""DBX-11: barcode (exact: Item Barcode, item code, Batch, Serial No) and search (name, code, barcode,
	ranked exact > prefix > contains) for items missing from the local catalogue. Profile item groups
	apply; a match on a template or non-sales item is reported as ``not_an_item`` instead of a hit."""
	common.require_cashier()
	if not isinstance(term, str) or not term.strip() or len(term) > 140:
		fail("ValidationFailed", "term is required (at most 140 characters)", reason="term")
	if kind not in (None, "barcode", "search"):
		fail("ValidationFailed", "kind must be barcode or search", reason="kind")
	term = term.strip()
	limit = max(1, min(common.minor(limit, "limit", minimum=1), 100))
	profile = _profile_for(pos_profile)
	groups = sorted(common.expand_groups("Item Group", [r.item_group for r in profile.get("item_groups") or [] if r.item_group])) if profile.get("item_groups") else []
	hits, matched, not_an_item = [], {}, False

	def add(code, **extra):
		if code not in matched:
			matched[code] = extra

	if kind in (None, "barcode"):
		for r in frappe.db.sql("select parent, uom, barcode from `tabItem Barcode` where barcode=%s limit 10", (term,), as_dict=True):
			add(r.parent, matched_barcode=r.barcode, matched_uom=r.uom)
		if frappe.db.exists("Item", term):
			add(term)
		batch = frappe.db.get_value("Batch", term, "item")
		if batch:
			add(batch, batch_no=term)
		serial = frappe.db.get_value("Serial No", term, "item_code")
		if serial:
			add(serial, serial_no=term)
	if kind == "search" or (kind is None and not matched):
		from daybox_adapter.api import posfields

		# POS Settings.pos_search_fields: validated Item columns (meta + has_column), so safe to name in SQL
		extra_cols = [f["fieldname"] for f in posfields.search_fields()]
		extra_where = "".join(f" or i.`{c}` like %s" for c in extra_cols)
		like, prefix = _like(term), term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
		ranked = None
		if _conf_int("daybox_lookup_fast", 1) and not extra_cols:
			ranked = _lookup_fast(term, like, prefix, limit * 3)
		if ranked is None:
			ranked = _lookup_ranked("(i.name like %s or i.item_name like %s or b.barcode like %s" + extra_where + ")",
				(like, like, like, *([like] * len(extra_cols))), term, prefix, limit * 3)
		for name in ranked:
			add(name)
	if matched:
		rows = frappe.db.sql(f"select {ITEM_FIELDS} from `tabItem` where name in ({','.join(['%s'] * len(matched))})",
			tuple(matched), as_dict=True)
		by_name = {r.name: r for r in rows}
		ok = []
		for code in matched:
			r = by_name.get(code)
			if not r:
				continue
			if r.has_variants or not r.is_sales_item:
				not_an_item = True
				continue
			if r.disabled or (groups and r.item_group not in groups):
				continue
			ok.append(r)
		for rec, r in zip(build_item_records(ok), ok, strict=True):
			x = matched[r.name]
			hits.append({"item": rec, "matched_barcode": x.get("matched_barcode"), "matched_uom": x.get("matched_uom"),
				"batch_no": x.get("batch_no"), "serial_no": x.get("serial_no"),
				"price": _price_record(r.name, x.get("matched_uom") or r.sales_uom or r.stock_uom, profile),
				"qty_hint": 1.0})
	return {"meta": common.meta(), "hits": hits[:limit], "not_an_item": bool(not_an_item and not hits)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def stock_availability(items=None, pos_profile: str | None = None):
	"""DBX-16 advisory stock: Bin of the profile warehouse (a client warehouse is validated against the
	profile's), available = actual - POS-reserved (always 0 in Sales Invoice mode)."""
	common.require_cashier()
	items = common.parse(items)
	if not isinstance(items, list) or not items or len(items) > 200:
		fail("ValidationFailed", "items must be a list of 1 to 200 entries", reason="items")
	profile = _profile_for(pos_profile)
	from daybox_adapter.api.cartbuild import negative_allowed

	rows = []
	for it in items:
		if not isinstance(it, dict) or not it.get("item_code"):
			fail("ValidationFailed", "each entry needs item_code", reason="items")
		code = it["item_code"]
		wh = it.get("warehouse") or profile.warehouse
		if wh != profile.warehouse:
			fail("ValidationFailed", "warehouse is set by the POS Profile", reason="warehouse", profile_warehouse=profile.warehouse)
		meta = frappe.db.get_value("Item", code, ["is_stock_item"], as_dict=True)
		if not meta:
			fail("ItemNotFound", f"Item {code} not found", item_code=code)
		bin_ = frappe.db.get_value("Bin", {"item_code": code, "warehouse": wh}, ["actual_qty", "reserved_qty"], as_dict=True)
		actual = flt(bin_.actual_qty) if bin_ else 0.0
		reserved = 0.0
		try:
			from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_pos_reserved_qty

			reserved = flt(get_pos_reserved_qty(code, wh))
		except Exception:  # noqa: BLE001  POS Invoice reservation is not a thing in Sales Invoice mode
			reserved = 0.0
		available = actual - reserved
		negative_global = negative_allowed(code)
		want = flt(it["qty"]) if it.get("qty") is not None else None
		rows.append({"item_code": code, "warehouse": wh, "actual_qty": actual, "reserved_pos_qty": reserved,
			"available_qty": available, "is_stock_item": bool(meta.is_stock_item), "negative_allowed": negative_global,
			"sufficient": (not meta.is_stock_item) or negative_global or want is None or available >= want})
	return {"meta": common.meta(), "rows": rows, "advisory": True}


def _bucket_hashes(profile, prefix_len):
	"""{prefix: (count, hash)} over Items in the profile's scope, with their selling prices of the profile
	price list. Hash = sha256 of count, the sum and the xor of crc32(name|modified) rows (order free)."""
	groups = sorted(common.expand_groups("Item Group", [r.item_group for r in profile.get("item_groups") or [] if r.item_group])) if profile.get("item_groups") else []
	where, vals = "", []
	if groups:
		where, vals = " and item_group in (" + ",".join(["%s"] * len(groups)) + ")", list(groups)
	agg = {}
	for r in frappe.db.sql(
		f"select left(name, %s) p, count(*) c, sum(crc32(concat(name,'|',date_format(modified,'%%Y-%%m-%%d %%H:%%i:%%s.%%f')))) s, "
		f"bit_xor(crc32(concat(name,'|',date_format(modified,'%%Y-%%m-%%d %%H:%%i:%%s.%%f')))) x from `tabItem` where 1=1 {where} group by p",
		[prefix_len, *vals], as_dict=True):
		agg[r.p] = [cint(r.c), cint(r.s), cint(r.x)]
	for r in frappe.db.sql(
		"select left(item_code, %s) p, count(*) c, sum(crc32(concat(name,'|',date_format(modified,'%%Y-%%m-%%d %%H:%%i:%%s.%%f')))) s, "
		"bit_xor(crc32(concat(name,'|',date_format(modified,'%%Y-%%m-%%d %%H:%%i:%%s.%%f')))) x from `tabItem Price` "
		"where price_list=%s and selling=1 and (customer is null or customer = '') group by p", (prefix_len, profile.selling_price_list), as_dict=True):
		a = agg.setdefault(r.p, [0, 0, 0])
		a[0] += cint(r.c)
		a[1] += cint(r.s)
		a[2] ^= cint(r.x)
	return {p: (v[0], common.sha_hex(f"{v[0]}:{v[1]}:{v[2]}")[:16]) for p, v in agg.items()}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def catalogue_reconcile(mode: str, buckets=None, bucket_prefix_len: int = 2, keys=None, pos_profile: str | None = None):
	"""DBX-10: repair a drifted local catalogue without a full reload.

	``buckets``: the client sends (prefix, count, hash) per item-code prefix; the server returns the
	prefixes whose count or hash differs (or that exist on one side only) and the items and prices of
	those prefixes. ``keys``: the client sends item codes; the server returns the records it has and
	``missing_on_server`` for codes that no longer exist (deleted or out of scope). The server's own
	buckets are always returned so a client can seed its baseline."""
	common.require_cashier()
	if mode not in ("buckets", "keys"):
		fail("ValidationFailed", "mode must be buckets or keys", reason="mode")
	profile = _profile_for(pos_profile)
	plen = max(1, min(common.minor(bucket_prefix_len, "bucket_prefix_len", minimum=1), 8))
	common.end_snapshot()
	server = _bucket_hashes(profile, plen)
	total = sum(c for c, _ in server.values())
	out = {"meta": common.meta(), "server_total": cint(frappe.db.count("Item")), "mismatched_prefixes": [], "items": [],
		"prices": [], "missing_on_server": [],
		"buckets": [{"prefix": p, "count": c, "hash": h} for p, (c, h) in sorted(server.items())]}
	del total
	cap = 2000
	if mode == "buckets":
		b = common.parse(buckets) or []
		if not isinstance(b, list):
			fail("ValidationFailed", "buckets must be a list", reason="buckets")
		client = {}
		for x in b:
			if not isinstance(x, dict) or not isinstance(x.get("prefix"), str):
				fail("ValidationFailed", "bucket needs prefix, count, hash", reason="buckets")
			client[x["prefix"]] = (cint(x.get("count")), str(x.get("hash") or ""))
		bscope = sorted(common.expand_groups("Item Group", [r.item_group for r in profile.get("item_groups") or [] if r.item_group]))
		bscope_sql = " and item_group in (" + ",".join(["%s"] * len(bscope)) + ")" if bscope else ""
		mism = sorted(p for p in set(server) | set(client) if server.get(p) != client.get(p))
		out["mismatched_prefixes"] = mism
		for p in mism:
			if len(out["items"]) >= cap:
				break
			rows = frappe.db.sql(f"select {ITEM_FIELDS} from `tabItem` where left(name, %s) = %s{bscope_sql} limit %s",
				(plen, p, *bscope, cap), as_dict=True)
			groups = {r.item_group for r in rows}
			del groups
			out["items"] += build_item_records(rows)
			for pr in frappe.db.sql(
				"select item_code, price_list, uom, currency, price_list_rate, valid_from, valid_upto, customer, batch_no, modified "
				"from `tabItem Price` where left(item_code, %s) = %s and price_list=%s and selling=1 and (customer is null or customer = '') limit %s",
				(plen, p, profile.selling_price_list, cap), as_dict=True):
				out["prices"].append({"item_code": pr.item_code, "price_list": pr.price_list, "uom": pr.uom, "currency": pr.currency,
					"price_minor": common.to_minor(pr.price_list_rate), "valid_from": str(pr.valid_from) if pr.valid_from else None,
					"valid_upto": str(pr.valid_upto) if pr.valid_upto else None, "customer": pr.customer, "batch_no": pr.batch_no,
					"modified": _iso(pr.modified)})
	else:
		ks = common.parse(keys) or []
		if not isinstance(ks, list) or len(ks) > cap or any(not isinstance(k, str) for k in ks):
			fail("ValidationFailed", f"keys must be a list of at most {cap} item codes", reason="keys")
		if ks:
			scope = sorted(common.expand_groups("Item Group", [r.item_group for r in profile.get("item_groups") or [] if r.item_group]))
			scope_sql = " and item_group in (" + ",".join(["%s"] * len(scope)) + ")" if scope else ""  # out of scope reads as missing
			rows = frappe.db.sql(f"select {ITEM_FIELDS} from `tabItem` where name in ({','.join(['%s'] * len(ks))}){scope_sql}",
				(*ks, *scope), as_dict=True)
			found = {r.name for r in rows}
			out["missing_on_server"] = sorted(set(ks) - found)
			out["items"] = build_item_records(rows)
			for pr in frappe.db.sql(
				f"select item_code, price_list, uom, currency, price_list_rate, valid_from, valid_upto, customer, batch_no, modified "
				f"from `tabItem Price` where item_code in ({','.join(['%s'] * len(found))}) and price_list=%s and selling=1 "
				"and (customer is null or customer = '')", (*sorted(found), profile.selling_price_list), as_dict=True) if found else []:
				out["prices"].append({"item_code": pr.item_code, "price_list": pr.price_list, "uom": pr.uom, "currency": pr.currency,
					"price_minor": common.to_minor(pr.price_list_rate), "valid_from": str(pr.valid_from) if pr.valid_from else None,
					"valid_upto": str(pr.valid_upto) if pr.valid_upto else None, "customer": pr.customer, "batch_no": pr.batch_no,
					"modified": _iso(pr.modified)})
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def serial_autofill(item_code: str, qty=1, batch_no: str | None = None, exclude=None, pos_profile: str | None = None):
	"""Matrix #49: up to ``qty`` Active serials of the item in the profile warehouse, oldest first, skipping ``exclude`` and
	serials reserved on a parked bill or another till's draft invoice. Returns ``{serial_nos, available}``."""
	from daybox_adapter.api import cartbuild

	common.require_cashier()
	if not isinstance(item_code, str) or not frappe.db.exists("Item", item_code):
		fail("ItemNotFound", f"Item {item_code} not found", item_code=item_code)
	if not frappe.db.get_value("Item", item_code, "has_serial_no"):
		fail("ValidationFailed", f"Item {item_code} is not serialised", reason="not_serial", item_code=item_code)
	n = int(common.number(qty, "qty", minimum=0, maximum=1000, exclusive_min=True))
	exclude = common.parse(exclude) or []
	if not isinstance(exclude, list) or any(not isinstance(x, str) for x in exclude):
		fail("ValidationFailed", "exclude must be a list of serial numbers", reason="exclude")
	profile = _profile_for(pos_profile)
	filters = {"item_code": item_code, "status": "Active", "warehouse": profile.warehouse}
	if batch_no:
		filters["batch_no"] = batch_no
	skip = set(exclude)
	picked, total, start = [], 0, 0
	while True:
		rows = frappe.get_all("Serial No", filters=filters, pluck="name", order_by="creation asc, name asc", limit_start=start, limit_page_length=200)
		if not rows:
			break
		start += len(rows)
		cand = [r for r in rows if r not in skip]
		held = cartbuild.reserved_serials(cand)
		for r in cand:
			if r not in held:
				total += 1
				if len(picked) < n:
					picked.append(r)
	return {"meta": common.meta(), "serial_nos": picked, "available": total}


# ---- catalogue_version, cart_validate (speed layer) ----------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def catalogue_version(pos_profile: str | None = None):
	"""Three change tokens of the till's catalogue (items and prices, stock, pricing rules) and the poll interval.
	A client polls this and calls catalogue_delta only when a token moved."""
	common.require_cashier()
	from daybox_adapter.api import catcache

	profile = _profile_for(pos_profile)
	t = catcache.tokens(profile)
	return {"meta": common.meta(), "catalogue_token": t["catalogue"], "stock_token": t["stock"], "rules_token": t["rules"],
		"tax_token": t["tax"], "wait": bool(_conf_int("daybox_catalogue_wait", 0)),
		"poll_after_s": cint(frappe.conf.get("daybox_catalogue_poll_s") or 30)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def catalogue_wait(catalogue_token: str | None = None, stock_token: str | None = None, rules_token: str | None = None,
	timeout_s: int = 20, pos_profile: str | None = None):
	"""Long-poll for a catalogue change (lane H1, off unless ``daybox_catalogue_wait`` is set): answers as soon as one of
	the three tokens differs from the ones sent, or after ``timeout_s`` (capped by ``daybox_catalogue_wait_max_s``,
	default 25). A doc event's bump publishes on redis after its commit, so a waiting till hears of a saved Item or Item
	Price in about a second; stock (Bin rows, no doc event) is re-checked every second through the token micro-cache.
	Each waiting till holds one web worker for the wait: size the workers before switching it on (async gevent workers are the
	right kind for a long-poll). Off, it answers at once with ``enabled: false`` and the till keeps polling ``catalogue_version``.

	R4-04: one wait per till at a time and at most ``daybox_catalogue_wait_max_concurrent`` (default 4) across the site; a wait
	past either answers at once with ``enabled: false`` (``reason: busy``), so the till falls back to polling and no caller can
	hold every worker. The method is rate limited (``security.RATE_LIMITS``) and the hold is capped (``daybox_catalogue_wait_max_s``,
	never above 55 s)."""
	common.require_cashier()
	from daybox_adapter.api import catcache

	profile = _profile_for(pos_profile)
	enabled = bool(_conf_int("daybox_catalogue_wait", 0))
	timeout = max(0, min(cint(timeout_s), _conf_int("daybox_catalogue_wait_max_s", 25), 55))
	known = (catalogue_token or "", stock_token or "", rules_token or "")
	t0 = time.monotonic()

	def look():
		common.end_snapshot()  # REPEATABLE READ: a fresh snapshot sees what committed since the last look
		t = catcache.tokens(profile)
		return t, (t["catalogue"], t["stock"], t["rules"]) != known

	t, changed = look()
	slot = None
	if enabled and not changed and timeout:
		slot = _wait_slot(timeout)
		if slot is None:
			return {"meta": common.meta(), "enabled": False, "reason": "busy", "changed": False, "catalogue_token": t["catalogue"],
				"stock_token": t["stock"], "rules_token": t["rules"], "waited_ms": int((time.monotonic() - t0) * 1000)}
	if slot is not None:
		out = {"t": t}
		try:
			changed = _hold(look, timeout, t0, changed, out)
		finally:
			_free_slot(slot)
		t = out["t"]
	return {"meta": common.meta(), "enabled": enabled, "changed": bool(changed), "catalogue_token": t["catalogue"],
		"stock_token": t["stock"], "rules_token": t["rules"], "waited_ms": int((time.monotonic() - t0) * 1000)}


WAIT_SITE_KEY = "dbx:catwait:site"


def _wait_slot(timeout):
	"""Take a long-poll slot: this till's own (``SET NX`` with a TTL past the hold) and one of the site's (a sorted set of
	expiry times: a worker that died leaves a slot that expires by itself). None when either is taken, or when the counter
	Redis cannot be reached (the wait is then refused, never unbounded)."""
	import secrets as _secrets

	from daybox_adapter.api import identity, security

	try:
		store = security.counters()
		row = identity.require_session()
		who = (row.get("name") if row else None) or frappe.session.user
		mine = security._k(f"dbx:catwait:till:{who}")
		token = _secrets.token_hex(8)
		if not store.set(mine, token, nx=True, ex=int(timeout) + 10):
			return None
		site = security._k(WAIT_SITE_KEY)
		now = time.time()
		store.zremrangebyscore(site, "-inf", now)
		store.zadd(site, {token: now + timeout + 10})
		store.expire(site, int(timeout) + 60)
		if store.zcard(site) > max(1, _conf_int("daybox_catalogue_wait_max_concurrent", 4)):
			store.zrem(site, token)
			store.delete(mine)
			return None
		return (mine, site, token)
	except Exception:  # noqa: BLE001
		return None


def _free_slot(slot):
	from daybox_adapter.api import security

	mine, site, token = slot
	try:
		store = security.counters()
		store.zrem(site, token)
		store.delete(mine)
	except Exception:  # noqa: BLE001  the TTLs free the slots
		pass


def _hold(look, timeout, t0, changed, out):
	"""The wait itself: a pub/sub message or the once-a-second look, until a token moves or the time is up."""
	ps = None
	try:
		ps = frappe.cache.pubsub(ignore_subscribe_messages=True)
		from daybox_adapter.api import catcache

		ps.subscribe(catcache.channel())
	except Exception:  # noqa: BLE001  no pub/sub: the once-a-second look still answers
		ps = None
	try:
		while not changed:
			left = timeout - (time.monotonic() - t0)
			if left <= 0:
				break
			step = min(left, 1.0)
			try:
				if ps is None or ps.get_message(timeout=step) is None:
					if ps is None:
						time.sleep(step)
			except Exception:  # noqa: BLE001
				ps = None
			out["t"], changed = look()
	finally:
		if ps is not None:
			try:
				ps.close()
			except Exception:  # noqa: BLE001
				pass
	return changed


def _money_text(minor) -> str:
	return f"{common.to_money(minor):.{common.precision()}f}"


def _pick_price(rows, uom, customer):
	"""The row ERPNext's get_item_price picks for ``uom`` among the item's rows (``uom`` in ('', uom), the latest
	valid_from first, then the row in that UOM); a customer row of the same list wins."""
	def best(cands):
		cands = [r for r in cands if r.uom == uom or not r.uom]
		cands.sort(key=lambda r: (str(r.valid_from or ""), r.uom == uom, str(r.modified)), reverse=True)
		return cands[0] if cands else None

	if customer:
		hit = best([r for r in rows if r.customer == customer])
		if hit:
			return hit
	return best([r for r in rows if not r.customer])


def _uom_price_minor(rows, uom, stock_uom, factor, customer, not_uom_dependent):
	"""R5 M2: the list price of one ``uom`` as ERPNext's get_price_list_rate_for computes it. A row in that UOM is the
	price as it is; a row without a UOM (or, with no row for ``uom``, the stock-UOM row) is multiplied by the conversion
	factor, unless the price list is "not UOM dependent". The product is rounded as ERPNext rounds price_list_rate
	(``flt`` to the currency precision with the site's rounding method), then taken to minor units. Before, a row
	without a UOM was taken as the price of a Box, and a Box of 12 at 9.99 a unit was "changed from 119.88 to 9.99"."""
	hit = _pick_price(rows, uom, customer)
	if not hit and uom != stock_uom:
		hit = _pick_price(rows, stock_uom, customer)
	if not hit:
		return None
	rate = flt(hit.price_list_rate)
	if (hit.uom or "") == uom or not_uom_dependent:
		return common.to_minor(rate)
	return common.to_minor(flt(rate * flt(factor), common.precision()))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def cart_validate(lines=None, pos_profile: str | None = None, customer: str | None = None, catalogue_token: str | None = None):
	"""Pre-checkout check of a cart against the live catalogue: reports per-line issues (never fails on a business
	problem), batch queried. ``ok`` is false when any issue is blocking."""
	common.require_cashier()
	from daybox_adapter.api import cartbuild, catcache

	lines = common.parse(lines)
	if not isinstance(lines, list) or not lines:
		fail("ValidationFailed", "lines must be a non-empty list", reason="empty_cart")
	if len(lines) > cartbuild.MAX_LINES:
		fail("ValidationFailed", f"at most {cartbuild.MAX_LINES} lines", reason="too_many_lines")
	for key, val in (("customer", customer), ("catalogue_token", catalogue_token)):
		if val is not None and not isinstance(val, str):
			fail("ValidationFailed", f"{key} must be text", reason=key)
	clean = []
	for ln in lines:
		if not isinstance(ln, dict):
			fail("ValidationFailed", "line must be an object", reason="malformed")
		code = ln.get("item_code")
		if not isinstance(code, str) or not code:
			fail("ValidationFailed", "each line needs an item_code", reason="item_code")
		uom = ln.get("uom")
		if uom is not None and not isinstance(uom, str):
			fail("ValidationFailed", "uom must be text", reason="uom")
		qty = common.number(ln.get("qty"), "qty", minimum=0, maximum=cartbuild.max_qty(), exclusive_min=True)
		lr = common.minor(ln["list_rate_minor"], "list_rate_minor") if ln.get("list_rate_minor") is not None else None
		clean.append({"line_id": ln.get("line_id"), "item_code": code, "qty": qty, "uom": uom or None, "list_rate_minor": lr})
	profile = _profile_for(pos_profile)
	customer_ignored = False
	if customer:
		from daybox_adapter.api import customer as customer_mod

		if not customer_mod.in_scope(customer, profile):  # R4-07: only a customer this till may serve has its prices read
			customer, customer_ignored = None, True
	token = catcache.tokens(profile)["catalogue"]
	not_uom_dependent = bool(cint(frappe.get_cached_value("Price List", profile.selling_price_list, "price_not_uom_dependent")))
	codes = sorted({c["item_code"] for c in clean})
	marks = ",".join(["%s"] * len(codes))
	items = {r.name: r for r in frappe.db.sql(
		f"select name, disabled, is_sales_item, has_variants, is_stock_item, item_group, stock_uom, sales_uom from `tabItem` where name in ({marks})",
		codes, as_dict=True)}
	conv = {}
	for r in frappe.db.sql(f"select parent, uom, conversion_factor from `tabUOM Conversion Detail` where parent in ({marks})", codes, as_dict=True):
		conv.setdefault(r.parent, {})[r.uom] = flt(r.conversion_factor)
	prices = {}
	today = nowdate()  # the site's date, not MariaDB's curdate() (the database may run in another time zone)
	for r in frappe.db.sql(
		f"select item_code, uom, price_list_rate, valid_from, customer, modified from `tabItem Price` where item_code in ({marks}) "
		"and price_list=%s and selling=1 and (valid_from is null or valid_from <= %s) and (valid_upto is null or valid_upto >= %s) "
		"and (customer is null or customer='' or customer=%s)", (*codes, profile.selling_price_list, today, today, customer or ""),
		as_dict=True):
		prices.setdefault(r.item_code, []).append(r)
	bins = {r.item_code: flt(r.actual_qty) for r in frappe.db.sql(
		f"select item_code, actual_qty from `tabBin` where warehouse=%s and item_code in ({marks})", (profile.warehouse, *codes), as_dict=True)}
	groups = cartbuild.profile_item_groups(profile)
	neg = {}
	asked = {}  # stock-uom qty already requested per item by earlier lines of this cart
	out = []
	for c in clean:
		code, issues = c["item_code"], []

		def add(kind, blocking, message, **details):
			issues.append({"code": kind, "blocking": blocking, "message": message, **details})

		it = items.get(code)
		if not it:
			add("item_not_found", True, f"Item {code} was not found")
			out.append({"line_id": c["line_id"], "item_code": code, "issues": issues})
			continue
		if it.disabled:
			add("item_disabled", True, f"{code} is disabled")
		if it.has_variants or not it.is_sales_item:
			add("not_sellable", True, f"{code} cannot be sold")
		if groups and it.item_group not in groups:
			add("out_of_scope", True, f"{code} is not sold at this till", item_group=it.item_group)
		stock_uom = it.stock_uom
		factors = conv.get(code, {})
		uom = c["uom"] or it.sales_uom or stock_uom
		factor = 1.0
		if uom != stock_uom:
			if uom in factors and factors[uom]:
				factor = factors[uom]
			elif c["uom"]:
				add("uom_invalid", True, f"{uom} is not a unit of {code}", uom=uom)
		server_minor = _uom_price_minor(prices.get(code, []), uom, stock_uom, factor, customer, not_uom_dependent)
		if server_minor is None:
			add("no_price", True, f"{code} has no price in {profile.selling_price_list}", price_list=profile.selling_price_list)
		elif c["list_rate_minor"] is not None and c["list_rate_minor"] != server_minor:
			# blocking: submit_sale refuses a drifted list price (TotalsMismatch with price_drift); say why before it does
			add("price_changed", True, f"Price changed from {_money_text(c['list_rate_minor'])} to {_money_text(server_minor)}",
				client_minor=c["list_rate_minor"], server_minor=server_minor)
		if it.is_stock_item and not it.disabled:
			need = c["qty"] * factor
			available = bins.get(code, 0.0) - asked.get(code, 0.0)
			asked[code] = asked.get(code, 0.0) + need
			if available + 1e-9 < need:
				if code not in neg:
					neg[code] = cartbuild.negative_allowed(code)
				add("stock_short", not neg[code], f"Only {flt(max(available, 0.0), 3):g} of {code} in stock",
					available=max(available, 0.0), requested=need)
		out.append({"line_id": c["line_id"], "item_code": code, "issues": issues})
	return {"meta": common.meta(), "ok": not any(i["blocking"] for ln in out for i in ln["issues"]), "catalogue_token": token,
		"stale": bool(catalogue_token and catalogue_token != token), "lines": out,
		**({"customer_ignored": True} if customer_ignored else {})}
