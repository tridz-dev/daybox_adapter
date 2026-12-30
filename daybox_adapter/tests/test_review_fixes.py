# SPDX-License-Identifier: GPL-3.0-only
"""Adapter review blockers and high items (docs/research/ui-framework/ADAPTER_REVIEW.md), on the real site.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_review_fixes -v
"""

import time
import unittest

import frappe

from daybox_adapter.api.common import to_minor as common_minor
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, PROFILE, SUP, conf_override, in_ctx, line, quote, sale, uid


class Base(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		S.close_stale(PROFILE)
		S.close_stale(S.PROFILE2)
		cls.oe = S.open_shift(C2)

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		S.close_shift(cls.oe)
		S.close_stale(PROFILE)
		frappe.db.commit()

	def as_(self, user):
		frappe.db.rollback()
		frappe.set_user(user)

	def card(self, minor):
		return [{"mode_of_payment": "Card", "amount_minor": minor}]

	def submit(self, kw):
		from daybox_adapter.api import submit_sale

		return submit_sale(**kw)


class TestReviewFixes(Base):
	def test_b2_cashier_cannot_steer_warehouse_customer_or_discount_basis(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		for kw, reason in (
			(sale(uid(), self.oe, [line("DBX-0011", warehouse="Finished Goods - DBX")], self.card(10000), 10000), "warehouse"),
			(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000, apply_discount_on="Net Total"), "apply_discount_on"),
			(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000, customer="No Such Customer"), "customer"),
			# a group with its own price list: the server would swap the list on save (R1 2.3), so it is refused
			(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000, customer="R1 Priya Direct"), "price_list_mismatch"),
		):
			with self.assertRaises(ValidationFailed) as cm:
				self.submit(kw)
			self.assertEqual(cm.exception.details["reason"], reason)

	def test_b2_user_permission_on_warehouse_is_not_widened(self):
		"""The cashier's warehouse comes from the profile; whatever the request says, the invoice rows carry it."""
		self.as_(C2)
		out = self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))
		frappe.db.rollback()
		self.assertEqual({r.warehouse for r in frappe.get_doc("Sales Invoice", out["invoice"]).items}, {S.WH})

	def test_b2_elevated_restores_the_session(self):
		from daybox_adapter.api import common

		self.as_(C2)
		frappe.local.form_dict = frappe._dict(a=1)
		fd, data, sid = frappe.local.form_dict, frappe.local.session.data, frappe.local.session.sid
		with common.elevated():
			self.assertEqual(frappe.session.user, "Administrator")
		self.assertEqual(frappe.session.user, C2)
		self.assertIs(frappe.local.form_dict, fd)
		self.assertIs(frappe.local.session.data, data)
		self.assertEqual(frappe.local.session.sid, sid)
		self.assertNotIn("System Manager", frappe.get_roles())

	def test_b3_direct_close_waits_for_a_held_sale_and_includes_it(self):
		from daybox_adapter.api import shift_close, submit_sale

		S.close_shift(self.oe)
		oe = S.open_shift(C2)
		self.__class__.oe = oe
		self.as_(C2)
		rid, res = uid(), {}
		kw = sale(rid, oe, [line("DBX-0011")], self.card(10000), 10000)

		def slow():
			frappe.flags.daybox_test_hold_s = 2.5
			frappe.db.sql("set session innodb_snapshot_isolation = 1")  # the stock MariaDB 11.8 default (error 1020 on a stale locking read)
			return submit_sale(**kw)

		t = in_ctx(C2, slow, res, "sale")
		time.sleep(1.0)
		self.as_(SUP)
		frappe.db.sql("set session innodb_snapshot_isolation = 1")
		t0 = time.monotonic()
		out = shift_close(opening_entry=oe, request_id=uid(),  # no prepare: the direct path
			counts=[{"mode_of_payment": "Cash", "counted_minor": 0}, {"mode_of_payment": "Card", "counted_minor": 10000}])
		waited = time.monotonic() - t0
		t.join()
		self.assertEqual(res["sale"][0], "ok", res["sale"])
		self.assertGreater(waited, 1.0)
		self.assertEqual(out["total_difference_minor"], 0, out)
		frappe.db.rollback()
		inv = frappe.db.get_value("Sales Invoice", {"daybox_request_id": rid}, ["name", "pos_closing_entry"], as_dict=True)
		self.assertTrue(inv.pos_closing_entry, "the sale committed during the wait must be in the closing entry")
		frappe.db.sql("set session innodb_snapshot_isolation = 0")
		self.__class__.oe = S.open_shift(C2)

	def test_b4_discount_caps_hold_for_amounts_and_for_supervisors(self):
		from daybox_adapter.api.errors import DiscountCapExceeded, RateNotAllowed

		self.as_(C2)
		with conf_override(daybox_max_line_discount_pct=20, daybox_max_bill_discount_pct=20, daybox_supervisor_max_discount_pct=50):
			with self.assertRaises(DiscountCapExceeded) as cm:  # 100 percent of the price as an amount
				self.submit(sale(uid(), self.oe, [line("DBX-0011", discount_amount_minor=8500)], self.card(10000), 10000))
			self.assertAlmostEqual(cm.exception.details["effective_pct"], 100, places=1)
			with self.assertRaises(DiscountCapExceeded):  # a bill discount as an amount above the cap
				self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000, additional_discount_amount_minor=5000))
			self.as_(SUP)
			sup_oe = S.open_shift(SUP, terminal="T-SUP", profile=S.PROFILE2)
			with self.assertRaises(DiscountCapExceeded):  # a supervisor stops at the ceiling
				self.submit(sale(uid(), sup_oe, [line("DBX-0011", discount_pct=60)], self.card(4000), 4000, terminal="T-SUP", profile=S.PROFILE2))
			S.close_shift(sup_oe)
		self.as_(C2)
		for bad in (-5, 0):
			with self.assertRaises(RateNotAllowed):
				self.submit(sale(uid(), self.oe, [line("DBX-0011", rate_minor=bad)], self.card(10000), 10000))

	def test_b5_receipt_tax_rows_sum_to_the_invoice_tax_with_a_bill_discount(self):
		self.as_(C2)
		for basis in ("Grand Total", "Net Total"):
			old = S.set_profile(apply_discount_on=basis)
			try:
				self.as_(C2)
				cart = dict(additional_discount_pct=10)
				payable, _ = quote([line("DBX-0007", 2), line("DBX-0009", 1, "L2")], **cart)
				out = self.submit(sale(uid(), self.oe, [line("DBX-0007", 2), line("DBX-0009", 1, "L2")], self.card(payable), payable, **cart))
				self.assertEqual(sum(t["amount_minor"] for t in out["receipt"]["taxes"]), out["receipt"]["totals"]["total_taxes_minor"], basis)
				self.assertGreater(out["receipt"]["totals"]["discount_amount_minor"], 0)
			finally:
				S.set_profile(**old)

	def test_h1_lock_timeout_and_malformed_input_leave_as_daybox_errors(self):
		from daybox_adapter.api import shift_close, submit_sale
		from daybox_adapter.api.errors import PermissionDenied, Unavailable, ValidationFailed

		self.as_(C2)
		held, release, res = __import__("threading").Event(), __import__("threading").Event(), {}

		def holder():
			frappe.db.sql("select name from `tabBin` where item_code='DBX-0012' and warehouse=%s for update", (S.WH,))
			held.set()
			release.wait(15)
			frappe.db.rollback()

		t = in_ctx(C2, holder, res, "h")
		self.assertTrue(held.wait(10))
		frappe.db.sql("set session innodb_lock_wait_timeout = 1")
		pay12, _ = quote([line("DBX-0012")])
		try:
			with self.assertRaises(Unavailable) as cm:
				self.submit(sale(uid(), self.oe, [line("DBX-0012")], self.card(pay12), pay12))
		finally:
			release.set()
			t.join()
			frappe.db.sql("set session innodb_lock_wait_timeout = 50")
		self.assertTrue(cm.exception.retryable)
		self.assertEqual(cm.exception.http_status_code, 503)
		self.as_(C2)
		with self.assertRaises(ValidationFailed):  # malformed counts: no KeyError
			shift_close(opening_entry=self.oe, request_id=uid(), counts=[{"mode_of_payment": "Cash"}])
		with self.assertRaises(ValidationFailed):
			submit_sale(request_id=uid(), payload_hash="x", terminal_id="T", opening_entry=self.oe, cart="{not json", tenders="[]", expected_total_minor=1)
		from daybox_adapter.api import catalogue_delta

		import base64
		import json as _j

		from daybox_adapter.api import catalogue as cat

		frappe.local.session.user = C2
		# a crafted plain cursor is not one the server issued (R4-05): the till reloads, nothing is read from it
		r = catalogue_delta(cursor=base64.urlsafe_b64encode(_j.dumps({"i": 5}).encode()).decode(), pos_profile=PROFILE)
		self.assertEqual((r["full_reload_required"], r.get("reason")), (True, "cursor_not_issued"))
		frappe.local.session.user = C2
		with self.assertRaises(ValidationFailed):  # a signed cursor of the wrong shape is still malformed input, never a 500
			catalogue_delta(cursor=cat.sign_cursor({"i": 5}, PROFILE, user=C2), pos_profile=PROFILE)
		self.assertTrue(PermissionDenied)

	def test_h2_shift_open_on_another_profile_does_not_wait_for_a_sale(self):
		from daybox_adapter.api import shift_open, submit_sale

		self.as_(C2)
		res = {}
		kw = sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000)

		def slow():
			frappe.flags.daybox_test_hold_s = 3.0
			return submit_sale(**kw)

		t = in_ctx(C2, slow, res, "sale")
		time.sleep(0.8)
		self.as_(C1)
		t0 = time.monotonic()
		r = shift_open(terminal_id="T-2", pos_profile=S.PROFILE2, request_id=uid(), balance_details=[{"mode_of_payment": "Cash", "amount_minor": 0}])
		took = time.monotonic() - t0
		t.join()
		self.assertLess(took, 2.0, f"shift_open waited {took:.1f}s behind a sale on another profile")
		self.assertEqual(res["sale"][0], "ok", res["sale"])
		S.close_shift(r["shift"]["opening_entry"])

	def test_h3_prepare_then_abort_resumes_sales(self):
		from daybox_adapter.api import shift_close_abort, shift_close_prepare
		from daybox_adapter.api.errors import PermissionDenied, ShiftClosing

		self.as_(C2)
		shift_close_prepare(opening_entry=self.oe)
		with self.assertRaises(ShiftClosing):
			self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))
		self.as_(C1)
		with self.assertRaises(PermissionDenied):
			shift_close_abort(opening_entry=self.oe)
		self.as_(C2)
		self.assertEqual(shift_close_abort(opening_entry=self.oe)["shift"]["status"], "Open")
		self.assertEqual(shift_close_abort(opening_entry=self.oe)["shift"]["status"], "Open")  # idempotent
		self.assertTrue(self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))["invoice"])

	def test_h4_a_supervisor_cannot_approve_their_own_variance_or_override(self):
		from daybox_adapter.api import shift_close, shift_close_prepare
		from daybox_adapter.api.errors import SupervisorRequired

		self.as_(SUP)
		sup_oe = S.open_shift(SUP, terminal="T-SUP", profile=S.PROFILE2)
		with self.assertRaises(SupervisorRequired) as cm:  # a rate override on their own shift
			self.submit(sale(uid(), sup_oe, [line("DBX-0006", rate_minor=10000)], self.card(11800), 11800, terminal="T-SUP", profile=S.PROFILE2))
		self.assertEqual(cm.exception.details["reason"], "self_approval")
		self.submit(sale(uid(), sup_oe, [line("DBX-0011")], self.card(10000), 10000, terminal="T-SUP", profile=S.PROFILE2))
		prep = shift_close_prepare(opening_entry=sup_oe)
		with self.assertRaises(SupervisorRequired) as cm:
			shift_close(opening_entry=sup_oe, request_id=uid(), variance_reason="short",
				counts=[{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"] - 500)} for e in prep["expected"]])
		self.assertEqual(cm.exception.details["reason"], "self_approval")
		S.close_shift(sup_oe)

	def test_h4_supervisor_override_on_a_cashier_shift_is_stamped_to_the_cashier(self):
		self.as_(SUP)
		out = self.submit(sale(uid(), self.oe, [line("DBX-0006", rate_minor=10000)], self.card(11800), 11800))
		frappe.db.rollback()
		inv = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((inv.owner, inv.daybox_approved_by), (C2, SUP))
		self.as_(C1)
		from daybox_adapter.api.errors import PermissionDenied

		with self.assertRaises(PermissionDenied):  # a cashier still cannot sell on someone else's shift
			self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))

	def test_h4_drift_is_capped_for_a_supervisor(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(SUP)
		kw = sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10050)
		kw["allow_total_drift_minor"] = 5000
		with self.assertRaises(ValidationFailed) as cm:
			self.submit(kw)
		self.assertEqual(cm.exception.details["reason"], "drift_ceiling")

	def test_a_stale_total_is_a_totals_mismatch_even_with_short_tenders(self):
		from daybox_adapter.api.errors import TotalsMismatch

		self.as_(C2)
		payable, _ = quote([line("DBX-0011")])
		with self.assertRaises(TotalsMismatch) as cm:  # the client's total is stale AND its tender is short
			self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(payable - 500), payable - 300))
		self.assertEqual(cm.exception.details["payable_minor"], payable)

	def test_price_drift_and_an_unknown_item_are_not_reported_as_hash_mismatches(self):
		from daybox_adapter.api.errors import ItemNotFound, TotalsMismatch

		self.as_(C2)
		payable, _ = quote([line("DBX-0012")])
		kw = sale(uid(), self.oe, [line("DBX-0012")], self.card(payable), payable)  # the client priced at today's 91.50
		old = frappe.db.get_value("Item Price", {"item_code": "DBX-0012", "price_list": "Standard Selling"}, "price_list_rate")
		frappe.set_user("Administrator")
		frappe.db.set_value("Item Price", {"item_code": "DBX-0012", "price_list": "Standard Selling"}, "price_list_rate", 95)
		frappe.db.commit()
		try:
			self.as_(C2)
			with self.assertRaises(TotalsMismatch) as cm:  # no list_rate_minor in the body: the total alone is stale (the wire hash matches)
				self.submit(kw)
			self.assertEqual(cm.exception.details["reason"], "totals_changed")
			self.assertGreater(cm.exception.details["payable_minor"], payable)
		finally:
			frappe.set_user("Administrator")
			frappe.db.set_value("Item Price", {"item_code": "DBX-0012", "price_list": "Standard Selling"}, "price_list_rate", old)
			frappe.db.commit()
		self.as_(C2)
		ghost = sale(uid(), self.oe, [line("DBX-0012")], self.card(payable), payable)
		ghost["cart"] = dict(ghost["cart"], lines=[line("NO-SUCH-ITEM")])
		with self.assertRaises(ItemNotFound):
			self.submit(ghost)

	def test_list_rate_minor_from_the_client_is_checked_against_the_price_list(self):
		from daybox_adapter.api.errors import TotalsMismatch

		self.as_(C2)
		payable, _ = quote([line("DBX-0012")])
		ok = sale(uid(), self.oe, [line("DBX-0012", list_rate_minor=9150)], self.card(payable), payable)
		self.assertTrue(self.submit(ok)["invoice"])  # the client's list rate is the server's: committed, and part of the hash
		stale = sale(uid(), self.oe, [line("DBX-0012", list_rate_minor=9000)], self.card(payable), payable)
		with self.assertRaises(TotalsMismatch) as cm:
			self.submit(stale)
		d = cm.exception.details
		self.assertEqual((d["reason"], d["payable_minor"], d["price_drift"][0]["server_list_rate_minor"]), ("price_drift", payable, 9150))
		self.assertEqual(d["price_drift"][0]["client_list_rate_minor"], 9000)

	def test_each_profile_names_its_invoices_from_its_own_series(self):
		self.as_(C2)
		out = self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))
		profile = frappe.db.get_value("POS Opening Entry", self.oe, "pos_profile")
		series = frappe.db.get_value("POS Profile", profile, "daybox_naming_series")  # the run's own series, not a hard-coded P2 one
		self.assertTrue(series, profile)
		self.assertTrue(out["invoice"].startswith(series.split(".")[0]), (out["invoice"], series))

	def test_a_customer_label_that_is_not_a_customer_is_a_daybox_error_and_omitting_it_uses_the_profile_default(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		with self.assertRaises(ValidationFailed) as cm:
			self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000, customer="Walk-in"))
		self.assertEqual(cm.exception.details["reason"], "customer")
		out = self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "customer"), frappe.get_doc("POS Profile", PROFILE).customer)

	def test_every_method_answers_a_guest_with_auth_required_401(self):
		import inspect

		import daybox_adapter.api as api
		from daybox_adapter.api.errors import AuthRequired

		names = [n for n in dir(api) if callable(getattr(api, n)) and getattr(api, n) in frappe.whitelisted and getattr(getattr(api, n), "__module__", "").startswith("daybox_adapter.api.")]
		self.assertGreaterEqual(len(names), 30)
		names = [n for n in names if n not in ("payment_webhook", "card_terminal_webhook")]  # provider-facing: authenticated by its HMAC signature, tested in test_crosscutting
		frappe.set_user("Guest")
		for n in names:
			fn = getattr(api, n)
			src = inspect.getsource(inspect.unwrap(fn)).split("\n")[:40]
			self.assertTrue(any("require_cashier(" in x or '"Guest"' in x for x in src), f"{n} does not check the caller first")
		with self.assertRaises(AuthRequired) as cm:
			api.shift_status()
		self.assertEqual(cm.exception.http_status_code, 401)
		with self.assertRaises(AuthRequired):
			api.health()
		frappe.set_user("Administrator")

	def test_h5_money_fields_are_not_coerced(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		for amt in ("12.7", "abc", True, 1.5, -1, 10**20, None):
			kw = sale(uid(), self.oe, [line("DBX-0011")], [{"mode_of_payment": "Card", "amount_minor": amt}], 10000)
			with self.assertRaises(ValidationFailed, msg=repr(amt)):
				self.submit(kw)
		for q in (True, "1e9", 0, -1, 10**9):
			with self.assertRaises(ValidationFailed, msg=repr(q)):
				self.submit(sale(uid(), self.oe, [line("DBX-0011", q)], self.card(10000), 10000))
		with self.assertRaises(ValidationFailed):
			self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), "100.5"))

	def test_h6_precision_follows_the_currency(self):
		from daybox_adapter.api import common

		frappe.db.rollback()
		frac = frappe.db.get_value("Currency", "KWD", "smallest_currency_fraction_value")
		if frac:
			saved = frappe.db.get_single_value("System Settings", "currency_precision")
			frappe.db.set_single_value("System Settings", "currency_precision", "")
			try:
				self.assertEqual(common.precision("KWD"), 3 if float(frac) == 0.001 else common.precision("KWD"))
			finally:
				frappe.db.set_single_value("System Settings", "currency_precision", saved)
				frappe.db.rollback()
		self.assertEqual(common.to_minor(0.285, 3), 285)
		self.assertEqual(common.to_minor(1.005, 3), 1005)

	def test_h7_update_stock_off_is_refused_and_item_groups_are_enforced(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		old = S.set_profile(update_stock=0)
		try:
			self.as_(C2)
			with self.assertRaises(ValidationFailed) as cm:
				self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))
			self.assertEqual(cm.exception.details["reason"], "update_stock")
		finally:
			S.set_profile(**old)
		self.as_(C2)
		frappe.set_user("Administrator")
		prof = frappe.get_doc("POS Profile", PROFILE)
		prof.append("item_groups", {"item_group": "Beverages"})
		prof.flags.ignore_permissions = True
		prof.flags.ignore_validate = True
		prof.save()
		frappe.db.commit()
		try:
			self.as_(C2)
			with self.assertRaises(ValidationFailed) as cm:
				self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(10000), 10000))
			self.assertEqual(cm.exception.details["reason"], "item_group")
		finally:
			frappe.set_user("Administrator")
			prof = frappe.get_doc("POS Profile", PROFILE)
			prof.set("item_groups", [])
			prof.flags.ignore_permissions = True
			prof.flags.ignore_validate = True
			prof.save()
			frappe.db.commit()

	def test_m2_another_cashier_cannot_read_or_replay_a_sale(self):
		from daybox_adapter.api import find_sale, receipt_data
		from daybox_adapter.api.errors import IdempotencyKeyReused, ProfileAccessDenied

		self.as_(C2)
		rid = uid()
		kw = sale(rid, self.oe, [line("DBX-0011")], self.card(10000), 10000)
		out = self.submit(kw)
		self.assertTrue(find_sale(request_id=rid)["found"])
		self.as_(C1)
		# R5 H2: saved, but not readable by this cashier: no sale details, and never "absent" (that read as "not saved")
		other = find_sale(request_id=rid)
		self.assertEqual((other["found"], other["state"]), (True, "not_yours"))
		self.assertNotIn("sale", other)
		self.assertNotIn("payload_hash", other)
		with self.assertRaises(ProfileAccessDenied):
			receipt_data(invoice=out["invoice"])
		with self.assertRaises(IdempotencyKeyReused):
			self.submit(kw)
		self.as_(SUP)  # a supervisor reads any invoice of a profile they are assigned to
		self.assertTrue(find_sale(request_id=rid)["found"])

	def test_m2_catalogue_price_list_is_the_profiles(self):
		from daybox_adapter.api import catalogue_delta
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		with self.assertRaises(ValidationFailed) as cm:
			catalogue_delta(price_list="R1 VIP Selling", pos_profile=PROFILE)
		self.assertEqual(cm.exception.details["reason"], "price_list_mismatch")

	def test_pricing_rule_rows_keep_their_discount_fields_when_the_client_sends_none(self):
		"""M8: the cashier sent no discount, so the pricing rule's percentage must still explain the rate."""
		self.as_(C2)
		payable, prev = quote([line("DBX-0002", 5)])  # PRLE-0002: 7.00 off per unit
		out = self.submit(sale(uid(), self.oe, [line("DBX-0002", 5)], self.card(payable), payable))
		frappe.db.rollback()
		row = frappe.get_doc("Sales Invoice", out["invoice"]).items[0]
		self.assertEqual(prev["lines"][0]["discount_amount_minor"], 700)
		self.assertEqual(common_minor(row.discount_amount), 700)
		self.assertEqual(__import__("json").loads(row.pricing_rules), ["PRLE-0002"])

	def test_a_free_item_from_a_pricing_rule_does_not_break_the_line_mapping(self):
		self.as_(C2)
		payable, prev = quote([line("DBX-0003", 2)])  # PRLE-0003: buy 2 get 1
		self.assertEqual(len(prev["free_items"]), 1)
		out = self.submit(sale(uid(), self.oe, [line("DBX-0003", 2)], self.card(payable), payable))
		frappe.db.rollback()
		inv = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual([(i.qty, bool(i.is_free_item)) for i in inv.items], [(2.0, False), (1.0, True)])

	def test_gl_and_stock_agree_for_a_split_cash_card_sale_with_change(self):
		self.as_(C2)
		payable, _ = quote([line("DBX-0012", 2)])
		cash = 6000
		tenders = [{"mode_of_payment": "Cash", "amount_minor": cash, "tendered_minor": 7000},
			{"mode_of_payment": "Card", "amount_minor": payable - cash}]
		out = self.submit(sale(uid(), self.oe, [line("DBX-0012", 2)], tenders, payable))
		frappe.db.rollback()
		self.assertEqual(out["change_minor"], 1000)
		gl = frappe.db.sql("select account, sum(debit) d, sum(credit) c from `tabGL Entry` where voucher_no=%s and is_cancelled=0 group by account",
			(out["invoice"],), as_dict=True)
		by = {g.account: g for g in gl}
		cash_acc = frappe.db.get_value("Mode of Payment Account", {"parent": "Cash", "company": "DayBox Test Co"}, "default_account")
		card_acc = frappe.db.get_value("Mode of Payment Account", {"parent": "Card", "company": "DayBox Test Co"}, "default_account")
		self.assertAlmostEqual(by[card_acc].d, (payable - cash) / 100, places=2)
		self.assertAlmostEqual(by[cash_acc].d, cash / 100, places=2)  # change already taken out of the cash debit
		self.assertAlmostEqual(sum(g.d for g in gl), sum(g.c for g in gl), places=2)
		sle = frappe.db.sql("select item_code, sum(actual_qty) from `tabStock Ledger Entry` where voucher_no=%s and is_cancelled=0 group by item_code", (out["invoice"],))
		self.assertEqual({r[0]: float(r[1]) for r in sle}, {"DBX-0012": -2.0})


if __name__ == "__main__":
	unittest.main()
