# SPDX-License-Identifier: GPL-3.0-only
"""The error-code list has one source, ``CODES`` in ``api/errors.py``; doc 22 section 3 and the OpenAPI ``ErrorCode``
enum are generated from it (``tools/gen_error_codes.py``). This test fails when a copy drifts from the source, when a
code the spec retired comes back, or when the source loses its notes table shape.

Needs no site (the source is parsed, Frappe is not imported):

    cd daybox-adapter && python3 -m unittest daybox_adapter.tests.test_error_codes_spec -v

On a bench copy of the adapter (no ``docs/`` next to it) the spec comparisons are skipped; the repo CI job
``error-codes`` runs ``python3 tools/gen_error_codes.py --check`` on the full checkout.
"""

import importlib.util
import os
import unittest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # .../daybox_adapter (the package)
ERRORS_PY = os.path.join(PKG, "api", "errors.py")
REPO = os.path.dirname(os.path.dirname(PKG))
GEN = os.path.join(REPO, "tools", "gen_error_codes.py")

# Codes doc 22 listed before 2026-12-23 that the adapter never raised; the cases answer with the code on the right.
RETIRED = {
	"CouponInvalid": "ValidationFailed",
	"LoyaltyRedeemInvalid": "ValidationFailed",
	"EffectInvalid": "TotalsMismatch",
	"WebhookSignatureInvalid": "AuthFailed",
}


def _gen():
	if not os.path.exists(GEN):
		return None
	spec = importlib.util.spec_from_file_location("gen_error_codes", GEN)
	mod = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(mod)
	return mod


def source_codes():
	"""[(code, status, retryable)] from errors.py, parsed without importing Frappe."""
	import ast

	tree = ast.parse(open(ERRORS_PY, encoding="utf-8").read())
	for node in tree.body:
		if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "CODES" for t in node.targets):
			return [(k.value, *ast.literal_eval(v)) for k, v in zip(node.value.keys, node.value.values)]
	raise AssertionError("no CODES dict in api/errors.py")


def spec_copies():
	"""(doc table rows, OpenAPI enum) or (None, None) outside a repo checkout."""
	g = _gen()
	if g is None or not os.path.exists(g.DOC) or not os.path.exists(g.OPENAPI):
		return None, None
	return g.parse_doc_table(open(g.DOC, encoding="utf-8").read()), g.parse_openapi_enum(open(g.OPENAPI, encoding="utf-8").read())


class TestErrorCodesSpec(unittest.TestCase):
	def test_source_is_well_formed(self):
		codes = source_codes()
		names = [c for c, _, _ in codes]
		self.assertEqual(len(names), len(set(names)), "a code is listed twice")
		for c, status, retry in codes:
			self.assertTrue(c[:1].isupper() and c.isidentifier(), c)
			self.assertIn(status, (401, 403, 404, 409, 410, 417, 422, 429, 503), c)
			self.assertIsInstance(retry, bool, c)

	def test_retired_codes_stay_retired(self):
		names = {c for c, _, _ in source_codes()}
		for old, now in RETIRED.items():
			self.assertNotIn(old, names, f"{old} came back: add it to doc 22 deliberately and drop it from RETIRED")
			self.assertIn(now, names)

	def test_doc_22_table_matches_the_source(self):
		table, _ = spec_copies()
		if table is None:
			self.skipTest("no docs/ next to the adapter (bench copy)")
		self.assertEqual(table, [(c, s, r) for c, s, r in source_codes()], "run python3 tools/gen_error_codes.py")

	def test_openapi_enum_matches_the_source(self):
		_, enum = spec_copies()
		if enum is None:
			self.skipTest("no docs/ next to the adapter (bench copy)")
		self.assertEqual(enum, [c for c, _, _ in source_codes()], "run python3 tools/gen_error_codes.py")

	def test_generated_files_are_current(self):
		g = _gen()
		if g is None:
			self.skipTest("no tools/gen_error_codes.py (bench copy)")
		(doc, new_doc), (api, new_api) = g.generate()
		self.assertEqual(doc, new_doc, "doc 22 error table is stale: run python3 tools/gen_error_codes.py")
		self.assertEqual(api, new_api, "OpenAPI ErrorCode enum is stale: run python3 tools/gen_error_codes.py")


if __name__ == "__main__":
	unittest.main()
