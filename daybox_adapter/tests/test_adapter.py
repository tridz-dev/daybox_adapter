# SPDX-License-Identifier: GPL-3.0-only
"""In-process tests against a real site (not ``bench run-tests``: under ``frappe.in_test`` ERPNext's
closing path consolidates every unconsolidated POS Invoice on the site).

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_adapter -v

Needs setup_site.setup() to have run. The suite commits (it sells and closes real shifts).
"""

import os
import threading
import time
import unittest
import uuid

import frappe

SITE = os.environ.get("DAYBOX_SITE", "dbxr-pos.localhost")
from daybox_adapter.tests import support as _S  # noqa: E402

PROFILE = _S.PROFILE
CASHIER = "daybox.cashier2@dbxr.test"
SUPERVISOR = "daybox.supervisor@dbxr.test"


def in_ctx(user, fn, results, key):
	"""Run fn in a fresh frappe context (own DB connection) on a thread."""

	def run():
		frappe.init(site=SITE, sites_path="sites")
		frappe.connect()
		_S.pin_conf()
		frappe.set_user(user)
		try:
			results[key] = ("ok", fn())
		except Exception as e:  # noqa: BLE001
			frappe.db.rollback()
			results[key] = ("err", e)
		finally:
			frappe.destroy()

	t = threading.Thread(target=run)
	t.start()
	return t


def cart(code, qty=1):
	return {"pos_profile": PROFILE, "lines": [{"line_id": "L1", "item_code": code, "qty": qty}]}


def sale_kwargs(rid, oe, code="DBX-0011", qty=1, terminal="T-9", cart_override=None, tenders=None, expected=None, **extra):
	from daybox_adapter.api import common

	c = cart_override or cart(code, qty)
	t = tenders or [{"mode_of_payment": "Card", "amount_minor": 10000 * qty}]
	exp = expected if expected is not None else 10000 * qty
	kw = dict(request_id=rid, terminal_id=terminal, opening_entry=oe, cart=c, tenders=t, expected_total_minor=exp, **extra)
	# the wire hash (doc 22 section 1.1): the request body itself
	h = common.wire_payload_hash({k: v for k, v in kw.items() if k not in ("request_id", "payload_hash")})
	return {**kw, "payload_hash": "sha256:" + h}


class TestPure(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.init(site=SITE, sites_path="sites")
		frappe.connect()
		_S.pin_conf()
		frappe.set_user("Administrator")

	def test_error_codes_match_the_spec_table(self):
		from daybox_adapter.api.errors import CODES, ERRORS
		from daybox_adapter.tests.test_error_codes_spec import source_codes, spec_copies

		# One source: CODES. The live classes are built from it, and doc 22 section 3 and the OpenAPI ErrorCode enum are
		# generated from it (tools/gen_error_codes.py; the spec copies are compared when docs/ is next to the adapter).
		self.assertEqual({c: (cls.http_status_code, cls.retryable) for c, cls in ERRORS.items()}, CODES)
		self.assertEqual(source_codes(), [(c, s, r) for c, (s, r) in CODES.items()])
		table, enum = spec_copies()
		if table is not None:
			self.assertEqual(table, source_codes())
			self.assertEqual(enum, list(CODES))
		self.assertEqual([(ERRORS[c].http_status_code, ERRORS[c].retryable) for c in ("TerminalDisabled", "TerminalMismatch", "RateLimited")],
			[(403, False), (403, False), (429, True)])
		self.assertEqual((ERRORS["ParkedBillsOpen"].http_status_code, ERRORS["ParkedBillsOpen"].retryable), (409, False))
		self.assertEqual(ERRORS["DuplicateInFlight"].http_status_code, 409)
		self.assertTrue(ERRORS["DuplicateInFlight"].retryable)
		self.assertEqual(ERRORS["ValidationFailed"].http_status_code, 417)
		self.assertEqual(ERRORS["CursorTooOld"].http_status_code, 410)

	def test_a_duplicate_document_name_is_not_the_retryable_unavailable(self):
		"""A name collision (naming series behind the table) fails the same way on every retry: ValidationFailed with
		reason duplicate_name, and an Error Log entry that says how to fix the series."""
		from daybox_adapter.api.common import api
		from daybox_adapter.api.errors import ValidationFailed

		@api
		def collide():
			raise frappe.DuplicateEntryError("Sales Invoice", "ACC-SINV-DUP-0001", None)

		before = frappe.db.count("Error Log", {"method": "daybox_adapter duplicate document name"})
		with self.assertRaises(ValidationFailed) as cm:
			collide()
		self.assertFalse(cm.exception.retryable)
		self.assertEqual((cm.exception.details["reason"], cm.exception.details["name"]), ("duplicate_name", "ACC-SINV-DUP-0001"))
		self.assertEqual(frappe.db.count("Error Log", {"method": "daybox_adapter duplicate document name"}), before + 1)
		frappe.db.rollback()

	def test_golden_vectors_shared_with_daybox_core(self):
		"""Every vector of the file daybox-core also reads: canonical_json and sha256 reproduce exactly."""
		import json
		import os

		from daybox_adapter.api.common import canonical_json, payload_hash, sha_hex

		here = os.path.dirname(__file__)
		data = json.load(open(os.path.join(here, "payload_hash_vectors.json")))
		self.assertGreaterEqual(len(data["vectors"]), 15)
		for v in data["vectors"]:
			self.assertEqual(canonical_json(v["input"]), v["canonical_json"], v["name"])
			self.assertEqual(payload_hash(v["input"]), v["sha256"], v["name"])
		for s in data["strings"]:
			self.assertEqual(canonical_json(s["raw"]), s["canonical"], s["name"])
		self.assertEqual(sha_hex("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")

	def test_wire_hash_vectors_and_normalisation(self):
		"""The wire hash (doc 22 section 1.1) reproduces every ``wire_*`` vector from the body as the adapter receives it:
		the vector input plus request_id, payload_hash and supervisor_token, with integral numbers as floats."""
		import json
		import os

		from daybox_adapter.api.common import wire_canonical_json, wire_payload_hash

		data = json.load(open(os.path.join(os.path.dirname(__file__), "payload_hash_vectors.json")))
		wire = [v for v in data["vectors"] if v["kind"].startswith("wire_")]
		self.assertGreaterEqual(len(wire), 5)
		names = {v["name"] for v in wire}
		for n in ("wire_sale_coupon", "wire_sale_loyalty_redeem", "wire_sale_ext_paid", "wire_return_no_remarks",
			"wire_send_bill_default_destination"):
			self.assertIn(n, names)

		def as_received(x):
			# what json.loads yields for the client's body: integral quantities arrive as 3.0
			if isinstance(x, dict):
				return {k: (float(v) if k == "qty" and isinstance(v, int) else as_received(v)) for k, v in x.items()}
			if isinstance(x, list):
				return [as_received(v) for v in x]
			return x

		for v in wire:
			body = as_received(v["input"])
			body.update({"request_id": "any", "payload_hash": "sha256:" + "0" * 64, "supervisor_token": "secret"})
			if "cart" in body:
				body["cart"]["supervisor_token"] = "secret"
			self.assertEqual(wire_canonical_json(body), v["canonical_json"], v["name"])
			self.assertEqual(wire_payload_hash(body), v["sha256"], v["name"])
		# an omitted field is not a null field: they hash differently
		a = {"remarks": None, "x": 1}
		b = {"x": 1}
		self.assertNotEqual(wire_payload_hash(a), wire_payload_hash(b))
		# bool is not an integral float, and a fractional float is kept
		self.assertEqual(wire_canonical_json({"a": True, "b": 12.5, "c": 2.0, "d": "\u00e4"}), '{"a":true,"b":12.5,"c":2,"d":"\u00e4"}')

	def test_the_wire_request_maps_to_the_core_sale_vector(self):
		"""A wire submit_sale rebuilt into core's SaleRequest object hashes to the golden vector sale_basic_ascii."""
		import json
		import os

		from daybox_adapter.api.common import payload_hash, payload_object

		data = json.load(open(os.path.join(os.path.dirname(__file__), "payload_hash_vectors.json")))
		want = next(v for v in data["vectors"] if v["name"] == "sale_basic_ascii")
		cart = {"lines": [{"line_id": "l1", "item_code": "COF-001", "qty": 2, "rate_minor": 380},
			{"line_id": "l2", "item_code": "BAK-002", "qty": 1, "rate_minor": 650, "discount_pct": 10.0}]}
		tenders = [{"mode_of_payment": "Cash", "amount_minor": 1000}, {"mode_of_payment": "Card", "amount_minor": 410, "reference_no": "AUTH123"}]
		obj = payload_object("POS-OPE-2026-00001", cart, tenders, 1410, None, [], {})
		self.assertEqual(obj, want["input"])
		self.assertEqual(payload_hash(obj), want["sha256"])

	def test_to_minor_is_decimal_and_precision_follows_the_currency(self):
		from daybox_adapter.api import common

		self.assertEqual([common.to_minor(x, 2) for x in (0.285, 1.005, 2.675, 19.999, -0.285)], [29, 101, 268, 2000, -29])
		self.assertEqual(common.to_minor(1.2345, 3), 1235)
		self.assertEqual(common.to_money(1235), 1.235 if common.precision() == 3 else common.to_money(1235))

	def test_money_inputs_are_validated_not_coerced(self):
		from daybox_adapter.api import common
		from daybox_adapter.api.errors import ValidationFailed

		for bad in ("12.7", "abc", True, 1.5, None, [], 10**16, -1):
			with self.assertRaises(ValidationFailed, msg=repr(bad)):
				common.minor(bad, "amount_minor")
		self.assertEqual(common.minor("12", "x"), 12)
		self.assertEqual(common.minor(0, "x"), 0)
		for bad in (True, "1e9", float("nan"), float("inf"), -1, 0, 10**9):
			with self.assertRaises(ValidationFailed, msg=repr(bad)):
				common.number(bad, "qty", minimum=0, maximum=100000, exclusive_min=True)


class TestSite(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.init(site=SITE, sites_path="sites")
		frappe.connect()
		_S.pin_conf()
		frappe.set_user("Administrator")
		_S.ensure_fixtures()
		from daybox_adapter.api import shift_close, shift_close_prepare, shift_open

		cls.api = (shift_open, shift_close_prepare, shift_close)
		for stale in frappe.db.get_all("POS Opening Entry", filters={"pos_profile": PROFILE, "status": "Open", "docstatus": 1}, pluck="name"):
			cls._close(stale, SUPERVISOR)
		frappe.set_user(CASHIER)
		r = shift_open(terminal_id="T-9", pos_profile=PROFILE, request_id=str(uuid.uuid4()),
			balance_details=[{"mode_of_payment": "Cash", "amount_minor": 0}])
		cls.oe = r["shift"]["opening_entry"]

	@classmethod
	def _close(cls, oe, user):
		from daybox_adapter.api import shift_close, shift_close_prepare

		frappe.set_user(user)
		prep = shift_close_prepare(opening_entry=oe)
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in prep["expected"]]
		return shift_close(opening_entry=oe, request_id=str(uuid.uuid4()), counts=counts)

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		if frappe.db.get_value("POS Opening Entry", cls.oe, "status") == "Open":
			cls._close(cls.oe, SUPERVISOR)
		frappe.db.commit()

	def invoices(self, rid):
		frappe.db.rollback()
		return frappe.db.get_all("Sales Invoice", filters={"daybox_request_id": rid}, pluck="name")

	def test_unique_index_backstop_when_the_named_lock_is_bypassed(self):
		"""Both requests skip the lock and pass the lookup: the unique index decides, the loser rolls
		back, re-reads the winner and answers replayed=true (never a second invoice)."""
		from daybox_adapter.api import submit_sale

		stock0 = frappe.db.get_value("Bin", {"item_code": "DBX-0011", "warehouse": "Stores - DBX"}, "actual_qty")
		rounds = []
		for _ in range(6):
			rid = str(uuid.uuid4())
			kw = sale_kwargs(rid, self.oe)
			res, barrier = {}, threading.Barrier(2)

			def go(kw=kw, barrier=barrier):
				frappe.flags.daybox_skip_lock = True
				barrier.wait()
				return submit_sale(**kw)

			ts = [in_ctx(CASHIER, go, res, i) for i in range(2)]
			[t.join() for t in ts]
			kinds = sorted(("replayed" if v[1]["replayed"] else "committed") if v[0] == "ok" else type(v[1]).__name__ for v in res.values())
			rounds.append(kinds)
			self.assertEqual(len(self.invoices(rid)), 1, kinds)
		self.assertTrue(all(k == ["committed", "replayed"] for k in rounds), rounds)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Bin", {"item_code": "DBX-0011", "warehouse": "Stores - DBX"}, "actual_qty"), stock0 - 6)
		print("backstop rounds:", rounds)

	def test_find_sale_in_flight_and_duplicate_in_flight_while_the_lock_is_held(self):
		from daybox_adapter.api import find_sale, submit_sale
		from daybox_adapter.api.errors import DuplicateInFlight

		rid = str(uuid.uuid4())
		held, release, res = threading.Event(), threading.Event(), {}

		def holder():
			frappe.db.sql("select get_lock(%s, 0)", (f"dbx:{frappe.local.site}:{rid}",))
			held.set()
			release.wait(10)
			frappe.db.sql("select release_lock(%s)", (f"dbx:{frappe.local.site}:{rid}",))

		t = in_ctx(CASHIER, holder, res, "h")
		self.assertTrue(held.wait(10))
		frappe.set_user(CASHIER)
		self.assertEqual(find_sale(request_id=rid)["state"], "in_flight")
		with self.assertRaises(DuplicateInFlight):
			submit_sale(**sale_kwargs(rid, self.oe))
		release.set()
		t.join()
		self.assertEqual(find_sale(request_id=rid)["state"], "absent")
		self.assertEqual(self.invoices(rid), [])

	def test_close_waits_for_a_sale_holding_the_fence_then_rejects_later_sales(self):
		"""Acceptance (f): a sale in flight finishes before close_prepare returns and is in its
		figures; a sale that starts after the fence is refused with ShiftClosing."""
		from daybox_adapter.api import shift_close, shift_close_prepare, shift_open, submit_sale
		from daybox_adapter.api.errors import ShiftClosing

		frappe.set_user(SUPERVISOR)
		# a dedicated shift so the other tests keep theirs
		self._close(self.oe, SUPERVISOR)
		frappe.set_user(CASHIER)
		oe = shift_open(terminal_id="T-9", pos_profile=PROFILE, request_id=str(uuid.uuid4()),
			balance_details=[{"mode_of_payment": "Cash", "amount_minor": 0}])["shift"]["opening_entry"]
		self.__class__.oe = oe
		rid = str(uuid.uuid4())
		res = {}

		def slow_sale():
			frappe.flags.daybox_test_hold_s = 2.5
			return submit_sale(**sale_kwargs(rid, oe))

		t0 = time.monotonic()
		t_sale = in_ctx(CASHIER, slow_sale, res, "sale")
		time.sleep(1.0)  # the sale now holds the shared fence
		prep = shift_close_prepare(opening_entry=oe)
		waited = time.monotonic() - t0
		t_sale.join()
		self.assertEqual(res["sale"][0], "ok", res["sale"])
		self.assertGreater(waited, 2.0, "close_prepare must wait for the in-flight sale")
		self.assertEqual(prep["shift"]["status"], "Closing")
		# blind count (ADAPTER_REQUESTS 9): the cashier is told the modes to count and the fence, no figure
		for k in ("expected", "invoice_count", "net_sales_minor", "taxes"):
			self.assertNotIn(k, prep)
		self.assertIn("Cash", [m["mode_of_payment"] for m in prep["modes"]])
		with self.assertRaises(ShiftClosing):
			submit_sale(**sale_kwargs(str(uuid.uuid4()), oe))
		frappe.set_user(SUPERVISOR)  # a supervisor's own view keeps the figures
		fig = shift_close_prepare(opening_entry=oe)
		self.assertEqual(fig["invoice_count"], 1)
		frappe.set_user(CASHIER)
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in fig["expected"]]
		out = shift_close(opening_entry=oe, request_id=str(uuid.uuid4()), counts=counts)
		self.assertEqual(out["total_difference_minor"], 0)
		# reopen a shift for tearDown symmetry
		frappe.set_user(CASHIER)
		self.__class__.oe = shift_open(terminal_id="T-9", pos_profile=PROFILE, request_id=str(uuid.uuid4()),
			balance_details=[{"mode_of_payment": "Cash", "amount_minor": 0}])["shift"]["opening_entry"]

	def test_concurrent_shift_open_yields_one_open_entry(self):
		"""Native check-then-insert lets two openings through (runtime evidence D05); the POS Profile
		row lock and the named locks must leave exactly one."""
		from daybox_adapter.api import shift_open
		from daybox_adapter.api.errors import ShiftAlreadyOpen

		self._close(self.oe, SUPERVISOR)
		outcomes = []
		for _ in range(4):
			res, barrier = {}, threading.Barrier(2)

			def go(user_n, barrier=barrier):
				barrier.wait()
				return shift_open(terminal_id=f"T-{user_n}", pos_profile=PROFILE, request_id=str(uuid.uuid4()),
					balance_details=[{"mode_of_payment": "Cash", "amount_minor": 0}])

			ts = [in_ctx(u, lambda n=n: go(n), res, n) for n, u in enumerate(("daybox.cashier1@dbxr.test", CASHIER))]
			[t.join() for t in ts]
			frappe.db.rollback()
			opened = frappe.db.get_all("POS Opening Entry", filters={"pos_profile": PROFILE, "status": "Open", "docstatus": 1}, pluck="name")
			self.assertEqual(len(opened), 1, res)
			kinds = sorted("opened" if v[0] == "ok" else type(v[1]).__name__ for v in res.values())
			self.assertEqual(kinds, ["ShiftAlreadyOpen", "opened"], kinds)
			outcomes.append(kinds)
			self._close(opened[0], SUPERVISOR)
		print("shift_open race rounds:", outcomes)
		frappe.set_user(CASHIER)
		self.__class__.oe = shift_open(terminal_id="T-9", pos_profile=PROFILE, request_id=str(uuid.uuid4()),
			balance_details=[{"mode_of_payment": "Cash", "amount_minor": 0}])["shift"]["opening_entry"]
		self.assertTrue(ShiftAlreadyOpen)

	def test_roles_are_enforced(self):
		from daybox_adapter.api import find_sale, submit_sale
		from daybox_adapter.api.errors import PermissionDenied

		frappe.set_user("norole@dbxr.test")  # exists on the site with no roles
		with self.assertRaises(PermissionDenied):
			submit_sale(**sale_kwargs(str(uuid.uuid4()), self.oe))
		with self.assertRaises(PermissionDenied):
			find_sale(request_id=str(uuid.uuid4()))
		frappe.set_user(CASHIER)


if __name__ == "__main__":
	unittest.main()
