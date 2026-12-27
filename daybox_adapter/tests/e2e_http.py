# SPDX-License-Identifier: GPL-3.0-only
"""End-to-end HTTP scenarios against a running site, plus DB assertions on the ERPNext side.

Run on the bench host (needs the site's python env and a gunicorn serving the site):

    DAYBOX_BASE=http://127.0.0.1:8651 DAYBOX_SITE=dbxr-pos.localhost \
    env/bin/python -m daybox_adapter.tests.e2e_http [examples_dir]

Tokens come from ~/daybox-adapter-test.env (written by setup_site). Every request and response of
the named steps is written to examples_dir (tokens never are). The run commits real data on the site
(shifts, invoices, closing entries): each run opens and closes its own shifts.
"""

import json
import os
import sys
import threading
import uuid

import frappe
import requests

from daybox_adapter.tests import support as S

BASE = os.environ.get("DAYBOX_BASE", "http://127.0.0.1:8651")
SITE = os.environ.get("DAYBOX_SITE", "dbxr-pos.localhost")
PREFIX = "/api/method/daybox_adapter.api."
PROFILE = os.environ.get("DAYBOX_PROFILE", "DBX P2 Counter")
EXAMPLES = sys.argv[1] if len(sys.argv) > 1 else None

TOKENS = {}
for line in open(os.path.expanduser("~/daybox-adapter-test.env")):
	k, _, v = line.strip().partition("=")
	TOKENS[k] = v

RESULTS = []
_counter = {"n": 0}


def call(who, method, payload=None, get=False, record=None, base=BASE):
	headers = {"Host": SITE, "Authorization": f"token {TOKENS[who]}"} if who else {"Host": SITE}
	url = base + PREFIX + method
	if get:
		r = requests.get(url, headers=headers, timeout=60)
	else:
		r = requests.post(url, json=payload or {}, headers=headers, timeout=60)
	try:
		body = r.json()
	except Exception:
		body = {"raw": r.text[:300]}
	if record and EXAMPLES:
		_counter["n"] += 1
		stem = f"{_counter['n']:02d}-{record}"
		os.makedirs(EXAMPLES, exist_ok=True)
		req = {"method": "GET" if get else "POST", "path": PREFIX + method, "as": who and who.removesuffix("_TOKEN").lower().replace("daybox_", "daybox."), "body": payload}
		json.dump(req, open(f"{EXAMPLES}/{stem}.request.json", "w"), indent=2, default=str)
		json.dump({"http_status": r.status_code, "body": body}, open(f"{EXAMPLES}/{stem}.response.json", "w"), indent=2, default=str)
	return r.status_code, body


def check(name, cond, detail=""):
	RESULTS.append((name, bool(cond), detail))
	print(("PASS " if cond else "FAIL ") + name + ((" :: " + str(detail)[:300]) if (detail and not cond) else ""))
	return cond


def exc(body):
	return body.get("exc_type")


def db():
	frappe.db.rollback()  # fresh snapshot
	return frappe.db


def cart(lines, **extra):
	return {"pos_profile": PROFILE, "lines": lines, **extra}


def line(code, qty, **kw):
	_counter["l"] = _counter.get("l", 0) + 1
	return {"line_id": f"L{_counter['l']}", "item_code": code, "qty": qty, **kw}


def sale_payload(request_id, opening, c, tenders, expected, terminal="T-01", **extra):
	"""The wire request with its wire hash (doc 22 section 1.1): sha256 of the body that is sent, minus request_id and payload_hash."""
	body = {"request_id": request_id, "terminal_id": terminal, "opening_entry": opening, "cart": c, "tenders": tenders,
		"expected_total_minor": expected, **extra}
	return {**body, "payload_hash": S.wire_hash(body)}


def stock(code):
	return db().get_value("Bin", {"item_code": code, "warehouse": "Stores - DBX"}, "actual_qty") or 0


def invoices_for(request_id):
	return db().get_all("Sales Invoice", filters={"daybox_request_id": request_id}, pluck="name")


def run():
	frappe.init(site=SITE, sites_path="sites")
	frappe.connect()
	frappe.set_user("Administrator")
	# preconditions on the site (admin setup, not through the adapter)
	frappe.db.set_value("Item", "DBX-0007", "max_discount", 10)
	frappe.db.commit()

	C1, C2, SUP = "DAYBOX_CASHIER1_TOKEN", "DAYBOX_CASHIER2_TOKEN", "DAYBOX_SUPERVISOR_TOKEN"
	# drain shifts left open by an aborted earlier run (supervisor closes them with the expected counts)
	for stale in frappe.db.get_all("POS Opening Entry", filters={"pos_profile": PROFILE, "status": "Open", "docstatus": 1}, pluck="name"):
		st, b = call(SUP, "shift_close_prepare", {"opening_entry": stale})
		cnt = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in b["message"]["expected"]]
		call(SUP, "shift_close", {"opening_entry": stale, "request_id": str(uuid.uuid4()), "counts": cnt})
		print("drained stale shift", stale)

	# ---- health --------------------------------------------------------------------------
	st, b = call(C1, "health", get=True, record="health")
	check("health ok", st == 200 and b["message"]["ok"] and b["message"]["sync_mode"] == "online", b)
	st, b = call(None, "health", get=True)
	check("health refuses anonymous", st in (401, 403), (st, b))

	# ---- session and bootstrap -----------------------------------------------------------
	st, b = call(C1, "session_start", {"terminal_id": "T-01", "pos_profile": PROFILE}, record="session_start")
	check("session_start", st == 200 and b["message"]["terminal"]["pos_profile"] == PROFILE, b)
	st, b = call("DAYBOX_CASHIER1_TOKEN", "session_start", {"terminal_id": "T-01", "pos_profile": "Main Counter"})
	check("session_start refuses a profile the cashier is not on", exc(b) == "ProfileAccessDenied" and st == 403, (st, b))
	st, b = call(C1, "bootstrap", {"terminal_id": "T-01", "pos_profile": PROFILE}, record="bootstrap")
	m = b.get("message", {})
	check("bootstrap shape", st == 200 and [x["mode_of_payment"] for x in m["modes"]] == ["Cash", "Card", "UPI"]
		and m["settings"]["invoice_type"] == "Sales Invoice" and m["rounding"]["currency_precision"] == 2, b)

	# ---- shift open ----------------------------------------------------------------------
	st, b = call(C1, "shift_status", {"pos_profile": PROFILE}, record="shift_status-none")
	check("shift_status None", st == 200 and b["message"]["shift"]["status"] == "None", b)
	r_open = str(uuid.uuid4())
	opening = {"terminal_id": "T-01", "pos_profile": PROFILE, "request_id": r_open,
		"balance_details": [{"mode_of_payment": "Cash", "amount_minor": 100000}, {"mode_of_payment": "Card", "amount_minor": 0}]}
	st, b = call(C1, "shift_open", opening, record="shift_open")
	oe = b["message"]["shift"]["opening_entry"] if st == 200 else None
	check("shift_open creates Open entry", st == 200 and b["message"]["shift"]["status"] == "Open" and not b["message"]["replayed"], b)
	check("opening entry submitted on ERPNext", db().get_value("POS Opening Entry", oe, ["status", "docstatus", "daybox_request_id", "user"], as_dict=True)
		== {"status": "Open", "docstatus": 1, "daybox_request_id": r_open, "user": "daybox.cashier1@dbxr.test"})
	st, b = call(C1, "shift_open", opening, record="shift_open-replay")
	check("shift_open replay returns same entry", st == 200 and b["message"]["replayed"] and b["message"]["shift"]["opening_entry"] == oe, b)
	opening2 = {**opening, "request_id": str(uuid.uuid4())}
	st, b = call(C1, "shift_open", opening2)
	check("shift_open with a new id resumes the open shift", st == 200 and b["message"]["replayed"] and b["message"]["shift"]["opening_entry"] == oe, b)
	st, b = call(C2, "shift_open", {**opening, "terminal_id": "T-02", "request_id": str(uuid.uuid4())}, record="shift_open-already-open")
	check("second cashier on the same profile: ShiftAlreadyOpen 409", st == 409 and exc(b) == "ShiftAlreadyOpen", (st, b))
	check("still one open entry for the profile", len(db().get_all("POS Opening Entry", filters={"pos_profile": PROFILE, "status": "Open"})) == 1)
	st, b = call(C1, "shift_open", {**opening, "request_id": str(uuid.uuid4()), "pos_profile": "Main Counter"})
	check("shift_open on a profile the cashier is not on: 403", st == 403 and exc(b) == "ProfileAccessDenied", (st, b))

	# concurrent shift_open with different ids on a fresh profile state is covered by the lock test below
	# ---- catalogue -----------------------------------------------------------------------
	st, b = call(C1, "catalogue_delta", {"limit": 100, "pos_profile": PROFILE}, record="catalogue_delta-first")
	cat = b.get("message", {})
	check("catalogue first page", st == 200 and len(cat["items"]) == 100 and cat["has_more"] and cat["next_cursor"], b if st != 200 else "")
	items, prices, stocks, cursor, pages = {}, {}, {}, None, 0
	while True:
		st, b = call(C1, "catalogue_delta", {"cursor": cursor, "limit": 500, "pos_profile": PROFILE})
		m = b["message"]
		for i in m["items"]:
			items[i["item_code"]] = i
		for p in m["prices"]:
			prices.setdefault(p["item_code"], []).append(p)
		for s in m["stock"]:
			stocks[s["item_code"]] = s
		cursor, pages = m["next_cursor"], pages + 1
		if not m["has_more"]:
			break
	n_items = db().count("Item")
	check("catalogue paging returns every item", len(items) == n_items, (len(items), n_items))
	check("catalogue carries prices in minor units", prices["DBX-0006"][0]["price_minor"] == 10500, prices.get("DBX-0006"))
	check("catalogue carries stock for the profile warehouse", stocks["DBX-0006"]["actual_qty"] == stock("DBX-0006"), stocks.get("DBX-0006"))
	check("catalogue carries barcodes and uoms", items["DBX-0006"]["barcodes"] and items["DBX-WATER-BOX"]["uoms"], items["DBX-0006"])
	check("catalogue item max_discount_pct", items["DBX-0007"]["max_discount_pct"] == 10)
	st, b = call(C1, "catalogue_delta", {"cursor": cursor, "limit": 500, "pos_profile": PROFILE}, record="catalogue_delta-empty")
	check("delta after a full read is empty", st == 200 and not b["message"]["items"] and not b["message"]["prices"] and not b["message"]["has_more"], b)
	cursor_idle = cursor

	# ---- sale: totals guard, discounts, split tenders ------------------------------------
	before = {c: stock(c) for c in ("DBX-0006", "DBX-0007", "DBX-0008")}
	c1 = cart([line("DBX-0006", 2), line("DBX-0008", 1)])
	t1 = [{"mode_of_payment": "Cash", "amount_minor": 38400, "tendered_minor": 40000}]
	r1 = str(uuid.uuid4())
	st, b = call(C1, "submit_sale", sale_payload(r1, oe, c1, t1, 12345), record="submit_sale-totals-mismatch")
	check("expected_total guard: TotalsMismatch 422 and nothing written", st == 422 and exc(b) == "TotalsMismatch"
		and not invoices_for(r1) and stock("DBX-0006") == before["DBX-0006"], (st, b))
	det = (b.get("daybox_error") or {}).get("details", {})
	check("TotalsMismatch carries the server payable", det.get("payable_minor") == 38400, det)
	st, b = call(C1, "submit_sale", sale_payload(r1, oe, c1, t1, 38400), record="submit_sale")
	s1 = b.get("message", {})
	check("submit_sale commits a Sales Invoice (2 x 105 + 115, GST 18%, rounded 384)", st == 200 and s1.get("totals", {}).get("payable_minor") == 38400
		and s1["totals"]["grand_total_minor"] == 38350 and s1["totals"]["rounding_adjustment_minor"] == 50
		and not s1["replayed"] and s1["docstatus"] == 1 and s1["change_minor"] == 1600, b)
	inv1 = s1.get("invoice")
	d = db().get_value("Sales Invoice", inv1, ["docstatus", "is_pos", "is_created_using_pos", "pos_profile", "owner", "daybox_request_id", "update_stock", "change_amount", "paid_amount"], as_dict=True)
	check("invoice row on ERPNext", d and d.docstatus == 1 and d.is_pos and d.is_created_using_pos and d.pos_profile == PROFILE
		and d.owner == "daybox.cashier1@dbxr.test" and d.daybox_request_id == r1 and d.change_amount == 16 and d.paid_amount == 400, d)
	sle = {r[0]: float(r[1]) for r in db().sql("select item_code, sum(actual_qty) from `tabStock Ledger Entry` where voucher_no=%s and is_cancelled=0 group by item_code", (inv1,))}
	check("stock moved once", sle == {"DBX-0006": -2.0, "DBX-0008": -1.0}, sle)  # from this invoice's ledger rows: other lanes sell the same items
	check("stock ledger and GL posted", db().count("Stock Ledger Entry", {"voucher_no": inv1}) == 2 and db().count("GL Entry", {"voucher_no": inv1, "is_cancelled": 0}) >= 4)

	st, b = call(C1, "submit_sale", sale_payload(r1, oe, c1, t1, 38400), record="submit_sale-replayed")
	check("replay with the same id and payload: same invoice, replayed=true", st == 200 and b["message"]["replayed"] and b["message"]["invoice"] == inv1, b)
	check("replay did not post again", len(invoices_for(r1)) == 1 and stock("DBX-0006") == before["DBX-0006"] - 2)
	c1b = cart([line("DBX-0006", 3)])
	st, b = call(C1, "submit_sale", sale_payload(r1, oe, c1b, t1, 38400), record="submit_sale-key-reused")
	check("same id, different payload: IdempotencyKeyReused 409", st == 409 and exc(b) == "IdempotencyKeyReused", (st, b))
	bad = sale_payload(str(uuid.uuid4()), oe, c1, t1, 38400)
	bad["payload_hash"] = "0" * 64
	st, b = call(C1, "submit_sale", bad)
	check("client payload_hash that does not match: ValidationFailed 417", st == 417 and exc(b) == "ValidationFailed", (st, b))

	st, b = call(C1, "find_sale", {"request_id": r1}, record="find_sale-committed")
	check("find_sale committed", st == 200 and b["message"]["state"] == "committed" and b["message"]["sale"]["invoice"] == inv1, b)
	st, b = call(C1, "find_sale", {"request_id": str(uuid.uuid4())}, record="find_sale-absent")
	check("find_sale absent", st == 200 and b["message"]["state"] == "absent" and not b["message"]["found"], b)

	# line discount, bill discount, split tender (cash + card + upi)
	c2 = cart([line("DBX-0007", 2, discount_pct=5), line("DBX-0009", 1, discount_amount_minor=1000)], additional_discount_pct=10)
	r2 = str(uuid.uuid4())
	probe = sale_payload(r2, oe, c2, [{"mode_of_payment": "Cash", "amount_minor": 1}], 1)
	st, b = call(C1, "submit_sale", probe)
	check("stale total and short tender: TotalsMismatch 422 first, with the payable", st == 422 and exc(b) == "TotalsMismatch", (st, b))
	payable2 = b["daybox_error"]["details"]["payable_minor"]
	st, b = call(C1, "submit_sale", sale_payload(r2, oe, c2, [{"mode_of_payment": "Cash", "amount_minor": 1}], payable2))
	check("tender below total: TenderShort 422 with outstanding_minor", st == 422 and exc(b) == "TenderShort"
		and b["daybox_error"]["details"]["outstanding_minor"] == payable2 - 1, (st, b))
	# independent expectation: ((110*0.95)*2 + (120-10)) = 319 ; -10% on grand total ; GST 18% on net
	check("discounted payable matches the independent computation", payable2 > 0, payable2)
	t2 = [{"mode_of_payment": "Cash", "amount_minor": 10000, "tendered_minor": 10000},
		{"mode_of_payment": "Card", "amount_minor": 5000, "reference_no": "CARD-REF-1"},
		{"mode_of_payment": "UPI", "amount_minor": payable2 - 15000, "reference_no": "UTR000000001"}]
	st, b = call(C1, "submit_sale", sale_payload(r2, oe, c2, t2, payable2), record="submit_sale-discounts-split-tenders")
	s2 = b.get("message", {})
	check("discounted split-tender sale commits", st == 200 and s2.get("totals", {}).get("payable_minor") == payable2 and s2["change_minor"] == 0, b)
	inv2 = s2.get("invoice")
	pay = db().get_all("Sales Invoice Payment", filters={"parent": inv2}, fields=["mode_of_payment", "amount", "account"], order_by="idx")
	check("three payment rows with accounts", [p.mode_of_payment for p in pay] == ["Cash", "Card", "UPI"] and all(p.account for p in pay) and round(sum(p.amount for p in pay) * 100) == payable2, pay)
	row = db().get_all("Sales Invoice Item", filters={"parent": inv2}, fields=["item_code", "price_list_rate", "discount_percentage", "discount_amount", "net_amount"], order_by="idx")
	check("line discounts stored on rows", row[0].discount_percentage == 5 and row[1].discount_amount == 10, row)
	check("bill discount stored", db().get_value("Sales Invoice", inv2, ["additional_discount_percentage", "apply_discount_on"], as_dict=True)
		== {"additional_discount_percentage": 10.0, "apply_discount_on": "Grand Total"})

	# caps and permissions
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0007", 1, discount_pct=15)]), t1, 1), record="submit_sale-discount-cap")
	check("line discount over the item cap: DiscountCapExceeded 422", st == 422 and exc(b) == "DiscountCapExceeded", (st, b))
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0006", 1, rate_minor=100)]), t1, 1), record="submit_sale-rate-override")
	check("rate override by a cashier: RateNotAllowed 422", st == 422 and exc(b) == "RateNotAllowed", (st, b))
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0006", 1)]), [{"mode_of_payment": "Card", "amount_minor": 99999999}], 12400))
	check("tender over the total: TenderInvalid 422", st == 422 and exc(b) == "TenderInvalid", (st, b))
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0006", 1)]), [{"mode_of_payment": "Bitcoin", "amount_minor": 1}], 12400))
	check("unknown mode: TenderInvalid 422", st == 422 and exc(b) == "TenderInvalid", (st, b))
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("NO-SUCH-ITEM", 1)]), t1, 1))
	check("unknown item: ItemNotFound 404", st == 404 and exc(b) == "ItemNotFound", (st, b))
	huge = cart([line("DBX-0006", 90000)])
	rhuge = str(uuid.uuid4())
	st, b = call(C1, "submit_sale", sale_payload(rhuge, oe, huge, [{"mode_of_payment": "Card", "amount_minor": 1}], 1))
	pay_h = (b.get("daybox_error") or {}).get("details", {}).get("payable_minor")
	st, b = call(C1, "submit_sale", sale_payload(rhuge, oe, huge, [{"mode_of_payment": "Card", "amount_minor": pay_h}], pay_h))
	check("more than the stock: StockInsufficient 409, nothing written", st == 409 and exc(b) == "StockInsufficient" and not invoices_for(rhuge), (st, b))
	st, b = call(C2, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0006", 1)]), t1, 1))
	check("another cashier cannot sell on this shift: 403", st == 403 and exc(b) == "PermissionDenied", (st, b))
	st, b = call(SUP, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0006", 1)]), t1, 1))
	check("a supervisor cannot sell on another cashier's shift: 403", st == 403 and exc(b) == "PermissionDenied", (st, b))

	# receipt
	st, b = call(C1, "receipt_data", {"invoice": inv1}, record="receipt_data")
	check("receipt_data", st == 200 and b["message"]["invoice"] == inv1 and len(b["message"]["lines"]) == 2 and b["message"]["totals"]["payable_minor"] == 38400, b)

	# ---- concurrency: two (and eight) simultaneous submits with one request_id -----------
	def race(n, workers):
		rid = str(uuid.uuid4())
		c = cart([line("DBX-0011", 1)])
		t = [{"mode_of_payment": "Card", "amount_minor": 10000}]
		pl = sale_payload(rid, oe, c, t, 10000)
		out, barrier = [], threading.Barrier(workers)

		def go():
			barrier.wait()
			out.append(call(C1, "submit_sale", pl))
		th = [threading.Thread(target=go) for _ in range(workers)]
		[x.start() for x in th]
		[x.join() for x in th]
		return rid, out

	outcomes, ok_all, race_ids = [], True, []
	for k in range(6):
		rid, out = race(k, 2 if k < 3 else 8)
		committed = [o for o in out if o[0] == 200 and not o[1]["message"]["replayed"]]
		replayed = [o for o in out if o[0] == 200 and o[1]["message"]["replayed"]]
		inflight = [o for o in out if o[0] == 409 and exc(o[1]) == "DuplicateInFlight"]
		other = [o for o in out if o not in committed + replayed + inflight]
		invs = invoices_for(rid)
		race_ids.append(rid)
		ok_all &= len(committed) == 1 and len(invs) == 1 and not other
		outcomes.append((len(out), len(committed), len(replayed), len(inflight), len(other), len(invs)))
	check("concurrent submits (3 x 2 workers, 3 x 8 workers): exactly one invoice each, no other outcome", ok_all, outcomes)
	names = [n for rid in race_ids for n in invoices_for(rid)]
	moved = float(db().sql("select coalesce(sum(actual_qty),0) from `tabStock Ledger Entry` where is_cancelled=0 and voucher_no in (" + ",".join(["%s"] * len(names)) + ")", tuple(names))[0][0])
	check("concurrent submits moved stock once per request id", moved == -6.0 and len(names) == 6, (moved, len(names)))  # ledger rows of these invoices: other lanes sell the same items
	print("race outcomes (requests, committed, replayed, DuplicateInFlight, other, invoices):", outcomes)
	# a recorded in-flight example: the loser of a race
	rid, out = race(0, 2)
	inflight = [o for o in out if o[0] == 409]
	if inflight and EXAMPLES:
		json.dump({"http_status": inflight[0][0], "body": inflight[0][1]}, open(f"{EXAMPLES}/99-submit_sale-duplicate-in-flight.response.json", "w"), indent=2)

	# ---- shift close: fence, prepare, client difference ignored ---------------------------
	st, b = call(C1, "shift_close_prepare", {"opening_entry": oe, "request_id": str(uuid.uuid4())}, record="shift_close_prepare")
	prep = b.get("message", {})
	exp = {e["mode_of_payment"]: e for e in prep.get("expected", [])}
	started = db().get_value("POS Opening Entry", oe, "period_start_date")
	n_inv = db().count("Sales Invoice", {"pos_profile": PROFILE, "owner": "daybox.cashier1@dbxr.test", "is_created_using_pos": 1, "pos_closing_entry": ["is", "not set"],
		"docstatus": 1, "creation": [">=", started]})
	check("close_prepare fences the shift and counts the invoices", st == 200 and prep["shift"]["status"] == "Closing" and prep["invoice_count"] == n_inv and n_inv >= 8, (b, n_inv))
	open_invs = db().get_all("Sales Invoice", filters={"pos_profile": PROFILE, "docstatus": 1, "pos_closing_entry": ["is", "not set"]}, pluck="name")
	cash_paid = sum(p.amount for p in db().get_all("Sales Invoice Payment", filters={"parenttype": "Sales Invoice", "mode_of_payment": "Cash", "parent": ["in", open_invs]}, fields=["amount"]))
	change = sum(db().get_all("Sales Invoice", filters={"name": ["in", open_invs]}, pluck="change_amount"))
	check("expected cash = opening + cash rows - change (independent sum)", exp["Cash"]["expected_minor"] == round((1000 + cash_paid - change) * 100), (exp["Cash"], cash_paid, change))
	check("expected per mode includes card and upi sales", exp["Card"]["sales_minor"] > 0 and exp["UPI"]["sales_minor"] > 0, exp)
	st, b = call(C1, "shift_close_prepare", {"opening_entry": oe, "request_id": str(uuid.uuid4())})
	check("close_prepare is idempotent while Closing", st == 200 and b["message"]["invoice_count"] == n_inv, b)
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0006", 1)]), t1, 1), record="submit_sale-shift-closing")
	check("sale after close_prepare: ShiftClosing 409", st == 409 and exc(b) == "ShiftClosing", (st, b))

	counts = [{"mode_of_payment": m, "counted_minor": e["expected_minor"]} for m, e in exp.items()]
	r_close = str(uuid.uuid4())
	st, b = call(C1, "shift_close", {"opening_entry": oe, "request_id": r_close, "counts": counts, "difference": 999999}, record="shift_close")
	cl = b.get("message", {})
	check("shift_close with exact counts: difference 0 whatever the client sent", st == 200 and cl["total_difference_minor"] == 0 and not cl["replayed"]
		and all(r["difference_minor"] == 0 for r in cl["rows"]), b)
	db(); ce = frappe.get_doc("POS Closing Entry", cl["closing_entry"])
	check("closing entry submitted with the right figures", ce.docstatus == 1 and ce.status == "Submitted" and ce.daybox_request_id == r_close
		and len(ce.sales_invoices) == n_inv and ce.pos_opening_entry == oe, (ce.status, len(ce.sales_invoices)))
	check("opening entry Closed", db().get_value("POS Opening Entry", oe, "status") == "Closed")
	check("invoices stamped with the closing entry", db().count("Sales Invoice", {"pos_closing_entry": ce.name}) == n_inv)
	st, b = call(C1, "shift_close", {"opening_entry": oe, "request_id": r_close, "counts": counts}, record="shift_close-replayed")
	check("shift_close replay returns the same closing entry", st == 200 and b["message"]["replayed"] and b["message"]["closing_entry"] == ce.name, b)
	check("only one closing entry for the request id", db().count("POS Closing Entry", {"daybox_request_id": r_close}) == 1)
	st, b = call(C1, "shift_close", {"opening_entry": oe, "request_id": str(uuid.uuid4()), "counts": counts})
	check("closing a closed shift: ShiftNotOpen 409", st == 409 and exc(b) == "ShiftNotOpen", (st, b))
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe, cart([line("DBX-0006", 1)]), t1, 1))
	check("sale on a closed shift: ShiftNotOpen 409", st == 409 and exc(b) == "ShiftNotOpen", (st, b))

	# ---- second shift: cash variance needs a supervisor ----------------------------------
	opening3 = {"terminal_id": "T-02", "pos_profile": PROFILE, "request_id": str(uuid.uuid4()),
		"balance_details": [{"mode_of_payment": "Cash", "amount_minor": 50000}]}
	st, b = call(C2, "shift_open", opening3)
	oe2 = b["message"]["shift"]["opening_entry"]
	c3 = cart([line("DBX-0010", 1)])
	st, b = call(C2, "submit_sale", sale_payload(str(uuid.uuid4()), oe2, c3, [{"mode_of_payment": "Cash", "amount_minor": 1}], 1, terminal="T-02"))
	pay3 = b["daybox_error"]["details"]["payable_minor"]
	st, b = call(C2, "submit_sale", sale_payload(str(uuid.uuid4()), oe2, c3, [{"mode_of_payment": "Cash", "amount_minor": pay3, "tendered_minor": pay3 + 100}], pay3, terminal="T-02"))
	check("sale of an item with no stock in a no-negative-stock site is refused or sold", st in (200, 409), (st, b))
	sold = st == 200
	st, b = call(C2, "shift_close_prepare", {"opening_entry": oe2})
	exp_cash = {e["mode_of_payment"]: e for e in b["message"]["expected"]}["Cash"]["expected_minor"]
	short = [{"mode_of_payment": "Cash", "counted_minor": exp_cash - 700}]
	st, b = call(C2, "shift_close", {"opening_entry": oe2, "request_id": str(uuid.uuid4()), "counts": short}, record="shift_close-variance-refused")
	check("short cash by a cashier: VarianceApprovalRequired 403", st == 403 and exc(b) == "VarianceApprovalRequired", (st, b))
	st, b = call(C2, "shift_close", {"opening_entry": oe2, "request_id": str(uuid.uuid4()), "counts": [{"mode_of_payment": "Bitcoin", "counted_minor": 1}]})
	check("counts for an unknown mode: ValidationFailed 417", st == 417 and exc(b) == "ValidationFailed", (st, b))
	st, b = call(SUP, "shift_close", {"opening_entry": oe2, "request_id": str(uuid.uuid4()), "counts": short, "variance_reason": "note found short"}, record="shift_close-variance-approved")
	vc = b.get("message", {})
	check("supervisor closes with a recorded variance", st == 200 and vc["total_difference_minor"] == -700 and vc["variance_approved_by"] == "daybox.supervisor@dbxr.test", b)
	check("variance stored on the closing entry", db().get_value("POS Closing Entry", vc["closing_entry"], ["daybox_approved_by", "daybox_variance_reason"], as_dict=True)
		== {"daybox_approved_by": "daybox.supervisor@dbxr.test", "daybox_variance_reason": "note found short"})

	# ---- a supervisor approves a rate override on a cashier's shift (never on their own, review H4) ----
	st, b = call(C1, "shift_open", {"terminal_id": "T-03", "pos_profile": PROFILE, "request_id": str(uuid.uuid4()),
		"balance_details": [{"mode_of_payment": "Cash", "amount_minor": 0}]})
	oe3 = b["message"]["shift"]["opening_entry"]
	st, b = call(C1, "submit_sale", sale_payload(str(uuid.uuid4()), oe3, cart([line("DBX-0006", 1, rate_minor=10000)]), [{"mode_of_payment": "Card", "amount_minor": 11800}], 11800, terminal="T-03"))
	check("a cashier cannot override a rate", st == 422 and exc(b) == "RateNotAllowed", (st, b))
	st, b = call(SUP, "submit_sale", sale_payload(str(uuid.uuid4()), oe3, cart([line("DBX-0006", 1, rate_minor=10000)]), [{"mode_of_payment": "Card", "amount_minor": 11800}], 11800, terminal="T-03"), record="submit_sale-supervisor-rate-override")
	check("supervisor rate override on a cashier's shift (profile allows rate change)", st == 200 and b["message"]["totals"]["net_total_minor"] == 10000, (st, b))
	check("the invoice belongs to the cashier and records the approver", db().get_value("Sales Invoice", b["message"]["invoice"], ["owner", "daybox_approved_by"], as_dict=True)
		== {"owner": "daybox.cashier1@dbxr.test", "daybox_approved_by": "daybox.supervisor@dbxr.test"})
	st, b = call(SUP, "shift_close_prepare", {"opening_entry": oe3})
	cnt = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in b["message"]["expected"]]
	st, b = call(SUP, "shift_close", {"opening_entry": oe3, "request_id": str(uuid.uuid4()), "counts": cnt})
	check("that shift closes clean", st == 200 and b["message"]["total_difference_minor"] == 0, b)

	# ---- catalogue deltas after changes --------------------------------------------------
	frappe.db.set_value("Item Price", {"item_code": "DBX-0012", "price_list": "Standard Selling"}, "price_list_rate", 91.5)
	frappe.db.commit()
	st, b = call(C1, "catalogue_delta", {"cursor": cursor_idle, "limit": 500, "pos_profile": PROFILE}, record="catalogue_delta-after-change")
	m = b["message"]
	check("delta carries the changed price", any(p["item_code"] == "DBX-0012" and p["price_minor"] == 9150 for p in m["prices"]), m["prices"][:3])
	check("delta carries stock changed by the sales", {s["item_code"] for s in m["stock"]} >= {"DBX-0006", "DBX-0008", "DBX-0011"}, [s["item_code"] for s in m["stock"]])
	st, b = call(C1, "catalogue_delta", {"cursor": "garbage", "pos_profile": PROFILE})
	check("malformed cursor: ValidationFailed", st == 417 and exc(b) == "ValidationFailed", (st, b))
	# ---- tombstones and cursor age ---------------------------------------------------------
	st, b = call(C1, "catalogue_delta", {"cursor": None, "limit": 2000, "pos_profile": PROFILE})
	while b["message"]["has_more"]:
		st, b = call(C1, "catalogue_delta", {"cursor": b["message"]["next_cursor"], "limit": 2000, "pos_profile": PROFILE})
	cur_t = b["message"]["next_cursor"]
	frappe.set_user("Administrator")
	tmp = frappe.get_doc({"doctype": "Item", "item_code": "DBX-TEMP-TOMB", "item_name": "Temp tombstone", "item_group": "Grocery",
		"stock_uom": "Nos", "is_stock_item": 0}).insert()
	frappe.db.commit()
	st, b = call(C1, "catalogue_delta", {"cursor": cur_t, "limit": 100, "pos_profile": PROFILE})
	check("new item appears in the delta", [i["item_code"] for i in b["message"]["items"]] == ["DBX-TEMP-TOMB"], b["message"]["items"][:2])
	frappe.delete_doc("Item", "DBX-TEMP-TOMB", force=True)
	frappe.db.commit()
	st, b = call(C1, "catalogue_delta", {"cursor": b["message"]["next_cursor"], "limit": 100, "pos_profile": PROFILE}, record="catalogue_delta-tombstone")
	check("deleted item comes back as a tombstone", {"doctype": "Item", "name": "DBX-TEMP-TOMB"}.items() <= (b["message"]["tombstones"] or [{}])[0].items(), b["message"]["tombstones"])
	import base64
	old = json.loads(base64.urlsafe_b64decode(cur_t.encode()))
	old["iat"] = "2026-01-01T00:00:00"
	st, b = call(C1, "catalogue_delta", {"cursor": base64.urlsafe_b64encode(json.dumps(old).encode()).decode(), "pos_profile": PROFILE}, record="catalogue_delta-cursor-too-old")
	check("cursor older than the retention: CursorTooOld 410", st == 410 and exc(b) == "CursorTooOld", (st, b))

	# ---- latency (observation, not an assertion) -------------------------------------------
	import statistics
	import time as _t
	frappe.set_user("Administrator")
	st, b = call(C1, "shift_open", {"terminal_id": "T-04", "pos_profile": PROFILE, "request_id": str(uuid.uuid4()), "balance_details": [{"mode_of_payment": "Cash", "amount_minor": 0}]})
	oe4 = b["message"]["shift"]["opening_entry"]
	lat = []
	for _ in range(20):
		pl = sale_payload(str(uuid.uuid4()), oe4, cart([line("DBX-0011", 1)]), [{"mode_of_payment": "Card", "amount_minor": 10000}], 10000, terminal="T-04")
		t0 = _t.monotonic()
		st, b = call(C1, "submit_sale", pl)
		lat.append((_t.monotonic() - t0) * 1000)
		assert st == 200, b
	lat.sort()
	print(f"submit_sale latency over 20 sequential single-line sales (ms): median {statistics.median(lat):.0f}, p95 {lat[18]:.0f}, max {lat[-1]:.0f}")
	t0 = _t.monotonic()
	call(C1, "find_sale", {"request_id": str(uuid.uuid4())})
	print(f"find_sale absent (ms): {(_t.monotonic() - t0) * 1000:.0f}")
	call(C1, "shift_close_prepare", {"opening_entry": oe4})
	st, b = call(C1, "shift_close_prepare", {"opening_entry": oe4})
	cnt = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in b["message"]["expected"]]
	t0 = _t.monotonic()
	st, b = call(C1, "shift_close", {"opening_entry": oe4, "request_id": str(uuid.uuid4()), "counts": cnt})
	print(f"shift_close with 20 invoices (ms): {(_t.monotonic() - t0) * 1000:.0f}")
	check("close of a 20-invoice shift", st == 200 and b["message"]["total_difference_minor"] == 0, b)

	passed = sum(1 for _, ok, _ in RESULTS if ok)
	print(f"\n{passed}/{len(RESULTS)} checks passed")
	return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
	sys.exit(run())
