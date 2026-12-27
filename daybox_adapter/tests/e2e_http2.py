# SPDX-License-Identifier: GPL-3.0-only
"""HTTP end-to-end for the phase 2 operations, recording examples (numbered from 30) and measuring a 3-till load.

    DAYBOX_BASE=http://127.0.0.1:8653 env/bin/python -m daybox_adapter.tests.e2e_http2 [examples_dir]

Needs a running gunicorn, the tokens from ~/daybox-adapter-test.env and the fixtures of tests/support.py.
"""

import json
import statistics
import sys
import threading
import time
import uuid

import frappe
import requests

from daybox_adapter.tests import e2e_http as E
from daybox_adapter.tests import support as S
from daybox_adapter.tests.e2e_http import BASE, PROFILE, call, check, exc

C1, C2, SUP = "DAYBOX_CASHIER1_TOKEN", "DAYBOX_CASHIER2_TOKEN", "DAYBOX_SUPERVISOR_TOKEN"
CARD = lambda n, **kw: [{"mode_of_payment": "Card", "amount_minor": n, **kw}]  # noqa: E731


def uid():
	return str(uuid.uuid4())


def ln(code, qty=1, i=1, **kw):
	return {"line_id": f"L{i}", "item_code": code, "qty": qty, **kw}


def sale_body(oe, lines, tenders, expected, terminal="T-20", customer=None, rid=None, **cart_extra):
	c = {"pos_profile": PROFILE, "lines": lines, **cart_extra}
	if customer:
		c["customer"] = customer
	body = E.sale_payload(rid or uid(), oe, c, tenders, expected, terminal=terminal, **({"customer": customer} if customer else {}))
	return body


def open_shift(who, terminal, profile=PROFILE, cash=0):
	st, b = call(who, "shift_open", {"terminal_id": terminal, "pos_profile": profile, "request_id": uid(),
		"balance_details": [{"mode_of_payment": "Cash", "amount_minor": cash}]})
	return b["message"]["shift"]["opening_entry"]


def close_shift(who, oe):
	st, b = call(who, "shift_close_prepare", {"opening_entry": oe})
	cnt = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in b["message"]["expected"]]
	return call(who, "shift_close", {"opening_entry": oe, "request_id": uid(), "counts": cnt})


def run():
	S.init_site()
	S.ensure_fixtures()
	E._counter["n"] = 29
	S.close_stale(PROFILE)
	S.close_stale(S.PROFILE2)
	frappe.db.commit()
	oe = open_shift(C1, "T-20")

	st, b = call(C1, "session_end", {}, record="session_end")
	check("session_end reports the open shift and keeps it open", st == 200 and b["message"]["shift_open"] and b["message"]["opening_entry"] == oe, b)

	# ---- price preview, coupon, loyalty -------------------------------------------------------
	lines = [ln("DBX-0009", 2), ln("DBX-0012", 1, 2)]
	st, b = call(C1, "price_preview", {"lines": lines, "pos_profile": PROFILE, "additional_discount_pct": 5}, record="price_preview")
	m = b.get("message", {})
	payable = m["totals"]["payable_minor"]
	check("price_preview totals and lines", st == 200 and len(m["lines"]) == 2 and payable > 0 and m["extensions"]["effects"] == [], b)
	st, b = call(C1, "price_preview", {"lines": [ln("DBX-0009", 3)], "pos_profile": PROFILE, "customer": "DBX T Plain", "coupon_code": "R-CART"}, record="price_preview-coupon")
	eff = b["message"]["extensions"]["effects"]
	check("coupon preview returns a BillDiscount AppliedEffect", st == 200 and eff and eff[0]["kind"] == "BillDiscount" and eff[0]["amount_minor"] > 0, b)
	st, b = call(C1, "price_preview", {"lines": [ln("DBX-0009", 2)], "pos_profile": PROFILE, "customer": "DBX T Loyal", "redeem_loyalty_points": True, "loyalty_points": 30}, record="price_preview-loyalty")
	eff = b["message"]["extensions"]["effects"]
	check("loyalty preview returns a PaidByExtension AppliedEffect and the tender due", st == 200 and eff[0]["kind"] == "PaidByExtension" and eff[0]["amount_minor"] == 3000
		and b["message"]["totals"]["tender_due_minor"] == b["message"]["totals"]["payable_minor"] - 3000, b)
	st, b = call(C1, "price_preview", {"lines": [ln("DBX-0009", 2)], "pos_profile": PROFILE, "customer": "DBX T Credit", "redeem_loyalty_points": True, "loyalty_points": 5}, record="price_preview-redeem-no-program")
	check("redeem without a programme is refused at preview", st == 417 and b["daybox_error"]["details"]["reason"] == "no_loyalty_program", b)
	st, b = call(C1, "coupon_check", {"coupon_code": "R-CART", "customer": "DBX T Plain"}, record="coupon_check")
	check("coupon_check resolves the printed code to the document name", st == 200 and b["message"]["coupon_code"] == "R1-CART15", b)
	st, b = call(C1, "coupon_check", {"coupon_code": "R-EXPIRE", "customer": "DBX T Plain"}, record="coupon_check-expired")
	check("coupon_check expired", st == 417 and b["daybox_error"]["details"]["reason"] == "coupon_expired", b)

	# ---- the sale, then recent_sales, returns -------------------------------------------------
	rid = uid()
	body = sale_body(oe, lines, CARD(payable), payable, additional_discount_pct=5, rid=rid)
	st, b = call(C1, "submit_sale", body, record="submit_sale-preview-equals-submit")
	check("a sale at the previewed payable commits", st == 200 and b["message"]["totals"]["payable_minor"] == payable, b)
	inv = b["message"]["invoice"]
	st, b = call(C1, "recent_sales", {"limit": 5}, record="recent_sales")
	check("recent_sales lists the sale first and flags it returnable", st == 200 and b["message"]["sales"][0]["invoice"] == inv and b["message"]["sales"][0]["returnable"], b)
	st, b = call(C1, "recent_sales", {"scope": "profile", "mobile": "98765 43210", "date_from": time.strftime("%Y-%m-%d")}, record="recent_sales-filters")
	check("recent_sales filters answer", st == 200 and isinstance(b["message"]["sales"], list), b)
	frappe.db.rollback()
	rows = [r.name for r in frappe.get_doc("Sales Invoice", inv).items]
	st, b = call(C1, "return_prepare", {"invoice": inv, "rows": [{"row": rows[0], "qty": 1}]}, record="return_prepare")
	pm = b["message"]
	check("return_prepare quotes a partial refund and lists the original tenders", st == 200 and pm["returnable"] and 0 < pm["quote"]["refund_minor"] < payable
		and pm["original_tenders"][0]["mode_of_payment"] == "Card", b)
	refund = pm["quote"]["refund_minor"]
	def ret_body(rid_, invoice, rws, refunds, expected, reason="damaged", mode="original_tender", remarks=None):
		body = {"request_id": rid_, "terminal_id": "T-20", "opening_entry": oe, "return_against": invoice, "rows": rws, "refunds": refunds,
			"expected_refund_minor": expected, "reason_code": reason, "remarks": remarks, "refund_mode": mode}
		return {**body, "payload_hash": S.wire_hash(body)}  # the wire hash (doc 22 section 1.1)

	rr = uid()
	rb = ret_body(rr, inv, [{"row": rows[0], "qty": 1}], [{"mode_of_payment": "Card", "amount_minor": refund, "reference_no": "RRN77XX"}], refund)
	st, b = call(C1, "submit_return", rb, record="submit_return")
	check("partial return commits with the card refund", st == 200 and b["message"]["refunded_minor"] == refund and not b["message"]["replayed"], b)
	st, b = call(C1, "submit_return", rb, record="submit_return-replayed")
	check("return replay", st == 200 and b["message"]["replayed"], b)
	bad = ret_body(uid(), inv, [{"row": rows[0], "qty": 5}], [], 0)
	st, b = call(C1, "submit_return", bad, record="submit_return-cap-exceeded")
	check("return above the quantity left: ReturnCapExceeded 422", st == 422 and exc(b) == "ReturnCapExceeded", (st, b))
	bad = ret_body(uid(), inv, [{"row": rows[1], "qty": 1}], [{"mode_of_payment": "UPI", "amount_minor": 1, "reference_no": "REFX01"}], 1)
	st, b = call(C1, "submit_return", bad)
	check("a return of the wrong amount is refused (TotalsMismatch)", st == 422 and exc(b) == "TotalsMismatch", (st, b))

	# ---- credit note and credit note as a tender --------------------------------------------
	cust = S.new_customer("DBX E2E Credit")
	frappe.db.commit()
	cl = [ln("DBX-0009", 2)]
	st, b = call(C1, "price_preview", {"lines": cl, "pos_profile": PROFILE, "customer": cust})
	p2 = b["message"]["totals"]["payable_minor"]
	st, b = call(C1, "submit_sale", sale_body(oe, cl, CARD(p2), p2, customer=cust))
	inv2 = b["message"]["invoice"]
	frappe.db.rollback()
	rw2 = [r.name for r in frappe.get_doc("Sales Invoice", inv2).items]
	st, b = call(C1, "submit_return", ret_body(uid(), inv2, [{"row": rw2[0], "qty": 2}], [], p2, mode="credit_note"), record="submit_return-credit-note")
	cn = b.get("message", {}).get("credit_note", {}).get("invoice")
	check("credit note return: no refund tender, balance equals the return", st == 200 and b["message"]["refund_mode"] == "credit_note" and b["message"]["credit_note"]["balance_minor"] == p2, b)
	st, b = call(C1, "customer_search", {"term": cust, "include_balances": True}, record="customer_search-credit-balance")
	check("customer_search shows the credit balance and the note", st == 200 and b["message"]["customers"][0]["credit_balance_minor"] == p2, b)
	one = [ln("DBX-0012", 1)]
	st, b = call(C1, "price_preview", {"lines": one, "pos_profile": PROFILE, "customer": cust})
	due = b["message"]["totals"]["payable_minor"]
	tend = [{"mode_of_payment": "Cash", "amount_minor": 1000, "tendered_minor": 1000}, {"credit_note": cn, "amount_minor": due - 1000}]
	st, b = call(C1, "submit_sale", sale_body(oe, one, tend, due, customer=cust), record="submit_sale-credit-note-tender")
	check("credit note applied as a tender: invoice Paid, credit shown on the receipt", st == 200 and b["message"]["receipt"]["credit_applied_minor"] == due - 1000
		and b["message"]["outstanding_minor"] == 0, b)

	# ---- customers --------------------------------------------------------------------------
	tag = uid()[:6]
	cr = uid()
	st, b = call(C1, "customer_create", {"request_id": cr, "customer_name": f"E2E Cust {tag}", "mobile_no": f"+91 7{int(tag, 16) % 10**9:09d}", "email_id": f"e2e{tag}@example.test"}, record="customer_create")
	check("customer_create", st == 200 and not b["message"]["replayed"], b)
	cname = b["message"]["customer"]["name"]
	st, b = call(C1, "customer_create", {"request_id": cr, "customer_name": f"E2E Cust {tag}"}, record="customer_create-replayed")
	check("customer_create replay", st == 200 and b["message"]["replayed"] and b["message"]["customer"]["name"] == cname, b)
	st, b = call(C1, "customer_create", {"request_id": uid(), "customer_name": "Dup", "mobile_no": "+91 98765 43210"}, record="customer_create-duplicate-mobile")
	check("customer_create duplicate mobile refused", st == 417 and b["daybox_error"]["details"]["reason"] == "duplicate_mobile", b)
	st, b = call(C1, "customer_update", {"request_id": uid(), "customer": cname, "loyalty_program": "DBX Loyalty", "default_payment_mode": "UPI"}, record="customer_update")
	check("customer_update enrols and sets the default mode", st == 200 and b["message"]["customer"]["loyalty_program"] == "DBX Loyalty", b)
	st, b = call(C1, "customer_search", {"term": "9876543210", "include_balances": True}, record="customer_search-phone")
	check("customer_search by phone with loyalty balance", st == 200 and b["message"]["customers"][0]["name"] == "DBX T Loyal" and b["message"]["customers"][0]["loyalty_points"] >= 0, b)

	# ---- lookup, stock, reconcile ----------------------------------------------------------
	st, b = call(C1, "lookup_item", {"term": "DBXBC0012"}, record="lookup_item-barcode")
	check("lookup_item by barcode", st == 200 and b["message"]["hits"][0]["item"]["item_code"] == "DBX-0012", b)
	st, b = call(C1, "lookup_item", {"term": "DBX-001", "kind": "search", "limit": 3}, record="lookup_item-search")
	check("lookup_item search", st == 200 and len(b["message"]["hits"]) == 3, b)
	st, b = call(C1, "stock_availability", {"items": [{"item_code": "DBX-LAST1", "qty": 2}]}, record="stock_availability")
	check("stock_availability", st == 200 and b["message"]["rows"][0]["available_qty"] >= 0, b)
	st, b = call(C1, "catalogue_reconcile", {"mode": "buckets", "buckets": [], "bucket_prefix_len": 6}, record="catalogue_reconcile-baseline")
	mine = b["message"]["buckets"]
	st, b = call(C1, "catalogue_reconcile", {"mode": "buckets", "buckets": mine, "bucket_prefix_len": 6}, record="catalogue_reconcile-in-sync")
	check("catalogue_reconcile in sync", st == 200 and b["message"]["mismatched_prefixes"] == [], b)
	st, b = call(C1, "catalogue_reconcile", {"mode": "keys", "keys": ["DBX-0005", "DBX-GONE"]}, record="catalogue_reconcile-keys")
	check("catalogue_reconcile keys", st == 200 and b["message"]["missing_on_server"] == ["DBX-GONE"], b)

	# ---- cash movement and X report --------------------------------------------------------
	st, b = call(C1, "cash_movement", {"request_id": uid(), "terminal_id": "T-20", "opening_entry": oe, "kind": "pay_in", "mode_of_payment": "Cash", "amount_minor": 5000, "reason_code": "float"}, record="cash_movement")
	check("cash_movement pay_in", st == 200 and b["message"]["amount_minor"] == 5000, b)
	st, b = call(C1, "cash_reconciliation", {"opening_entry": oe}, record="cash_reconciliation")
	cash = {e["mode_of_payment"]: e for e in b["message"]["expected"]}["Cash"]
	check("X report includes the movement", st == 200 and cash["cash_movements_minor"] == 5000, b)

	# ---- payment attempts and the close fence ----------------------------------------------
	aid = "e2e-" + uid()[:10]
	for state, extra in (("created", {}), ("sent_to_device", {}), ("unknown", {"note": "timeout"})):
		st, b = call(C1, "payment_attempt_report", {"attempt": {"attempt_id": aid, "state": state, "mode_of_payment": "Card", "amount_minor": 5900, **extra}, "opening_entry": oe},
			record=f"payment_attempt_report-{state}")
	check("attempt is unknown", st == 200 and b["message"]["state"] == "unknown", b)
	st, b = call(C1, "payment_attempt_report", {"attempt": {"attempt_id": aid, "state": "declined", "mode_of_payment": "Card", "amount_minor": 5900}, "opening_entry": oe}, record="payment_attempt_report-illegal")
	check("unknown to declined is refused", st == 417 and b["daybox_error"]["details"]["reason"] == "illegal_transition", b)
	st, b = call(C1, "submit_sale", sale_body(oe, [ln("DBX-0012")], CARD(10800, attempt_id=aid), 10800), record="submit_sale-attempt-unknown")
	check("a sale on an unknown attempt: PaymentAttemptUnknown 409, no retry", st == 409 and exc(b) == "PaymentAttemptUnknown", (st, b))
	st, b = call(C1, "shift_close_prepare", {"opening_entry": oe}, record="shift_close_prepare-unconfirmed")
	check("prepare counts the unconfirmed attempt", st == 200 and b["message"]["unconfirmed_attempts"] == 1, b)
	st, b = call(C1, "shift_close", {"opening_entry": oe, "request_id": uid(), "counts": [{"mode_of_payment": "Cash", "counted_minor": 0}]}, record="shift_close-unconfirmed-attempt")
	check("close is refused while an attempt is unknown", st == 409 and exc(b) == "PaymentAttemptUnknown", (st, b))
	st, b = call(C1, "payment_attempt_resolve", {"attempt_id": aid, "resolution": "not_charged", "evidence": "x", "supervisor_token": "n/a"})
	check("a cashier cannot resolve: SupervisorRequired", st == 403 and exc(b) == "SupervisorRequired", (st, b))
	st, b = call(SUP, "payment_attempt_resolve", {"attempt_id": aid, "resolution": "not_charged", "evidence": "terminal shows no charge, slip 0042", "supervisor_token": "n/a"}, record="payment_attempt_resolve")
	check("a supervisor resolves it", st == 200 and b["message"]["state"] == "voided", b)
	st, b = call(C1, "shift_close_abort", {"opening_entry": oe}, record="shift_close_abort")
	check("shift_close_abort reopens the shift", st == 200 and b["message"]["shift"]["status"] == "Open", b)

	# ---- bill: preview (real rendering over HTTP), send, options, status -------------------
	st, b = call(C1, "bill_preview", {"invoice": inv}, record="bill_preview")
	check("bill_preview renders the saved bill with real assets", st == 200 and inv in b["message"]["html"] and not b["message"]["draft"], (st, str(b)[:300]))
	st, b = call(C1, "bill_preview", {"cart": {"pos_profile": PROFILE, "lines": [ln("DBX-0012", 2)]}}, record="bill_preview-unsaved-cart")
	check("bill_preview renders an unsaved cart as a draft", st == 200 and b["message"]["draft"] and "DBX-0012" in b["message"]["html"], (st, str(b)[:300]))
	frappe.set_user("Administrator")
	if not frappe.db.exists("Email Account", "DBX E2E Outgoing"):
		ea = frappe.new_doc("Email Account")
		ea.update({"email_account_name": "DBX E2E Outgoing", "email_id": "pos-e2e@dbxr.test", "enable_outgoing": 1, "default_outgoing": 1,
			"smtp_server": "localhost", "smtp_port": 2525, "enable_incoming": 0})
		ea.flags.ignore_validate = True
		ea.flags.ignore_mandatory = True
		ea.insert(ignore_permissions=True)
		frappe.db.commit()
	try:
		st, b = call(C1, "bill_options", {"invoice": inv}, record="bill_options")
		check("bill_options: email on, sms off, no auto send", st == 200 and b["message"]["channels"]["email"]["available"] and not b["message"]["channels"]["sms"]["available"]
			and not b["message"]["auto_send_active"], b)
		sb = {"request_id": uid(), "invoice": inv, "channel": "email", "to": "tcredit@example.test"}
		st, b = call(C1, "send_bill", sb, record="send_bill-email")
		check("send_bill email goes to the queue", st == 200 and b["message"]["status"] == "queued" and b["message"]["provider_ref"], b)
		st, b = call(C1, "send_bill", sb, record="send_bill-replayed")
		check("send_bill replay", st == 200 and b["message"]["replayed"], b)
		st, b = call(C1, "send_bill", {"request_id": uid(), "invoice": inv, "channel": "sms", "to": "+919000022222"}, record="send_bill-sms-not-configured")
		check("send_bill sms without a gateway: recorded as failed", st == 200 and b["message"]["status"] == "failed" and b["message"]["error"] == "sms_not_configured", b)
		st, b = call(C1, "bill_send_status", {"invoice": inv}, record="bill_send_status")
		check("bill_send_status lists both sends", st == 200 and len(b["message"]["sends"]) == 2, b)
	finally:
		frappe.set_user("Administrator")
		frappe.db.sql("delete from `tabEmail Account` where name='DBX E2E Outgoing'")
		frappe.db.commit()

	# ---- error body carries no traceback, malformed input is a DayBox error ---------------
	st, b = call(C1, "submit_sale", {"request_id": uid(), "payload_hash": "x", "terminal_id": "T", "opening_entry": oe, "cart": "{nope", "tenders": "[]", "expected_total_minor": 1}, record="submit_sale-malformed")
	check("malformed cart: ValidationFailed, no traceback in the body", st == 417 and exc(b) == "ValidationFailed" and "exc" not in b and "exception" not in b, (st, list(b)))

	# ---- the response is lost after commit: find_sale then resubmit ------------------------
	lost = uid()
	lb = sale_body(oe, [ln("DBX-0011")], CARD(10000), 10000, rid=lost)
	try:
		requests.post(BASE + E.PREFIX + "submit_sale", json=lb, headers={"Host": E.SITE, "Authorization": f"token {E.TOKENS[C1]}"}, timeout=0.05)
	except requests.exceptions.RequestException:
		pass  # the client gave up before reading the response
	time.sleep(4)
	st, b = call(C1, "find_sale", {"request_id": lost}, record="find_sale-after-lost-response")
	check("find_sale after a lost response says committed", st == 200 and b["message"]["state"] == "committed", b)
	st, b = call(C1, "submit_sale", lb)
	check("the resubmit is a replay, one invoice", st == 200 and b["message"]["replayed"] and len(E.invoices_for(lost)) == 1, b)

	# ---- 3 tills selling at once -----------------------------------------------------------
	st, b = close_shift(C1, oe)
	check("tills close clean", st == 200, b)
	profiles = [(C1, PROFILE, "T-L1"), (C2, S.PROFILE2, "T-L2")]
	third = "DBX P2 Counter 3"
	frappe.set_user("Administrator")
	if not frappe.db.exists("POS Profile", third):
		p = frappe.copy_doc(frappe.get_doc("POS Profile", S.PROFILE2))
		p.__newname = third
		p.insert(ignore_permissions=True)
		frappe.db.commit()
	S.ensure_series(third, "ACC-SINV-P2C-.YYYY.-")
	profiles.append((SUP, third, "T-L3"))
	shifts = {who: open_shift(who, term, prof) for who, prof, term in profiles}
	lat, errs, lock = [], [], threading.Lock()

	def load(label, items):
		bodies = {}
		for (who, prof, term), item in zip(profiles, items, strict=True):  # built here: the frappe context is not thread safe
			st, pv = call(who, "price_preview", {"lines": [ln(item)], "pos_profile": prof})
			pay = pv["message"]["totals"]["payable_minor"]
			bodies[who] = []
			for _ in range(8):
				body = sale_body(shifts[who], [ln(item)], CARD(pay), pay, terminal=term)
				body["cart"]["pos_profile"] = prof
				body["payload_hash"] = S.wire_hash(body)
				bodies[who].append(body)
		lat, errs, lock = [], [], threading.Lock()

		def till(who):
			for body in bodies[who]:
				t0 = time.monotonic()
				s_, bb = call(who, "submit_sale", body)
				with lock:
					lat.append((time.monotonic() - t0) * 1000)
					if s_ != 200:
						errs.append((s_, exc(bb)))

		ts = [threading.Thread(target=till, args=(p[0],)) for p in profiles]
		t0 = time.monotonic()
		[t.start() for t in ts]
		[t.join() for t in ts]
		wall = time.monotonic() - t0
		lat.sort()
		print(f"load ({label}): 3 tills x 8 sales in {wall:.1f}s; per-sale ms p50 {statistics.median(lat):.0f}, p95 {lat[int(len(lat) * .95) - 1]:.0f}, max {lat[-1]:.0f}; errors {errs}")
		check(f"3 tills selling at once ({label}): all 24 sales committed, no lock failures", len(lat) == 24 and not errs, errs)

	load("one series per profile, the same item", ("DBX-0011",) * 3)
	load("one series per profile, a different item per till", ("DBX-0011", "DBX-0012", "DBX-0009"))
	for who, prof, term in profiles:
		close_shift(who, shifts[who])
	frappe.set_user("Administrator")

	passed = sum(1 for _, ok, _ in E.RESULTS if ok)
	print(f"\n{passed}/{len(E.RESULTS)} checks passed")
	sys.exit(0 if passed == len(E.RESULTS) else 1)


if __name__ == "__main__":
	run()
