# SPDX-License-Identifier: GPL-3.0-only
"""Lane H1 catalogue limits (docs/research/PERFORMANCE_ARCHITECTURE.md 4.14 to 4.17): compressed pages, the overlap window
that catches a late commit, restore detection, the indexed lookup_item path, the catalogue_wait long-poll and the tax
token. Own items (``DBX-H1T-``), removed again.

    cd <bench>/sites && PYTHONPATH=<src> ../env/bin/python -m unittest daybox_adapter.tests.test_h1_catalogue -v
"""

import gzip
import json
import threading
import time
import unittest
from unittest import mock

import frappe
from frappe.utils import add_to_date, now_datetime

from daybox_adapter.api import catalogue_delta, catalogue_version, catalogue_wait, catcache, common
from daybox_adapter.api import catalogue as cat
from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, P3A
from daybox_adapter.tests.support import conf_override

PREFIX = "DBX-H1T-"


def _admin():
	frappe.db.rollback()
	frappe.set_user("Administrator")


def _dec(c):
	return cat.read_cursor(c)


def _enc(c):
	"""A cursor as the server would issue it to C1 on P3A (R4-05: an unsigned or edited one only makes the till reload)."""
	return cat.sign_cursor(c, P3A, user=C1)


class FakeRequest:
	"""What `_respond` and Frappe's `as_json` read of a request."""

	path = "/api/method/daybox_adapter.api.catalogue_delta"

	def __init__(self, accept):
		self.headers = {"Accept-Encoding": accept} if accept is not None else {}


class TestH1Catalogue(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		P.ensure_p3()
		common.ensure_indexes()  # DDL commits implicitly: before any test data
		cls.profile = frappe.get_doc("POS Profile", P3A)
		cls.pl, cls.wh = cls.profile.selling_price_list, cls.profile.warehouse
		cls.group = frappe.db.get_value("Item", {"disabled": 0, "is_sales_item": 1, "has_variants": 0}, "item_group")
		groups = [r.item_group for r in cls.profile.get("item_groups") or [] if r.item_group]
		if groups:
			cls.group = groups[0] if not frappe.db.get_value("Item Group", groups[0], "is_group") else (
				frappe.db.get_value("Item Group", {"is_group": 0, "parent_item_group": groups[0]}, "name") or groups[0])
		cls.cleanup()
		_admin()
		for i, (name, barcode) in enumerate((("Zymurgy Ale 500ml", "77001001"), ("Ale Zymurgic Pack", "77001002"),
			("Pale Ale", "77001003"), ("Ginger 100% pure_x", "77001004"), ("Café Crème Brûlée", "77001005"), ("Bjørn Öl", None))):
			cls.item(f"{PREFIX}{i}", name, barcode)
		frappe.db.commit()

	@classmethod
	def item(cls, code, name, barcode=None):
		it = frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": name, "item_group": cls.group, "stock_uom": "Nos",
			"is_stock_item": 0, "is_sales_item": 1, "barcodes": [{"barcode": barcode}] if barcode else []})
		it.flags.ignore_permissions = True
		it.insert()
		ip = frappe.get_doc({"doctype": "Item Price", "item_code": code, "price_list": cls.pl, "price_list_rate": 10, "selling": 1})
		ip.flags.ignore_permissions = True
		ip.insert()
		return ip.name

	@classmethod
	def cleanup(cls):
		_admin()
		like = PREFIX + "%"
		frappe.db.sql("delete from `tabItem Price` where item_code like %s", (like,))
		for n in frappe.db.sql_list("select name from `tabItem` where name like %s", (like,)):
			frappe.delete_doc("Item", n, force=True, ignore_permissions=True)
		frappe.db.sql("delete from `tabDeleted Document` where deleted_name like %s", (like,))
		frappe.db.commit()
		catcache.bump()

	@classmethod
	def tearDownClass(cls):
		cls.cleanup()

	def tearDown(self):
		frappe.local.request = None
		_admin()

	def delta(self, cursor=None, limit=2000, **kw):
		frappe.db.rollback()
		frappe.set_user(C1)
		return catalogue_delta(cursor=cursor, limit=limit, pos_profile=P3A, **kw)

	def head(self):
		"""Load everything; the cursor of the last page (has_more false, round end)."""
		cur, pages = None, 0
		while pages < 500:
			r = self.delta(cur)
			pages += 1
			cur = r["next_cursor"]
			if not r["has_more"]:
				return cur
		self.fail("no end")

	# ---- gzip (4.14) ---------------------------------------------------------------------------

	def test_gzip_only_when_asked_and_bytes_are_frappes_json(self):
		# a request object without the till's session header: the caller check is not what this test is about
		with mock.patch.object(common, "require_cashier", return_value=False):
			self._gzip_cases()

	def _gzip_cases(self):
		plain = self.delta(limit=50)
		self.assertIsInstance(plain, dict, "an in-process call has no request: the dict")
		with conf_override(daybox_catalogue_gzip_min_kb=0):
			frappe.local.request = FakeRequest("gzip, deflate")
			resp = self.delta(limit=50)
			self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
			self.assertEqual(resp.headers.get("Vary"), "Accept-Encoding")
			body = json.loads(gzip.decompress(resp.get_data()))
			self.assertIn("message", body)  # plus whatever logs Frappe adds to any response
			got = body["message"]
			self.assertEqual((got["items"], got["prices"], got["has_more"]), (plain["items"], plain["prices"], plain["has_more"]))
			self.assertEqual(_dec(got["next_cursor"])["i"], _dec(plain["next_cursor"])["i"])
			frappe.local.request = FakeRequest("identity")
			self.assertIsInstance(self.delta(limit=50), dict, "not asked: plain")
			frappe.local.request = FakeRequest("gzip")
			with conf_override(daybox_catalogue_gzip=0):
				self.assertIsInstance(self.delta(limit=50), dict, "switched off: plain")
		frappe.local.request = FakeRequest("gzip")
		with conf_override(daybox_catalogue_gzip_min_kb=100000):
			small = self.delta(limit=5)
			self.assertNotIn("Content-Encoding", small.headers, "below the threshold: Frappe's response, uncompressed")
			frappe.local.request = None
			self.assertEqual(json.loads(small.get_data())["message"]["items"], self.delta(limit=5)["items"])

	def test_a_loading_page_never_computes_the_stock_or_tax_tokens(self):
		# the compiled page cache keys on the catalogue and rules tokens only; tax and stock reach tills via catalogue_version
		catcache.bump()
		with mock.patch.object(catcache, "_compute", side_effect=AssertionError("full token set computed on a page")):
			first = self.delta(limit=5)
			self.assertTrue(first["has_more"])
			self.delta(first["next_cursor"], limit=5)
		self.assertEqual(len(self.version()["tax_token"]), 16, "catalogue_version still carries the tax token")

	# ---- overlap window (4.17) -----------------------------------------------------------------

	def late_price(self, code, seconds_ago):
		"""An Item Price whose transaction set `modified` `seconds_ago` but committed only now."""
		_admin()
		ip = frappe.get_doc({"doctype": "Item Price", "item_code": code, "price_list": self.pl, "price_list_rate": 77, "selling": 1,
			"uom": "Nos", "valid_from": "2020-01-01"})
		ip.flags.ignore_permissions = True
		ip.insert()
		frappe.db.set_value("Item Price", ip.name, "modified", add_to_date(now_datetime(), seconds=-seconds_ago), update_modified=False)
		frappe.db.commit()
		return ip.name

	def test_a_late_commit_inside_the_window_is_read_again(self):
		_admin()
		# something newer than the late row, so the till's cursor passes the late row's `modified` before it commits
		self.item(PREFIX + "NOW", "Fresh row")
		frappe.db.commit()
		cur = self.head()
		self.assertEqual(_dec(cur).get("e"), 1)
		late = self.late_price(PREFIX + "0", 30)
		try:
			with conf_override(daybox_catalogue_overlap_s=0):
				missed = self.delta(cur)
			self.assertEqual([p for p in missed["prices"] if p["price_minor"] == 7700], [], "control: skipped without the window")
			got = self.delta(cur)
			self.assertIn(7700, [p["price_minor"] for p in got["prices"] if p["item_code"] == PREFIX + "0"], "the window reads it again")
			# the window never moves a finished stream behind the cursor, and the round ends
			self.assertFalse(got["has_more"])
			new = _dec(got["next_cursor"])
			for k in ("i", "p", "s", "t"):
				self.assertGreaterEqual(new[k], _dec(cur)[k], k)
			# a re-read with the window again sends the recent rows once more (the till drops unchanged ones), never loops
			again = self.delta(got["next_cursor"])
			self.assertFalse(again["has_more"])
		finally:
			_admin()
			frappe.delete_doc("Item Price", late, force=True, ignore_permissions=True)
			frappe.db.commit()

	def test_a_window_larger_than_a_page_pages_through_without_skipping(self):
		_admin()
		names = [self.item(f"{PREFIX}W{i}", f"Window {i}") for i in range(6)]
		frappe.db.commit()
		cur = self.head()
		seen = set()
		r = self.delta(cur, limit=2)
		pages = 1
		while True:
			seen.update(p["item_code"] for p in r["prices"])
			if not r["has_more"] or pages > 200:
				break
			r = self.delta(r["next_cursor"], limit=2)
			pages += 1
		self.assertFalse(r["has_more"])
		self.assertTrue({f"{PREFIX}W{i}" for i in range(6)} <= seen, "every row of the window, across pages")
		self.assertEqual(len(names), 6)

	def test_recreated_item_tombstone_is_not_resent_with_it(self):
		_admin()
		code = PREFIX + "RE"
		self.item(code, "Recreated")
		frappe.db.commit()
		frappe.delete_doc("Item", code, force=True, ignore_permissions=True)
		frappe.db.sql("delete from `tabItem Price` where item_code = %s", (code,))
		frappe.db.commit()
		self.item(code, "Recreated again")
		frappe.db.commit()
		pages = []
		cur = None
		while True:
			r = self.delta(cur)
			pages.append(r)
			cur = r["next_cursor"]
			if not r["has_more"]:
				break
		r = self.delta(cur)  # the overlap round re-reads the delete and the new item together
		items = [i["item_code"] for i in r["items"]]
		self.assertIn(code, items)
		self.assertNotIn(code, [t["name"] for t in r["tombstones"] if t["doctype"] == "Item"])

	# ---- restore detection (4.18) --------------------------------------------------------------

	def test_a_cursor_from_after_a_restore_reloads(self):
		cur = _dec(self.head())
		self.assertFalse(self.delta(_enc(cur))["full_reload_required"])
		self.assertEqual(cur.get("e"), 1, "an end cursor (what a snapshot keeps) is checked")
		ahead = dict(cur)
		ahead["p"] = [cat._ts(add_to_date(now_datetime(), days=1)), "zzz"]
		r = self.delta(_enc(ahead))
		self.assertTrue(r["full_reload_required"])
		self.assertEqual(r.get("reason"), "server_restored")
		self.assertEqual((r["items"], r["prices"], r["tombstones"]), ([], [], []))
		with conf_override(daybox_catalogue_restore_check=0):
			self.assertFalse(self.delta(_enc(ahead))["full_reload_required"])
		# within the slack (a newest row whose modified was set back by hand) is not a restore
		near = dict(cur)
		near["i"] = [cat._ts(add_to_date(frappe.utils.get_datetime(cat._high_water(self.profile)), seconds=60)), ""]
		self.assertFalse(self.delta(_enc(near))["full_reload_required"])

	# ---- lookup_item fast path (4.19) ----------------------------------------------------------

	def test_lookup_fast_path_answers_exactly_the_plain_query(self):
		from daybox_adapter.api import lookup_item

		terms = ["zymurg", "Zymurgy", "ale", PREFIX, PREFIX + "1", "77001002", "7700100", "100%", "pure_x", "_", "%", "zzqx-none",
			"pale ale", "ALE ZYM", "cafe", "CAFÉ", "creme", "brulee", "bjorn", "ol", "café crème"]
		terms += frappe.db.sql_list("select item_name from `tabItem` where disabled = 0 order by modified desc limit 5")
		terms += [n[:3] for n in frappe.db.sql_list("select name from `tabItem` order by name limit 3")]
		frappe.set_user(C1)
		for term in terms:
			for limit in (1, 5, 20):
				frappe.db.rollback()
				with conf_override(daybox_lookup_fast=0):
					slow = lookup_item(term=term, kind="search", limit=limit, pos_profile=P3A)
				fast = lookup_item(term=term, kind="search", limit=limit, pos_profile=P3A)
				self.assertEqual([h["item"]["item_code"] for h in fast["hits"]], [h["item"]["item_code"] for h in slow["hits"]], (term, limit))
				self.assertEqual(fast["not_an_item"], slow["not_an_item"], term)

	def test_lookup_indexes_exist(self):
		self.assertTrue(frappe.db.sql("show index from `tabItem` where Column_name = 'item_name' and Seq_in_index = 1"))

	# ---- catalogue_version tax token, catalogue_wait (4.15, 4.16) ------------------------------

	def version(self):
		frappe.db.rollback()
		frappe.set_user(C1)
		return catalogue_version(pos_profile=P3A)

	def test_version_carries_tax_token_and_wait_flag(self):
		a = self.version()
		self.assertEqual(len(a["tax_token"]), 16)
		self.assertIs(a["wait"], False)
		_admin()
		self.item(PREFIX + "TX", "Tax neutral")  # an item save moves the catalogue token, not the tax token
		frappe.db.commit()
		b = self.version()
		self.assertNotEqual(a["catalogue_token"], b["catalogue_token"])
		self.assertEqual(a["tax_token"], b["tax_token"])
		tpl = frappe.db.get_value("Item Tax Template", {}, "name")
		if tpl:
			_admin()
			old = frappe.db.get_value("Item Tax Template", tpl, "modified")
			frappe.db.set_value("Item Tax Template", tpl, "modified", now_datetime(), update_modified=False)
			frappe.db.commit()
			try:
				with conf_override(daybox_catalogue_token_ttl_ms=0):
					self.assertNotEqual(b["tax_token"], self.version()["tax_token"])
			finally:
				_admin()
				frappe.db.set_value("Item Tax Template", tpl, "modified", old, update_modified=False)
				frappe.db.commit()
		with conf_override(daybox_catalogue_wait=1):
			self.assertIs(self.version()["wait"], True)

	def wait(self, v, timeout):
		frappe.db.rollback()
		frappe.set_user(C1)
		return catalogue_wait(catalogue_token=v["catalogue_token"], stock_token=v["stock_token"], rules_token=v["rules_token"],
			timeout_s=timeout, pos_profile=P3A)

	def test_wait_is_off_by_default_and_answers_at_once(self):
		v = self.version()
		t = time.monotonic()
		r = self.wait(v, 5)
		self.assertLess(time.monotonic() - t, 1.0)
		self.assertEqual((r["enabled"], r["changed"]), (False, False))

	def test_wait_answers_a_stale_till_at_once_and_times_out_when_nothing_moves(self):
		with conf_override(daybox_catalogue_wait=1, daybox_catalogue_token_ttl_ms=0):
			v = self.version()
			r = self.wait(dict(v, catalogue_token="0" * 16), 5)
			self.assertEqual((r["enabled"], r["changed"]), (True, True))
			self.assertLess(r["waited_ms"], 1000)
			t = time.monotonic()
			r = self.wait(v, 2)
			self.assertEqual((r["enabled"], r["changed"]), (True, False))
			self.assertGreaterEqual(time.monotonic() - t, 1.9)

	def test_wait_wakes_within_a_second_of_a_committed_change(self):
		site, sites = frappe.local.site, frappe.local.sites_path

		def bump_later():
			time.sleep(0.6)
			frappe.init(site=site, sites_path=sites)
			frappe.connect()
			try:
				catcache._incr()  # what a doc event runs after its commit
			finally:
				frappe.destroy()

		with conf_override(daybox_catalogue_wait=1):
			v = self.version()
			th = threading.Thread(target=bump_later)
			th.start()
			t = time.monotonic()
			r = self.wait(v, 10)
			took = time.monotonic() - t
			th.join()
		self.assertTrue(r["changed"])
		self.assertLess(took, 1.6, f"woke after {took:.2f} s (bump at 0.6 s)")
		print(f"\ncatalogue_wait woke {took - 0.6:.3f} s after the bump")


if __name__ == "__main__":
	unittest.main()
