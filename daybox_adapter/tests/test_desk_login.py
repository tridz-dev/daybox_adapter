# SPDX-License-Identifier: GPL-3.0-only
"""One-click desk sign-in from a till (api/desk.py): the path allowlist, the https rule, and the single-use token (mint, consume,
expiry, reuse, malformed); on a site also the switch, eligibility and the consume endpoint.

The pure part needs no site (Frappe is stubbed when it is not importable):

    cd daybox-adapter && python3 -m unittest daybox_adapter.tests.test_desk_login -v

On a bench the site part runs too:

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_desk_login -v
"""

import importlib.util
import os
import sys
import types
import unittest

try:
	import frappe  # noqa: F401

	HAVE_FRAPPE = True
except ImportError:
	HAVE_FRAPPE = False


def _load_pure():
	"""api/desk.py with Frappe and the adapter's Frappe-bound modules stubbed (only when Frappe is absent)."""
	if HAVE_FRAPPE:
		from daybox_adapter.api import desk

		return desk
	path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api", "desk.py")
	fr = types.ModuleType("frappe")
	fr.whitelist = lambda **_k: (lambda f: f)
	api = types.ModuleType("daybox_adapter.api")
	api.__path__ = []
	api.common = types.SimpleNamespace(api=lambda f: f)
	errors = types.ModuleType("daybox_adapter.api.errors")

	def fail(code, msg, **d):
		raise RuntimeError(code, msg, d)

	errors.fail = fail
	saved = {k: sys.modules.get(k) for k in ("frappe", "daybox_adapter.api", "daybox_adapter.api.errors")}
	sys.modules.update({"frappe": fr, "daybox_adapter.api": api, "daybox_adapter.api.errors": errors})
	try:
		spec = importlib.util.spec_from_file_location("dbx_desk_pure", path)
		mod = importlib.util.module_from_spec(spec)
		spec.loader.exec_module(mod)
		return mod
	finally:
		for k, v in saved.items():
			if v is None:
				sys.modules.pop(k, None)
			else:
				sys.modules[k] = v


D = _load_pure()


class DictStore:
	"""``put`` / atomic ``take`` over a dict, with expiry by the test clock (what Redis SETEX + GET/DEL does)."""

	def __init__(self, clock):
		self.d, self.clock = {}, clock

	def put(self, key, value, ttl):
		self.d[key] = (value, self.clock() + ttl)

	def take(self, key):
		v = self.d.pop(key, None)
		if v is None or v[1] < self.clock():
			return None
		return v[0]


class Clock:
	def __init__(self):
		self.t = 1_000_000.0

	def __call__(self):
		return self.t


class TestPaths(unittest.TestCase):
	def test_allowlisted_paths(self):
		for p in ("/app/pos-profile/Main%20Counter", "/app/pos-opening-entry/POS-OPE-2026-00001", "/app/pos-closing-entry?pos_profile=Main%20Counter",
			"/app/sales-invoice/ACC-SINV-2026-00042", "/app/item", "/app/item-price?price_list=Standard%20Selling", "/app/pricing-rule",
			"/app/daybox-terminal?terminal_id=T1", "/app/query-report/DayBox%20PIN%20Status", "/app/query-report/Sales%20Register",
			"/app/pos-profile/A%2FB"):
			self.assertEqual(D.clean_path(p), p, p)

	def test_refused_paths(self):
		for p in (None, "", 42, "app/item", "/app", "/app/", "/desk/item", "https://evil.example/app/item", "//evil.example/app/item",
			"/app/user", "/app/user/Administrator", "/app/system-settings", "/app/item/../user", "/app/pos-profile/..", "/app/pos-profile/%2E%2E",
			"/app/item?owner=x", "/app/item?price_list=a&price_list=b", "/app/pos-profile/X?pos_profile=Y", "/app/query-report/General%20Ledger",
			"/app/query-report/DayBox%20PIN%20Status?pos_profile=x", "/app/item#x", "/app/item\\x", "/app/pos-profile/a b", "/app/item/x/y",
			"/app/pos-profile/%0Aevil", "/app/pos-profile/%ZZ", "/app/item?price_list", "/app/" + "a" * 500, "/app/pos-profile/Café",
			"/api/method/frappe.auth.get_logged_user", "/app/pos-profile/%FF"):
			self.assertIsNone(D.clean_path(p), repr(p))

	def test_secure_base(self):
		self.assertTrue(D.secure_base("https://erp.example.com"))
		self.assertTrue(D.secure_base("http://localhost:8000"))
		self.assertTrue(D.secure_base("http://127.0.0.1:8120"))
		self.assertFalse(D.secure_base("http://erp.example.com"))
		self.assertFalse(D.secure_base("http://localhost.evil.example"))
		self.assertFalse(D.secure_base("ftp://localhost"))
		self.assertFalse(D.secure_base(None))

	def test_ttl_is_clamped(self):
		self.assertEqual(D.ttl_s(None), 60)
		self.assertEqual(D.ttl_s("x"), 60)
		self.assertEqual(D.ttl_s(1), 15)
		self.assertEqual(D.ttl_s(10_000), 120)
		self.assertEqual(D.ttl_s(45), 45)

	def test_login_redirect_keeps_only_allowlisted_paths(self):
		self.assertEqual(D.login_redirect("/app/item"), "/login?redirect-to=%2Fapp%2Fitem")
		self.assertEqual(D.login_redirect("https://evil.example"), "/login?redirect-to=%2Fapp")
		self.assertEqual(D.login_redirect(None), "/login?redirect-to=%2Fapp")


class TestTokens(unittest.TestCase):
	def setUp(self):
		self.clock = Clock()
		self.store = DictStore(self.clock)
		self.book = D.TokenBook(self.store, clock=self.clock)

	def test_mint_then_consume_once(self):
		t = self.book.mint("sup@x.test", "T1", "/app/item", 60, till_user="till@x.test")
		self.assertTrue(t.startswith(D.TOKEN_PREFIX))
		self.assertNotIn(t, repr(self.store.d), "the token itself is never stored, only its digest")
		rec, why = self.book.take(t)
		self.assertIsNone(why)
		self.assertEqual((rec["user"], rec["terminal_id"], rec["path"], rec["till_user"]), ("sup@x.test", "T1", "/app/item", "till@x.test"))

	def test_reuse_is_refused(self):
		t = self.book.mint("sup@x.test", "T1", "/app/item", 60)
		self.assertIsNone(self.book.take(t)[1])
		self.assertEqual(self.book.take(t), (None, "unknown"))

	def test_expiry(self):
		t = self.book.mint("sup@x.test", "T1", "/app/item", 60)
		self.clock.t += 61
		self.assertEqual(self.book.take(t)[0], None)

	def test_expiry_is_checked_even_if_the_store_kept_it(self):
		t = self.book.mint("sup@x.test", "T1", "/app/item", 60)
		key = D.KEY_PREFIX + D.token_digest(t)
		v, _ = self.store.d[key]
		self.store.d[key] = (v, self.clock() + 10_000)  # a store that did not expire it
		self.clock.t += 61
		self.assertEqual(self.book.take(t), (None, "expired"))

	def test_unknown_and_malformed(self):
		self.assertEqual(self.book.take(D.TOKEN_PREFIX + "A" * 43), (None, "unknown"))
		for bad in (None, "", "abc", "dbxs_" + "A" * 43, D.TOKEN_PREFIX, D.TOKEN_PREFIX + "A" * 200, 12):
			self.assertEqual(self.book.take(bad), (None, "malformed"), repr(bad))

	def test_tokens_are_random(self):
		a = self.book.mint("sup@x.test", "T1", "/app/item", 60)
		b = self.book.mint("sup@x.test", "T1", "/app/item", 60)
		self.assertNotEqual(a, b)
		self.assertGreaterEqual(len(a) - len(D.TOKEN_PREFIX), 43)

	def test_a_stored_path_off_the_allowlist_is_refused(self):
		t = self.book.mint("sup@x.test", "T1", "/app/user/Administrator", 60)
		self.assertEqual(self.book.take(t), (None, "path"))


@unittest.skipUnless(HAVE_FRAPPE, "frappe not importable: pure checks only")
class TestSite(unittest.TestCase):
	"""The switch, the https rule and eligibility on a real site (users ``daybox.dl.*@dbxr.test``, removed afterwards)."""

	SUP, SYS, CASHIER = (f"daybox.dl.{n}@dbxr.test" for n in ("sup", "sys", "cashier"))
	USERS = {SUP: ["DayBox Supervisor"], SYS: ["DayBox Supervisor", "System Manager"], CASHIER: ["DayBox Cashier"]}

	@classmethod
	def setUpClass(cls):
		import frappe

		from daybox_adapter.tests import support as S

		S.init_site()
		frappe.set_user("Administrator")
		cls._clean()
		for u, roles in cls.USERS.items():
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0,
				"user_type": "System User", "roles": [{"role": r} for r in roles]})
			d.insert(ignore_permissions=True)
		frappe.db.commit()

	@classmethod
	def _clean(cls):
		import frappe

		frappe.db.rollback()
		frappe.db.sql("delete from `tabDayBox Audit Event` where user in %s or approver in %s", (list(cls.USERS), list(cls.USERS)))
		for u in cls.USERS:
			if frappe.db.exists("User", u):
				frappe.delete_doc("User", u, force=True, ignore_permissions=True)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		cls._clean()

	def test_off_by_default(self):
		from daybox_adapter.tests.support import conf_override

		with conf_override(daybox_desk_login_enabled=None):
			self.assertFalse(D.enabled())
			self.assertFalse(D.status()["login_enabled"])
			rec, why, _ = D._consume(D.TOKEN_PREFIX + "A" * 43)
			self.assertEqual((rec, why), (None, "desk_login_disabled"))

	def test_eligibility(self):
		self.assertTrue(D.eligible(self.SUP))
		self.assertFalse(D.eligible(self.SYS), "a System Manager is never signed in from a till")
		self.assertFalse(D.eligible("Administrator"))
		self.assertFalse(D.eligible(self.CASHIER))
		self.assertFalse(D.eligible("nobody@dbxr.test"))

	def test_consume_signs_in_once_through_the_redis_store(self):
		import frappe

		from daybox_adapter.tests.support import conf_override

		with conf_override(daybox_desk_login_enabled=1, host_name="https://erp.example.test"):
			t = D.TokenBook(D.RedisStore()).mint(self.SUP, "T-DL", "/app/item", 60)
			rec, why, _ = D._consume(t)
			self.assertIsNone(why)
			self.assertEqual(rec["user"], self.SUP)
			self.assertEqual(D._consume(t)[1], "unknown")
			t2 = D.TokenBook(D.RedisStore()).mint(self.SYS, "T-DL", "/app/item", 60)
			self.assertEqual(D._consume(t2)[1], "not_eligible")
		frappe.set_user("Administrator")

	def test_plain_http_site_is_refused(self):
		from daybox_adapter.tests.support import conf_override

		with conf_override(daybox_desk_login_enabled=1, host_name="http://erp.example.test"):
			self.assertFalse(D.status()["login_enabled"])
			self.assertEqual(D._consume(D.TOKEN_PREFIX + "A" * 43)[1], "https_required")


if __name__ == "__main__":
	unittest.main()
