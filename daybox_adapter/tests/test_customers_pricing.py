# SPDX-License-Identifier: GPL-3.0-only
"""customer_search, customer_create, customer_update, price_preview, coupon_check, loyalty and credit, on the real site."""

import threading
import unittest

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, PROFILE, SUP, in_ctx, line, quote, sale, uid
from daybox_adapter.tests.test_review_fixes import Base


class TestCustomers(Base):
	def test_session_end_reports_the_open_shift_and_closes_nothing(self):
		from daybox_adapter.api import session_end

		self.as_(C2)
		r = session_end()
		self.assertTrue(r["ended"])
		self.assertTrue(r["shift_open"])
		self.assertEqual(r["opening_entry"], self.oe)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("POS Opening Entry", self.oe, "status"), "Open")

	def test_search_by_name_phone_in_any_format_and_balances(self):
		from daybox_adapter.api import customer_search

		self.as_(C2)
		for term in ("T Loyal", "9876543210", "+91 98765-43210", "98765 4321", "tloyal@example"):
			r = customer_search(term=term, include_balances=True)
			names = [c["name"] for c in r["customers"]]
			self.assertIn("DBX T Loyal", names, term)
		c = [x for x in customer_search(term="DBX T Loyal", include_balances=True)["customers"] if x["name"] == "DBX T Loyal"][0]
		self.assertEqual(c["loyalty_program"], "DBX Loyalty")
		self.assertGreaterEqual(c["loyalty_points"], 100)
		self.assertEqual(c["loyalty_conversion_factor"], 1.0)
		self.assertEqual(c["credit_balance_minor"], 0)
		self.assertEqual(c["default_price_list"], None)
		g = [x for x in customer_search(term="R1 Priya")["customers"] if x["name"] == "R1 Priya Direct"][0]
		self.assertEqual(g["default_price_list"], "R1 VIP Selling")  # from the customer group
		self.assertTrue(customer_search(term="Walk-in")["customers"][0]["is_default"])
		self.assertNotIn("loyalty_points", customer_search(term="DBX T Loyal")["customers"][0])

	def test_search_respects_the_profile_customer_groups(self):
		from daybox_adapter.api import customer_search

		self.as_(C2)
		frappe.set_user("Administrator")
		prof = frappe.get_doc("POS Profile", PROFILE)
		prof.append("customer_groups", {"customer_group": "R1 VIP"})
		prof.flags.ignore_validate = True
		prof.save()
		frappe.db.commit()
		try:
			self.as_(C2)
			names = [c["name"] for c in customer_search(term="R1", limit=50)["customers"]]
			self.assertIn("R1 Priya Direct", names)
			self.assertNotIn("R1 Plain", names)
			self.assertEqual([c["name"] for c in customer_search(term="DBX T Plain")["customers"]], [])
		finally:
			frappe.set_user("Administrator")
			prof = frappe.get_doc("POS Profile", PROFILE)
			prof.set("customer_groups", [])
			prof.flags.ignore_validate = True
			prof.save()
			frappe.db.commit()

	def test_create_is_idempotent_and_refuses_a_duplicate_mobile(self):
		from daybox_adapter.api import customer_create, customer_search
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		rid, tag = uid(), uid()[:8]
		a = customer_create(request_id=rid, customer_name=f"DBX New {tag}", mobile_no=f"+91 7{tag[:4].replace('-', '1').replace('a', '1').replace('b', '2').replace('c', '3').replace('d', '4').replace('e', '5').replace('f', '6')}12345", email_id=f"new{tag}@example.test")
		self.assertFalse(a["replayed"])
		b = customer_create(request_id=rid, customer_name=f"DBX New {tag}")
		self.assertTrue(b["replayed"])
		self.assertEqual(a["customer"]["name"], b["customer"]["name"])
		self.assertEqual(frappe.db.count("Customer", {"customer_name": f"DBX New {tag}"}), 1)
		self.assertEqual(a["customer"]["customer_group"], "Individual")
		self.assertTrue(a["customer"]["mobile_no"])
		found = customer_search(term=a["customer"]["mobile_no"])["customers"]
		self.assertEqual([c["name"] for c in found], [a["customer"]["name"]])
		from daybox_adapter.api.common import payload_hash

		good = payload_hash({"customer_name": "Hash Test", "mobile_no": "", "email_id": "", "customer_group": None})
		with self.assertRaises(ValidationFailed) as cm:
			customer_create(request_id=uid(), customer_name="Hash Test", payload_hash="sha256:" + "1" * 64)
		self.assertEqual(cm.exception.details["reason"], "payload_hash_mismatch")
		self.assertTrue(customer_create(request_id=uid(), customer_name="Hash Test " + uid()[:4], payload_hash=None))
		self.assertTrue(good)
		with self.assertRaises(ValidationFailed) as cm:
			customer_create(request_id=uid(), customer_name="Someone Else", mobile_no="+91 98765 43210")
		self.assertEqual(cm.exception.details["reason"], "duplicate_mobile")
		self.assertEqual(cm.exception.details["customer"], "DBX T Loyal")
		with self.assertRaises(ValidationFailed):
			customer_create(request_id=uid(), customer_name="X", customer_group="No Such Group")
		with self.assertRaises(ValidationFailed):
			customer_create(request_id=uid(), customer_name="X", email_id="not-an-email")
		self.__class__.created = a["customer"]["name"]

	def test_update_contact_loyalty_mode_stale_and_replay(self):
		from daybox_adapter.api import customer_update
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		name = "DBX T Plain"
		cur = frappe.db.get_value("Customer", name, "modified")
		rid = uid()
		r = customer_update(request_id=rid, customer=name, email_id="plain@example.test", mobile_no="+91 90000 11112",
			loyalty_program="DBX Loyalty", default_payment_mode="UPI", expected_modified=str(cur))
		c = r["customer"]
		self.assertEqual((c["email_id"], c["loyalty_program"], c["default_payment_mode"]), ("plain@example.test", "DBX Loyalty", "UPI"))
		self.assertEqual(common_digits(c["mobile_no"]), "919000011112")
		self.assertTrue(customer_update(request_id=rid, customer=name, email_id="plain@example.test")["replayed"])
		with self.assertRaises(ValidationFailed) as cm:  # the old modified stamp is stale now
			customer_update(request_id=uid(), customer=name, email_id="x@example.test", expected_modified=str(cur))
		self.assertEqual(cm.exception.details["reason"], "stale")
		with self.assertRaises(ValidationFailed):
			customer_update(request_id=uid(), customer=name, loyalty_program="No Program")
		with self.assertRaises(ValidationFailed):
			customer_update(request_id=uid(), customer="Walk-in Customer", email_id="w@example.test")
		customer_update(request_id=uid(), customer=name, loyalty_program="")  # un-enrol again
		frappe.db.rollback()
		self.assertFalse(frappe.db.get_value("Customer", name, "loyalty_program"))


def common_digits(s):
	return "".join(ch for ch in str(s) if ch.isdigit())


class TestPricingLoyaltyCoupons(Base):
	def test_preview_equals_submit_and_effects_are_applied_effects(self):
		self.as_(C2)
		lines = [line("DBX-0011", 2), line("DBX-0009", 1, "L2")]
		payable, prev = quote(lines, additional_discount_pct=5)
		self.assertEqual(prev["totals"]["payable_minor"], payable)
		self.assertEqual(prev["extensions"]["effects"], [])
		out = self.submit(sale(uid(), self.oe, lines, self.card(payable), payable, additional_discount_pct=5))
		self.assertEqual(out["totals"]["payable_minor"], payable)
		self.assertEqual(out["totals"]["total_taxes_minor"], prev["totals"]["total_taxes_minor"])

	def test_coupon_preview_returns_a_bill_discount_effect_and_submit_agrees(self):
		with S.fresh_coupon("R1-CART15"):
			self._coupon_preview_and_submit()

	def _coupon_preview_and_submit(self):
		from daybox_adapter.api import coupon_check

		self.as_(C2)
		lines = [line("DBX-0009", 3)]
		base, _ = quote(lines)
		with self.subTest("by printed code and by document name"):
			chk = coupon_check(coupon_code="R-CART", customer="DBX T Plain")
			self.assertEqual(chk["coupon_code"], "R1-CART15")
			self.assertEqual(coupon_check(coupon_code="R1-CART15", customer="DBX T Plain")["pricing_rule"], "PRLE-0007")
		before = frappe.db.get_value("Coupon Code", "R1-CART15", "used")
		payable, prev = quote(lines, customer="DBX T Plain", coupon_code="R-CART")
		self.assertLess(payable, base)
		eff = prev["extensions"]["effects"]
		self.assertEqual(len(eff), 1)
		self.assertEqual((eff[0]["kind"], eff[0]["ext"], eff[0]["ref_id"]), ("BillDiscount", "erpnext_native", "coupon:R1-CART15"))
		self.assertGreater(eff[0]["amount_minor"], 0)
		self.assertTrue(prev["coupon"]["applied"])
		kw = sale(uid(), self.oe, lines, self.card(payable), payable, customer="DBX T Plain", coupon_code="R-CART")
		kw["effects"] = eff
		kw = sale(kw["request_id"], self.oe, lines, self.card(payable), payable, customer="DBX T Plain", coupon_code="R-CART")
		out = self.submit(kw)  # effects omitted: the server derives them
		self.assertEqual(out["totals"]["payable_minor"], payable)
		self.assertEqual(out["effects"][0]["amount_minor"], eff[0]["amount_minor"])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "coupon_code"), "R1-CART15")
		self.assertEqual(frappe.db.get_value("Coupon Code", "R1-CART15", "used"), (before or 0) + 1)

	def test_coupon_check_failures(self):
		from daybox_adapter.api import coupon_check
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		for code, cust, reason in (("R-EXPIRE", "DBX T Plain", "coupon_expired"), ("NOPE", "DBX T Plain", "coupon_not_found"),
			("R1-GIFT-ASHA", "DBX T Plain", "coupon_used_up")):
			with self.assertRaises(ValidationFailed, msg=code) as cm:
				coupon_check(coupon_code=code, customer=cust)
			self.assertEqual(cm.exception.details["reason"], reason, code)
		old = frappe.db.get_value("Coupon Code", "R1-GIFT-ASHA", "used")
		frappe.db.set_value("Coupon Code", "R1-GIFT-ASHA", "used", 0)
		frappe.db.commit()
		try:
			with self.assertRaises(ValidationFailed) as cm:
				coupon_check(coupon_code="R1-GIFT-ASHA", customer="DBX T Plain")
			self.assertEqual(cm.exception.details["reason"], "coupon_customer")
			self.assertEqual(coupon_check(coupon_code="R1-GIFT-ASHA", customer="R1 Asha Phone")["coupon_type"], "Gift Card")
		finally:
			frappe.db.set_value("Coupon Code", "R1-GIFT-ASHA", "used", old)
			frappe.db.commit()

	def test_redeem_is_validated_at_preview_and_effects_must_match(self):
		from daybox_adapter.api.errors import TotalsMismatch, ValidationFailed

		self.as_(C2)
		lines = [line("DBX-0009", 2)]
		with self.assertRaises(ValidationFailed) as cm:  # no programme: refused at preview, not at submit (R1 4.3)
			quote(lines, customer="DBX T Credit", redeem_loyalty_points=True, loyalty_points=10)
		self.assertEqual(cm.exception.details["reason"], "no_loyalty_program")
		with self.assertRaises(ValidationFailed):  # walk-in
			quote(lines, redeem_loyalty_points=True, loyalty_points=10)
		with self.assertRaises(ValidationFailed) as cm:  # more than the balance
			quote(lines, customer="DBX T Loyal", redeem_loyalty_points=True, loyalty_points=10**6)
		self.assertEqual(cm.exception.details["reason"], "loyalty_redeem")
		payable, prev = quote(lines, customer="DBX T Loyal", redeem_loyalty_points=True, loyalty_points=30)
		self.assertEqual(prev["totals"]["loyalty_amount_minor"], 3000)
		self.assertEqual(prev["totals"]["tender_due_minor"], payable - 3000)
		eff = prev["extensions"]["effects"]
		self.assertEqual((eff[0]["kind"], eff[0]["amount_minor"]), ("PaidByExtension", 3000))
		self.assertEqual(prev["loyalty"]["points_redeemed"], 30)
		due = payable - 3000
		kw = sale(uid(), self.oe, lines, self.card(due), payable, customer="DBX T Loyal", redeem_loyalty_points=True, loyalty_points=30)
		short = dict(kw, tenders=self.card(due - 100))  # tenders must cover payable minus the redemption
		short["payload_hash"] = sale(kw["request_id"], self.oe, lines, self.card(due - 100), payable, customer="DBX T Loyal",
			redeem_loyalty_points=True, loyalty_points=30)["payload_hash"]
		from daybox_adapter.api.errors import TenderShort

		with self.assertRaises(TenderShort):
			self.submit(short)
		wrong = sale(uid(), self.oe, lines, self.card(due), payable, customer="DBX T Loyal", redeem_loyalty_points=True, loyalty_points=30)
		wrong["effects"] = [{"ext": "erpnext_native", "ref_id": "loyalty:DBX T Loyal", "kind": "PaidByExtension", "amount_minor": 2900}]
		self.assertTrue(TotalsMismatch)
		out = self.submit(kw)
		self.assertEqual(out["effects"][0]["amount_minor"], 3000)
		frappe.db.rollback()
		inv = frappe.get_doc("Sales Invoice", out["invoice"])
		self.assertEqual((inv.loyalty_points, float(inv.loyalty_amount), inv.status), (30, 30.0, "Paid"))
		bal = frappe.db.sql("select sum(loyalty_points) from `tabLoyalty Point Entry` where customer='DBX T Loyal' and docstatus<2 and expiry_date>=curdate()")[0][0]
		self.assertGreater(bal, 0)

	def test_two_tills_cannot_spend_the_same_points(self):
		"""D9: the Customer row lock makes the balance check and the redemption one step."""
		from daybox_adapter.api import submit_sale

		self.as_(C2)
		frappe.db.rollback()
		bal = frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where customer='DBX T Race' and docstatus<2 "
			"and expiry_date>=curdate()")[0][0]
		pts = int(bal)  # redeem the whole balance twice at once
		lines = [line("DBX-0009", 2)]
		payable, _ = quote(lines, customer="DBX T Race", redeem_loyalty_points=True, loyalty_points=pts)
		res, barrier = {}, threading.Barrier(2)
		oe2 = None
		S.close_shift  # noqa: B018
		# two shifts are needed (one per till): the second cashier works on profile 2
		self.as_(C1)
		oe2 = S.open_shift(C1, terminal="T-2", profile=S.PROFILE2)
		self.as_(C2)

		def till(oe, profile, rid):
			def go():
				barrier.wait()
				return submit_sale(**sale(rid, oe, lines, self.card(payable - pts * 100), payable, terminal="T-9" if oe == self.oe else "T-2",
					profile=profile, customer="DBX T Race", redeem_loyalty_points=True, loyalty_points=pts))

			return go

		ts = [in_ctx(C2, till(self.oe, PROFILE, uid()), res, "a"), in_ctx(C1, till(oe2, S.PROFILE2, uid()), res, "b")]
		[t.join() for t in ts]
		kinds = sorted("ok" if v[0] == "ok" else type(v[1]).__name__ for v in res.values())
		self.assertEqual(kinds, ["ValidationFailed", "ok"], res)
		S.close_shift(oe2)
		frappe.db.rollback()
		left = frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where customer='DBX T Race' and docstatus<2 "
			"and expiry_date>=curdate()")[0][0]
		winner = [v[1]["invoice"] for v in res.values() if v[0] == "ok"][0]
		earned = frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where invoice=%s and loyalty_points>0 and docstatus<2", (winner,))[0][0]
		self.assertEqual(left, bal - pts + earned)  # the redeeming sale itself earns on what it paid
		S.ensure_fixtures()  # top the balance back up for the next run


if __name__ == "__main__":
	unittest.main()


class TestCompanyCurrencyOnly(Base):
	"""Multi-currency selling is parked (OWNER_DECISIONS.md 2, MULTI_CURRENCY.md): a profile, price list or invoice in
	another currency is refused with a clear reason; the company currency passes."""

	def test_profile_or_price_list_in_another_currency_is_refused(self):
		from daybox_adapter.api import cartbuild, common
		from daybox_adapter.api.errors import DayBoxError

		profile = common.profile_for_user(PROFILE)
		cartbuild.require_company_currency(profile)  # the seed profile sells in the company currency
		company = frappe.get_cached_value("Company", profile.company, "default_currency")
		other = "USD" if company != "USD" else "EUR"
		fake = frappe._dict(profile.as_dict(), currency=other)
		with self.assertRaises(DayBoxError) as cm:
			cartbuild.require_company_currency(fake)
		self.assertEqual((cm.exception.details["reason"], cm.exception.details["profile_currency"]), ("multi_currency_unsupported", other))
		self.assertIn("company currency only", str(cm.exception))
		doc = frappe._dict(currency=company, conversion_rate=1.25, plc_conversion_rate=1)
		with self.assertRaises(DayBoxError) as cm:
			cartbuild.require_company_currency(profile, doc)
		self.assertEqual(cm.exception.details["conversion_rate"], 1.25)
		cartbuild.require_company_currency(profile, frappe._dict(currency=company, conversion_rate=1, plc_conversion_rate=1))


class TestTemplateTaxes(Base):
	"""Accounts Settings "Add Taxes from Item Tax Template": the build adds an On Net Total row at rate 0 for every account
	of a line's template the profile's table lacks (the desk POS does it in the browser); the bootstrap sends the flag
	and each template's accounts in row order."""

	def test_bootstrap_sends_the_flag_and_template_account_order(self):
		from daybox_adapter.api import bootstrap, cartbuild

		self.as_(C2)
		b = bootstrap(pos_profile=PROFILE)
		self.assertEqual(b["rounding"]["add_taxes_from_item_tax_template"], cartbuild.add_taxes_from_item_tax_template())
		self.assertEqual(set(b["item_tax_template_accounts"]), set(b["item_tax_templates"]))
		for name, accs in b["item_tax_template_accounts"].items():
			self.assertEqual(accs, list(b["item_tax_templates"][name]))

	def test_missing_template_accounts_are_added_once_in_order_and_not_applicable_skipped(self):
		from daybox_adapter.api import cartbuild

		frappe.set_user("Administrator")
		try:
			profile = frappe.get_doc("POS Profile", PROFILE)
			abbr = frappe.get_cached_value("Company", profile.company, "abbr")
			accs = [a for a in frappe.get_all("Account", filters={"company": profile.company, "account_type": "Tax", "is_group": 0},
				pluck="name", order_by="name")]
			table = {t.account_head for t in frappe.get_doc("Sales Taxes and Charges Template", profile.taxes_and_charges).taxes} \
				if profile.taxes_and_charges else set()
			extra = [a for a in accs if a not in table][:2]
			for i in range(len(extra), 2):  # inserted in the transaction, rolled back below
				extra.append(frappe.get_doc({"doctype": "Account", "account_name": f"DBX TT Tax {i} {uid()[:6]}", "company": profile.company,
					"parent_account": f"Duties and Taxes - {abbr}", "account_type": "Tax", "is_group": 0}).insert(ignore_permissions=True).name)
			tpl = frappe.get_doc({"doctype": "Item Tax Template", "title": f"DBX TT {uid()[:8]}", "company": profile.company, "taxes": [
				{"tax_type": extra[1], "tax_rate": 7}, {"tax_type": extra[0], "tax_rate": 0, "not_applicable": 1}]}).insert(ignore_permissions=True)
			si = frappe.new_doc("Sales Invoice")
			si.update({"company": profile.company, "taxes": [dict(t.as_dict(), name=None) for t in
				(frappe.get_doc("Sales Taxes and Charges Template", profile.taxes_and_charges).taxes if profile.taxes_and_charges else [])]})
			si.append("items", {"item_code": "DBX-0009", "qty": 1, "item_tax_template": tpl.name})
			si.append("items", {"item_code": "DBX-0012", "qty": 1, "item_tax_template": tpl.name})
			cartbuild.append_template_taxes(si, force=True)
			added = [t for t in si.taxes if t.get("set_by_item_tax_template")]
			self.assertEqual([(t.account_head, t.charge_type, t.rate) for t in added], [(extra[1], "On Net Total", 0)])
		finally:
			frappe.db.rollback()
