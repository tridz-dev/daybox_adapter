# SPDX-License-Identifier: GPL-3.0-only
"""Every whitelisted adapter method checks its caller before it does anything else.

Every DayBox method is ``allow_guest=True`` (the adapter answers a guest with its own 401 body instead of Frappe's HTML),
so the caller check inside the method is the only gate. This test enumerates EVERY ``@frappe.whitelist`` function in the
package by parsing the source (not only the ones re-exported from ``daybox_adapter.api``: Frappe also serves
``daybox_adapter.api.<module>.<fn>``), and fails when one lacks a recognised guard in its first lines. A new endpoint
either calls a guard or gets an entry in ``EXEMPT`` with the check that replaces it.

The static part needs no site:

    cd daybox-adapter && python3 -m unittest daybox_adapter.tests.test_authz_coverage -v

On a bench the runtime part also cross-checks ``frappe.whitelisted`` (catches a method whitelisted at import time in a
way the parser cannot see):

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_authz_coverage -v
"""

import ast
import os
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # .../daybox_adapter (the package)

# A call to one of these in the first GUARD_LINES lines of the body counts as the caller check.
GUARDS = (
	"require_cashier(",  # api user + roles + session token (common.require_cashier)
	"_manager(",  # enrol token: hashed, unexpired, same IP, Enroller role (api/enrol.py)
	"_own_terminal(",  # the till's own API user for that terminal (api/enrol.py; calls require_cashier)
	"_require_system_manager(",  # desk PIN management: System Manager only (api/pinadmin.py)
	'in (None, "Guest")',  # explicit guest refusal before an optional token path (enrol.rotate_till_key)
)
GUARD_LINES = 40

# Methods with no caller guard by design, and the substitute check that must appear in their body.
EXEMPT = {
	("api/upi.py", "payment_webhook"): ("handle_webhook(", "provider-facing: HMAC-SHA256 signature + timestamp window"),
	("api/cardterm.py", "card_terminal_webhook"): ("handle_webhook(", "provider-facing: the connector's signature check (parse_webhook)"),
	("api/enrol.py", "start"): ("_limited(", "manager username+password login, rate limited per IP; no session minted"),
	("api/desk.py", "desk_login"): ("_consume(", "browser end of a one-click desk sign-in: a single-use 256-bit token, minted "
		"after till key + session + fresh supervisor PIN (desk_login_mint), site switch and https checked again"),
}


def whitelisted():
	"""(relative path, function name, decorator text, body text) of every whitelisted function outside tests/."""
	out = []
	for root, dirs, files in os.walk(PKG):
		dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__")]
		for f in files:
			if not f.endswith(".py"):
				continue
			path = os.path.join(root, f)
			rel = os.path.relpath(path, PKG).replace(os.sep, "/")
			with open(path, encoding="utf-8") as fh:
				src = fh.read()
			lines = src.split("\n")
			for node in ast.walk(ast.parse(src, rel)):
				if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
					continue
				decs = [ast.unparse(d) for d in node.decorator_list]
				if not any("whitelist" in d for d in decs):
					continue
				first = node.body[0].lineno - 1
				out.append((rel, node.name, " ".join(decs), "\n".join(lines[first:first + GUARD_LINES])))
	return sorted(out)


def unguarded(items):
	"""``rel:name`` of every item with neither a guard nor an exemption (an exemption whose check is gone counts too)."""
	bad = []
	for rel, name, _decs, body in items:
		if (rel, name) in EXEMPT:
			if EXEMPT[(rel, name)][0] not in body:
				bad.append(f"{rel}:{name} (exempt, substitute check gone)")
		elif not any(g in body for g in GUARDS):
			bad.append(f"{rel}:{name}")
	return bad


class TestAuthzCoverage(unittest.TestCase):
	def test_enumeration_finds_the_known_surface(self):
		names = {(r, n) for r, n, _, _ in whitelisted()}
		self.assertGreaterEqual(len(names), 60, "the parser lost methods")
		for known in (("api/sale.py", "submit_sale"), ("api/shift.py", "shift_close"), ("api/upi.py", "payment_webhook")):
			self.assertIn(known, names)

	def test_every_whitelisted_method_checks_the_caller_first(self):
		self.assertEqual(unguarded(whitelisted()), [], "whitelisted without a caller check in the first lines; call "
			"common.require_cashier() (or another guard in GUARDS) or add an EXEMPT entry naming the substitute check")

	def test_the_checker_flags_a_new_unguarded_endpoint(self):
		fake = [
			("api/new.py", "leak", "frappe.whitelist(allow_guest=True, methods=['POST'])", "return frappe.get_all('Sales Invoice')"),
			("api/new.py", "ok", "frappe.whitelist(allow_guest=True, methods=['POST'])", "common.require_cashier()\nreturn 1"),
			("api/upi.py", "payment_webhook", "frappe.whitelist(allow_guest=True, methods=['POST'])", "return {}"),
		]
		self.assertEqual(unguarded(fake), ["api/new.py:leak", "api/upi.py:payment_webhook (exempt, substitute check gone)"])

	def test_every_whitelisted_method_is_post_only_except_health(self):
		get_ok = {("api/session.py", "health"), ("api/desk.py", "desk_login")}  # desk_login: a browser navigation, single-use token
		for rel, name, decs, _ in whitelisted():
			if (rel, name) in get_ok:
				continue
			self.assertIn("methods=['POST']", decs.replace('"', "'"), f"{rel}:{name} accepts GET (CSRF-able, cacheable)")

	def test_exempt_entries_still_exist(self):
		names = {(r, n) for r, n, _, _ in whitelisted()}
		for key in EXEMPT:
			self.assertIn(key, names, f"stale EXEMPT entry {key}")

	def test_runtime_whitelist_matches_the_parsed_one(self):
		try:
			import frappe
		except ImportError:
			self.skipTest("frappe not importable: static checks only")
		if not getattr(frappe.local, "site", None):
			try:
				from daybox_adapter.tests import support as S

				S.init_site()
			except Exception as e:  # no bench/site here
				self.skipTest(f"no site: {e}")
		import importlib

		parsed = set()
		for rel, name, _, _ in whitelisted():
			mod = "daybox_adapter." + rel[:-3].replace("/", ".")
			parsed.add((mod, name))
			importlib.import_module(mod)
		live = set()
		for fn in frappe.whitelisted:
			mod = getattr(fn, "__module__", "") or ""
			if mod.startswith("daybox_adapter."):
				live.add((mod, getattr(fn, "__name__", "")))
		self.assertEqual(sorted(live - parsed), [], "whitelisted at runtime but invisible to the parser")


if __name__ == "__main__":
	unittest.main()
