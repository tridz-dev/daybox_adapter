# SPDX-License-Identifier: GPL-3.0-only
"""Sales team (commission), sales partner, project and cost center on a bill; bootstrap.selling; the past-orders
status filter; customer name edit. Real site."""

import frappe
from frappe.utils import flt, nowdate

from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, PROFILE, line, quote, sale, uid
from daybox_adapter.tests.test_review_fixes import Base

SP_A, SP_B, SP_OFF = "DBX SP Asha", "DBX SP Ravi", "DBX SP Retired"
PARTNER = "DBX Partner Kiosk"


def _company(profile=PROFILE):
	return frappe.db.get_value("POS Profile", profile, "company")


def _abbr(company):
	return frappe.db.get_value("Company", company, "abbr")


def ensure_attribution_fixtures(profile=PROFILE):
	"""Sales persons (one disabled), a partner, a live and a closed project, a leaf and a group cost center. Idempotent."""
	user = frappe.session.user
	frappe.set_user("Administrator")
	company = _company(profile)
	abbr = _abbr(company)
	root_sp = frappe.db.get_value("Sales Person", {"is_group": 1, "parent_sales_person": ["in", ["", None]]}, "name") or "Sales Team"
	for name, rate, enabled in ((SP_A, 5, 1), (SP_B, 2.5, 1), (SP_OFF, 1, 0)):
		if not frappe.db.exists("Sales Person", name):
			frappe.get_doc({"doctype": "Sales Person", "sales_person_name": name, "parent_sales_person": root_sp, "is_group": 0,
				"commission_rate": rate, "enabled": enabled}).insert(ignore_permissions=True)
	if not frappe.db.exists("Sales Partner", PARTNER):
		terr = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
		frappe.get_doc({"doctype": "Sales Partner", "partner_name": PARTNER, "territory": terr, "commission_rate": 3}).insert(ignore_permissions=True)
	for pname, status in (("DBX LB Live", "Open"), ("DBX LB Done", "Completed")):
		if not frappe.db.exists("Project", {"project_name": pname}):
			frappe.get_doc({"doctype": "Project", "project_name": pname, "company": company, "status": status}).insert(ignore_permissions=True)
	root_cc = frappe.db.get_value("Cost Center", {"company": company, "is_group": 1}, "name")
	leaf = f"DBX LB Counter - {abbr}"
	if not frappe.db.exists("Cost Center", leaf):
		frappe.get_doc({"doctype": "Cost Center", "cost_center_name": "DBX LB Counter", "company": company, "parent_cost_center": root_cc,
			"is_group": 0}).insert(ignore_permissions=True)
	frappe.db.commit()
	frappe.set_user(user)
	return {
		"live": frappe.db.get_value("Project", {"project_name": "DBX LB Live"}, "name"),
		"done": frappe.db.get_value("Project", {"project_name": "DBX LB Done"}, "name"),
		"cc": leaf,
		"cc_group": root_cc,
	}


class TestSellingAttribution(Base):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.fx = ensure_attribution_fixtures()

	def _sale(self, **attr):
		payable, _ = quote([line("DBX-0011")])
		return sale(uid(), self.oe, [line("DBX-0011")], self.card(payable), payable, **attr)

	def test_bootstrap_lists_the_choices_of_the_profile_company(self):
		from daybox_adapter.api import bootstrap

		self.as_(C2)
		sel = bootstrap(pos_profile=PROFILE)["selling"]
		people = [c["name"] for c in sel["sales_persons"]]
		self.assertIn(SP_A, people)
		self.assertNotIn(SP_OFF, people)  # disabled
		self.assertIn(PARTNER, [c["name"] for c in sel["sales_partners"]])
		self.assertIn(self.fx["live"], [c["name"] for c in sel["projects"]])
		self.assertNotIn(self.fx["done"], [c["name"] for c in sel["projects"]])
		ccs = [c["name"] for c in sel["cost_centers"]]
		self.assertIn(self.fx["cc"], ccs)
		self.assertNotIn(self.fx["cc_group"], ccs)
		self.assertEqual(sel["default_cost_center"], frappe.db.get_value("POS Profile", PROFILE, "cost_center"))

	def test_default_sales_person_is_the_users_employee(self):
		from daybox_adapter.api.attribution import default_sales_person

		frappe.set_user("Administrator")
		company = _company()
		emp = frappe.db.get_value("Employee", {"user_id": C2}, "name")
		if not emp:
			emp = frappe.get_doc({"doctype": "Employee", "first_name": "DBX Cashier Two", "gender": "Female", "date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01", "company": company, "user_id": C2, "status": "Active"}).insert(ignore_permissions=True).name
		frappe.db.set_value("Sales Person", SP_A, "employee", emp)
		frappe.db.commit()
		try:
			self.assertEqual(default_sales_person(C2), SP_A)
			self.assertIsNone(default_sales_person("Administrator"))
		finally:
			frappe.db.set_value("Sales Person", SP_A, "employee", None)
			frappe.db.commit()

	def test_sale_carries_team_partner_project_and_cost_center(self):
		self.as_(C2)
		team = [{"sales_person": SP_A, "allocated_percentage": 60}, {"sales_person": SP_B, "allocated_percentage": 40}]
		r = self.submit(self._sale(sales_team=team, sales_partner=PARTNER, project=self.fx["live"], cost_center=self.fx["cc"]))
		frappe.db.rollback()
		si = frappe.get_doc("Sales Invoice", r["invoice"])
		self.assertEqual([(t.sales_person, flt(t.allocated_percentage)) for t in si.sales_team], [(SP_A, 60), (SP_B, 40)])
		a = si.sales_team[0]
		self.assertAlmostEqual(flt(a.allocated_amount), flt(si.base_net_total) * 0.6, places=2)
		self.assertAlmostEqual(flt(a.incentives), flt(a.allocated_amount) * 0.05, places=2)  # native commission
		self.assertEqual((si.sales_partner, flt(si.commission_rate)), (PARTNER, 3))
		self.assertAlmostEqual(flt(si.total_commission), flt(si.base_net_total) * 0.03, places=2)
		self.assertEqual((si.project, si.cost_center), (self.fx["live"], self.fx["cc"]))
		self.assertTrue(all(i.cost_center == self.fx["cc"] and i.project == self.fx["live"] for i in si.items))
		income = frappe.get_all("GL Entry", filters={"voucher_no": si.name, "is_cancelled": 0, "credit": [">", 0]}, pluck="cost_center")
		self.assertIn(self.fx["cc"], income)

	def test_single_row_without_share_takes_the_whole_bill_and_none_leaves_native(self):
		self.as_(C2)
		r = self.submit(self._sale(sales_team=[{"sales_person": SP_B}]))
		frappe.db.rollback()
		si = frappe.get_doc("Sales Invoice", r["invoice"])
		self.assertEqual([(t.sales_person, flt(t.allocated_percentage)) for t in si.sales_team], [(SP_B, 100)])
		r = self.submit(self._sale())
		frappe.db.rollback()
		si = frappe.get_doc("Sales Invoice", r["invoice"])
		self.assertEqual(si.cost_center or frappe.db.get_value("POS Profile", PROFILE, "cost_center"), frappe.db.get_value("POS Profile", PROFILE, "cost_center"))
		self.assertFalse(si.sales_partner)

	def test_refusals(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		cases = (
			({"sales_team": [{"sales_person": "No Such Person"}]}, "sales_person"),
			({"sales_team": [{"sales_person": SP_OFF}]}, "sales_person"),
			({"sales_team": [{"sales_person": SP_A, "allocated_percentage": 60}, {"sales_person": SP_B, "allocated_percentage": 30}]}, "sales_team"),
			({"sales_team": [{"sales_person": SP_A, "allocated_percentage": 50}, {"sales_person": SP_A, "allocated_percentage": 50}]}, "sales_team"),
			({"sales_partner": "No Such Partner"}, "sales_partner"),
			({"project": self.fx["done"]}, "project"),
			({"project": "No Such Project"}, "project"),
			({"cost_center": self.fx["cc_group"]}, "cost_center"),
			({"cost_center": "No Such CC"}, "cost_center"),
		)
		for attr, reason in cases:
			with self.assertRaises(ValidationFailed, msg=str(attr)) as cm:
				self.submit(self._sale(**attr))
			self.assertEqual(cm.exception.details["reason"], reason, attr)

	def test_preview_validates_the_same_fields(self):
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		with self.assertRaises(ValidationFailed) as cm:
			quote([line("DBX-0011")], cost_center=self.fx["cc_group"])
		self.assertEqual(cm.exception.details["reason"], "cost_center")


class TestPastOrderStatus(Base):
	def test_status_filters(self):
		from daybox_adapter.api import recent_sales
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		payable, _ = quote([line("DBX-0011")])
		paid = self.submit(sale(uid(), self.oe, [line("DBX-0011")], self.card(payable), payable))
		paid_inv = paid["invoice"]
		# a draft (a native POS hold) of this cashier on the profile
		frappe.set_user("Administrator")
		d = frappe.new_doc("Sales Invoice")
		d.update({"company": _company(), "customer": frappe.db.get_value("POS Profile", PROFILE, "customer"), "is_pos": 1, "is_created_using_pos": 1,
			"pos_profile": PROFILE, "posting_date": nowdate(), "update_stock": 1})
		d.append("items", {"item_code": "DBX-0011", "qty": 1, "warehouse": S.WH})
		d.set_missing_values()
		d.insert(ignore_permissions=True)
		frappe.db.set_value("Sales Invoice", d.name, "owner", C2)
		frappe.db.commit()
		try:
			self.as_(C2)
			drafts = [s["invoice"] for s in recent_sales(scope="profile", pos_profile=PROFILE, status="draft", limit=100)["sales"]]
			self.assertIn(d.name, drafts)
			self.assertNotIn(paid_inv, drafts)
			got = recent_sales(scope="profile", pos_profile=PROFILE, status="paid", limit=100)["sales"]
			self.assertIn(paid_inv, [s["invoice"] for s in got])
			self.assertNotIn(d.name, [s["invoice"] for s in got])
			for st in ("partly_paid", "consolidated", "credit_note_issued", "return"):
				rows = recent_sales(scope="profile", pos_profile=PROFILE, status=st, limit=100)["sales"]
				self.assertNotIn(paid_inv, [s["invoice"] for s in rows], st)
			for s in recent_sales(scope="profile", pos_profile=PROFILE, status="partly_paid", limit=100)["sales"]:
				self.assertGreater(frappe.db.get_value("Sales Invoice", s["invoice"], "outstanding_amount"), 0)
			for s in recent_sales(scope="profile", pos_profile=PROFILE, status="consolidated", limit=100)["sales"]:
				v = frappe.db.get_value("Sales Invoice", s["invoice"], ["is_consolidated", "pos_closing_entry"], as_dict=True)
				self.assertTrue(v.is_consolidated or v.pos_closing_entry)
			with self.assertRaises(ValidationFailed):
				recent_sales(scope="profile", pos_profile=PROFILE, status="bogus")
		finally:
			frappe.set_user("Administrator")
			frappe.delete_doc("Sales Invoice", d.name, force=True, ignore_permissions=True)
			frappe.db.commit()


class TestCustomerName(Base):
	def test_name_edit_and_blank_refused(self):
		from daybox_adapter.api import customer_update
		from daybox_adapter.api.errors import ValidationFailed

		self.as_(C2)
		name = S.new_customer("DBX LB Edit")
		self.as_(C2)
		r = customer_update(request_id=uid(), customer=name, customer_name="  Asha Menon  ", mobile_no="+91 90000 7" + uid()[:4].translate(str.maketrans("abcdef", "123456")),
			email_id="asha.menon@example.test")
		self.assertEqual(r["customer"]["customer_name"], "Asha Menon")
		self.assertEqual(r["customer"]["email_id"], "asha.menon@example.test")
		with self.assertRaises(ValidationFailed) as cm:
			customer_update(request_id=uid(), customer=name, customer_name="  ")
		self.assertEqual(cm.exception.details["reason"], "customer_name")
