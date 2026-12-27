# SPDX-License-Identifier: GPL-3.0-only
"""Lane F-F: the fixes for REVIEW_R4_SECURITY (R4-01 to R4-12).

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_ff_security

``FF`` uses the named-cashier fixtures of ``test_b2_cashiers`` (people, tills, per-till profiles; removed in its teardown).
``FFMoney`` uses the shift of ``test_money_f1`` (cashier 2 on T-9) for the running card basis and later payments. Neither runs
the tests of the class it borrows from."""

import time
import unittest
from unittest import mock

import frappe

from daybox_adapter.api import catalogue as cat
from daybox_adapter.api import cardbatch, credential, identity, security
from daybox_adapter.api import enrol as E
from daybox_adapter.tests import support as S
from daybox_adapter.tests import test_b2_cashiers as B2
from daybox_adapter.tests import test_money_f1 as F1
from daybox_adapter.tests.support import conf_override, uid
from daybox_adapter.tests.test_phase6 import S1
from daybox_adapter.tests.test_b2_cashiers import CA, CB, MGR, PINS, PROFILE, PWD, SUPV

AUD = "DayBox Audit Event"
SES = "DayBox Session"


def tag():
	return uid().replace("-", "")[:8].upper()


class FF(B2.TestB2):
	"""The b2 fixtures without the b2 tests."""

	def setUp(self):
		super().setUp()
		frappe.local.request = None

	def tearDown(self):
		super().tearDown()
		with conf_override(daybox_pin_iterations=2000):  # a test that changed a PIN puts the fixture's back
			for u in (CA, CB):
				if identity.must_change(u) or not identity._check_pin(u, PINS[u]):
					identity.set_pin(u, PINS[u], by="Administrator")
		frappe.db.commit()

	def pin_fail(self, minted, pr, who, n):
		from daybox_adapter.api import session_start

		frappe.set_user(minted["user"])
		for _ in range(n):
			with self.assertRaises(B2.ERRORS["AuthFailed"]):
				with conf_override(daybox_pin_iterations=2000):
					session_start(terminal_id=minted["terminal_id"], pos_profile=pr["pos_profile"], pin="000000", cashier=who)
			frappe.db.rollback()

	def unlock(self, minted, who, pin):
		frappe.set_user(minted["user"])
		frappe.local.daybox_session_row = None
		with conf_override(daybox_pin_iterations=2000):
			return E.admin_unlock(terminal_id=minted["terminal_id"], supervisor_user=who, supervisor_pin=pin)

	def unlock_refused(self, minted, who, pin):
		try:
			self.unlock(minted, who, pin)
		except B2.ERRORS["AuthFailed"] as e:
			frappe.db.rollback()
			return e.details
		self.fail("admin_unlock accepted")

	# ---- R4-01 ------------------------------------------------------------------------------
	def test_r4_01_an_empty_or_null_credential_kind_meets_the_pin_policy(self):
		minted, pr = self.till()
		with conf_override(daybox_pin_iterations=2000):
			identity.set_pin(CA, "358261", by=SUPV, forced=True)  # a supervisor's reset: CA must choose a new PIN first
		frappe.db.commit()
		for kind in ("pin", "", None):
			e = self.refused("ValidationFailed", self.sign_in, minted=minted, pr=pr, cashier=CA, pin="358261", credential_kind=kind)
			self.assertEqual(e.details.get("reason"), "pin_change_required", repr(kind))
		self.assertTrue(identity.must_change(CA))
		for kind in ("card", "PIN", " pin"):
			e = self.refused("ValidationFailed", self.sign_in, minted=minted, pr=pr, cashier=CA, pin="358261", credential_kind=kind)
			self.assertEqual(e.details.get("reason"), "credential_kind", repr(kind))
		# a legacy PIN shorter than today's minimum must be replaced, whatever the kind is spelled as
		with conf_override(daybox_pin_iterations=2000, daybox_pin_min_length=4):
			identity.set_pin(CA, "4829", by="Administrator")
		frappe.db.commit()
		for kind in ("", None):
			e = self.refused("ValidationFailed", self.sign_in, minted=minted, pr=pr, cashier=CA, pin="4829", credential_kind=kind)
			self.assertEqual(e.details.get("reason"), "pin_change_required", repr(kind))
		self.assertEqual(credential.normalise(None), "pin")
		self.assertEqual(credential.normalise(""), "pin")

	# ---- R4-02 ------------------------------------------------------------------------------
	def test_r4_02_admin_unlock_answers_a_right_pin_of_a_non_supervisor_like_a_wrong_one(self):
		minted, pr = self.till()
		wrong = self.unlock_refused(minted, CB, "000000")  # CB's first failure here
		right = self.unlock_refused(minted, CA, PINS[CA])  # CA's right PIN, but CA may not unlock: CA's first failure here
		unknown = self.unlock_refused(minted, "nobody-ff@dbxr.test", "123456")
		self.assertIn("attempts_remaining", right)
		self.assertEqual({k: v for k, v in right.items() if k == "attempts_remaining"},
			{k: v for k, v in wrong.items() if k == "attempts_remaining"})
		self.assertEqual(set(right), set(unknown))
		n = frappe.db.count(AUD, {"event": "auth.pin_failed", "user": CA, "terminal_id": minted["terminal_id"]})
		self.assertEqual(n, 1, "the right PIN of a non-supervisor is counted as a failure")
		self.assertEqual(frappe.db.count(AUD, {"event": "admin.unlock_refused", "terminal_id": minted["terminal_id"]}), 3)

	def test_r4_02_a_locked_till_still_stops_other_names_at_admin_unlock(self):
		minted, pr = self.till()
		with conf_override(daybox_terminal_max_failures=3, daybox_pin_max_failures=50):
			self.pin_fail(minted, pr, "nobody-ff1@dbxr.test", 3)  # the till is locked now
			self.assertEqual(self.unlock_refused(minted, CB, PINS[CB]).get("attempts_remaining"), 0)  # right PIN, not a supervisor
			self.assertEqual(self.unlock_refused(minted, CA, "000000").get("attempts_remaining"), 0)
			self.assertTrue(self.unlock(minted, SUPV, PINS[SUPV])["ok"])  # the supervisor of the till's profile still releases it
		self.assertEqual(frappe.db.count(AUD, {"event": "auth.pin_failed", "user": CB, "terminal_id": minted["terminal_id"]}), 0,
			"refused by the till lock before the check")

	def test_r4_02_admin_unlock_is_rate_limited_per_till(self):
		self.assertIn("admin_unlock", security.RATE_LIMITS, "limited by default, not only when a site configures it")
		minted, pr = self.till()
		with conf_override(daybox_rate_limits={"admin_unlock": [2, 60]}):
			for _ in range(2):
				self.unlock_refused(minted, CB, "000000")
			with self.assertRaises(B2.ERRORS["RateLimited"]):
				self.unlock(minted, SUPV, PINS[SUPV])
			frappe.db.rollback()

	def test_r4_02_supervisor_approve_answers_a_non_supervisor_like_a_wrong_pin(self):
		from daybox_adapter.api import supervisor_approve

		minted, pr = self.till()
		self.sign_in(minted, pr, CB)
		oe = self.open_shift(minted, pr)["opening_entry"]
		self.at(minted)
		scope = {"amount_minor": 100, "opening_entry": oe}
		with conf_override(daybox_pin_iterations=2000):
			with self.assertRaises(B2.ERRORS["AuthFailed"]) as cm:
				supervisor_approve(action="cash_movement", terminal_id=minted["terminal_id"], request_id=uid(), supervisor_user=CA,
					supervisor_pin=PINS[CA], scope=scope)
		frappe.db.rollback()
		self.assertIn("attempts_remaining", cm.exception.details, "a right PIN of a cashier gets the wrong-PIN body")
		self.assertTrue(frappe.get_all(AUD, filters={"event": "supervisor.denied", "approver": CA, "terminal_id": minted["terminal_id"]}))

	# ---- R4-08 ------------------------------------------------------------------------------
	def test_r4_08_a_till_users_pin_cannot_be_reset_by_a_supervisor_and_never_signs_the_cashiers_out(self):
		from daybox_adapter.api import pin_set

		minted, pr = self.till()
		self.sign_in(minted, pr, SUPV)
		self.at(minted)
		e = self.refused("PermissionDenied", pin_set, user=minted["user"], pin="582913")
		self.assertEqual(e.details.get("reason"), "till_user")
		self.sign_in(minted, pr, CA)
		live = frappe.get_all(SES, filters={"cashier": CA, "terminal_id": minted["terminal_id"], "revoked_at": ["is", "not set"]}, pluck="name")
		self.assertTrue(live)
		frappe.set_user("Administrator")
		with conf_override(daybox_pin_iterations=2000):
			identity.set_pin(minted["user"], "582913", by="Administrator")
		frappe.db.commit()
		self.assertFalse(frappe.db.get_value(SES, live[0], "revoked_at"), "the cashier's session on the till stays")

	# ---- R4-09 ------------------------------------------------------------------------------
	def test_r4_09_enrolment_locks_are_site_scoped(self):
		for kind in ("mint", "profile"):
			name = E._enrol_lock(kind, "TB-Lock1")
			self.assertTrue(name.startswith(f"dbx:{frappe.local.site}:enrol:{kind}:"), name)
		long = E._enrol_lock("mint", "T" * 32)
		self.assertLessEqual(len(long), 64)
		self.assertNotEqual(long, E._enrol_lock("profile", "T" * 32))

	def test_r4_09_a_name_that_would_be_cut_is_refused(self):
		frappe.set_user("Guest")
		tok = E.start(usr=MGR, pwd=PWD)["enrol_token"]
		base = "B" * 120
		with mock.patch.object(E, "_manager_profiles", return_value=[frappe._dict(name=base)]):
			e = self.refused("ValidationFailed", E.create_till_profile, enrol_token=tok, base_profile=base, terminal_id="TB" + "9" * 28)
		self.assertEqual(e.details.get("reason"), "profile_name_too_long")

	def test_r4_09_an_existing_profile_of_another_origin_is_not_returned(self):
		tid = "TB" + uid()[:6]
		self.tids.append(tid)
		frappe.set_user("Administrator")
		doc = frappe.copy_doc(frappe.get_doc("POS Profile", PROFILE))
		doc.name = f"{PROFILE} - {tid}"
		setattr(doc, "__newname", doc.name)  # (no name mangling inside the class)
		doc.daybox_naming_series = None
		doc.set("applicable_for_users", [])
		doc.flags.ignore_permissions = True
		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.set_user("Guest")
		tok = E.start(usr=MGR, pwd=PWD)["enrol_token"]
		e = self.refused("ValidationFailed", E.create_till_profile, enrol_token=tok, base_profile=PROFILE, terminal_id=tid)
		self.assertEqual(e.details.get("reason"), "profile_name_taken")

	def test_r4_09_new_till_profiles_are_rate_limited_per_manager(self):
		frappe.set_user("Guest")
		tok = E.start(usr=MGR, pwd=PWD)["enrol_token"]
		security.counter_delete(f"dbx:rl:till_profile_by_manager:{MGR}:{int(time.time() // 3600)}")
		with conf_override(daybox_rate_limits={"till_profile_by_manager": [1, 3600]}):
			for i in range(2):
				tid = "TB" + uid()[:6]
				self.tids.append(tid)
				try:
					E.create_till_profile(enrol_token=tok, base_profile=PROFILE, terminal_id=tid)
				except B2.ERRORS["RateLimited"]:
					frappe.db.rollback()
					self.assertEqual(i, 1)
					break
			else:
				self.fail("the second new profile was not limited")
		security.counter_delete(f"dbx:rl:till_profile_by_manager:{MGR}:{int(time.time() // 3600)}")

	# ---- R4-10 ------------------------------------------------------------------------------
	def test_r4_10_a_sign_in_without_the_till_lock_fails_closed(self):
		minted, pr = self.till()
		real = frappe.local.db.sql

		def busy(q, *a, **k):
			if isinstance(q, str) and "get_lock" in q and a and str(a[0][0]).endswith(f":till:{minted['user']}"):
				return ((0,),)
			return real(q, *a, **k)

		with mock.patch.object(frappe.local.db, "sql", side_effect=busy):
			e = self.refused("Unavailable", self.sign_in, minted=minted, pr=pr, cashier=CA)
		self.assertEqual(e.details.get("reason"), "busy")
		self.assertFalse(frappe.get_all(SES, filters={"cashier": CA, "terminal_id": minted["terminal_id"]}))

	# ---- R4-06 ------------------------------------------------------------------------------
	def card_sale(self, minted, pr, oe, tenders, total=10000):
		from daybox_adapter.api import submit_sale

		self.at(minted)
		kw = S.sale(uid(), oe, [S.line("DBX-0011", 1)], tenders, total, terminal=minted["terminal_id"], profile=pr["pos_profile"])
		return submit_sale(**kw)

	def dup_of(self, minted, pr, oe, tenders):
		try:
			self.card_sale(minted, pr, oe, tenders)
		except B2.ERRORS["SupervisorRequired"] as e:
			frappe.db.rollback()
			self.assertEqual(e.details.get("approval_for"), "duplicate_reference")
			return e.details["duplicates"]
		return None

	def test_r4_06_a_code_reused_under_another_mode_of_the_same_type_or_twice_in_a_bill_is_caught(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		self.assertEqual((cardbatch._mode_type("Card"), cardbatch._mode_type("UPI")), ("Bank", "Bank"))  # the test site's UPI is Bank
		code = "D" + tag()
		self.card_sale(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code}])
		dups = self.dup_of(minted, pr, oe, [{"mode_of_payment": "UPI", "amount_minor": 10000, "approval_code": code}])
		self.assertTrue(dups and dups[0]["mode_of_payment"] == "UPI" and dups[0]["invoices"], dups)
		twice = "E" + tag()  # one tender per mode in a bill: the same code under two modes of the type
		dups = self.dup_of(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 5000, "approval_code": twice},
			{"mode_of_payment": "UPI", "amount_minor": 5000, "approval_code": twice}])
		self.assertTrue(dups and dups[0].get("same_bill"), dups)

	def test_oi_95_a_short_code_is_a_duplicate_only_with_the_same_amount_and_card(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		code = "K" + tag()[:5]  # six characters, like a card machine's approval code
		self.card_sale(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code, "card_last4": "4242"}])
		split = [{"mode_of_payment": "Card", "amount_minor": 6000, "approval_code": code}, {"mode_of_payment": "Cash", "amount_minor": 4000}]
		self.assertIsNone(self.dup_of(minted, pr, oe, split), "the same code on another amount is a chance collision")
		with conf_override(daybox_duplicate_code_second_key=0):
			self.assertTrue(self.dup_of(minted, pr, oe, split), "0 = the code alone, as before")
		same = [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code}]
		dups = self.dup_of(minted, pr, oe, same)
		self.assertTrue(dups, "the same code and amount is a reused slip even without the last 4 digits")
		self.assertEqual(dups[0]["matched_on"][:2], ["approval_code", "amount"], dups)
		if cardbatch._has_field(cardbatch.LAST4_FIELD):
			other_card = [{**same[0], "card_last4": "1881"}]
			self.assertIsNone(self.dup_of(minted, pr, oe, other_card), "another card's last 4 digits: another payment")
			dups = self.dup_of(minted, pr, oe, [{**same[0], "card_last4": "4242"}])
			self.assertTrue(dups and "card_last4" in dups[0]["matched_on"], dups)
		if cardbatch._has_field(cardbatch.RRN_FIELD):
			rcode = "R" + tag()[:5]
			rrn1, rrn2 = "5" + str(time.time_ns())[-11:], "6" + str(time.time_ns())[-11:]
			self.card_sale(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": rcode, "card_rrn": rrn1}])
			self.assertIsNone(self.dup_of(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": rcode,
				"card_rrn": rrn2}]), "two RRNs are two card transactions")
			dups = self.dup_of(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": rcode, "card_rrn": rrn1}])
			self.assertTrue(dups, "the same RRN is caught (on the RRN itself and on the code)")
			self.assertIn(cardbatch.RRN_FIELD, {d["field"] for d in dups}, dups)

	def test_oi_95_a_utr_and_a_later_payment_are_still_compared_alone(self):
		self.assertTrue(cardbatch.second_key_on())
		with conf_override(daybox_duplicate_code_second_key="0"):
			self.assertFalse(cardbatch.second_key_on())
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		code = "L" + tag()[:5]
		self.card_sale(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code}])
		self.assertTrue(cardbatch.reference_hits("Card", "reference_no", code, minted["terminal_id"]), "no tender: the code alone")
		self.assertIsNone(cardbatch.reference_hits("Card", "reference_no", code, minted["terminal_id"], tender={"amount_minor": 999}))
		frappe.db.rollback()

	def test_r4_06_the_window_spans_midnight_and_can_cover_all_history(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		code = "W" + tag()
		inv = self.card_sale(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code}])["invoice"]
		frappe.db.set_value("Sales Invoice", inv, "posting_date", frappe.utils.add_days(frappe.utils.nowdate(), -1), update_modified=False)
		frappe.db.commit()
		tender = [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code}]
		self.assertTrue(self.dup_of(minted, pr, oe, tender), "yesterday's code is caught by default (a shift past midnight)")
		frappe.db.set_value("Sales Invoice", inv, "posting_date", frappe.utils.add_days(frappe.utils.nowdate(), -20), update_modified=False)
		frappe.db.commit()
		with conf_override(daybox_duplicate_reference_days=-1):
			self.assertTrue(self.dup_of(minted, pr, oe, tender), "all history when the tenant asks for it")
		with conf_override(daybox_duplicate_reference_days=0):
			frappe.db.set_value("Sales Invoice", inv, "posting_date", frappe.utils.add_days(frappe.utils.nowdate(), -1), update_modified=False)
			frappe.db.commit()
			self.assertIsNone(self.dup_of(minted, pr, oe, tender), "today only")

	def test_r4_06_a_refusal_names_no_bill_of_another_store_and_the_reference_lock_is_held_then_released(self):
		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		oe = self.open_shift(minted, pr)["opening_entry"]
		code = "X" + tag()
		inv = self.card_sale(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code}])["invoice"]
		frappe.db.set_value("Sales Invoice", inv, "pos_profile", "Some Other Store Profile", update_modified=False)  # not CA's profile
		frappe.db.commit()
		dups = self.dup_of(minted, pr, oe, [{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": code}])
		self.assertEqual((dups[0]["invoices"], dups[0]["elsewhere"]), ([], 1), dups)
		frappe.db.set_value("Sales Invoice", inv, "pos_profile", pr["pos_profile"], update_modified=False)
		frappe.db.commit()
		lock = "dbx:ref:" + frappe.utils.cstr(__import__("daybox_adapter.api.common", fromlist=["sha_hex"]).sha_hex(
			f"{frappe.local.site}|Bank|{code}"))[:40]
		self.assertIsNone(frappe.db.sql("select is_used_lock(%s)", (lock,))[0][0], "released when the request ended")
		real = frappe.local.db.sql

		def held(q, *a, **k):
			if isinstance(q, str) and "get_lock" in q and a and str(a[0][0]).startswith("dbx:ref:"):
				return ((0,),)
			return real(q, *a, **k)

		with conf_override(daybox_reference_lock_wait_s=1), mock.patch.object(frappe.local.db, "sql", side_effect=held):
			e = self.refused("Unavailable", self.card_sale, minted=minted, pr=pr, oe=oe,
				tenders=[{"mode_of_payment": "Card", "amount_minor": 10000, "approval_code": "Y" + tag()}])
		self.assertEqual(e.details.get("reason"), "busy")

	# ---- R4-07 ------------------------------------------------------------------------------
	def test_r4_07_cart_validate_reads_no_price_of_a_customer_outside_the_tills_scope(self):
		from daybox_adapter.api import cart_validate

		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		frappe.set_user("Administrator")
		groups = frappe.get_all("Customer Group", filters={"is_group": 0}, pluck="name", limit=2)
		self.assertEqual(len(groups), 2)
		cust = frappe.get_doc({"doctype": "Customer", "customer_name": "DBX FF Other " + tag(), "customer_group": groups[1]})
		cust.insert(ignore_permissions=True)
		price_list = frappe.db.get_value("POS Profile", pr["pos_profile"], "selling_price_list")
		special = frappe.get_doc({"doctype": "Item Price", "item_code": "DBX-0011", "price_list": price_list, "price_list_rate": 1.23,
			"customer": cust.name, "selling": 1})
		special.insert(ignore_permissions=True)
		prof = frappe.get_doc("POS Profile", pr["pos_profile"])
		prof.set("customer_groups", [{"customer_group": groups[0]}])
		prof.flags.ignore_permissions = True
		prof.save(ignore_permissions=True)
		frappe.db.commit()
		try:
			self.at(minted)
			out = cart_validate(lines=[{"item_code": "DBX-0011", "qty": 1, "list_rate_minor": 123}], pos_profile=pr["pos_profile"],
				customer=cust.name)
			self.assertTrue(out.get("customer_ignored"))
			changed = [i for i in out["lines"][0]["issues"] if i["code"] == "price_changed"]
			self.assertTrue(changed, "the special price of another store's customer is not confirmed")
			self.assertNotEqual(changed[0]["server_minor"], 123)
			self.at(minted)
			self.assertTrue(cart_validate(lines=[{"item_code": "DBX-0011", "qty": 1}], pos_profile=pr["pos_profile"],
				customer="No Such Customer FF").get("customer_ignored"))
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()
			frappe.delete_doc("Item Price", special.name, force=True, ignore_permissions=True)
			frappe.delete_doc("Customer", cust.name, force=True, ignore_permissions=True)
			frappe.db.commit()

	# ---- R4-04 ------------------------------------------------------------------------------
	def test_r4_04_one_wait_per_till_and_a_site_cap(self):
		from daybox_adapter.api.catalogue import catalogue_wait

		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		sess = frappe.db.get_value(SES, {"token_hash": identity._hash_token(frappe.local.daybox_session_token)}, "name")
		store = security.counters()
		mine = security._k(f"dbx:catwait:till:{sess}")
		site = security._k(cat.WAIT_SITE_KEY)
		from daybox_adapter.api.catalogue import catalogue_version

		self.at(minted)
		v = catalogue_version(pos_profile=pr["pos_profile"])  # the tokens the till is at: nothing changes, so a wait holds
		args = dict(catalogue_token=v["catalogue_token"], stock_token=v["stock_token"], rules_token=v["rules_token"], timeout_s=1,
			pos_profile=pr["pos_profile"])
		try:
			with conf_override(daybox_catalogue_wait=1):
				store.set(mine, "other-request", ex=30)  # this till already waits
				self.at(minted)
				r = catalogue_wait(**args)
				self.assertEqual((r["enabled"], r.get("reason")), (False, "busy"))
				self.assertLess(r["waited_ms"], 900, "answered at once")
				store.delete(mine)
				with conf_override(daybox_catalogue_wait_max_concurrent=1):
					store.zadd(site, {"ff-other-till": time.time() + 30})  # the site's one slot is taken
					self.at(minted)
					self.assertEqual(catalogue_wait(**args).get("reason"), "busy")
					store.zadd(site, {"ff-other-till": time.time() - 1})  # a slot of a worker that died expires by itself
					self.at(minted)
					r = catalogue_wait(**args)
					self.assertTrue(r["enabled"] and not r.get("reason"), r)
				self.assertFalse(store.exists(mine), "the till's slot is freed after the wait")
		finally:
			store.zrem(site, "ff-other-till")
			store.delete(mine)
		self.assertIn("catalogue_wait", security.RATE_LIMITS)

	# ---- R4-05 ------------------------------------------------------------------------------
	def test_r4_05_security_counters_live_outside_the_evicting_cache(self):
		self.assertIsNot(security.counters(), frappe.cache, "the bench has a queue Redis (noeviction)")
		raw = "dbx:ff:probe:" + tag()
		try:
			self.assertEqual(security._bump(raw, 30), 1)
			self.assertIsNone(frappe.cache.get(security._k(raw)), "not in the cache Redis")
			self.assertEqual(security.counter_get(raw), 1)
		finally:
			security.counter_delete(raw)
		self.assertIsNone(security.counter_store_problem())

	def test_r4_05_only_server_issued_cursors_and_valid_limits_are_read(self):
		from daybox_adapter.api import catalogue_delta

		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		self.at(minted)
		first = catalogue_delta(pos_profile=pr["pos_profile"], limit=5)
		c = cat.read_cursor(first["next_cursor"])
		self.at(minted)
		self.assertFalse(catalogue_delta(cursor=first["next_cursor"], pos_profile=pr["pos_profile"], limit=5)["full_reload_required"])
		forged = dict(c, L=1, i=["1970-01-01 00:00:00.000000", ""])
		body = cat.sign_cursor(forged, pr["pos_profile"]).rpartition(".")[0]
		for bad in (body, body + "." + "0" * 32, cat.sign_cursor(forged, PROFILE, user=minted["user"]),
				cat.sign_cursor(forged, pr["pos_profile"], user=CA)):
			self.at(minted)
			r = catalogue_delta(cursor=bad, pos_profile=pr["pos_profile"], limit=5)
			self.assertEqual((r["full_reload_required"], r.get("reason"), r["items"], r["next_cursor"]), (True, "cursor_not_issued", [], None))
		for limit in (0, -1, 2001, "abc", 1.5):
			self.at(minted)
			e = self.refused("ValidationFailed", catalogue_delta, pos_profile=pr["pos_profile"], limit=limit)
			self.assertIn(e.details.get("reason"), ("limit", "type"), limit)
		self.at(minted)
		e = self.refused("ValidationFailed", catalogue_delta, cursor="%%%not-base64", pos_profile=pr["pos_profile"], limit=5)
		self.assertEqual(e.details.get("reason"), "cursor")
		self.sign_in(minted, pr, CB)  # another person at the same till keeps the till's cursor (no full reload at a switch)
		self.at(minted)
		self.assertFalse(catalogue_delta(cursor=first["next_cursor"], pos_profile=pr["pos_profile"], limit=5)["full_reload_required"])

	def test_r4_05_the_page_cache_is_bounded_per_profile_and_by_page_size(self):
		from daybox_adapter.api import catalogue_delta

		minted, pr = self.till()
		self.sign_in(minted, pr, CA)
		stored = []
		real = frappe.cache.set

		def spy(*a, **k):
			key = a[0] if a else k.get("name")
			if b"daybox_catpage:" in (key if isinstance(key, bytes) else str(key).encode()):
				stored.append(key)
			return real(*a, **k)

		with mock.patch.object(frappe.cache, "set", side_effect=spy), conf_override(daybox_catalogue_cache_max_entries=1):
			self.at(minted)
			r = catalogue_delta(pos_profile=pr["pos_profile"], limit=100)
			self.assertTrue(r["has_more"], "the fixture catalogue has more than 100 items")
			self.at(minted)
			catalogue_delta(cursor=r["next_cursor"], pos_profile=pr["pos_profile"], limit=100)
			self.assertEqual(len(stored), 1, "the second page of this profile is past the cap: served, not stored")
			self.at(minted)
			catalogue_delta(pos_profile=pr["pos_profile"], limit=7)
			self.assertEqual(len(stored), 1, "an unusual page size is never stored")

	# ---- R4-12 ------------------------------------------------------------------------------
	def test_r4_12_health_shows_the_security_posture_to_supervisors_only(self):
		from daybox_adapter.api import health

		minted, pr = self.till()
		for who in (minted["user"], CA):
			frappe.set_user(who)
			h = health()
			self.assertTrue({"identity", "security", "config_warnings", "deploy_gate", "extension_config"}.isdisjoint(h), who)
			self.assertIn("ok", h)
		frappe.set_user(SUPV)
		self.assertIn("fail_open", health()["security"])

	def test_r4_12_a_replayed_close_is_shown_only_to_whom_the_close_may_be(self):
		from daybox_adapter.api import shift_close, shift_close_prepare

		(a, pa), (b, pb) = (self.till(), self.till())
		self.sign_in(a, pa, CA)
		oe = self.open_shift(a, pa)["opening_entry"]
		self.at(a)
		shift_close_prepare(opening_entry=oe)
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"])} for e in S.expected_rows(oe)]
		rid = uid()
		self.at(a)
		shift_close(opening_entry=oe, request_id=rid, counts=counts, variance_reason="test", checklist=S.checklist_done("close"))
		frappe.db.sql("delete from `tabPOS Profile User` where parent=%s and user=%s", (pa["pos_profile"], SUPV))
		frappe.clear_document_cache("POS Profile", pa["pos_profile"])
		frappe.db.commit()
		self.sign_in(b, pb, SUPV)  # a supervisor of till B who is not on till A's profile
		self.at(b)
		e = self.refused("PermissionDenied", shift_close, opening_entry=oe, request_id=rid, counts=counts, checklist=S.checklist_done("close"))
		self.assertEqual(e.details.get("reason"), "profile_scope")

	def test_r4_12_the_lookup_index_keeps_a_few_sites_per_worker(self):
		saved = dict(cat._TEXT_INDEX)
		try:
			cat._TEXT_INDEX.clear()
			for i in range(3):
				cat._TEXT_INDEX[f"other-site-{i}.test"] = ((0, None), [])
			with conf_override(daybox_lookup_index_sites=2):
				cat._text_index()
			self.assertLessEqual(len(cat._TEXT_INDEX), 2)
			self.assertIn(frappe.local.site, cat._TEXT_INDEX)
		finally:
			cat._TEXT_INDEX.clear()
			cat._TEXT_INDEX.update(saved)


for _n in dir(B2.TestB2):  # the b2 tests are run by their own module
	if _n.startswith("test") and _n not in FF.__dict__:
		setattr(FF, _n, None)


class FFMoney(F1.TestF1Money):
	"""The shift of cashier 2 on T-9 (test_money_f1) without the f1 tests."""

	def forced_counts(self, not_counted=False):
		"""A supervisor's counts: cash as expected, another non-cash mode (the test site's UPI is Bank) read off its machine as
		the day's cumulative, the card typed as 0 or marked not counted."""
		prev = cardbatch._previous_running(F1.TERM, frappe.utils.getdate(frappe.utils.nowdate()))
		pend = cardbatch.pending_unverified(F1.TERM, frappe.utils.getdate(frappe.utils.nowdate()))
		out = []
		for r in S.expected_rows(self.oe):
			m, exp = r["mode_of_payment"], max(0, r["expected_minor"])
			v = exp if cardbatch.is_cash(m) else 0 if m == "Card" else prev.get(m, 0) + pend.get(m, {}).get("minor", 0) + exp
			row = {"mode_of_payment": m, "counted_minor": v}
			if not_counted and m == "Card":
				row = {"mode_of_payment": m, "not_counted": True}
			out.append(row)
		return out

	# ---- R4-03 ------------------------------------------------------------------------------
	def test_r4_03_a_forced_close_never_puts_a_figure_nobody_counted_into_the_running_chain(self):
		from daybox_adapter.api import shift_close, shift_close_prepare

		today = frappe.utils.getdate(frappe.utils.nowdate())
		with conf_override(daybox_card_batch_basis="running"):
			frappe.db.rollback()
			prev0 = cardbatch._previous_running(F1.TERM, today).get("Card", 0)
			pend0 = cardbatch.pending_unverified(F1.TERM, today).get("Card", {}).get("minor", 0)
			self.submit(self.pay("Card", {"approval_code": "F" + F1.tag()}, 10000))
			exp_a = self.card_expected()
			self.as_(F1.SUP)
			shift_close_prepare(opening_entry=self.oe)
			# typing 0 for the card is now the machine's cumulative, not "the server fills it in"
			e = self.error_of(shift_close, opening_entry=self.oe, request_id=uid(), counts=self.forced_counts(), checklist=S.checklist_done("close"))
			self.assertIn((F1.code(e), F1.reason(e)), (("ValidationFailed", "batch_below_previous"), ("VarianceApprovalRequired", None)), e)
			# not counted: a second supervisor approves the whole card figure; the cumulative is not advanced
			rid = uid()
			self.as_(F1.SUP)
			args = dict(opening_entry=self.oe, request_id=rid, counts=self.forced_counts(not_counted=True), checklist=S.checklist_done("close"))
			e = self.error_of(shift_close, **args)
			self.assertEqual(F1.code(e), "VarianceApprovalRequired", e)
			self.assertEqual(e.details["card_not_counted_minor"], {"Card": exp_a})
			amount = e.details["approval"]["scope"]["amount_minor"]
			self.assertGreaterEqual(amount, exp_a)
			tok = self.approve(F1.SUP, "variance_approval", rid, S1, {"amount_minor": amount, "opening_entry": self.oe})
			self.as_(F1.SUP)
			out = shift_close(**args, supervisor_token=tok, variance_reason="forced close, card machine not read")
			self.assertEqual(out["card_unverified"]["not_counted"], {"Card": exp_a})
			d = self.audit("shift.card_batch", opening_entry=self.oe)[0]
			self.assertEqual(d["running_minor"].get("Card", 0), prev0, "the verified cumulative stays where it was")
			self.assertEqual(d["pending_unverified"]["Card"]["minor"], pend0 + exp_a)
			self.assertTrue(self.audit("shift.card_not_counted", opening_entry=self.oe))
			oe_a = self.oe
			# the next shift on the terminal: its count takes the uncounted figure off its own, and names where it came from
			type(self).oe = S.open_shift(F1.C2)
			frappe.db.commit()
			self.submit(self.pay("Card", {"approval_code": "G" + F1.tag()}, 10000))
			exp_b = self.card_expected()
			e = self.error_of(self.close_as_owner)  # keys prev0 + exp_b: shift A's card charges were never on the machine
			self.assertEqual(F1.code(e), "VarianceApprovalRequired", e)
			self.assertEqual(e.details["differences_minor"], {"Card": -(pend0 + exp_a)})
			self.assertIn(oe_a, e.details["carried_unverified"]["Card"]["from"])
			self.abort_close()
			out = self.close_as_owner(card_abs=prev0 + pend0 + exp_a + exp_b)  # the machine had them after all
			card = next(r for r in out["rows"] if r["mode_of_payment"] == "Card")
			self.assertEqual((card["difference_minor"], card["counted_minor"]), (0, exp_b))
			self.assertIn(oe_a, out["card_unverified"]["carried"]["Card"]["from"])
			d = self.audit("shift.card_batch", opening_entry=self.oe)[0]
			self.assertEqual((d["running_minor"]["Card"], d.get("pending_unverified")), (prev0 + pend0 + exp_a + exp_b, None))
			type(self).oe = S.open_shift(F1.C2)
			frappe.db.commit()

	def test_oi_93_a_forced_close_keeps_its_own_terminal_difference_off_the_next_shift(self):
		"""OI-93 (review R5 M4) regression: shift A is force-closed on the running basis with the machine's cumulative keyed 1.00
		short. The difference is A's (approved by a second supervisor) and the verified cumulative is what was keyed, so shift B,
		keying its own cumulative, closes with no difference."""
		from daybox_adapter.api import shift_close, shift_close_prepare

		today = frappe.utils.getdate(frappe.utils.nowdate())
		with conf_override(daybox_card_batch_basis="running"):
			frappe.db.rollback()
			prev0 = cardbatch._previous_running(F1.TERM, today).get("Card", 0)
			pend0 = cardbatch.pending_unverified(F1.TERM, today).get("Card", {}).get("minor", 0)
			self.submit(self.pay("Card", {"approval_code": "K" + F1.tag()}, 10000))
			exp_a = self.card_expected()
			keyed = prev0 + pend0 + exp_a - 100  # the machine's cumulative after A: 1.00 less than A's card tenders
			self.as_(F1.SUP)
			shift_close_prepare(opening_entry=self.oe)
			counts = [dict(r, counted_minor=keyed) if r["mode_of_payment"] == "Card" else r for r in self.forced_counts()]
			rid = uid()
			args = dict(opening_entry=self.oe, request_id=rid, counts=counts, checklist=S.checklist_done("close"))
			self.as_(F1.SUP)
			e = self.error_of(shift_close, **args)
			self.assertEqual(F1.code(e), "VarianceApprovalRequired", e)
			self.assertEqual(e.details["differences_minor"], {"Card": -100})
			amount = e.details["approval"]["scope"]["amount_minor"]
			tok = self.approve(F1.SUP, "variance_approval", rid, S1, {"amount_minor": amount, "opening_entry": self.oe})
			self.as_(F1.SUP)
			out = shift_close(**args, supervisor_token=tok, variance_reason="forced close, card slip 1.00 short")
			card = next(r for r in out["rows"] if r["mode_of_payment"] == "Card")
			self.assertEqual(card["difference_minor"], -100, "the difference stays on the shift that had it")
			d = self.audit("shift.card_batch", opening_entry=self.oe)[0]
			self.assertEqual((d["running_minor"]["Card"], d.get("pending_unverified")), (keyed, None))
			# shift B on the same terminal keys its own cumulative: no difference carried over from A
			type(self).oe = S.open_shift(F1.C2)
			frappe.db.commit()
			self.submit(self.pay("Card", {"approval_code": "L" + F1.tag()}, 10000))
			exp_b = self.card_expected()
			out = self.close_as_owner(card_abs=keyed + exp_b)
			card = next(r for r in out["rows"] if r["mode_of_payment"] == "Card")
			self.assertEqual((card["difference_minor"], card["counted_minor"]), (0, exp_b))
			self.assertFalse(out["card_unverified"]["carried"])
			type(self).oe = S.open_shift(F1.C2)
			frappe.db.commit()

	def test_r4_03_not_counted_is_only_for_a_forced_close_on_the_running_basis(self):
		from daybox_adapter.api import shift_close, shift_close_prepare

		with conf_override(daybox_card_batch_basis="running"):
			self.as_(F1.C2)
			shift_close_prepare(opening_entry=self.oe)
			self.as_(F1.C2)
			e = self.error_of(shift_close, opening_entry=self.oe, request_id=uid(), counts=self.forced_counts(not_counted=True),
				checklist=S.checklist_done("close"))
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", "not_counted"))
			self.as_(F1.C2)
			self.abort_close()
		# OI-94: on the shift basis an uncounted card mode is the variance approval for its whole expected figure
		self.submit(self.pay("Card", {"approval_code": "U" + F1.tag()}, 10000))
		self.as_(F1.SUP)
		shift_close_prepare(opening_entry=self.oe)
		self.as_(F1.SUP)
		e = self.error_of(shift_close, opening_entry=self.oe, request_id=uid(), counts=self.shift_counts(not_counted=("Card",)),
			checklist=S.checklist_done("close"))
		self.assertEqual(F1.code(e), "VarianceApprovalRequired", e)
		self.assertEqual(e.details["card_not_counted_minor"], {"Card": self.card_expected()})
		self.as_(F1.C2)
		self.abort_close()

	def shift_counts(self, not_counted=(), card_minor=None):
		"""Shift-basis counts: each mode exactly as expected, the modes in ``not_counted`` marked so (their figure left out)."""
		out = []
		for r in S.expected_rows(self.oe):
			m, exp = r["mode_of_payment"], max(0, r["expected_minor"])
			if m in not_counted:
				out.append({"mode_of_payment": m, "not_counted": True})
			else:
				out.append({"mode_of_payment": m, "counted_minor": card_minor if m == "Card" and card_minor is not None else exp})
		return out

	# ---- OI-94 ------------------------------------------------------------------------------
	def test_oi_94_a_mode_the_close_did_not_ask_for_is_not_counted_not_a_false_shortage(self):
		from daybox_adapter.api import shift_close, shift_close_prepare, z_report

		with conf_override(daybox_card_batch_basis="shift"), F1.phone_upi():
			self.submit(self.pay("UPI", {"reference_no": "utr" + F1.tag() + "94"}, 10000))
			upi = next(r["expected_minor"] for r in S.expected_rows(self.oe) if r["mode_of_payment"] == "UPI")
			self.assertGreater(upi, 0)
			self.as_(F1.C2)
			shift_close_prepare(opening_entry=self.oe)
			# cash is always counted
			cash = next(r["mode_of_payment"] for r in S.expected_rows(self.oe) if cardbatch.is_cash(r["mode_of_payment"]))
			self.as_(F1.C2)
			e = self.error_of(shift_close, opening_entry=self.oe, request_id=uid(), counts=self.shift_counts(not_counted=(cash,)),
				checklist=S.checklist_done("close"))
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", "not_counted"))
			# an older till: its own figure 0 for a mode it never asked (after a restart) is a shortage that needs a supervisor
			counts = [dict(c, counted_minor=0) if c["mode_of_payment"] == "UPI" else c for c in self.shift_counts()]
			self.as_(F1.C2)
			e = self.error_of(shift_close, opening_entry=self.oe, request_id=uid(), counts=counts, checklist=S.checklist_done("close"))
			self.assertEqual(F1.code(e), "VarianceApprovalRequired", e)
			self.assertEqual(e.details["differences_minor"].get("UPI"), -upi)
			# now: not counted, no shortage and no approval for a non-card mode; named in the result, the audit and the Z report
			rid = uid()
			args = dict(opening_entry=self.oe, request_id=rid, counts=self.shift_counts(not_counted=("UPI",)), checklist=S.checklist_done("close"))
			self.as_(F1.C2)
			out = shift_close(**args)
			row = next(r for r in out["rows"] if r["mode_of_payment"] == "UPI")
			self.assertEqual((row["difference_minor"], row["counted_minor"], out["not_counted"]), (0, upi, ["UPI"]))
			self.assertIsNone(out["variance_approved_by"])
			d = self.audit(cardbatch.NOT_COUNTED_EVENT, opening_entry=self.oe)[0]
			self.assertEqual((d["not_counted_minor"], d["approved"]), ({"UPI": upi}, []))
			self.as_(F1.C2)
			self.assertEqual(shift_close(**args)["not_counted"], ["UPI"], "a replay names it too")
			self.as_(F1.C2)
			z = z_report(closing_entry=out["closing_entry"])
			self.assertEqual((z["not_counted"], z["not_counted_minor"]), (["UPI"], {"UPI": upi}))
		type(self).oe = S.open_shift(F1.C2)
		frappe.db.commit()

	def test_oi_96_97_health_warns_about_the_running_card_basis_only_when_chosen(self):
		from daybox_adapter.api import health

		self.as_(F1.SUP)
		with conf_override(daybox_card_batch_basis="shift"):
			self.assertFalse([w for w in health()["config_warnings"] if w["kind"] == "card_batch_running"], "the default warns nothing")
		with conf_override(daybox_card_batch_basis="running"):
			warn = [w for w in health()["config_warnings"] if w["kind"] == "card_batch_running"]
		self.assertTrue(warn)
		self.assertTrue(all(w["basis"] == "running" and len(w["limits"]) == 3 for w in warn), warn)

	def test_oi_94_a_card_mode_or_every_mode_needs_the_supervisor(self):
		self.assertEqual(cardbatch.uncounted_needing_approval({"Card": 5}), {"Card": 5})
		with F1.phone_upi():
			self.assertEqual(cardbatch.uncounted_needing_approval({"UPI": 5}), {})
			with conf_override(daybox_close_not_counted_approval="all"):
				self.assertEqual(cardbatch.uncounted_needing_approval({"UPI": 5, "Card": 7}), {"UPI": 5, "Card": 7})

	# ---- OI-96 / OI-97: modes classified by ERPNext's Mode of Payment type -------------------
	def test_oi_96_97_the_class_and_running_basis_follow_the_erpnext_type(self):
		self.assertEqual((cardbatch.mode_class("Cash"), cardbatch.mode_class("Card")), ("cash", "card"))
		self.assertEqual(cardbatch.mode_class("UPI"), "card", "the test site's UPI is type Bank: ERPNext's type decides, not the name")
		self.assertEqual(cardbatch.mode_class("No Such Mode"), "other")
		with F1.phone_upi():
			self.assertEqual(cardbatch.mode_class("UPI"), "phone")
			self.assertFalse(cardbatch.runs_on_running_basis("UPI"), "a Phone mode is this shift's own figure by default")
			self.assertTrue(cardbatch.runs_on_running_basis("Card"))
			self.assertFalse(cardbatch.runs_on_running_basis("Cash"))
			ov = {"UPI": "running", "Card": "shift", "Cash": "running"}
			with conf_override(daybox_card_batch_mode_basis=ov):
				self.assertEqual(cardbatch.mode_basis_overrides(), ov)
				self.assertEqual((cardbatch.runs_on_running_basis("UPI"), cardbatch.runs_on_running_basis("Card")), (True, False))
				self.assertFalse(cardbatch.runs_on_running_basis("Cash"), "cash is never in the card batch, whatever the override")
			with conf_override(daybox_card_batch_mode_basis='{"UPI": "Running"}'):  # a JSON string, any case
				self.assertTrue(cardbatch.runs_on_running_basis("UPI"))
			with conf_override(daybox_card_batch_mode_basis="not json"):
				self.assertEqual(cardbatch.mode_basis_overrides(), {})
			self.assertEqual(cardbatch.running_modes(S.PROFILE), [], "the shift basis counts no running total")
			with conf_override(daybox_card_batch_basis="running"):
				rm = cardbatch.running_modes(S.PROFILE)
				self.assertIn("Card", rm)
				self.assertFalse({"UPI", "Cash"} & set(rm), rm)
				rows = {r["mode_of_payment"]: r for r in cardbatch.profile_modes(S.PROFILE)}
				self.assertEqual((rows["Card"]["class"], rows["Card"]["card_batch_running"]), ("card", True))
				self.assertEqual((rows["UPI"]["class"], rows["UPI"]["card_batch_running"]), ("phone", False))
				self.assertTrue(rows["Cash"]["is_cash"] and not rows["Cash"]["card_batch_running"])
				self.assertTrue(all(isinstance(r["enabled"], bool) and isinstance(r["default"], bool) for r in rows.values()))
		# OI-94 and the duplicate check read the same class
		self.assertEqual(cardbatch.uncounted_needing_approval({"Card": 5, "Cash": 3}), {"Card": 5})
		self.assertTrue(cardbatch.needs_code("Bank") and not cardbatch.needs_code("Phone") and not cardbatch.needs_code(None))

	def test_oi_96_97_bootstrap_and_close_prepare_publish_the_classification(self):
		from daybox_adapter.api import bootstrap, shift_close_prepare

		self.as_(F1.C2)
		b = bootstrap(terminal_id=F1.TERM, pos_profile=S.PROFILE)
		self.assertEqual(b["settings"]["card_batch_running_modes"], [])
		self.assertTrue(all({"class", "enabled", "card_batch_running"} <= set(m) for m in b["modes"]), b["modes"])
		self.assertIn("card_batch_per_mode", b["capabilities"])
		with conf_override(daybox_card_batch_basis="running"), F1.phone_upi():
			self.as_(F1.C2)
			b = bootstrap(terminal_id=F1.TERM, pos_profile=S.PROFILE)
			self.assertIn("Card", b["settings"]["card_batch_running_modes"])
			self.assertNotIn("UPI", b["settings"]["card_batch_running_modes"])
			modes = {m["mode_of_payment"]: m for m in b["modes"]}
			self.assertEqual((modes["UPI"]["class"], modes["UPI"]["card_batch_running"], modes["Card"]["card_batch_running"]), ("phone", False, True))
			self.as_(F1.C2)
			out = shift_close_prepare(opening_entry=self.oe)
			pm = {m["mode_of_payment"]: m for m in out["modes"]}
			if "Card" in pm:
				self.assertEqual((pm["Card"]["class"], pm["Card"]["card_batch_running"]), ("card", True))
			self.assertTrue(all(not m["card_batch_running"] for m in out["modes"] if m["is_cash"]))
			self.as_(F1.C2)
			self.abort_close()

	def test_oi_96_97_a_per_mode_close_counts_the_card_as_running_and_upi_as_this_shift(self):
		from daybox_adapter.api import shift_close, shift_close_prepare, z_report

		today = frappe.utils.getdate(frappe.utils.nowdate())
		with conf_override(daybox_card_batch_basis="running"), F1.phone_upi():
			frappe.db.rollback()
			self.submit(self.pay("Card", {"approval_code": "P" + F1.tag()}, 10000))
			self.submit(self.pay("UPI", {"reference_no": "utr" + F1.tag() + "97"}, 10000))
			prev = cardbatch._previous_running(F1.TERM, today)
			pend = cardbatch.pending_unverified(F1.TERM, today)
			rows = S.expected_rows(self.oe)
			running = set(cardbatch.running_modes(S.PROFILE, [r["mode_of_payment"] for r in rows]))
			self.assertIn("Card", running)
			self.assertNotIn("UPI", running)

			def counts(upi_as_running=False):
				out = []
				for r in rows:
					m, exp = r["mode_of_payment"], max(0, r["expected_minor"])
					cum = prev.get(m, 0) + pend.get(m, {}).get("minor", 0) + exp
					v = cum if m in running or (upi_as_running and m == "UPI") else exp
					out.append({"mode_of_payment": m, "counted_minor": v})
				return out

			self.as_(F1.C2)
			shift_close_prepare(opening_entry=self.oe)
			# the UPI statement total of this shift with the Card machine's running total: no difference on either
			self.as_(F1.C2)
			e = self.error_of(shift_close, opening_entry=self.oe, request_id=uid(), counts=counts(), checklist=S.checklist_done("close"),
				card_batch_per_mode="yes")
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", "card_batch_per_mode"))
			self.as_(F1.C2)
			out = shift_close(opening_entry=self.oe, request_id=uid(), counts=counts(), checklist=S.checklist_done("close"),
				card_batch_per_mode=True)
			diffs = {r["mode_of_payment"]: r["difference_minor"] for r in out["rows"]}
			self.assertEqual((diffs["Card"], diffs["UPI"]), (0, 0), out["rows"])
			d = self.audit("shift.card_batch", opening_entry=self.oe)[0]
			self.assertTrue(d["per_mode"])
			self.assertIn("Card", d["running_modes"])
			self.assertNotIn("UPI", d["running_modes"])
			self.assertEqual(d["running_minor"].get("UPI", 0), prev.get("UPI", 0), "a shift-basis mode does not advance a running total")
			frappe.set_user(F1.SUP)
			z = z_report(closing_entry=out["closing_entry"])
			self.assertEqual(z["card_batch_running_modes"], d["running_modes"])
			self.assertEqual({r["mode_of_payment"]: r["class"] for r in z["rows"]}.get("UPI"), "phone")
			type(self).oe = S.open_shift(F1.C2)
			frappe.db.commit()

	def test_oi_96_97_health_names_ignored_per_mode_overrides(self):
		from daybox_adapter.api import health

		self.assertEqual(cardbatch.mode_basis_problems(), [])
		with conf_override(daybox_card_batch_mode_basis={"Cash": "running", "No Such Mode": "running", "Card": "sometimes", "UPI": "shift"}):
			probs = {p["mode_of_payment"]: p["problem"] for p in cardbatch.mode_basis_problems()}
			self.assertEqual(set(probs), {"Cash", "No Such Mode", "Card"}, probs)
			self.assertIn("Cash mode", probs["Cash"])
			self.as_(F1.SUP)
			self.assertTrue([w for w in health()["config_warnings"] if w["kind"] == "card_batch_mode_basis"])
		with conf_override(daybox_card_batch_mode_basis=[1, 2]):
			self.assertEqual(cardbatch.mode_basis_problems()[0]["problem"], "not a JSON object: ignored")
		with conf_override(daybox_card_batch_basis="running"):
			self.as_(F1.SUP)
			warn = [w for w in health()["config_warnings"] if w["kind"] == "card_batch_running"]
		self.assertTrue(warn and all("running_modes" in w and "API level 6" in w["limits"][2] for w in warn), warn)

	# ---- R4-06: later payments --------------------------------------------------------------
	def owing_invoice(self):
		from daybox_adapter.api import submit_sale

		cust = S.new_customer("FF6")
		lines = [S.line("DBX-0012", 1)]
		self.as_(F1.C2)
		payable, _ = S.quote(lines, customer=cust)
		kw = S.rehash(S.sale(uid(), self.oe, lines, [{"mode_of_payment": "Cash", "amount_minor": 100}], payable, customer=cust), pay_later=True)
		with conf_override(daybox_pay_later=1):
			return submit_sale(**kw)["invoice"]

	def test_r4_06_a_later_payment_checks_its_reference_and_reused_ones(self):
		from daybox_adapter.api.payment import invoice_payment

		inv = self.owing_invoice()
		base = dict(terminal_id=F1.TERM, opening_entry=self.oe, invoice=inv, amount_minor=100)
		for mode, ref, why in (("Card", "x", "approval_code"), ("Card", "4" * 16, "card_number"), ("Card", "AB-12", "approval_code")):
			self.as_(F1.C2)
			e = self.error_of(invoice_payment, request_id=uid(), mode_of_payment=mode, reference_no=ref, **base)
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", why), ref)
		with conf_override(daybox_card_approval_code="required"):
			self.as_(F1.C2)
			e = self.error_of(invoice_payment, request_id=uid(), mode_of_payment="Card", **base)
			self.assertEqual((F1.code(e), F1.reason(e)), ("ValidationFailed", "approval_code"))
		used = "P" + F1.tag()
		self.submit(self.pay("Card", {"approval_code": used}))
		rid = uid()
		self.as_(F1.C2)
		e = self.error_of(invoice_payment, request_id=rid, mode_of_payment="UPI", reference_no=used.lower(), **base)  # UPI is Bank here
		self.assertEqual((F1.code(e), e.details.get("approval_for")), ("SupervisorRequired", "duplicate_reference"), e)
		tok = self.approve(F1.C2, "duplicate_reference", rid, F1.SUP, {"amount_minor": 100, "opening_entry": self.oe})
		self.as_(F1.C2)
		out = invoice_payment(request_id=rid, mode_of_payment="UPI", reference_no=used.lower(), supervisor_token=tok, **base)
		self.assertTrue(out["payment_entry"])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Payment Entry", out["payment_entry"], "reference_no"), used, "stored normalised")
		self.as_(F1.C2)
		self.assertTrue(invoice_payment(request_id=rid, mode_of_payment="UPI", reference_no=used.lower(), supervisor_token=tok, **base)["replayed"])
		# a code first booked on a later payment is caught at the next sale
		fresh = "Q" + F1.tag()
		self.as_(F1.C2)
		invoice_payment(request_id=uid(), mode_of_payment="Card", reference_no=fresh, **base)
		e = self.error_of(self.submit, self.pay("Card", {"approval_code": fresh}))
		self.assertEqual((F1.code(e), e.details.get("approval_for")), ("SupervisorRequired", "duplicate_reference"), e)
		self.assertTrue(e.details["duplicates"][0]["payment_entries"])


for _n in dir(F1.TestF1Money):  # the f1 tests are run by their own module
	if _n.startswith("test") and _n not in FFMoney.__dict__:
		setattr(FFMoney, _n, None)

if __name__ == "__main__":
	unittest.main()
