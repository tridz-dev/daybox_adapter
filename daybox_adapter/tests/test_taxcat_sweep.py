# SPDX-License-Identifier: GPL-3.0-only
"""Customer Tax Category reaches the till; an Item Group change re-ships its items in catalogue_delta. Rolled back.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_taxcat_sweep -v
"""

import unittest
from datetime import timedelta
from unittest import mock

import frappe
from frappe.utils import add_to_date, now_datetime

from daybox_adapter.api import catalogue, common
from daybox_adapter.api.customer import customer_dict
from daybox_adapter.tests import support as S
from daybox_adapter.tests.test_serial_batch import Base, make_item


def _cur(profile, g_ago_hours=1):
	"""A cursor at the head of every stream but the group one, in the profile's scope (a cursor without the scope hash
	asks for a full reload)."""
	now = now_datetime()
	ts = catalogue._ts
	groups = sorted(common.expand_groups("Item Group", [r.item_group for r in profile.get("item_groups") or [] if r.item_group]))
	# R4-05: a cursor is only honoured when the server signed it for this profile and caller (an unsigned one reloads)
	return catalogue.sign_cursor({
		"iat": now.isoformat(), "i": [ts(now), ""], "p": [ts(now), ""], "s": [ts(now), ""], "t": [ts(now), ""],
		"g": [ts(add_to_date(now, hours=-g_ago_hours)), ""], "h": catalogue._scope_hash(profile, groups)}, profile.name)


class TestTaxCat(Base):
	def setUp(self):
		super().setUp()
		if not frappe.db.exists("Tax Category", "DBX-TC-CAT"):
			frappe.get_doc({"doctype": "Tax Category", "title": "DBX-TC-CAT"}).insert(ignore_permissions=True)

	def cashier(self):
		from contextlib import ExitStack

		st = ExitStack()
		st.enter_context(mock.patch.object(common, "require_cashier", return_value=False))
		st.enter_context(mock.patch.object(common, "profile_for_user", return_value=self.profile))
		return st

	def test_customer_payload_carries_tax_category(self):
		name = frappe.db.get_value("Customer", {"disabled": 0}, "name")
		frappe.db.set_value("Customer", name, "tax_category", "DBX-TC-CAT")
		frappe.clear_document_cache("Customer", name)
		self.assertEqual(customer_dict(name, balances=False)["tax_category"], "DBX-TC-CAT")
		frappe.db.set_value("Customer", name, "tax_category", None)
		frappe.clear_document_cache("Customer", name)
		self.assertIsNone(customer_dict(name, balances=False)["tax_category"])

	def test_item_group_change_reships_its_items(self):
		p = self.profile
		parent = (p.get("item_groups") or [None])[0]
		parent = parent.item_group if parent else "All Item Groups"
		frappe.get_doc({"doctype": "Item Group", "item_group_name": "DBX-TC-GRP", "parent_item_group": parent, "is_group": 0}).insert(ignore_permissions=True)
		code = make_item("DBX-TC-ITEM")
		frappe.db.set_value("Item", code, "item_group", "DBX-TC-GRP", update_modified=False)
		tmpl = frappe.db.get_value("Item Tax Template", {"disabled": 0}, "name")
		g = frappe.get_doc("Item Group", "DBX-TC-GRP")
		if tmpl:
			g.append("taxes", {"item_tax_template": tmpl, "tax_category": "DBX-TC-CAT"})
		g.save(ignore_permissions=True)  # modified = now; the item itself is older than the cursor
		frappe.db.set_value("Item", code, "modified", add_to_date(now_datetime(), hours=-5), update_modified=False)
		with self.cashier():
			d = catalogue.catalogue_delta(cursor=_cur(p), pos_profile=p.name)
			got = {i["item_code"]: i for i in d["items"]}
			self.assertIn(code, got)
			self.assertFalse(d["full_reload_required"])
			if tmpl:
				self.assertEqual(got[code]["item_tax_templates"][0]["source"], "DBX-TC-GRP")
				self.assertEqual(got[code]["item_tax_templates"][0]["tax_category"], "DBX-TC-CAT")
			# the cursor moved past the group: the next page does not repeat the item
			d2 = catalogue.catalogue_delta(cursor=d["next_cursor"], pos_profile=p.name)
			self.assertNotIn(code, {i["item_code"] for i in d2["items"]})

	def test_unchanged_group_ships_nothing(self):
		with self.cashier():
			d = catalogue.catalogue_delta(cursor=_cur(self.profile, g_ago_hours=-1), pos_profile=self.profile.name)
		self.assertEqual(d["items"], [])


if __name__ == "__main__":
	unittest.main()
