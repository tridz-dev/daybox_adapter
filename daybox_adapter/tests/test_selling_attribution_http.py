# SPDX-License-Identifier: GPL-3.0-only
"""Lane B live check through the running adapter (gunicorn on DAYBOX_BASE, default port 8662): bootstrap.selling, a sale
with a sales team, partner, project and cost center (native commission on the invoice), a split that does not add up,
recent_sales by status, and customer_update of the name. Leaves no open shift.

    flock ~/locks/dbxr-pos.lock bash -c 'DAYBOX_BASE=http://127.0.0.1:8662 bash ~/integ-run.sh ~/daybox-adapter-src laneb test_selling_attribution_http'
"""

import os
import unittest
import uuid

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests import test_phase4_http as H
from daybox_adapter.tests.p4_support import P4A
from daybox_adapter.tests.test_selling_attribution import PARTNER, SP_A, SP_B, ensure_attribution_fixtures

H.BASE = os.environ.get("DAYBOX_BASE", "http://127.0.0.1:8662")
TERM = "T-LBH"


def ok(r):
	assert r.status_code == 200, (r.status_code, r.text[:400])
	return r.json()["message"]


class TestSellingAttributionHttp(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		H.TestSessionOverHttp.setUpClass()
		cls.fx = ensure_attribution_fixtures(P4A)

	def tearDown(self):
		frappe.db.rollback()
		oe = frappe.db.get_value("POS Opening Entry", {"user": H.USER, "status": "Open", "docstatus": 1, "daybox_terminal_id": TERM}, "name")
		if oe:
			S.close_shift(oe)
			frappe.db.commit()
		H.SESSION["token"] = None

	def test_attribution_status_filter_and_customer_name_over_http(self):
		H.start_session(TERM, P4A)
		sel = ok(H.post("bootstrap", {"terminal_id": TERM, "pos_profile": P4A}))["selling"]
		self.assertIn(SP_A, [c["name"] for c in sel["sales_persons"]])
		self.assertIn(PARTNER, [c["name"] for c in sel["sales_partners"]])
		self.assertIn(self.fx["cc"], [c["name"] for c in sel["cost_centers"]])
		self.assertIn(self.fx["live"], [c["name"] for c in sel["projects"]])
		boot = ok(H.post("bootstrap", {"terminal_id": TERM, "pos_profile": P4A}))
		rows = [{"mode_of_payment": m["mode_of_payment"], "amount_minor": 0} for m in boot["modes"]]
		oe = ok(H.post("shift_open", {"terminal_id": TERM, "pos_profile": P4A, "request_id": str(uuid.uuid4()), "balance_details": rows,
			"checklist": [{"id": c["id"], "done": True} for c in boot["settings"]["shift_checklist"] if c["phase"] == "open"]}))["shift"]["opening_entry"]
		lines = [{"line_id": "L1", "item_code": "DBX-0011", "qty": 1}]
		pay = ok(H.post("price_preview", {"lines": lines, "pos_profile": P4A, "cost_center": self.fx["cc"]}))["totals"]["payable_minor"]
		card = next(m["mode_of_payment"] for m in boot["modes"] if not m["is_cash"])
		cart = {"pos_profile": P4A, "lines": lines, "sales_team": [{"sales_person": SP_A, "allocated_percentage": 60.0}, {"sales_person": SP_B, "allocated_percentage": 40.0}],
			"sales_partner": PARTNER, "project": self.fx["live"], "cost_center": self.fx["cc"]}

		def body(c):
			kw = dict(request_id=str(uuid.uuid4()), terminal_id=TERM, opening_entry=oe, cart=c, tenders=[{"mode_of_payment": card, "amount_minor": pay, "approval_code": "SA" + uuid.uuid4().hex[:8].upper()}],
				expected_total_minor=pay)
			return {**kw, "payload_hash": S.wire_hash(kw)}

		inv = ok(H.post("submit_sale", body(cart)))["invoice"]
		frappe.db.rollback()
		si = frappe.get_doc("Sales Invoice", inv)
		self.assertEqual([(t.sales_person, t.allocated_percentage) for t in si.sales_team], [(SP_A, 60), (SP_B, 40)])
		self.assertEqual((si.sales_partner, si.project, si.cost_center), (PARTNER, self.fx["live"], self.fx["cc"]))
		self.assertGreater(si.total_commission, 0)
		self.assertGreater(si.sales_team[0].incentives, 0)
		r = H.post("submit_sale", body(dict(cart, sales_team=[{"sales_person": SP_A, "allocated_percentage": 50}])))
		self.assertGreaterEqual(r.status_code, 400)
		self.assertIn("sales_team", r.text)
		paid = ok(H.post("recent_sales", {"scope": "profile", "pos_profile": P4A, "status": "paid", "limit": 100}))["sales"]
		self.assertIn(inv, [s["invoice"] for s in paid])
		for st in ("draft", "partly_paid", "consolidated", "credit_note_issued", "return"):
			got = ok(H.post("recent_sales", {"scope": "profile", "pos_profile": P4A, "status": st, "limit": 100}))["sales"]
			self.assertNotIn(inv, [s["invoice"] for s in got], st)
		cust = S.new_customer("DBX LB Http")
		c = ok(H.post("customer_update", {"request_id": str(uuid.uuid4()), "customer": cust, "customer_name": "Http Edit Name", "pos_profile": P4A}))["customer"]
		self.assertEqual(c["customer_name"], "Http Edit Name")


if __name__ == "__main__":
	unittest.main()
