# SPDX-License-Identifier: GPL-3.0-only
"""Build an unsaved Sales Invoice from a wire cart (shared by submit_sale, price_preview, bill_preview).

Everything the client could steer is taken from the POS Profile or validated against it first (review
B2): warehouse, customer, price list, discount basis. ``elevated`` wraps only the native calls that
check user permissions (``set_missing_values`` and the insert), not the whole build.
"""

import frappe
from frappe.utils import cint, flt, nowdate

from daybox_adapter.api import attribution, barcode, common
from daybox_adapter.api.errors import fail

SI = "Sales Invoice"
MAX_LINES = 500


def require_stock_profile(profile):
	"""Review H7: update_stock=0 posts GL without stock ledger, drifting stock and COGS silently."""
	if not cint(profile.update_stock):
		fail("ValidationFailed", f"POS Profile {profile.name} has update_stock off; DayBox needs it on",
			reason="update_stock", pos_profile=profile.name)


def _pct(key, default, profile=None):
	from daybox_adapter.api import limits

	return flt(limits.get(key.removeprefix("daybox_"), default, profile))


# Documented defaults, each a site config key a tenant sets (review D6): a cashier may give up to 10% on a line and 10% on the
# bill without anyone's approval; a supervisor approving on another cashier's shift may go up to 50%. The supervisor ceiling
# is never lower than the cashier caps (a ceiling of 0 therefore means "no more than the cashier caps").
CASHIER_LINE_DEFAULT = 10
CASHIER_BILL_DEFAULT = 10
SUPERVISOR_DISCOUNT_DEFAULT = 50


def max_line_pct(profile=None) -> float:
	"""Cashier cap on a line discount, percent (site config ``daybox_max_line_discount_pct``, default 10)."""
	return _pct("daybox_max_line_discount_pct", CASHIER_LINE_DEFAULT, profile)


def max_bill_pct(profile=None) -> float:
	"""Cashier cap on a bill discount, percent (``daybox_max_bill_discount_pct``, default 10)."""
	return _pct("daybox_max_bill_discount_pct", CASHIER_BILL_DEFAULT, profile)


def supervisor_pct(profile=None) -> float:
	"""Ceiling of any discount a supervisor may approve, percent (``daybox_supervisor_max_discount_pct``, default 50, never
	below the larger cashier cap). Above a cashier cap the approval must come from a second supervisor (N2), so the default
	has to leave room above the caps for that rule to apply out of the box."""
	return max(_pct("daybox_supervisor_max_discount_pct", SUPERVISOR_DISCOUNT_DEFAULT, profile), max_line_pct(profile), max_bill_pct(profile))


def max_qty() -> float:
	return flt(frappe.conf.get("daybox_max_qty") or 100000)


def profile_item_groups(profile) -> set:
	groups = [r.item_group for r in profile.get("item_groups") or [] if r.item_group]
	return common.expand_groups("Item Group", groups) if groups else set()


def _like_escape(s: str) -> str:
	return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def lock_serials(serials, timeout=10):
	"""Per-serial named locks (``GET_LOCK``), sorted so two callers never deadlock, held until this transaction commits or
	rolls back: the reservation check and the insert of the sale or parked bill happen under them (review finding 2). A request
	takes all of its serials in this one call (``check_lines`` collects them first, review finding 8): a second call would
	take its locks out of the global order."""
	import hashlib

	from frappe.exceptions import QueryDeadlockError

	names = sorted({f"dbx:sn:{hashlib.sha1(x.encode()).hexdigest()[:40]}" for x in serials or [] if x})
	held = frappe.local.flags.setdefault("daybox_serial_locks", set())
	got = []
	for n in names:
		if n in held:
			continue
		try:
			ok = cint(frappe.db.sql("select get_lock(%s, %s)", (n, timeout))[0][0]) == 1
		except Exception as e:
			# MariaDB refuses a GET_LOCK that would close a wait cycle between user locks (ER_USER_LOCK_DEADLOCK 3058, or
			# 1213): the serial is busy on another till, not a database outage (review finding 8)
			native = e.__cause__ or e
			if not (isinstance(e, QueryDeadlockError) or (getattr(native, "args", None) and native.args[0] in (1213, 3058))):
				raise
			ok = False
		if not ok:
			for g in got:
				common.release_lock(g)
				held.discard(g)
			fail("ValidationFailed", "A serial on this cart is being sold or parked on another till; try again", reason="serial_busy")
		got.append(n)
		held.add(n)
	if got:
		def release(got=tuple(got)):
			for g in got:
				common.release_lock(g)
				frappe.local.flags.get("daybox_serial_locks", set()).discard(g)

		frappe.db.after_commit.add(release)
		frappe.db.after_rollback.add(release)


def own_park_ids(park_ids, terminal_id):
	"""The ids of ``park_ids`` (client data) whose bill is on ``terminal_id`` and on the open shift of the caller on that
	terminal: only those may be excluded from the reservation check. Anything else is ignored, never trusted."""
	ids = [x for x in park_ids or () if isinstance(x, str) and x]
	if not ids or not terminal_id:
		return set()
	oe = frappe.db.get_value("POS Opening Entry", {"daybox_terminal_id": terminal_id, "status": "Open", "docstatus": 1,
		"user": frappe.session.user}, "name")
	if not oe:
		return set()
	return set(frappe.get_all("DayBox Parked Bill", filters={"park_id": ["in", ids[:MAX_LINES]], "terminal_id": terminal_id,
		"opening_entry": oe, "status": "parked"}, pluck="park_id"))


def _live_parked():
	"""Open parked bills that still hold their serials: on an open shift, or carried over from a closed shift (the
	``shift.carry_over_parked`` audit names them) and waiting for the next shift of that terminal. A parked row left on a
	closed shift without a carry-over, or on a cancelled one, holds nothing. Bounded: ``status`` is indexed and at most
	MAX_PARKED rows sit on one shift."""
	import json

	rows = frappe.db.sql(
		"select b.park_id, b.payload, b.opening_entry, oe.status oe_status, oe.docstatus oe_docstatus "
		"from `tabDayBox Parked Bill` b left join `tabPOS Opening Entry` oe on oe.name=b.opening_entry "
		"where b.status='parked' limit 20000", as_dict=True)
	closed = {r.opening_entry for r in rows if r.oe_docstatus == 1 and r.oe_status == "Closed"}
	carried = set()
	if closed and frappe.db.table_exists("DayBox Audit Event"):
		for a in frappe.get_all("DayBox Audit Event", filters={"event": "shift.carry_over_parked", "opening_entry": ["in", list(closed)]},
			pluck="details"):
			try:
				carried.update((json.loads(a or "{}") or {}).get("park_ids") or [])
			except ValueError:
				pass
	out = []
	for r in rows:
		live = (r.oe_docstatus == 1 and r.oe_status == "Open") or (r.opening_entry in closed and r.park_id in carried)
		if live:
			out.append(r)
	return out


def reserved_serials(serials, terminal_id=None, exclude_park_ids=(), lock=False):
	"""``{serial_no: source}`` of the given serials that are held elsewhere: on a live parked bill (any terminal, except the
	caller's own bills of ``exclude_park_ids``, the bills this sale recalls) or on a draft Sales Invoice / unconsolidated POS
	Invoice of another till. ``lock`` takes the per-serial locks first (the sale and park paths)."""
	import json

	out = {}
	want = sorted({x for x in serials or [] if x and isinstance(x, str)})
	if not want:
		return out
	if lock:
		lock_serials(want)
	skip = own_park_ids(exclude_park_ids, terminal_id) if exclude_park_ids else set()
	wset = set(want)
	for pb in _live_parked():
		p = pb.payload or ""
		if pb.park_id in skip or not any(json.dumps(sn) in p or json.dumps(sn, ensure_ascii=False) in p for sn in wset - set(out)):
			continue
		try:
			cart = json.loads(pb.payload or "null") or {}
		except ValueError:
			continue
		for ln in cart.get("lines") or []:
			for sn in (ln.get("serial_nos") or []) if isinstance(ln, dict) else []:
				if sn in wset and sn not in out:
					out[sn] = {"source": "parked", "park_id": pb.park_id}
	rest = [sn for sn in want if sn not in out]
	if not rest:
		return out
	# draft invoices: the bundle tables (v16, indexed on serial_no) and the serial_no text of the row, read per item_code
	# (indexed) with an escaped LIKE, never a scan of every invoice row
	if frappe.db.table_exists("Serial and Batch Entry"):
		bundle_q = (
			("select e.serial_no, p.name, p.daybox_terminal_id from `tabSerial and Batch Entry` e "
				"join `tabSerial and Batch Bundle` b on b.name=e.parent join `tabSales Invoice` p on p.name=b.voucher_no "
				"where e.serial_no in %(sns)s and b.voucher_type='Sales Invoice' and p.docstatus=0"),
			("select e.serial_no, p.name, null as daybox_terminal_id from `tabSerial and Batch Entry` e "
				"join `tabSerial and Batch Bundle` b on b.name=e.parent join `tabPOS Invoice` p on p.name=b.voucher_no "
				"where e.serial_no in %(sns)s and b.voucher_type='POS Invoice' and p.docstatus in (0, 1) "
				"and ifnull(p.consolidated_invoice, '')=''"),
		)
		for q in bundle_q:
			for r in frappe.db.sql(q, {"sns": rest}, as_dict=True):
				if r.serial_no in out or (terminal_id and r.daybox_terminal_id == terminal_id):
					continue
				out[r.serial_no] = {"source": "invoice", "invoice": r.name}
	rest = [sn for sn in rest if sn not in out]
	if not rest:
		return out
	items = dict(frappe.db.sql("select name, item_code from `tabSerial No` where name in %(sns)s", {"sns": rest}))
	queries = (
		("select i.serial_no, p.name, p.daybox_terminal_id from `tabSales Invoice Item` i join `tabSales Invoice` p on p.name=i.parent "
			"where i.item_code=%(item)s and p.docstatus=0 and i.serial_no like %(pat)s"),
		("select i.serial_no, p.name, null as daybox_terminal_id from `tabPOS Invoice Item` i join `tabPOS Invoice` p on p.name=i.parent "
			"where i.item_code=%(item)s and p.docstatus in (0, 1) and ifnull(p.consolidated_invoice, '')='' and i.serial_no like %(pat)s"),
	)
	for sn in rest:
		item = items.get(sn)
		if not item:
			continue  # not a Serial No of this site: nothing can hold it on an invoice (the line check refuses it)
		for q in queries:
			for r in frappe.db.sql(q, {"item": item, "pat": f"%{_like_escape(sn)}%"}, as_dict=True):
				if sn not in (r.serial_no or "").split("\n"):
					continue
				if terminal_id and r.daybox_terminal_id == terminal_id:
					continue
				out[sn] = {"source": "invoice", "invoice": r.name}
				break
			if sn in out:
				break
	return out


def check_lines(lines, profile, is_sup, terminal_id=None, exclude_park_ids=(), lock=False):
	"""Validate shape, items, quantities and discount inputs; raises DayBox errors. Returns True when a
	supervisor asks for a line discount the cashier could not give (the profile does not allow discount
	changes, or the percentage is above the cashier cap): that needs a second person (review N2, H4)."""
	if not isinstance(lines, list) or not lines:
		fail("ValidationFailed", "cart has no lines", reason="empty_cart")
	if len(lines) > MAX_LINES:
		fail("ValidationFailed", f"at most {MAX_LINES} lines", reason="too_many_lines")
	max_line = max_line_pct(profile)
	sup_ceiling = supervisor_pct(profile)
	allowed_groups = profile_item_groups(profile)
	seen = set()
	used_serials = set()
	override = False
	if lock:  # every serial of the request, locked once in sorted order (review finding 8)
		lock_serials([x.strip() for ln in lines if isinstance(ln, dict) and isinstance(ln.get("serial_nos"), list)
			for x in ln["serial_nos"] if isinstance(x, str)])
	for ln in lines:
		if not isinstance(ln, dict):
			fail("ValidationFailed", "line must be an object", reason="malformed")
		code = ln.get("item_code")
		if not code or not isinstance(code, str) or not frappe.db.exists("Item", code):
			fail("ItemNotFound", f"Item {code} not found", item_code=code)
		item = frappe.get_cached_doc("Item", code)
		if item.disabled:
			fail("ItemDisabled", f"Item {code} is disabled", item_code=code)
		if not item.is_sales_item or item.has_variants:
			fail("NotAnItem", f"Item {code} cannot be sold", item_code=code)
		if allowed_groups and item.item_group not in allowed_groups:
			fail("ValidationFailed", f"Item {code} is not in an item group of this POS Profile", reason="item_group",
				item_code=code, item_group=item.item_group)
		common.number(ln.get("qty"), "qty", minimum=0, maximum=max_qty(), exclusive_min=True)
		if ln.get("warehouse") not in (None, "", profile.warehouse):
			fail("ValidationFailed", "warehouse is set by the POS Profile", reason="warehouse", item_code=code,
				profile_warehouse=profile.warehouse)
		_check_serial_batch(ln, item, profile, used_serials)
		if item.has_serial_no:
			for sn, why in reserved_serials([x.strip() for x in ln.get("serial_nos") or [] if isinstance(x, str)], terminal_id,
				exclude_park_ids).items():
				fail("ValidationFailed", f"Serial {sn} is reserved on another bill", reason="serial_reserved", item_code=code,
					serial_no=sn, **why)
		note = ln.get("note")
		if note is not None and (not isinstance(note, str) or len(note) > 500):
			fail("ValidationFailed", "line note must be a string of at most 500 characters", reason="line_note", item_code=code)
		ln_id = ln.get("line_id")
		if ln_id in seen:
			fail("ValidationFailed", "duplicate line_id", reason="line_id", line_id=ln_id)
		seen.add(ln_id)
		pct = common.number(ln["discount_pct"], "discount_pct", 0, 100) if ln.get("discount_pct") is not None else 0
		amt = common.minor(ln["discount_amount_minor"], "discount_amount_minor") if ln.get("discount_amount_minor") is not None else 0
		if ln.get("rate_minor") is not None:
			common.minor(ln["rate_minor"], "rate_minor", minimum=None)
		if ln.get("list_rate_minor") is not None:
			common.minor(ln["list_rate_minor"], "list_rate_minor")
		if (pct or amt) and not (profile.allow_discount_change or is_sup):
			fail("DiscountCapExceeded", "Discounts are not allowed on this POS Profile", item_code=code)
		cap = flt(item.max_discount)
		if pct and cap and pct > cap:
			fail("DiscountCapExceeded", f"Maximum discount for {code} is {cap}%", item_code=code, cap_pct=cap, requested_pct=pct)
		if pct and pct > max_line and not is_sup:
			fail("DiscountCapExceeded", f"Line discount above the {max_line}% cap", item_code=code, cap_pct=max_line)
		if pct and is_sup and pct > sup_ceiling:
			fail("DiscountCapExceeded", f"Line discount above the supervisor ceiling of {sup_ceiling}%", item_code=code,
				cap_pct=sup_ceiling)
		if (pct or amt) and is_sup and (not profile.allow_discount_change or (pct and pct > max_line)):
			override = True
	return override


def _stock_qty(ln, item):
	"""Qty of a line in the stock UOM (what serials and batches are counted in)."""
	_uom, factor = _unit_conversion(item, ln.get("uom"))
	return flt(ln["qty"]) * flt(factor)


def _check_serial_batch(ln, item, profile, used_serials):
	"""Serial and batch lines (DEVIATIONS 73). The line carries ``serial_nos`` (list) and/or ``batch_no`` (string); every
	value is checked against the stock of the POS Profile warehouse before the invoice is built, so a bad pick is refused with
	a DayBox code instead of a native stock error at submit. Product Bundle lines carry neither (a component that needs one is
	refused: the cashier cannot pick for a packed row)."""
	from frappe.utils import getdate

	code = item.name
	serials, batch = ln.get("serial_nos"), ln.get("batch_no")
	if serials is not None and (not isinstance(serials, list) or any(not isinstance(x, str) or not x.strip() for x in serials)):
		fail("ValidationFailed", "serial_nos must be a list of serial numbers", reason="serial_nos", item_code=code)
	if batch is not None and not isinstance(batch, str):
		fail("ValidationFailed", "batch_no must be a string", reason="batch_no", item_code=code)
	serials = [x.strip() for x in serials or []]
	batch = (batch or "").strip()
	if not item.has_serial_no and serials:
		fail("ValidationFailed", f"Item {code} is not serialised", reason="serial_not_tracked", item_code=code)
	if not item.has_batch_no and batch:
		fail("ValidationFailed", f"Item {code} is not batch tracked", reason="batch_not_tracked", item_code=code)
	if is_bundle(code):
		for r in bundle_components(code):  # same lookup as the packed rows (Product Bundle.new_item_code, not its name)
			if frappe.get_cached_value("Item", r["item_code"], "has_serial_no") or frappe.get_cached_value("Item", r["item_code"], "has_batch_no"):
				fail("ValidationFailed", f"Bundle {code} has a serial or batch component {r['item_code']}", reason="bundle_serial_batch_unsupported",
					item_code=code, component=r["item_code"])
	if not (item.has_serial_no or item.has_batch_no):
		return
	if not item.is_stock_item:
		fail("ValidationFailed", f"Item {code} is not a stock item", reason="serial_batch_not_stock", item_code=code)
	qty = _stock_qty(ln, item)
	wh = profile.warehouse
	if item.has_serial_no:
		if qty != int(qty):
			fail("ValidationFailed", "A serialised item is sold in whole units", reason="serial_qty", item_code=code)
		if not serials:
			fail("ValidationFailed", f"Item {code} needs serial numbers", reason="serial_required", item_code=code)
		if len(serials) != int(qty) or len(set(serials)) != len(serials):
			fail("ValidationFailed", f"{code}: {int(qty)} unit(s) need {int(qty)} distinct serial numbers", reason="serial_count",
				item_code=code, qty=int(qty), serials=len(serials))
		for sn in serials:
			if sn in used_serials:
				fail("ValidationFailed", f"Serial {sn} is on two lines", reason="serial_duplicate", item_code=code, serial_no=sn)
			used_serials.add(sn)
		rows = {r.name: r for r in frappe.get_all("Serial No", filters={"name": ["in", serials]},
			fields=["name", "item_code", "warehouse", "status", "batch_no"])}
		for sn in serials:
			r = rows.get(sn)
			if not r or r.item_code != code:
				fail("ValidationFailed", f"Serial {sn} does not exist for {code}", reason="serial_not_found", item_code=code, serial_no=sn)
			if r.status != "Active" or not r.warehouse:
				fail("ValidationFailed", f"Serial {sn} is not in stock ({r.status})", reason="serial_not_available", item_code=code,
					serial_no=sn, status=r.status)
			if r.warehouse != wh:
				fail("ValidationFailed", f"Serial {sn} is not in the POS warehouse", reason="serial_wrong_warehouse", item_code=code,
					serial_no=sn, warehouse=r.warehouse, profile_warehouse=wh)
			if batch and r.batch_no and r.batch_no != batch:
				fail("ValidationFailed", f"Serial {sn} belongs to batch {r.batch_no}", reason="serial_batch_mismatch", item_code=code,
					serial_no=sn, batch_no=r.batch_no)
	if item.has_batch_no:
		if not batch:
			fail("ValidationFailed", f"Item {code} needs a batch number", reason="batch_required", item_code=code)
		b = frappe.db.get_value("Batch", batch, ["item", "disabled", "expiry_date"], as_dict=True)
		if not b or b.item != code:
			fail("ValidationFailed", f"Batch {batch} does not exist for {code}", reason="batch_not_found", item_code=code, batch_no=batch)
		if b.disabled:
			fail("ValidationFailed", f"Batch {batch} is disabled", reason="batch_disabled", item_code=code, batch_no=batch)
		if b.expiry_date and getdate(b.expiry_date) < getdate(nowdate()):
			fail("ValidationFailed", f"Batch {batch} expired on {b.expiry_date}", reason="batch_expired", item_code=code, batch_no=batch,
				expiry_date=str(b.expiry_date))
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		have = flt(get_batch_qty(batch_no=batch, warehouse=wh, item_code=code))
		if have + 1e-9 < qty and not negative_allowed(code):
			fail("StockInsufficient", f"Batch {batch} has {have} in the POS warehouse, {qty} needed", reason="batch_qty", item_code=code,
				batch_no=batch, available_qty=have, requested_qty=qty)


def negative_allowed(item_code) -> bool:
	"""ERPNext's own rule (stock_ledger.is_negative_stock_allowed): Stock Settings.allow_negative_stock or the Item's own flag.
	ERPNext v16 has no Warehouse-level flag."""
	from erpnext.stock.stock_ledger import is_negative_stock_allowed

	return bool(is_negative_stock_allowed(item_code=item_code))


def recheck_after_lock(lines, profile):
	"""Run after ``lock_bins``: the early checks read serials, batches and stock before the Bin rows were held, so a concurrent
	sale of the same serial or last unit could have committed in between. Re-read under the lock (READ COMMITTED sees the winner):
	the loser gets ``serial_not_available`` / ``StockInsufficient`` instead of a native error. Also checks that every stock
	component of a Product Bundle line is available (native posts packed rows without a DayBox code)."""
	if frappe.flags.get("daybox_skip_bin_lock"):  # test hook: the lock is off, keep the race visible
		return
	used = set()
	for ln in lines:
		item = frappe.get_cached_doc("Item", ln["item_code"])
		_check_serial_batch(ln, item, profile, used)
		comps = bundle_components(item.name)
		if comps:
			for c in comps:
				if not frappe.get_cached_value("Item", c["item_code"], "is_stock_item") or negative_allowed(c["item_code"]):
					continue
				need = flt(ln["qty"]) * flt(c["qty"])
				have = flt(frappe.db.get_value("Bin", {"item_code": c["item_code"], "warehouse": profile.warehouse}, "actual_qty"))
				if have + 1e-9 < need:
					fail("StockInsufficient", f"Bundle {item.name}: component {c['item_code']} has {have} in the POS warehouse, {need} needed",
						reason="bundle_component_qty", item_code=item.name, component=c["item_code"], available_qty=have, requested_qty=need)


def is_bundle(item_code) -> bool:
	return bool(_bundle_name(item_code))


def _bundle_name(item_code):
	"""The active Product Bundle of ``item_code``; one lookup per request (checks, Bin locks and the recheck ask again)."""
	return common.cached(("bundle", item_code), lambda: frappe.db.get_value("Product Bundle", {"new_item_code": item_code, "disabled": 0}, "name"))


def bundle_components(item_code) -> list:
	"""``[{item_code, qty, uom, description}]`` of the active Product Bundle of ``item_code`` (empty if it is no bundle). A
	fresh list per call: the per-request cache holds the rows, callers may change what they get."""
	name = _bundle_name(item_code)
	if not name:
		return []
	rows = common.cached(("bundle_rows", name), lambda: frappe.get_all("Product Bundle Item", filters={"parent": name},
		fields=["item_code", "qty", "uom", "description"], order_by="idx"))
	return [{"item_code": r.item_code, "qty": flt(r.qty), "uom": r.uom, "description": r.description} for r in rows]


def _unit_conversion(item, uom):
	uom = uom or item.sales_uom or item.stock_uom
	if uom == item.stock_uom:
		return uom, 1
	factor = common.cached(("uom_factor", item.name, uom),
		lambda: frappe.db.get_value("UOM Conversion Detail", {"parent": item.name, "uom": uom}, "conversion_factor"))
	if not factor:
		fail("ValidationFailed", f"UOM {uom} is not defined for {item.name}", reason="uom", item_code=item.name)
	return uom, factor


def resolve_coupon(code):
	"""A coupon given as the Coupon Code document name or as the printed code string -> the document name
	(R1: the Sales Invoice link must be the name)."""
	if not code:
		return None
	name = frappe.db.get_value("Coupon Code", code, "name") or frappe.db.get_value("Coupon Code", {"coupon_code": code}, "name")
	if not name:
		fail("ValidationFailed", f"Coupon {code} not found", reason="coupon_not_found", coupon_code=code)
	return name


def require_company_currency(profile, doc=None):
	"""DayBox sells in the company currency only (OWNER_DECISIONS.md 2, multi-currency PARKED-BY-DECISION,
	docs/research/parity/MULTI_CURRENCY.md): a POS Profile or price list in another currency, or an invoice with an
	exchange rate, is refused before anything is priced or booked (the till engine has no conversion step)."""
	company_currency = frappe.get_cached_value("Company", profile.company, "default_currency")
	pl_currency = frappe.get_cached_value("Price List", profile.selling_price_list, "currency") if profile.get("selling_price_list") else None
	found = {"profile_currency": profile.get("currency") or company_currency, "price_list_currency": pl_currency or company_currency}
	if doc is not None:
		found["invoice_currency"] = doc.get("currency") or company_currency
	odd = {k: v for k, v in found.items() if v != company_currency}
	if doc is not None and (flt(doc.get("conversion_rate") or 1) != 1 or flt(doc.get("plc_conversion_rate") or 1) != 1):
		odd["conversion_rate"] = flt(doc.get("conversion_rate") or 1)
	if odd:
		other = ", ".join(sorted({str(v) for k, v in odd.items() if k != "conversion_rate"})) or "another currency"
		fail("ValidationFailed", f"POS Profile {profile.name} would sell in {other} but company {profile.company} books in "
			f"{company_currency}. DayBox sells in the company currency only; set the profile and price list currency to "
			f"{company_currency}.", reason="multi_currency_unsupported", company_currency=company_currency, **odd)


def line_ref(request_id: str, n: int) -> str:
	"""The stable key of line ``n`` (1-based, cart order) of the sale ``request_id``: ``<request_id>:<n>``."""
	return f"{request_id}:{n}"


def build_invoice(cart, profile, req, is_sup, for_preview=False):
	"""Unsaved Sales Invoice with server prices, pricing rules, taxes and (optionally) coupon and
	loyalty redemption. ``req`` carries request_id, payload_hash, terminal_id, customer, note."""
	require_stock_profile(profile)
	lines = cart.get("lines")
	pk = cart.get("park_ids") or ([cart["park_id"]] if cart.get("park_id") else [])
	discount_override = check_lines(lines, profile, is_sup, req.get("terminal_id"), pk if isinstance(pk, list) else [],
		lock=not for_preview)
	labels = barcode.verify_cart(lines)  # weighed and price-embedded labels re-parsed with the tenant rules (DEVIATIONS 53)
	customer = common.profile_customer(profile, req.get("customer") or cart.get("customer"))
	# the discount basis is the profile's; a client that says otherwise would get different totals
	basis = profile.apply_discount_on or "Grand Total"
	if cart.get("apply_discount_on") not in (None, "", basis):
		fail("ValidationFailed", "apply_discount_on is set by the POS Profile", reason="apply_discount_on", profile_value=basis)
	coupon = resolve_coupon(cart.get("coupon_code"))
	doc = frappe.new_doc(SI)
	series = frappe.flags.get("daybox_naming_series") or profile.get("daybox_naming_series")
	if series:  # one series per profile: the series counter row is locked until commit (DEVIATIONS 29)
		doc.naming_series = series
	doc.update(
		{
			"company": profile.company,
			"customer": customer,
			"is_pos": 1,
			"is_created_using_pos": 1,
			"pos_profile": profile.name,
			"update_stock": 1,
			"posting_date": nowdate(),
			"daybox_request_id": req.get("request_id"),
			"daybox_payload_hash": req.get("payload_hash"),
			"daybox_terminal_id": req.get("terminal_id"),
			"daybox_cashier": req.get("cashier"),
			"remarks": req.get("note"),
			"coupon_code": coupon,
		}
	)
	for n, ln in enumerate(lines, 1):
		item = frappe.get_cached_doc("Item", ln["item_code"])
		uom, factor = _unit_conversion(item, ln.get("uom"))
		if ln.get("conversion_factor") is not None and flt(ln["conversion_factor"]) != flt(factor):
			fail("ValidationFailed", "conversion_factor differs from the item UOM table", reason="uom", item_code=item.name)
		row = {"item_code": item.name, "qty": flt(ln["qty"]), "uom": uom,
			"conversion_factor": flt(factor), "warehouse": profile.warehouse}
		if item.has_serial_no or item.has_batch_no:  # v16: the bundle is made from these fields when the invoice is submitted
			row["use_serial_batch_fields"] = 1
			if item.has_serial_no:
				row["serial_no"] = "\n".join(x.strip() for x in ln["serial_nos"])
			if item.has_batch_no:
				row["batch_no"] = ln["batch_no"].strip()
		if isinstance(ln.get("note"), str) and ln["note"].strip():
			row["description"] = ln["note"].strip()
		if req.get("request_id"):  # a return names this line by it, also after the sale was re-created (returns.py)
			row["daybox_line_ref"] = line_ref(req["request_id"], n)
		doc.append("items", row)
	with common.elevated():  # native get_party_account checks Account permission of the session user
		doc.set_missing_values()
	# set_missing_values re-reads profile defaults: re-apply cart-specific fields after it
	doc.pos_profile = profile.name
	doc.update_stock = 1
	attribution.apply(doc, profile, cart)  # sales team, sales partner, project, cost center (all optional)
	require_company_currency(profile, doc)
	append_template_taxes(doc)
	if doc.selling_price_list != profile.selling_price_list:
		fail("ValidationFailed", "The invoice would use another price list than the POS Profile", reason="price_list_mismatch",
			invoice_price_list=doc.selling_price_list, profile_price_list=profile.selling_price_list)
	cashier_rows = [r for r in doc.items if not r.get("is_free_item")]
	if len(cashier_rows) != len(lines):
		fail("ValidationFailed", "Pricing produced an unexpected line layout", reason="line_layout")
	doc.daybox_price_drift = []
	for row, ln in zip(cashier_rows, lines, strict=True):
		if isinstance(ln.get("note"), str) and ln["note"].strip():
			row.description = ln["note"].strip()  # set_missing_values may have refilled it from the item
	for idx, (row, ln) in enumerate(zip(cashier_rows, lines, strict=True)):
		price = flt(row.price_list_rate)
		if ln.get("list_rate_minor") is not None and cint(ln["list_rate_minor"]) != common.to_minor(price):
			# the client priced from a catalogue that is not the server's price list any more
			doc.daybox_price_drift.append({"item_code": row.item_code, "client_list_rate_minor": cint(ln["list_rate_minor"]),
				"server_list_rate_minor": common.to_minor(price)})
		label = labels.get(idx)
		if label and label["kind"] == "price":  # the label's price is authorised by the tenant's barcode rule (verified: qty 1, rate = price)
			barcode.check_price_ratio(label, common.to_minor(price), idx)
			row.price_list_rate = common.to_money(label["value"])
			price = row.price_list_rate
		elif ln.get("rate_minor") is not None and common.to_minor(price) != cint(ln["rate_minor"]):
			if not (is_sup and profile.allow_rate_change):
				fail("RateNotAllowed", "Rate differs from the price list and no override is allowed",
					item_code=row.item_code, price_list_minor=common.to_minor(price), requested_minor=cint(ln["rate_minor"]))
			if cint(ln["rate_minor"]) <= 0:
				fail("RateNotAllowed", "A rate override must be above zero", item_code=row.item_code)
			row.price_list_rate = common.to_money(ln["rate_minor"])
			price = row.price_list_rate
		if price <= 0:
			fail("ValidationFailed", "The item has no price in the POS Profile price list", reason="zero_price",
				item_code=row.item_code, price_list=profile.selling_price_list)
		row._daybox_price = price
		pct = flt(ln.get("discount_pct"))
		amt_minor = cint(ln.get("discount_amount_minor") or 0)
		if pct or amt_minor:  # only overwrite what the pricing rules set when the cashier sent a discount (review M8)
			row.discount_percentage = pct
			row.discount_amount = common.to_money(amt_minor)
		amt = common.to_money(amt_minor)
		cap = flt(frappe.get_cached_value("Item", row.item_code, "max_discount"))
		if amt and price:
			eff = amt / price * 100
			max_line = max_line_pct(profile)
			sup_ceiling = supervisor_pct(profile)
			if amt > price:
				fail("DiscountCapExceeded", "Discount exceeds the price", item_code=row.item_code)
			if cap and eff > cap + 1e-9:
				fail("DiscountCapExceeded", f"Maximum discount for {row.item_code} is {cap}%", item_code=row.item_code, cap_pct=cap,
					effective_pct=round(eff, 4))
			if not is_sup and eff > max_line + 1e-9:
				fail("DiscountCapExceeded", f"Line discount above the {max_line}% cap", item_code=row.item_code,
					cap_pct=max_line, effective_pct=round(eff, 4))
			if is_sup and eff > sup_ceiling + 1e-9:
				fail("DiscountCapExceeded", f"Line discount above the supervisor ceiling of {sup_ceiling}%",
					item_code=row.item_code, cap_pct=sup_ceiling, effective_pct=round(eff, 4))
			if is_sup and (not profile.allow_discount_change or eff > max_line + 1e-9):
				discount_override = True
	doc.set("payments", [])
	doc.calculate_taxes_and_totals()
	if not cint(doc.get("ignore_pricing_rule")):
		# transaction-level rules (and coupons on them) are applied by the native validate on insert; apply them
		# here too so the totals guard and the preview see what the invoice will really be
		from erpnext.accounts.doctype.pricing_rule.utils import apply_pricing_rule_on_transaction

		with common.elevated():
			apply_pricing_rule_on_transaction(doc)
	discount_override = _bill_discount(doc, cart, profile, is_sup, basis) or discount_override
	_redeem(doc, cart, profile, customer, lock=not for_preview)
	common.clear_native_loyalty(doc)
	doc.daybox_discount_override = bool(discount_override)  # a supervisor discount above the cashier caps (N2)
	return doc


def add_taxes_from_item_tax_template():
	return bool(cint(frappe.db.get_single_value("Accounts Settings", "add_taxes_from_item_tax_template")))


def append_template_taxes(doc, force=False):
	"""Accounts Settings "Automatically add Taxes and Charges from Item Tax Template" on a POS sale. ERPNext's desk POS adds
	the rows as items are added (transaction.js ``add_taxes_from_item_tax_template``); the server's ``set_taxes_and_charges``
	returns early for ``is_pos``, so without this an API sale of an item whose template rates an account the profile's
	table lacks would carry no such tax. For each line in order (the template ``set_missing_values`` picked), each
	account of the template in row order that the table lacks, not applicable ones skipped: one On Net Total row at rate
	0, ``set_by_item_tax_template`` (kept out of the base item tax map, so only the template rates it). The till adds the
	same rows (``daybox-core/src/erpcalc.rs`` ``template_rows``). ``force``: the money vectors, without the setting."""
	if not (force or add_taxes_from_item_tax_template()):
		return
	from erpnext.stock.get_item_details import NOT_APPLICABLE_TAX, _get_item_tax_map

	for row in doc.items:
		if not row.get("item_tax_template"):
			continue
		for account, rate in _get_item_tax_map(doc=doc, tax_template=row.item_tax_template, as_json=False).items():
			if rate == NOT_APPLICABLE_TAX or any(t.account_head == account for t in doc.get("taxes") or []):
				continue
			doc.append("taxes", {"charge_type": "On Net Total", "account_head": account, "rate": 0, "description": account,
				"set_by_item_tax_template": 1, "category": "Total", "add_deduct_tax": "Add"})


def _bill_discount(doc, cart, profile, is_sup, basis):
	bill_pct = common.number(cart["additional_discount_pct"], "additional_discount_pct", 0, 100) if cart.get("additional_discount_pct") is not None else 0
	bill_amt = common.minor(cart["additional_discount_amount_minor"], "additional_discount_amount_minor") if cart.get("additional_discount_amount_minor") is not None else 0
	if not (bill_pct or bill_amt):
		return False
	if doc.get("coupon_code") and (flt(doc.additional_discount_percentage) or flt(doc.discount_amount)):
		fail("ValidationFailed", "A coupon already sets the bill discount; send either the coupon or a bill discount",
			reason="coupon_bill_discount", coupon_code=doc.coupon_code)
	if not (profile.allow_discount_change or is_sup):
		fail("DiscountCapExceeded", "Discounts are not allowed on this POS Profile")
	if bill_pct and bill_amt:
		fail("ValidationFailed", "send a percent or an amount bill discount, not both", reason="discount")
	max_bill = max_bill_pct(profile)
	sup_ceiling = supervisor_pct(profile)
	base = flt(doc.net_total) if basis == "Net Total" else flt(doc.grand_total)
	eff = bill_pct or (common.to_money(bill_amt) / base * 100 if base else 100)
	if not is_sup and eff > max_bill + 1e-9:
		fail("DiscountCapExceeded", f"Bill discount above the {max_bill}% cap", cap_pct=max_bill, effective_pct=round(eff, 4))
	if is_sup and eff > sup_ceiling + 1e-9:
		fail("DiscountCapExceeded", f"Bill discount above the supervisor ceiling of {sup_ceiling}%", cap_pct=sup_ceiling,
			effective_pct=round(eff, 4))
	if eff > 100 + 1e-9:
		fail("DiscountCapExceeded", "Bill discount exceeds the bill")
	doc.apply_discount_on = basis
	doc.additional_discount_percentage = bill_pct
	doc.discount_amount = common.to_money(bill_amt)
	doc.calculate_taxes_and_totals()
	return bool(is_sup and (not profile.allow_discount_change or eff > max_bill + 1e-9))


def _redeem(doc, cart, profile, customer, lock=True):
	"""Native loyalty redemption (R1 section 4.3). The balance check runs under a Customer row lock so
	two tills cannot spend the same points (review D9). Validated here, not at submit (R1: a redeem on a
	customer without a programme fails at submit with a misleading GL error)."""
	if not cart.get("redeem_loyalty_points"):
		return
	if common.loyalty_provider() != "erpnext_native":
		fail("ValidationFailed", "Loyalty is handled by another provider on this site", reason="loyalty_provider",
			provider=common.loyalty_provider())
	points = common.minor(cart.get("loyalty_points"), "loyalty_points", minimum=1)
	program = frappe.db.get_value("Customer", customer, "loyalty_program")
	if not program:
		fail("ValidationFailed", "Customer is not in a loyalty program", reason="no_loyalty_program", customer=customer)
	if customer == profile.customer:
		fail("ValidationFailed", "Select a customer to redeem points", reason="no_loyalty_program", customer=customer)
	if lock:  # a preview must not wait for, or block, a sale or customer_update of this customer (review N10)
		frappe.db.sql("select name from `tabCustomer` where name=%s for update", (customer,))
	from erpnext.accounts.doctype.loyalty_program.loyalty_program import validate_loyalty_points

	doc.loyalty_program = program
	doc.redeem_loyalty_points = 1
	doc.loyalty_points = points
	try:
		with common.elevated():
			validate_loyalty_points(doc, points)
	except frappe.ValidationError as e:
		fail("ValidationFailed", common.plain(e), reason="loyalty_redeem", native_exc=type(e).__name__)
	# validate_loyalty_points keeps points x factor unrounded (0.333 x 826 = 275.058; 7164.495000000001): paid would then
	# be the cash plus a sub-cent figure and the invoice could be left a cent short. The till's value is this, rounded
	# to the currency (loyalty_preview); the insert's validate recomputes the raw figure only after the outstanding.
	doc.loyalty_amount = flt(doc.loyalty_amount, doc.precision("loyalty_amount"))
	doc.calculate_taxes_and_totals()


def finalize_loyalty(doc):
	"""Non-native provider: clear the native programme after everything that fetches it (review D3)."""
	common.clear_native_loyalty(doc)


def coupon_saving(doc, coupon) -> int:
	"""Minor units this coupon's pricing rule took off (item rows that carry the rule, plus a
	transaction-level discount when the rule is Transaction-level)."""
	rule = frappe.db.get_value("Coupon Code", coupon, "pricing_rule")
	if not rule:
		return 0
	saving = 0.0
	for r in doc.items:
		if rule in _row_rules(r):
			saving += flt(r.price_list_rate) * flt(r.qty) - flt(r.amount) if not r.get("is_free_item") else flt(r.price_list_rate) * flt(r.qty)
	if frappe.db.get_value("Pricing Rule", rule, "apply_on") == "Transaction":
		saving += flt(doc.discount_amount)
	return common.to_minor(saving)


def _row_rules(row) -> list:
	import json

	v = row.get("pricing_rules")
	if not v:
		return []
	try:
		x = json.loads(v)
		return x if isinstance(x, list) else [str(x)]
	except ValueError:
		return [p.strip() for p in str(v).split(",") if p.strip()]


def server_effects(doc) -> list:
	"""AppliedEffect list the server derives from the invoice: the coupon (BillDiscount) and the native
	loyalty redemption (PaidByExtension). Amounts are server numbers; the client never supplies them."""
	out = []
	if doc.get("coupon_code"):
		out.append({"ext": "erpnext_native", "ref_id": f"coupon:{doc.coupon_code}", "kind": "BillDiscount",
			"amount_minor": coupon_saving(doc, doc.coupon_code)})
	if cint(doc.get("redeem_loyalty_points")) and flt(doc.get("loyalty_amount")):
		out.append({"ext": "erpnext_native", "ref_id": f"loyalty:{doc.customer}", "kind": "PaidByExtension",
			"amount_minor": common.to_minor(doc.loyalty_amount)})
	return out


def lock_bins(lines, profile):
	"""``SELECT ... FOR UPDATE`` on the Bin rows of the stock items, sorted so two sales with the same
	items in another order cannot deadlock, taken before any stock validation (review B6, last unit).
	The transaction is READ COMMITTED (``common.begin_read_committed``) so the validation that follows
	sees what the winner committed."""
	if frappe.flags.get("daybox_skip_bin_lock"):  # test hook: show the race the lock closes
		return
	codes = set()
	for ln in lines:
		if frappe.get_cached_value("Item", ln["item_code"], "is_stock_item"):
			codes.add(ln["item_code"])
		codes.update(c["item_code"] for c in bundle_components(ln["item_code"])
			if frappe.get_cached_value("Item", c["item_code"], "is_stock_item"))  # packed rows move stock too
	codes = sorted(codes)
	for code in codes:
		if not frappe.db.exists("Bin", {"item_code": code, "warehouse": profile.warehouse}):
			# a first sale of the item has no Bin row to lock: create it before the lock, so two tills do not both
			# insert it inside ERPNext's posting (the loser is then a retryable collision, review N13)
			from erpnext.stock.utils import get_or_make_bin

			get_or_make_bin(code, profile.warehouse)
		frappe.db.sql("select name from `tabBin` where item_code=%s and warehouse=%s for update", (code, profile.warehouse))


RULE_SCOPE_MAX_ITEMS = 5000


def rule_scope(profile) -> dict:
	"""Which carts a selling Pricing Rule may change (bootstrap ``pricing_rule_scope``): ``{"all": reason or None, "items":
	[item codes]}``. The till does not evaluate pricing rules: a cart with one of these items (any cart, when ``all`` is set)
	is priced by the server instead of locally. Coupon-based rules count only with their coupon (a server effect); a
	profile that ignores pricing rules has no scope. Conservative: a rule limited to a customer, territory or quantity
	still counts."""
	none = {"all": None, "items": []}
	if cint(profile.get("ignore_pricing_rule")):
		return none
	today = nowdate()
	rules = frappe.get_all("Pricing Rule", filters={"disable": 0, "selling": 1, "coupon_code_based": 0},
		fields=["name", "apply_on", "company", "valid_from", "valid_upto", "apply_rule_on_other", "for_price_list"])
	items = set()
	for r in rules:
		if (r.company and r.company != profile.company) or (r.for_price_list and r.for_price_list != profile.selling_price_list):
			continue
		if (r.valid_from and str(r.valid_from) > today) or (r.valid_upto and str(r.valid_upto) < today):
			continue
		if r.apply_on == "Item Code" and not r.apply_rule_on_other:
			codes = frappe.get_all("Pricing Rule Item Code", filters={"parent": r.name}, pluck="item_code")
			items.update(codes)
			items.update(frappe.get_all("Item", filters={"variant_of": ["in", codes or [""]]}, pluck="name"))
		elif r.apply_on == "Item Group" and not r.apply_rule_on_other:
			for g in frappe.get_all("Pricing Rule Item Group", filters={"parent": r.name}, pluck="item_group"):
				lft, rgt = frappe.db.get_value("Item Group", g, ["lft", "rgt"]) or (None, None)
				if lft is None:
					continue
				groups = frappe.get_all("Item Group", filters={"lft": [">=", lft], "rgt": ["<=", rgt]}, pluck="name")
				items.update(frappe.get_all("Item", filters={"item_group": ["in", groups]}, pluck="name"))
		elif r.apply_on == "Brand" and not r.apply_rule_on_other:
			brands = frappe.get_all("Pricing Rule Brand", filters={"parent": r.name}, pluck="brand")
			items.update(frappe.get_all("Item", filters={"brand": ["in", brands or [""]]}, pluck="name"))
		else:
			return {"all": f"pricing rule {r.name} applies to the whole bill", "items": []}
		if len(items) > RULE_SCOPE_MAX_ITEMS:
			return {"all": f"pricing rules apply to more than {RULE_SCOPE_MAX_ITEMS} items", "items": []}
	return {"all": None, "items": sorted(items)}
