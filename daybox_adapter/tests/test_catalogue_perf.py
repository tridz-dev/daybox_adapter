# SPDX-License-Identifier: GPL-3.0-only
"""Catalogue speed layer: indexes, catalogue_version tokens, cart_validate. Own items (``DBX-P1T-``), removed again.

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_catalogue_perf -v
"""

import base64
import json
import unittest
from unittest import mock

import frappe

from daybox_adapter.api import cart_validate, catalogue_delta, catalogue_reconcile, catalogue_version, catcache, common
from daybox_adapter.api import catalogue as cat
from daybox_adapter.api import errors as E
from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, C2, P3A
from daybox_adapter.tests.support import conf_override

PREFIX = "DBX-P1T-"
CHEAP, BOXED, NOSTOCK, DISABLED = PREFIX + "CHEAP", PREFIX + "BOXED", PREFIX + "NOSTOCK", PREFIX + "OFF"
ITEMS = (CHEAP, BOXED, NOSTOCK, DISABLED)


def _admin():
	frappe.db.rollback()
	frappe.set_user("Administrator")


class TestCatalogueSpeed(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		P.ensure_p3()
		common.ensure_indexes()  # DDL commits implicitly: before any test data
		cls.profile = frappe.get_doc("POS Profile", P3A)
		cls.pl, cls.wh = cls.profile.selling_price_list, cls.profile.warehouse
		cls.cleanup()
		_admin()
		group = "Grocery" if frappe.db.exists("Item Group", "Grocery") else frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		for code, stock, extra in ((CHEAP, 1, {}), (BOXED, 1, {"uoms": [{"uom": "Box", "conversion_factor": 12}]}), (NOSTOCK, 0, {}),
			(DISABLED, 1, {"disabled": 1})):
			it = frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": group, "stock_uom": "Nos",
				"is_stock_item": stock, "is_sales_item": 1, **extra})
			it.flags.ignore_permissions = True
			it.insert()
			if code != DISABLED or True:
				cls.price(code, 10)
		cls.set_bin(CHEAP, 5)
		cls.set_bin(BOXED, 30)
		frappe.db.commit()

	@classmethod
	def price(cls, code, rate, uom=None):
		ip = frappe.get_doc({"doctype": "Item Price", "item_code": code, "price_list": cls.pl, "price_list_rate": rate, "selling": 1,
			**({"uom": uom} if uom else {})})
		ip.flags.ignore_permissions = True
		ip.insert()
		return ip.name

	@classmethod
	def set_bin(cls, code, qty):
		name = frappe.db.get_value("Bin", {"item_code": code, "warehouse": cls.wh})
		if name:
			frappe.db.set_value("Bin", name, "actual_qty", qty)
		else:
			b = frappe.get_doc({"doctype": "Bin", "item_code": code, "warehouse": cls.wh, "actual_qty": qty})
			b.flags.ignore_permissions = True
			b.insert()
		frappe.db.commit()

	@classmethod
	def cleanup(cls):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		like = PREFIX + "%"
		frappe.db.sql("delete from `tabBin` where item_code like %s", (like,))
		frappe.db.sql("delete from `tabItem Price` where item_code like %s", (like,))
		frappe.db.sql("delete from `tabPricing Rule` where title like %s", (like,))
		for n in frappe.db.sql_list("select name from `tabItem` where name like %s", (like,)):
			frappe.delete_doc("Item", n, force=True, ignore_permissions=True)
		frappe.db.sql("delete from `tabDeleted Document` where deleted_name like %s", (like,))
		frappe.db.commit()
		catcache.bump()

	@classmethod
	def tearDownClass(cls):
		cls.cleanup()

	def tearDown(self):
		_admin()

	def version(self, user=C1):
		frappe.db.rollback()
		frappe.set_user(user)
		return catalogue_version(pos_profile=P3A)

	def validate(self, lines, user=C1, **kw):
		frappe.db.rollback()
		frappe.set_user(user)
		return cart_validate(lines=lines, pos_profile=P3A, **kw)

	def issues(self, res, i=0):
		return {x["code"]: x for x in res["lines"][i]["issues"]}

	# ---- indexes --------------------------------------------------------------------------------

	def test_indexes_exist_and_are_idempotent(self):
		common.ensure_indexes()
		for dt, name in (("Item Price", "daybox_ip_pl_modified"), ("Bin", "daybox_bin_wh_modified")):
			cols = frappe.db.sql(f"select Column_name from information_schema.statistics where table_schema = database() and "
				f"table_name = 'tab{dt}' and index_name = %s order by Seq_in_index", (name,))
			self.assertEqual([c[0] for c in cols][-2:], ["modified", "name"], dt)
		for dt in ("Deleted Document", "Item Group"):
			self.assertTrue(frappe.db.sql(f"show index from `tab{dt}` where Column_name = 'modified' and Seq_in_index = 1"), dt)

	# ---- catalogue_version ----------------------------------------------------------------------

	def test_version_shape_and_stable(self):
		a = self.version()
		self.assertEqual({"meta", "catalogue_token", "stock_token", "rules_token", "tax_token", "wait", "poll_after_s"}, set(a))
		for k in ("catalogue_token", "stock_token", "rules_token"):
			self.assertEqual(len(a[k]), 16)
		b = self.version()
		self.assertEqual({k: a[k] for k in a if k != "meta"}, {k: b[k] for k in b if k != "meta"})
		with conf_override(daybox_catalogue_token_ttl_ms=0):
			c = self.version()
			d = self.version()
		self.assertEqual(c["catalogue_token"], d["catalogue_token"])

	def test_version_changes_on_price_save(self):
		a = self.version()
		_admin()
		name = frappe.db.get_value("Item Price", {"item_code": CHEAP, "price_list": self.pl})
		doc = frappe.get_doc("Item Price", name)
		doc.price_list_rate = 11
		doc.flags.ignore_permissions = True
		doc.save()
		frappe.db.commit()
		b = self.version()  # default ttl 2000: the bump must retire the cached tokens at once
		frappe.db.set_value("Item Price", name, "price_list_rate", 10)
		frappe.db.commit()
		self.assertNotEqual(a["catalogue_token"], b["catalogue_token"])
		self.assertEqual(a["stock_token"], b["stock_token"])

	def test_version_changes_on_item_disable(self):
		a = self.version()
		_admin()
		doc = frappe.get_doc("Item", NOSTOCK)
		doc.disabled = 1
		doc.flags.ignore_permissions = True
		doc.save()
		frappe.db.commit()
		try:
			self.assertNotEqual(a["catalogue_token"], self.version()["catalogue_token"])
		finally:
			_admin()
			doc = frappe.get_doc("Item", NOSTOCK)
			doc.disabled = 0
			doc.flags.ignore_permissions = True
			doc.save()
			frappe.db.commit()

	def test_rules_token_on_pricing_rule(self):
		a = self.version()
		_admin()
		rule = frappe.get_doc({"doctype": "Pricing Rule", "title": PREFIX + "RULE", "apply_on": "Item Code", "selling": 1,
			"items": [{"item_code": CHEAP}], "price_or_product_discount": "Price", "rate_or_discount": "Discount Percentage",
			"discount_percentage": 5, "company": self.profile.company})
		rule.flags.ignore_permissions = True
		rule.insert()
		frappe.db.commit()
		try:
			b = self.version()
			self.assertNotEqual(a["rules_token"], b["rules_token"])
			self.assertEqual(a["stock_token"], b["stock_token"])
		finally:
			_admin()
			frappe.delete_doc("Pricing Rule", rule.name, force=True, ignore_permissions=True)
			frappe.db.commit()

	def test_stock_token_on_bin_change_only(self):
		with conf_override(daybox_catalogue_token_ttl_ms=0):
			a = self.version()
			_admin()
			self.set_bin(CHEAP, 4)
			try:
				b = self.version()
				self.assertNotEqual(a["stock_token"], b["stock_token"])
				self.assertEqual(a["catalogue_token"], b["catalogue_token"])
				self.assertEqual(a["rules_token"], b["rules_token"])
			finally:
				self.set_bin(CHEAP, 5)

	def test_micro_cache_and_bump(self):
		with conf_override(daybox_catalogue_token_ttl_ms=2000):
			a = self.version()
			_admin()
			self.set_bin(CHEAP, 3)  # no doc event: the cached tokens are served
			try:
				self.assertEqual(a["stock_token"], self.version()["stock_token"])
				catcache.bump()  # bump retires the cached tokens at commit
				frappe.db.commit()
				self.assertNotEqual(a["stock_token"], self.version()["stock_token"])
			finally:
				self.set_bin(CHEAP, 5)

	def test_bump_never_raises(self):
		with mock.patch.object(frappe.cache, "incrby", side_effect=RuntimeError("down")):
			catcache.bump()
			frappe.db.after_commit.run()
		frappe.db.rollback()

	def test_bump_waits_for_commit(self):
		_admin()
		before = catcache._counter()
		name = frappe.db.get_value("Item Price", {"item_code": CHEAP, "price_list": self.pl})
		doc = frappe.get_doc("Item Price", name)
		doc.price_list_rate = 12
		doc.flags.ignore_permissions = True
		doc.save()
		self.assertEqual(catcache._counter(), before)  # saved, not committed: the counter has not moved
		frappe.db.commit()
		self.assertGreater(catcache._counter(), before)
		frappe.db.set_value("Item Price", name, "price_list_rate", 10)
		frappe.db.commit()

	def test_hooks_registered(self):
		from daybox_adapter import hooks

		for dt in ("Item", "Item Price", "Pricing Rule", "Coupon Code", "POS Settings"):
			self.assertIn("daybox_adapter.api.catcache.bump", hooks.doc_events[dt]["on_update"], dt)
		self.assertIn("daybox_adapter.api.identity.on_profile_change", hooks.doc_events["POS Profile"]["on_update"])

	# ---- cart_validate --------------------------------------------------------------------------

	def test_clean_cart_ok(self):
		r = self.validate([{"line_id": "a", "item_code": CHEAP, "qty": 2, "list_rate_minor": 1000},
			{"line_id": "b", "item_code": NOSTOCK, "qty": 1}], catalogue_token=self.version()["catalogue_token"])
		self.assertTrue(r["ok"])
		self.assertFalse(r["stale"])
		self.assertEqual([x["issues"] for x in r["lines"]], [[], []])
		self.assertEqual([x["line_id"] for x in r["lines"]], ["a", "b"])
		self.assertTrue(self.validate([{"line_id": "a", "item_code": CHEAP, "qty": 1}], catalogue_token="0" * 16)["stale"])

	def test_disabled_and_not_found(self):
		r = self.validate([{"line_id": "a", "item_code": DISABLED, "qty": 1}, {"line_id": "b", "item_code": PREFIX + "NOPE", "qty": 1}])
		self.assertFalse(r["ok"])
		self.assertTrue(self.issues(r, 0)["item_disabled"]["blocking"])
		self.assertTrue(self.issues(r, 1)["item_not_found"]["blocking"])

	def test_price_changed(self):
		r = self.validate([{"line_id": "a", "item_code": CHEAP, "qty": 1, "list_rate_minor": 800}])
		x = self.issues(r)["price_changed"]
		self.assertEqual((x["client_minor"], x["server_minor"]), (800, 1000))
		self.assertEqual(x["message"], "Price changed from 8.00 to 10.00")
		self.assertTrue(x["blocking"], "submit would refuse the drifted price: the pre-check blocks first")
		self.assertFalse(r["ok"])

	def test_customer_price_wins(self):
		_admin()
		cust = frappe.db.get_value("Customer", {"disabled": 0})
		ip = frappe.get_doc({"doctype": "Item Price", "item_code": CHEAP, "price_list": self.pl, "price_list_rate": 7, "selling": 1, "customer": cust})
		ip.flags.ignore_permissions = True
		ip.insert()
		frappe.db.commit()
		r = self.validate([{"line_id": "a", "item_code": CHEAP, "qty": 1, "list_rate_minor": 1000}], customer=cust)
		self.assertEqual(self.issues(r)["price_changed"]["server_minor"], 700)
		self.assertNotIn("price_changed", self.issues(self.validate([{"line_id": "a", "item_code": CHEAP, "qty": 1, "list_rate_minor": 1000}])))

	def test_uom_rules_and_converted_price(self):
		r = self.validate([{"line_id": "a", "item_code": BOXED, "qty": 1, "uom": "Box", "list_rate_minor": 12000},
			{"line_id": "b", "item_code": CHEAP, "qty": 1, "uom": "Box"}])
		self.assertEqual(self.issues(r, 0), {})  # 10.00 x 12 from the stock price
		self.assertTrue(self.issues(r, 1)["uom_invalid"]["blocking"])
		bad = self.validate([{"line_id": "a", "item_code": BOXED, "qty": 1, "uom": "Box", "list_rate_minor": 1000}])
		self.assertEqual(self.issues(bad)["price_changed"]["server_minor"], 12000)

	# ---- R5 M2: cart_validate prices a UOM as ERPNext does ---------------------------------------------------------

	def _in_tx(self, setup, lines):
		"""Run ``setup`` as Administrator and cart_validate as C1 in one transaction, then roll it all back. Also
		returns ERPNext's own price_list_rate for each line (the adapter's real build, preview only)."""
		from daybox_adapter.api import cartbuild

		_admin()
		try:
			setup()
			frappe.clear_document_cache("Price List", self.pl)
			for code in {ln["item_code"] for ln in lines}:
				frappe.clear_document_cache("Item", code)
			erp = []
			for ln in lines:
				doc = cartbuild.build_invoice({"lines": [{"line_id": "l1", "item_code": ln["item_code"], "qty": 1, "uom": ln.get("uom")}]},
					self.profile, {}, True, for_preview=True)
				erp.append(common.to_minor(doc.items[0].price_list_rate))
			frappe.set_user(C1)
			return cart_validate(lines=lines, pos_profile=P3A), erp
		finally:
			_admin()
			frappe.clear_document_cache("Price List", self.pl)
			catcache.bump()

	def _unit_row(self, code):
		return frappe.db.get_value("Item Price", {"item_code": code, "price_list": self.pl, "customer": ["is", "not set"]}, "name")

	def test_r5_m2_a_price_row_without_a_uom_is_multiplied_for_a_box(self):
		def setup():
			frappe.db.set_value("Item Price", self._unit_row(BOXED), {"uom": None, "price_list_rate": 9.99}, update_modified=False)

		r, erp = self._in_tx(setup, [{"line_id": "a", "item_code": BOXED, "qty": 1, "uom": "Box", "list_rate_minor": 11988}])
		self.assertEqual(erp, [11988], "ERPNext: 9.99 x 12")
		self.assertTrue(r["ok"], r)  # before: price_changed, "Price changed from 119.88 to 9.99", server_minor 999
		self.assertEqual(self.issues(r), {})

	def test_r5_m2_a_list_that_is_not_uom_dependent_takes_the_row_as_it_is(self):
		def setup():
			frappe.db.set_value("Price List", self.pl, "price_not_uom_dependent", 1, update_modified=False)

		r, erp = self._in_tx(setup, [{"line_id": "a", "item_code": BOXED, "qty": 1, "uom": "Box", "list_rate_minor": 12000}])
		self.assertEqual(erp, [1000], "ERPNext: the unit row as it is")
		self.assertEqual(self.issues(r)["price_changed"]["server_minor"], 1000)

	def test_r5_m2_a_derived_uom_price_is_rounded_as_erpnext_rounds_it(self):
		# 10.01 x 2.5 = 25.025: ERPNext rounds price_list_rate with the site's rounding (banker's: 25.02); half up gave 25.03
		def setup():
			frappe.db.set_value("Item Price", self._unit_row(BOXED), "price_list_rate", 10.01, update_modified=False)
			frappe.get_doc({"doctype": "UOM Conversion Detail", "parent": BOXED, "parenttype": "Item", "parentfield": "uoms", "idx": 40,
				"uom": "Pair", "conversion_factor": 2.5}).db_insert()
			frappe.get_doc({"doctype": "UOM Conversion Detail", "parent": BOXED, "parenttype": "Item", "parentfield": "uoms", "idx": 41,
				"uom": "Kg", "conversion_factor": 1 / 3}).db_insert()

		lines = [{"line_id": "a", "item_code": BOXED, "qty": 1, "uom": "Pair"}, {"line_id": "b", "item_code": BOXED, "qty": 1, "uom": "Kg"}]
		probe, erp = self._in_tx(setup, [dict(ln, list_rate_minor=1) for ln in lines])
		server = [self.issues(probe, i)["price_changed"]["server_minor"] for i in range(2)]
		self.assertEqual(server, erp, "cart_validate's price is ERPNext's")
		self.assertEqual(erp, [2502, 334])
		r, _ = self._in_tx(setup, [dict(ln, list_rate_minor=m) for ln, m in zip(lines, erp, strict=True)])
		self.assertTrue(r["ok"], r)

	def test_no_price(self):
		_admin()
		frappe.db.sql("delete from `tabItem Price` where item_code = %s", (NOSTOCK,))
		frappe.db.commit()
		catcache.bump()
		try:
			r = self.validate([{"line_id": "a", "item_code": NOSTOCK, "qty": 1}])
			self.assertTrue(self.issues(r)["no_price"]["blocking"])
			self.assertFalse(r["ok"])
		finally:
			_admin()
			self.price(NOSTOCK, 10)
			frappe.db.commit()

	def test_out_of_scope(self):
		from daybox_adapter.api import cartbuild

		with mock.patch.object(cartbuild, "profile_item_groups", return_value={"No Such Group"}):
			r = self.validate([{"line_id": "a", "item_code": CHEAP, "qty": 1}])
		self.assertTrue(self.issues(r)["out_of_scope"]["blocking"])

	def test_stock_short_blocking_and_negative_allowed(self):
		lines = [{"line_id": "a", "item_code": CHEAP, "qty": 9}]
		with mock.patch("daybox_adapter.api.cartbuild.negative_allowed", return_value=False):
			r = self.validate(lines)
		x = self.issues(r)["stock_short"]
		self.assertTrue(x["blocking"])
		self.assertEqual((x["available"], x["requested"]), (5, 9))
		self.assertFalse(r["ok"])
		with mock.patch("daybox_adapter.api.cartbuild.negative_allowed", return_value=True):
			r = self.validate(lines)
		self.assertFalse(self.issues(r)["stock_short"]["blocking"])
		self.assertTrue(r["ok"])
		# a boxed line asks 12 stock units per box
		with mock.patch("daybox_adapter.api.cartbuild.negative_allowed", return_value=False):
			r = self.validate([{"line_id": "a", "item_code": BOXED, "qty": 3, "uom": "Box"}])
		self.assertEqual(self.issues(r)["stock_short"]["requested"], 36)

	def test_malformed(self):
		for bad in (None, [], "x", [1], [{"qty": 1}], [{"item_code": CHEAP}], [{"item_code": CHEAP, "qty": 0}],
			[{"item_code": CHEAP, "qty": 1, "list_rate_minor": 1.5}], [{"item_code": CHEAP, "qty": 1, "uom": 5}]):
			with self.assertRaises(E.ValidationFailed, msg=str(bad)):
				self.validate(bad)

	def test_profile_access_denied(self):
		old = [r.user for r in frappe.get_doc("POS Profile", P3A).applicable_for_users]
		S.set_profile(P3A, applicable_for_users=[{"user": C2}])
		try:
			with self.assertRaises(E.ProfileAccessDenied):
				self.validate([{"line_id": "a", "item_code": CHEAP, "qty": 1}], user=C1)
			with self.assertRaises(E.ProfileAccessDenied):
				self.version(user=C1)
		finally:
			S.set_profile(P3A, applicable_for_users=[{"user": u} for u in old])

	def test_timing_ten_lines(self):
		import time

		lines = [{"line_id": str(i), "item_code": (CHEAP, BOXED, NOSTOCK)[i % 3], "qty": 1, "list_rate_minor": 1000} for i in range(10)]
		self.validate(lines)
		t = time.perf_counter()
		for _ in range(5):
			self.validate(lines)
		ms = (time.perf_counter() - t) / 5 * 1000
		print(f"cart_validate 10 lines: {ms:.1f} ms")
		self.assertLess(ms, 200)


class TestDeltaPhase2(unittest.TestCase):
	"""Scope hash, fresh-load tombstones, compiled page cache, cost fields, reconcile scope."""

	@classmethod
	def setUpClass(cls):
		TestCatalogueSpeed.setUpClass()
		cls.pl, cls.wh, cls.profile = TestCatalogueSpeed.pl, TestCatalogueSpeed.wh, TestCatalogueSpeed.profile

	@classmethod
	def tearDownClass(cls):
		TestCatalogueSpeed.cleanup()

	def setUp(self):
		# the page cache stores only the usual page sizes (R4-05); these tests page by 2 and 5 to stay small
		limits = S.conf_override(daybox_catalogue_cache_limits=[2, 5, 2000])
		limits.__enter__()
		self.addCleanup(limits.__exit__, None, None, None)

	def tearDown(self):
		_admin()

	def delta(self, cursor=None, limit=2000, user=C1):
		frappe.db.rollback()
		frappe.set_user(user)
		return catalogue_delta(cursor=cursor, limit=limit, pos_profile=P3A)

	def stream(self, limit=2000, pages=80, user=C1):
		out, cur = [], None
		for _ in range(pages):
			r = self.delta(cur, limit, user)
			out.append(r)
			cur = r["next_cursor"]
			if not r["has_more"]:
				break
		return out

	@staticmethod
	def strip(pages):
		out = []
		for r in pages:
			c = cat.read_cursor(r["next_cursor"])
			c.pop("iat")
			out.append({"items": r["items"], "prices": r["prices"], "tombstones": r["tombstones"], "stock": r["stock"],
				"cursor": c, "has_more": r["has_more"], "full": r["full_reload_required"]})
		return out

	def fresh_world(self):
		catcache.bump()
		frappe.db.commit()

	def test_recreated_item_has_no_tombstone_on_fresh_load(self):
		_admin()
		code = PREFIX + "RE"
		for _ in range(2):
			if frappe.db.exists("Item", code):
				frappe.delete_doc("Item", code, force=True, ignore_permissions=True)
			it = frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": frappe.db.get_value("Item", CHEAP, "item_group"),
				"stock_uom": "Nos", "is_stock_item": 0, "is_sales_item": 1})
			it.flags.ignore_permissions = True
			it.insert()
		frappe.db.commit()
		pages = self.stream()
		self.assertIn(code, [i["item_code"] for r in pages for i in r["items"]])
		self.assertNotIn(code, [t["name"] for r in pages for t in r["tombstones"]])

	def test_scope_change_forces_reload(self):
		first = self.delta(limit=5)
		cur = self.delta(first["next_cursor"], 5)
		self.assertFalse(cur["full_reload_required"])
		old = [r.item_group for r in frappe.get_doc("POS Profile", P3A).item_groups]
		other = frappe.db.get_value("Item Group", {"is_group": 0, "name": ["not in", old or [""]]}, "name")
		S.set_profile(P3A, item_groups=[{"item_group": other}])
		try:
			r = self.delta(first["next_cursor"], 5)
			self.assertTrue(r["full_reload_required"])
			self.assertEqual((r["items"], r["prices"], r["tombstones"]), ([], [], []))
		finally:
			S.set_profile(P3A, item_groups=[{"item_group": g} for g in old])
		self.assertFalse(self.delta(first["next_cursor"], 5)["full_reload_required"])

	def test_cursor_without_scope_hash_reloads(self):
		c = cat.read_cursor(self.delta(limit=5)["next_cursor"])
		c.pop("h")
		raw = cat.sign_cursor(c, P3A, user=C1)  # server-issued (R4-05), only the scope hash is missing
		r = self.delta(raw, 5)
		self.assertTrue(r["full_reload_required"])
		self.assertNotEqual(r.get("reason"), "cursor_not_issued")
		unsigned = base64.urlsafe_b64encode(json.dumps(c).encode()).decode()  # an older adapter's plain cursor reloads too
		self.assertEqual(self.delta(unsigned, 5).get("reason"), "cursor_not_issued")

	def test_page_cache_matches_uncached_stream(self):
		self.fresh_world()
		with conf_override(daybox_catalogue_cache=0):
			off = self.strip(self.stream(2, 3))
		self.fresh_world()
		miss = self.strip(self.stream(2, 3))
		hit = self.strip(self.stream(2, 3, user=C2))
		self.assertEqual(off, miss)
		self.assertEqual(miss, hit)

	def test_second_cashier_served_from_cache(self):
		from daybox_adapter.api import catalogue as cat

		self.fresh_world()
		real = cat.build_item_records
		with mock.patch.object(cat, "build_item_records", side_effect=real) as spy:
			a = self.delta(limit=5, user=C1)
			b = self.delta(limit=5, user=C2)
		self.assertEqual(spy.call_count, 1)
		self.assertEqual((a["items"], a["prices"], a["tombstones"]), (b["items"], b["prices"], b["tombstones"]))

	def test_price_change_is_not_a_stale_hit(self):
		def cheap_price(pages):
			return [p["price_minor"] for r in pages for p in r["prices"] if p["item_code"] == CHEAP and not p["customer"]]

		self.fresh_world()
		before = cheap_price(self.stream())
		_admin()
		name = frappe.db.get_value("Item Price", {"item_code": CHEAP, "price_list": self.pl})
		frappe.db.set_value("Item Price", name, "price_list_rate", 33)
		frappe.get_doc("Item Price", name).save(ignore_permissions=True)
		frappe.db.commit()
		try:
			after = cheap_price(self.stream())
			self.assertEqual(before, [1000])
			self.assertEqual(after, [3300])
		finally:
			_admin()
			frappe.db.set_value("Item Price", name, "price_list_rate", 10)
			frappe.db.commit()

	def test_flag_off_never_touches_cache(self):
		from daybox_adapter.api import catalogue as cat

		with conf_override(daybox_catalogue_cache=0), mock.patch.object(cat, "_cache_get") as g, mock.patch.object(cat, "_cache_put") as p:
			self.delta(limit=3)
		g.assert_not_called()
		p.assert_not_called()

	def test_refused_before_cache_read(self):
		from daybox_adapter.api import catalogue as cat

		old = [r.user for r in frappe.get_doc("POS Profile", P3A).applicable_for_users]
		S.set_profile(P3A, applicable_for_users=[{"user": C2}])
		try:
			with mock.patch.object(cat, "_cache_get") as g, self.assertRaises(E.ProfileAccessDenied):
				self.delta(limit=3, user=C1)
			g.assert_not_called()
		finally:
			S.set_profile(P3A, applicable_for_users=[{"user": u} for u in old])

	def test_cost_fields_dropped_from_search_fields(self):
		from daybox_adapter.api import posfields

		for n in ("valuation_rate", "last_purchase_rate", "Standard_Cost", "margin_rate", "purchase_rate_x"):
			self.assertTrue(posfields.is_cost_field(n), n)
		for n in ("standard_rate", "item_name", "brand", "opening_stock"):
			self.assertFalse(posfields.is_cost_field(n), n)
		rows = [frappe._dict(fieldname="valuation_rate", field="Val"), frappe._dict(fieldname="brand", field="Brand")]
		with mock.patch.object(frappe, "get_all", return_value=rows):
			self.assertEqual([f["fieldname"] for f in posfields.search_fields()], ["brand"])

	def test_reconcile_hides_customer_prices_and_out_of_scope(self):
		_admin()
		cust = frappe.db.get_value("Customer", {"disabled": 0})
		ip = frappe.get_doc({"doctype": "Item Price", "item_code": CHEAP, "price_list": self.pl, "price_list_rate": 7, "selling": 1, "customer": cust})
		ip.flags.ignore_permissions = True
		ip.insert()
		frappe.db.commit()
		frappe.db.rollback()
		frappe.set_user(C1)
		try:
			k = catalogue_reconcile(mode="keys", keys=[CHEAP], pos_profile=P3A)
			self.assertTrue(k["prices"])
			self.assertFalse([p for p in k["prices"] if p["customer"]])
			b = catalogue_reconcile(mode="buckets", buckets=[], bucket_prefix_len=8, pos_profile=P3A)
			self.assertTrue([p for p in b["prices"] if p["item_code"] == CHEAP])
			self.assertFalse([p for p in b["prices"] if p["customer"]])
			group = frappe.db.get_value("Item", CHEAP, "item_group")
			other = frappe.db.get_value("Item Group", {"is_group": 0, "name": ["!=", group]}, "name")
			if other:
				old = [r.item_group for r in frappe.get_doc("POS Profile", P3A).item_groups]
				S.set_profile(P3A, item_groups=[{"item_group": other}])
				try:
					frappe.set_user(C1)
					out = catalogue_reconcile(mode="keys", keys=[CHEAP], pos_profile=P3A)
					self.assertEqual((out["items"], out["prices"], out["missing_on_server"]), ([], [], [CHEAP]))
				finally:
					S.set_profile(P3A, item_groups=[{"item_group": g} for g in old])
		finally:
			_admin()
			frappe.db.sql("delete from `tabItem Price` where item_code = %s and customer = %s", (CHEAP, cust))
			frappe.db.commit()


if __name__ == "__main__":
	unittest.main()
