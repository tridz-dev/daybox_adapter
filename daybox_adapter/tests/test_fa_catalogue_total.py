# SPDX-License-Identifier: GPL-3.0-only
"""Lane FA: the first page of a fresh catalogue load says how many items the load brings (``items_total``), so the till can
show "n of N" while it loads (Mac G11 "the sync progress cannot say of N"). Read only.

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh <adapter copy> fa test_fa_catalogue_total
"""

import unittest

import frappe

from daybox_adapter.api import catalogue_delta, common
from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, P3A


class TestCatalogueTotal(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		P.ensure_p3()

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def delta(self, cursor=None, limit=500):
		frappe.db.rollback()
		frappe.set_user(C1)
		return catalogue_delta(cursor=cursor, limit=limit, pos_profile=P3A)

	def test_the_first_page_carries_the_count_and_later_pages_do_not(self):
		profile = frappe.get_doc("POS Profile", P3A)
		groups = sorted(common.expand_groups("Item Group", [r.item_group for r in profile.get("item_groups") or [] if r.item_group]))
		want = frappe.db.count("Item", {"item_group": ["in", groups]}) if groups else frappe.db.count("Item")
		first = self.delta(limit=5)
		self.assertEqual(first["items_total"], want)
		seen, cur, pages = len(first["items"]), first["next_cursor"], 1
		while pages < 2000:
			page = self.delta(cursor=cur, limit=500)
			self.assertNotIn("items_total", page)
			seen += len(page["items"])
			cur, pages = page["next_cursor"], pages + 1
			if not page["has_more"]:
				break
		self.assertEqual(seen, want, "the load brings exactly the items the first page announced")
		self.assertNotIn("items_total", self.delta(cursor=cur))  # the next round (an incremental poll)


if __name__ == "__main__":
	unittest.main()
