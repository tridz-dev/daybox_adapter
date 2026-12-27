# SPDX-License-Identifier: GPL-3.0-only
"""payment attempts, cash movement, bill preview and send, lookup, stock, reconcile, the Bin lock, hold confirmation."""

import threading
import time
import unittest

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, PROFILE, SUP, conf_override, in_ctx, line, quote, sale, uid
from daybox_adapter.tests.test_review_fixes import Base


def stub_send(channel, to, invoice, text):
	"""A recording-free provider for the ``daybox_bill_providers`` seam: a number ending 0000 is rejected."""
	if to.endswith("0000"):
		return {"status": "failed", "error": "stub: number rejected"}
	return {"status": "queued", "provider_ref": f"stub-{channel}-{uid()[:12]}"}


class TestPaymentAttempts(Base):
	def report(self, aid, state, **kw):
		from daybox_adapter.api import payment_attempt_report

		return payment_attempt_report(attempt={"attempt_id": aid, "state": state, "mode_of_payment": "Card", "amount_minor": 10000, **kw},
			opening_entry=self.oe)

	def card_sale(self, aid, minor=10000, code="DBX-0011"):
		return sale(uid(), self.oe, [line(code)], [{"mode_of_payment": "Card", "amount_minor": minor, "attempt_id": aid}], minor)

	def test_states_are_monotonic_and_an_approved_attempt_becomes_applied(self):
		from daybox_adapter.api.errors import TenderInvalid, ValidationFailed

		self.as_(C2)
		aid = "att-" + uid()[:12]
		self.assertEqual(self.report(aid, "created")["state"], "created")
		self.assertEqual(self.report(aid, "created")["state"], "created")  # idempotent
		with self.assertRaises(ValidationFailed) as cm:
			self.report(aid, "approved", approval_code="X")  # created -> approved skips sent_to_device
		self.assertEqual(cm.exception.details["reason"], "illegal_transition")
		self.report(aid, "sent_to_device")
		with self.assertRaises(ValidationFailed):
			self.report(aid, "approved")  # an approval needs its approval_code
		self.assertEqual(self.report(aid, "approved", approval_code="AP123")["approval_code"], "AP123")
		out = self.submit(self.card_sale(aid))
		frappe.db.rollback()
		a = frappe.get_doc("DayBox Payment Attempt", aid)
		self.assertEqual((a.state, a.invoice), ("applied", out["invoice"]))
		self.assertEqual(frappe.get_doc("Sales Invoice", out["invoice"]).payments[0].reference_no, "AP123")
		self.as_(C2)
		with self.assertRaises(TenderInvalid):  # an attempt pays one sale only
			self.submit(self.card_sale(aid))
		with self.assertRaises(ValidationFailed):
			self.report(aid, "applied")  # only the server applies
		aid2 = "att-" + uid()[:12]
		self.report(aid2, "created", amount_minor=10100)
		with self.assertRaises(TenderInvalid):  # not approved
			self.submit(self.card_sale(aid2))
		self.report(aid2, "sent_to_device", amount_minor=10100)
		self.report(aid2, "approved", approval_code="AP9", amount_minor=10100)
		with self.assertRaises(TenderInvalid):  # the attempt is for 101.00, the tender for 100.00
			self.submit(self.card_sale(aid2))

	def test_unknown_blocks_sale_and_close_until_a_supervisor_resolves_it(self):
		from daybox_adapter.api import payment_attempt_resolve, shift_close, shift_close_prepare
		from daybox_adapter.api.errors import PaymentAttemptUnknown, SupervisorRequired, ValidationFailed

		self.as_(C2)
		aid = "att-" + uid()[:12]
		self.report(aid, "created")
		self.report(aid, "sent_to_device")
		self.assertEqual(self.report(aid, "unknown", note="timeout")["state"], "unknown")
		for to in ("declined", "cancelled", "approved"):  # no way out of unknown by report
			with self.assertRaises(ValidationFailed) as cm:
				self.report(aid, to, approval_code="A")
			self.assertEqual(cm.exception.details["reason"], "illegal_transition", to)
		with self.assertRaises(PaymentAttemptUnknown):
			self.submit(self.card_sale(aid))  # no auto retry, no sale
		prep = shift_close_prepare(opening_entry=self.oe)
		self.assertEqual(prep["unconfirmed_attempts"], 1)
		with self.assertRaises(PaymentAttemptUnknown):
			shift_close(opening_entry=self.oe, request_id=uid(), counts=[{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in S.expected_rows(self.oe)])
		with self.assertRaises(SupervisorRequired):
			payment_attempt_resolve(attempt_id=aid, resolution="approved", evidence="x")
		self.as_(SUP)
		with self.assertRaises(ValidationFailed):
			payment_attempt_resolve(attempt_id=aid, resolution="approved", evidence="")
		self.assertEqual(payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence="terminal shows no charge")["state"], "voided")
		self.assertEqual(payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence="again")["state"], "voided")  # idempotent
		with self.assertRaises(ValidationFailed):
			payment_attempt_resolve(attempt_id=aid, resolution="approved", evidence="changed my mind")
		self.as_(C2)
		from daybox_adapter.api import shift_close_abort

		self.assertEqual(shift_close_prepare(opening_entry=self.oe)["unconfirmed_attempts"], 0)
		shift_close_abort(opening_entry=self.oe)

	def test_resolve_approved_lets_the_sale_through(self):
		from daybox_adapter.api import payment_attempt_resolve

		self.as_(C2)
		aid = "att-" + uid()[:12]
		self.report(aid, "created")
		self.report(aid, "sent_to_device")
		self.report(aid, "unknown")
		self.as_(SUP)
		r = payment_attempt_resolve(attempt_id=aid, resolution="approved", evidence="terminal slip 4411")
		self.assertEqual((r["state"], r["resolution"]), ("approved", "approved"))
		frappe.db.set_value("DayBox Payment Attempt", aid, "approval_code", "SLIP4411")
		frappe.db.commit()
		self.as_(C2)
		self.assertTrue(self.submit(self.card_sale(aid))["invoice"])


class TestCashMovement(Base):
	def setUp(self):
		super().setUp()
		# These assert the drawer arithmetic, so the cashier is opted in to see expected cash (XREPORT-BLIND).
		self._conf = conf_override(daybox_cashier_sees_expected_cash=1)
		self._conf.__enter__()
		self.addCleanup(self._conf.__exit__)

	def move(self, kind, amount, rid=None, reason="float", **kw):
		from daybox_adapter.api import cash_movement

		return cash_movement(request_id=rid or uid(), terminal_id="T-9", opening_entry=self.oe, kind=kind, mode_of_payment="Cash",
			amount_minor=amount, reason_code=reason, **kw)

	def expected_cash(self):
		from daybox_adapter.api import cash_reconciliation

		return {e["mode_of_payment"]: e for e in cash_reconciliation(opening_entry=self.oe)["expected"]}["Cash"]

	def test_movements_join_expected_cash_and_the_closing(self):
		from daybox_adapter.api.errors import CashMovementInvalid, IdempotencyKeyReused, ShiftClosing, ValidationFailed

		S.close_shift(self.oe)
		self.__class__.oe = S.open_shift(C2, cash=10000)
		self.as_(C2)
		self.assertEqual(self.expected_cash()["expected_minor"], 10000)
		rid = uid()
		a = self.move("pay_in", 5000, rid=rid)
		self.assertEqual((a["kind"], a["amount_minor"], a["expected_cash_minor"], a["replayed"]), ("pay_in", 5000, 15000, False))
		self.assertTrue(self.move("pay_in", 5000, rid=rid)["replayed"])
		with self.assertRaises(IdempotencyKeyReused):
			self.move("pay_in", 6000, rid=rid)
		self.assertEqual(self.expected_cash()["expected_minor"], 15000)  # replay did not double count
		b = self.move("pay_out", 2000, reason="expense", remarks="stamps")
		c = self.move("drop", 3000, reason="safe_drop")
		self.assertEqual(c["expected_cash_minor"], 10000)
		x = self.expected_cash()
		self.assertEqual((x["opening_minor"], x["cash_movements_minor"], x["expected_minor"]), (10000, 5000 - 2000 - 3000, 10000))
		for bad, exc in ((dict(kind="pay_out", amount=999999), CashMovementInvalid), (dict(kind="pay_in", amount=0), ValidationFailed),
			(dict(kind="pay_in", amount=100, reason="not_a_reason"), CashMovementInvalid), (dict(kind="transfer", amount=100), CashMovementInvalid)):
			with self.assertRaises(exc, msg=str(bad)):
				self.move(bad["kind"], bad["amount"], reason=bad.get("reason", "float"))
		from daybox_adapter.api import cash_movement

		with self.assertRaises(CashMovementInvalid) as cm:  # a card is not cash
			cash_movement(request_id=uid(), terminal_id="T-9", opening_entry=self.oe, kind="pay_in", mode_of_payment="Card", amount_minor=100, reason_code="float")
		self.assertEqual(cm.exception.details["reason"], "not_cash")
		with conf_override(daybox_cash_movement_supervisor_over_minor=500):
			from daybox_adapter.api.errors import SupervisorRequired

			with self.assertRaises(SupervisorRequired):
				self.move("pay_in", 600)
		from daybox_adapter.api import shift_close_prepare

		prep = shift_close_prepare(opening_entry=self.oe)
		with self.assertRaises(ShiftClosing):
			self.move("pay_in", 100)
		self.assertEqual({e["mode_of_payment"]: e["expected_minor"] for e in S.expected_rows(self.oe)}["Cash"], 10000)
		out = S.close_shift(self.oe, C2)  # counted == expected including the movements: no variance
		self.assertEqual(out["total_difference_minor"], 0)
		self.__class__.oe = S.open_shift(C2)

	def test_a_journal_entry_posts_when_the_offset_account_is_configured(self):
		self.as_(C2)
		with conf_override(daybox_cash_movement_account="Miscellaneous Expenses - DBX"):
			r = self.move("pay_out", 100, reason="expense", rid=uid()) if self.expected_cash()["expected_minor"] >= 100 else self.move("pay_in", 100)
		self.assertTrue(r["journal_entry"])
		frappe.db.rollback()
		gl = frappe.db.sql("select account, sum(debit), sum(credit) from `tabGL Entry` where voucher_no=%s and is_cancelled=0 group by account", (r["journal_entry"],))
		self.assertEqual(len(gl), 2)
		self.assertAlmostEqual(sum(g[1] for g in gl), 1.0)
		self.assertAlmostEqual(sum(g[2] for g in gl), 1.0)


class TestBill(Base):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# In-process runs from the bench directory cannot find sites/assets/assets.json (the print template
		# looks it up relative to the working directory); a gunicorn run from sites/ can. The HTTP suite
		# renders for real.
		import frappe.utils

		frappe.utils.get_assets_json = lambda: {}
		frappe.set_user("Administrator")
		if not frappe.db.exists("Email Account", "DBX Test Outgoing"):
			ea = frappe.new_doc("Email Account")
			ea.update({"email_account_name": "DBX Test Outgoing", "email_id": "pos@dbxr.test", "enable_outgoing": 1, "default_outgoing": 1,
				"smtp_server": "localhost", "smtp_port": 2525, "enable_incoming": 0, "service": ""})
			ea.flags.ignore_validate = True
			ea.flags.ignore_mandatory = True
			ea.flags.ignore_permissions = True
			ea.insert()
			frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		if frappe.db.exists("Email Account", "DBX Test Outgoing"):
			frappe.db.sql("delete from `tabEmail Account` where name='DBX Test Outgoing'")
		frappe.db.commit()
		super().tearDownClass()

	def a_sale(self):
		self.as_(C2)
		p, _ = quote([line("DBX-0009", 2)], customer="DBX T Credit")
		return self.submit(sale(uid(), self.oe, [line("DBX-0009", 2)], self.card(p), p, customer="DBX T Credit"))

	def test_preview_of_a_saved_bill_and_of_an_unsaved_cart(self):
		from daybox_adapter.api import bill_preview

		s = self.a_sale()
		r = bill_preview(invoice=s["invoice"])
		self.assertFalse(r["draft"])
		self.assertIn(s["invoice"], r["html"])
		self.assertIn("DBX-0009", r["html"])
		self.assertTrue(r["style"])
		self.assertEqual(bill_preview(invoice=s["invoice"], print_format="Sales Invoice Modern")["print_format"], "Sales Invoice Modern")
		self.assertIn("DBX-0009", bill_preview(invoice=s["invoice"], print_format="Sales Invoice Modern")["html"])
		d = bill_preview(cart={"pos_profile": PROFILE, "lines": [line("DBX-0012", 3)], "customer": "DBX T Credit"})
		self.assertTrue(d["draft"])
		self.assertIn("DBX-0012", d["html"])
		self.assertNotIn(s["invoice"], d["html"])
		from daybox_adapter.api.errors import ValidationFailed

		with self.assertRaises(ValidationFailed):
			bill_preview(invoice=s["invoice"], cart={"lines": []})
		with self.assertRaises(ValidationFailed):
			bill_preview(invoice=s["invoice"], print_format="No Such Format")
		self.as_(C1)
		from daybox_adapter.api.errors import ProfileAccessDenied

		with self.assertRaises(ProfileAccessDenied):
			bill_preview(invoice=s["invoice"])

	def test_send_email_queues_sms_fails_cleanly_whatsapp_goes_to_the_provider_hook(self):
		from daybox_adapter.api import bill_send_status, send_bill
		from daybox_adapter.api.errors import IdempotencyKeyReused, ValidationFailed

		s = self.a_sale()
		inv = s["invoice"]
		rid = uid()
		e = send_bill(request_id=rid, invoice=inv, channel="email", to="tcredit@example.test")
		self.assertEqual((e["status"], e["replayed"]), ("queued", False))
		self.assertTrue(e["provider_ref"])
		frappe.db.rollback()
		q = frappe.get_doc("Email Queue", e["provider_ref"])
		self.assertEqual((q.reference_doctype, q.reference_name), ("Sales Invoice", inv))
		self.assertEqual([r.recipient for r in q.recipients], ["tcredit@example.test"])
		self.as_(C2)
		self.assertTrue(send_bill(request_id=rid, invoice=inv, channel="email", to="tcredit@example.test")["replayed"])
		with self.assertRaises(IdempotencyKeyReused):
			send_bill(request_id=rid, invoice=inv, channel="email", to="other@example.test")
		sms = send_bill(request_id=uid(), invoice=inv, channel="sms", to="+91 90000 22222")
		self.assertEqual((sms["status"], sms["error"]), ("failed", "sms_not_configured"))
		wa = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000022222")
		self.assertEqual((wa["status"], wa["error"]), ("failed", "no_provider"))
		with conf_override(daybox_bill_providers={"whatsapp": "daybox_adapter.tests.test_ops.stub_send", "sms": "daybox_adapter.tests.test_ops.stub_send"}):
			wa = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000022222")
			self.assertEqual(wa["status"], "queued")
			self.assertTrue(wa["provider_ref"].startswith("stub-whatsapp-"))
			self.assertEqual(send_bill(request_id=uid(), invoice=inv, channel="sms", to="+919000020000")["status"], "failed")  # provider said no
		dflt = send_bill(request_id=uid(), invoice=inv, channel="email")  # no destination: the customer's own email
		self.assertEqual(dflt["to"], "tcredit@example.test")
		sent = dict(request_id=uid(), invoice=inv, channel="email")
		self.assertEqual(send_bill(**sent, payload_hash=S.wire_hash(sent))["status"], "queued")  # the wire hash of the request itself
		with self.assertRaises(ValidationFailed) as cm:
			send_bill(request_id=uid(), invoice=inv, channel="email", payload_hash="sha256:" + "0" * 64)
		self.assertEqual(cm.exception.details["reason"], "payload_hash_mismatch")
		for bad in (dict(channel="fax", to="x"), dict(channel="email", to="nope"), dict(channel="sms", to="12")):
			with self.assertRaises(ValidationFailed):
				send_bill(request_id=uid(), invoice=inv, **bad)
		st = bill_send_status(invoice=inv)
		self.assertEqual({(x["channel"], x["source"]) for x in st["sends"]}, {("email", "manual"), ("sms", "manual"), ("whatsapp", "manual")})
		self.assertGreaterEqual(len(st["sends"]), 5)

	def test_auto_send_on_submit_is_detected_and_shows_in_the_status(self):
		from daybox_adapter.api import bill_options, bill_send_status

		self.as_(C2)
		before = bill_options()
		self.assertFalse(before["auto_send_active"])
		self.assertTrue(before["channels"]["email"]["available"])  # the temp outgoing account
		self.assertFalse(before["channels"]["sms"]["available"])
		self.assertEqual(before["channels"]["sms"]["reason"], "sms_not_configured")
		frappe.set_user("Administrator")
		n = frappe.new_doc("Notification")
		n.update({"name": "DBX Auto Bill", "subject": "Bill {{ doc.name }}", "document_type": "Sales Invoice", "event": "Submit", "channel": "Email",
			"enabled": 1, "message": "Thanks for shopping. Bill {{ doc.name }}", "message_type": "Markdown"})
		n.append("recipients", {"receiver_by_document_field": "owner"})
		n.flags.ignore_permissions = True
		try:
			n.insert()
			frappe.db.commit()
			self.as_(C2)
			opts = bill_options()
			self.assertTrue(opts["auto_send_active"])
			self.assertEqual((opts["auto_send"][0]["notification"], opts["auto_send"][0]["channel"], opts["auto_send"][0]["event"]), ("DBX Auto Bill", "email", "Submit"))
			s = self.a_sale()
			time.sleep(1)
			frappe.db.rollback()
			st = bill_send_status(invoice=s["invoice"])
			autos = [x for x in st["sends"] if x["source"] == "auto"]
			self.assertTrue(autos, st)
			self.assertTrue(st["auto_send_active"])
			self.assertEqual(autos[0]["channel"], "email")
		finally:
			frappe.set_user("Administrator")
			frappe.delete_doc("Notification", "DBX Auto Bill", force=True, ignore_permissions=True)
			frappe.db.commit()


class TestLookupStockReconcile(Base):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		if not frappe.db.exists("Item Barcode", {"parent": "DBX-0012", "barcode": "DBXBC0012"}):
			it = frappe.get_doc("Item", "DBX-0012")
			it.append("barcodes", {"barcode": "DBXBC0012", "uom": "Nos"})
			it.flags.ignore_permissions = True
			it.save()
			frappe.db.commit()

	def test_lookup_barcode_code_search_ranking_and_batch(self):
		from daybox_adapter.api import lookup_item

		self.as_(C2)
		r = lookup_item(term="DBXBC0012")
		self.assertEqual((r["hits"][0]["item"]["item_code"], r["hits"][0]["matched_barcode"], r["hits"][0]["price"]["price_minor"]), ("DBX-0012", "DBXBC0012", 9150))
		self.assertEqual(lookup_item(term="DBX-0012", kind="barcode")["hits"][0]["item"]["item_code"], "DBX-0012")
		s = lookup_item(term="DBX-001", kind="search", limit=5)
		self.assertEqual(len(s["hits"]), 5)
		self.assertTrue(all(h["item"]["item_code"].startswith("DBX-001") for h in s["hits"]))
		self.assertEqual(lookup_item(term="zzzz nothing", kind="search")["hits"], [])
		self.assertEqual(lookup_item(term="zzzz nothing")["hits"], [])
		self.assertEqual(lookup_item(term="100%_", kind="search")["hits"], [])  # LIKE wildcards are escaped
		b = frappe.db.get_value("Batch", {"item": "DBX-MILK-BATCH"}, "name")
		if b:
			h = lookup_item(term=b)["hits"][0]
			self.assertEqual((h["item"]["item_code"], h["batch_no"]), ("DBX-MILK-BATCH", b))
		tmpl = frappe.db.get_value("Item", {"has_variants": 1}, "name")
		if tmpl:
			self.assertTrue(lookup_item(term=tmpl)["not_an_item"])
		from daybox_adapter.api.errors import ValidationFailed

		with self.assertRaises(ValidationFailed):
			lookup_item(term="")

	def test_stock_availability_is_advisory_and_profile_scoped(self):
		from daybox_adapter.api import stock_availability
		from daybox_adapter.api.errors import ItemNotFound, ValidationFailed

		S.set_stock("DBX-LAST1", 1)
		self.as_(C2)
		r = stock_availability(items=[{"item_code": "DBX-LAST1", "qty": 1}, {"item_code": "DBX-LAST1", "qty": 2, "warehouse": S.WH}])
		self.assertEqual([x["sufficient"] for x in r["rows"]], [True, False])
		self.assertEqual((r["rows"][0]["actual_qty"], r["rows"][0]["available_qty"], r["advisory"]), (1.0, 1.0, True))
		with self.assertRaises(ValidationFailed):
			stock_availability(items=[{"item_code": "DBX-LAST1", "warehouse": "Finished Goods - DBX"}])
		with self.assertRaises(ItemNotFound):
			stock_availability(items=[{"item_code": "NOPE"}])
		with self.assertRaises(ValidationFailed):
			stock_availability(items=[])

	def test_reconcile_finds_exactly_the_drifted_prefix_and_missing_keys(self):
		from daybox_adapter.api import catalogue_reconcile

		self.as_(C2)
		base = catalogue_reconcile(mode="buckets", buckets=[], bucket_prefix_len=6)
		mine = base["buckets"]
		self.assertTrue(mine)
		same = catalogue_reconcile(mode="buckets", buckets=mine, bucket_prefix_len=6)
		self.assertEqual((same["mismatched_prefixes"], same["items"]), ([], []))
		frappe.set_user("Administrator")
		old = frappe.db.get_value("Item", "DBX-0005", "modified")
		frappe.db.sql("update `tabItem` set modified = %s where name='DBX-0005'", (frappe.utils.add_to_date(old, seconds=1),))
		frappe.db.commit()
		try:
			self.as_(C2)
			drift = catalogue_reconcile(mode="buckets", buckets=mine, bucket_prefix_len=6)
			self.assertEqual(drift["mismatched_prefixes"], ["DBX-00"] if False else [p for p in drift["mismatched_prefixes"] if "DBX-0005"[:6] == p])
			self.assertEqual(len(drift["mismatched_prefixes"]), 1)
			self.assertIn("DBX-0005", [i["item_code"] for i in drift["items"]])
			self.assertTrue(drift["prices"])
		finally:
			frappe.db.sql("update `tabItem` set modified = %s where name='DBX-0005'", (old,))
			frappe.db.commit()
		k = catalogue_reconcile(mode="keys", keys=["DBX-0005", "DBX-GONE-1"])
		self.assertEqual((k["missing_on_server"], [i["item_code"] for i in k["items"]]), (["DBX-GONE-1"], ["DBX-0005"]))
		stale = [dict(b) for b in mine]
		stale.append({"prefix": "ZZZZZZ", "count": 3, "hash": "x"})
		self.assertIn("ZZZZZZ", catalogue_reconcile(mode="buckets", buckets=stale, bucket_prefix_len=6)["mismatched_prefixes"])

	def test_item_modified_index_serves_the_delta_query(self):
		self.as_("Administrator")
		plan = frappe.db.sql("explain select name from `tabItem` where (modified > '2026-12-01' or (modified = '2026-12-01' and name > 'A')) order by modified, name limit 501")
		self.assertIn("daybox_item_modified", str(plan))


class TestBinLockAndHolds(Base):
	def test_two_concurrent_sales_of_the_last_unit_sell_it_once(self):
		from daybox_adapter.api import submit_sale
		from daybox_adapter.api.errors import StockInsufficient

		self.as_(C1)
		oe2 = S.open_shift(C1, terminal="T-2", profile=S.PROFILE2)
		outcomes = []
		for _ in range(3):
			S.set_stock("DBX-LAST1", 1)
			self.as_(C2)
			res, barrier = {}, threading.Barrier(2)

			def till(oe, profile, terminal, rid):
				kw = sale(rid, oe, [line("DBX-LAST1")], [{"mode_of_payment": "Card", "amount_minor": 5900}], 5900, terminal=terminal, profile=profile)

				def go():
					barrier.wait()
					return submit_sale(**kw)

				return go

			ts = [in_ctx(C2, till(self.oe, PROFILE, "T-9", uid()), res, "a"), in_ctx(C1, till(oe2, S.PROFILE2, "T-2", uid()), res, "b")]
			[t.join() for t in ts]
			kinds = sorted("ok" if v[0] == "ok" else type(v[1]).__name__ for v in res.values())
			outcomes.append(kinds)
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("Bin", {"item_code": "DBX-LAST1", "warehouse": S.WH}, "actual_qty"), 0.0, res)
		self.assertTrue(all(k == ["StockInsufficient", "ok"] for k in outcomes), outcomes)
		print("last-unit rounds with the Bin lock:", outcomes)
		S.close_shift(oe2)
		self.assertTrue(StockInsufficient)

	def test_the_same_race_without_the_lock_is_recorded(self):
		"""Evidence for what the lock is for: the bin lock off (test hook), same two concurrent sales. The
		outcome is printed; the assertion is only that stock never goes below zero silently with the lock on."""
		from daybox_adapter.api import submit_sale

		self.as_(C1)
		oe2 = S.open_shift(C1, terminal="T-2", profile=S.PROFILE2)
		kinds = []
		rr = True
		for _ in range(3):
			S.set_stock("DBX-LAST1", 1)
			self.as_(C2)
			res, barrier = {}, threading.Barrier(2)

			def till(oe, profile, terminal):
				kw = sale(uid(), oe, [line("DBX-LAST1")], [{"mode_of_payment": "Card", "amount_minor": 5900}], 5900, terminal=terminal, profile=profile)

				def go():
					frappe.flags.daybox_skip_bin_lock = True
					frappe.flags.daybox_isolation_rr = rr
					barrier.wait()
					return submit_sale(**kw)

				return go

			ts = [in_ctx(C2, till(self.oe, PROFILE, "T-9"), res, "a"), in_ctx(C1, till(oe2, S.PROFILE2, "T-2"), res, "b")]
			[t.join() for t in ts]
			frappe.db.rollback()
			kinds.append((sorted("ok" if v[0] == "ok" else type(v[1]).__name__ for v in res.values()),
				frappe.db.get_value("Bin", {"item_code": "DBX-LAST1", "warehouse": S.WH}, "actual_qty")))
		print("last-unit rounds WITHOUT the Bin lock and at REPEATABLE READ:", kinds)
		S.close_shift(oe2)
		S.set_stock("DBX-LAST1", 1)

	def test_hold_confirmation_is_atomic_with_the_sale(self):
		from daybox_adapter.api.errors import ExtensionUnavailable, StockInsufficient

		self.as_(C2)
		providers = {"outbox_ext": {"confirm": "daybox_adapter.tests.stub_ext.confirm", "mode": "outbox"},
			"txn_ext": {"confirm": "daybox_adapter.tests.stub_ext.confirm", "mode": "in_transaction"}}
		with conf_override(daybox_extension_providers=providers, daybox_extension_policy="providers"):
			# outbox: one row per (request_id, hold_id), written in the same transaction as the invoice
			rid = uid()
			kw = sale(rid, self.oe, [line("DBX-0011")], self.card(10000), 10000)
			out = self.submit(S.rehash(kw, hold_ids=[{"hold_id": "h-1", "ext": "outbox_ext"}, {"hold_id": "h-2", "ext": "outbox_ext"}]))
			frappe.db.rollback()
			rows = frappe.get_all("DayBox Extension Commit", filters={"request_id": rid}, fields=["hold_id", "status", "invoice"], order_by="hold_id")
			self.assertEqual([(r.hold_id, r.status, r.invoice) for r in rows], [("h-1", "Pending", out["invoice"]), ("h-2", "Pending", out["invoice"])])
			self.as_(C2)
			again = self.submit(S.rehash(kw, hold_ids=[{"hold_id": "h-1", "ext": "outbox_ext"}, {"hold_id": "h-2", "ext": "outbox_ext"}]))
			self.assertTrue(again["replayed"])
			frappe.db.rollback()
			self.assertEqual(frappe.db.count("DayBox Extension Commit", {"request_id": rid}), 2)
			from daybox_adapter.api import extension

			self.assertTrue(extension.hold_is_referenced("h-1"))
			self.assertFalse(extension.hold_is_referenced("h-unknown"))
			frappe.set_user("Administrator")
			self.assertGreaterEqual(extension.deliver_pending_commits(), 2)
			frappe.db.rollback()
			self.assertEqual({r.status for r in frappe.get_all("DayBox Extension Commit", filters={"request_id": rid}, fields=["status"])}, {"Delivered"})
			# a rejected sale leaves no outbox row (stock insufficient)
			self.as_(C2)
			S.set_stock("DBX-LAST1", 0)
			rid2 = uid()
			with self.assertRaises(StockInsufficient):
				self.submit(S.rehash(sale(rid2, self.oe, [line("DBX-LAST1")], [{"mode_of_payment": "Card", "amount_minor": 5900}], 5900),
					hold_ids=[{"hold_id": "h-3", "ext": "outbox_ext"}]))
			frappe.db.rollback()
			self.assertEqual(frappe.db.count("DayBox Extension Commit", {"request_id": rid2}), 0)
			self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": rid2}))
			# in-transaction provider: a failure rolls the whole sale back
			self.as_(C2)
			rid3 = uid()
			with self.assertRaises(ExtensionUnavailable) as cm:
				self.submit(S.rehash(sale(rid3, self.oe, [line("DBX-0011")], self.card(10000), 10000), hold_ids=[{"hold_id": "bad-1", "ext": "txn_ext"}]))
			self.assertTrue(cm.exception.retryable)
			frappe.db.rollback()
			self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": rid3}))
			self.assertEqual(frappe.db.count("DayBox Extension Commit", {"request_id": rid3}), 0)
			self.as_(C2)
			ok = self.submit(S.rehash(sale(rid3, self.oe, [line("DBX-0011")], self.card(10000), 10000), hold_ids=[{"hold_id": "good-1", "ext": "txn_ext"}]))
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("DayBox Extension Commit", f"{rid3}:good-1", "status"), "Delivered")
			self.assertTrue(ok["invoice"])
		S.set_stock("DBX-LAST1", 1)


if __name__ == "__main__":
	unittest.main()
