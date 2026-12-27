# SPDX-License-Identifier: GPL-3.0-only
"""park, park_list, recall, park_discard (gap G2): idempotency, terminal and shift scope, once-only recall."""

import frappe

from daybox_adapter.api.errors import DayBoxError, IdempotencyKeyReused, ValidationFailed
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, SUP, uid
from daybox_adapter.tests.test_review_fixes import Base

TERM = "T-PARK"
OWNER, OTHER = C1, C2
CART = {"lines": [{"item_code": "DBX-0009", "qty": 2}, {"item_code": "DBX-0012", "qty": 1, "rate_minor": 500}],
	"coupon_code": None, "customer": "DBX T Plain"}


class TestPark(Base):
	"""Own shift (OWNER on the second test profile, terminal T-PARK) so a concurrent suite on the first profile cannot make
	closing it fail; the shift is closed directly at the end: it has no invoices and no cash."""

	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		cls._drop_own()
		cls.oe = S.open_shift(OWNER, terminal=TERM, profile=S.PROFILE2)

	@classmethod
	def _drop_own(cls):
		frappe.db.rollback()
		frappe.db.delete("DayBox Parked Bill", {"terminal_id": ["in", [TERM, "T-ELSEWHERE"]]})
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where daybox_terminal_id=%s and status='Open'", (TERM,))
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		cls._drop_own()

	def mk(self, label="Table 4", cart=None, rid=None, **kw):
		from daybox_adapter.api.park import park

		self.as_(OWNER)
		return park(request_id=rid or uid(), terminal_id=TERM, opening_entry=self.oe, cart=CART if cart is None else cart, label=label, **kw)

	def reason(self, fn, *a, **kw):
		with self.assertRaises(ValidationFailed) as cm:
			fn(*a, **kw)
		return cm.exception.details.get("reason")

	def test_park_list_recall_roundtrip(self):
		from daybox_adapter.api.park import park_list, recall

		p = self.mk(note="back in 5")
		self.assertEqual((p["status"], p["replayed"], p["cart"], p["cashier"]), ("parked", False, CART, OWNER))
		self.assertIn(p["park_id"], [b["park_id"] for b in park_list(terminal_id=TERM, opening_entry=self.oe)["parked"]])
		self.assertNotIn("cart", park_list(terminal_id=TERM, opening_entry=self.oe)["parked"][0])
		self.assertEqual(park_list(terminal_id=TERM, opening_entry=self.oe, with_cart=True)["parked"][0]["cart"], CART)
		rid = uid()
		r = recall(request_id=rid, terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"])
		self.assertEqual((r["status"], r["cart"], r["replayed"], r["closed_by"]), ("recalled", CART, False, OWNER))
		self.assertNotIn(p["park_id"], [b["park_id"] for b in park_list(terminal_id=TERM, opening_entry=self.oe)["parked"]])
		again = recall(request_id=rid, terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"])  # replay
		self.assertTrue(again["replayed"])
		self.assertEqual(again["cart"], CART)
		# a different request cannot recall it twice
		self.assertEqual(self.reason(recall, request_id=uid(), terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"]), "parked_not_found")
		with self.assertRaises(IdempotencyKeyReused):  # same request id, other bill
			recall(request_id=rid, terminal_id=TERM, opening_entry=self.oe, park_id="PK-other")

	def test_park_is_idempotent_per_request_id(self):
		rid = uid()
		a = self.mk(rid=rid)
		b = self.mk(rid=rid)
		self.assertEqual((a["park_id"], a["replayed"], b["replayed"]), (b["park_id"], False, True))
		with self.assertRaises(IdempotencyKeyReused):
			self.mk(rid=rid, label="other")
		self.as_(OTHER)
		from daybox_adapter.api.park import park

		with self.assertRaises(DayBoxError):  # another cashier cannot replay it (scope check first: PermissionDenied)
			park(request_id=rid, terminal_id=TERM, opening_entry=self.oe, cart=CART, label="Table 4")

	def test_scope_terminal_shift_and_owner(self):
		from daybox_adapter.api.errors import PermissionDenied, TerminalNotRegistered
		from daybox_adapter.api.park import park, park_discard, park_list, recall

		p = self.mk()
		with self.assertRaises(TerminalNotRegistered):  # terminal B
			recall(request_id=uid(), terminal_id="T-OTHER", opening_entry=self.oe, park_id=p["park_id"])
		with self.assertRaises(TerminalNotRegistered):
			park_list(terminal_id="T-OTHER", opening_entry=self.oe)
		self.as_(OTHER)  # another cashier does not own the shift
		for fn, kw in ((recall, {}), (park_discard, {})):
			with self.assertRaises(PermissionDenied):
				fn(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"])
		with self.assertRaises(PermissionDenied):
			park(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, cart=CART)
		# a bill row of another terminal/shift in the same table is invisible
		self.as_(OWNER)
		frappe.db.set_value("DayBox Parked Bill", p["park_id"], "terminal_id", "T-ELSEWHERE")
		frappe.db.commit()
		self.assertEqual(self.reason(recall, request_id=uid(), terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"]), "parked_not_found")
		frappe.db.set_value("DayBox Parked Bill", p["park_id"], {"terminal_id": TERM, "opening_entry": "ACC-POS-OTHER"})
		frappe.db.commit()
		self.assertEqual(self.reason(park_discard, request_id=uid(), terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"]), "parked_not_found")
		self.assertNotIn(p["park_id"], [b["park_id"] for b in park_list(terminal_id=TERM, opening_entry=self.oe)["parked"]])
		frappe.db.rollback()

	def test_discard_idempotent_and_final(self):
		from daybox_adapter.api.park import park_discard, recall

		p = self.mk()
		rid = uid()
		d = park_discard(request_id=rid, terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"])
		self.assertEqual((d["status"], d["replayed"]), ("discarded", False))
		self.assertNotIn("cart", d)
		self.assertTrue(park_discard(request_id=rid, terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"])["replayed"])
		self.assertEqual(self.reason(recall, request_id=uid(), terminal_id=TERM, opening_entry=self.oe, park_id=p["park_id"]), "parked_not_found")

	def test_validation_and_session(self):
		from daybox_adapter.api.errors import ShiftNotOpen
		from daybox_adapter.api.park import park

		for cart in ({}, {"lines": []}, [1], "not json"):
			self.assertEqual(self.reason(self.mk, cart=cart), "cart" if cart != "not json" else "json")
		self.assertEqual(self.reason(self.mk, label="x" * 141), "label")
		self.assertEqual(self.reason(park, request_id="nope", terminal_id=TERM, opening_entry=self.oe, cart=CART), "request_id")
		with self.assertRaises(ShiftNotOpen):
			park(request_id=uid(), terminal_id=TERM, opening_entry="ACC-POS-NOPE", cart=CART)
		self.as_("Guest")
		with self.assertRaises(DayBoxError):
			park(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, cart=CART)
		self.as_(OWNER)
		S.identity.TEST_SESSIONS = False  # no session token: refused like every other cashier method
		try:
			with self.assertRaises(DayBoxError):
				park(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, cart=CART)
		finally:
			S.identity.TEST_SESSIONS = True

	def test_replays_run_scope_checks_and_unknown_customer_is_dropped(self):
		from daybox_adapter.api.errors import PermissionDenied, TerminalNotRegistered
		from daybox_adapter.api.park import park, park_discard

		rid = uid()
		a = self.mk(rid=rid, customer="NO-SUCH-CUSTOMER-XYZ")
		self.assertIsNone(a["customer"])
		self.as_(OWNER)
		with self.assertRaises(TerminalNotRegistered):
			park(request_id=rid, terminal_id="T-ELSEWHERE", opening_entry=self.oe, cart=CART, label="Table 4")
		self.as_(OTHER)
		with self.assertRaises(PermissionDenied):  # another user gets the scope error, not the stored cart
			park(request_id=rid, terminal_id=TERM, opening_entry=self.oe, cart=CART, label="Table 4")
		self.as_(OWNER)
		crid = uid()
		park_discard(request_id=crid, terminal_id=TERM, opening_entry=self.oe, park_id=a["park_id"])
		self.as_(OTHER)
		with self.assertRaises(PermissionDenied):
			park_discard(request_id=crid, terminal_id=TERM, opening_entry=self.oe, park_id=a["park_id"])
		self.as_(OWNER)
		with self.assertRaises(TerminalNotRegistered):
			park_discard(request_id=crid, terminal_id="T-ELSEWHERE", opening_entry=self.oe, park_id=a["park_id"])
		self.assertTrue(park_discard(request_id=crid, terminal_id=TERM, opening_entry=self.oe, park_id=a["park_id"])["replayed"])


class TestParkSerialReservation(TestPark):
	def setUp(self):
		self.addCleanup(self._discard_open)

	def _discard_open(self):
		"""Each test here leaves no open bill: the inherited TestPark tests expect an empty shift."""
		frappe.db.rollback()
		frappe.db.sql("update `tabDayBox Parked Bill` set status='discarded' where terminal_id=%s and status='parked'", (TERM,))
		frappe.db.commit()

	def test_two_parked_bills_cannot_hold_one_serial(self):
		cart = {"lines": [{"item_code": "DBX-0009", "qty": 1, "serial_nos": ["DBX-PK-SN-1"]}]}
		self.mk(cart=cart)
		with self.assertRaises(ValidationFailed) as cm:
			self.mk(cart=cart)
		self.assertEqual((cm.exception.details["reason"], cm.exception.details["serial_no"]), ("serial_reserved", "DBX-PK-SN-1"))

	def test_concurrent_parks_of_one_serial_exactly_one_wins(self):
		"""Two tills park the same serial at the same moment: the per-serial lock makes check and insert one step."""
		from daybox_adapter.api.park import park
		from daybox_adapter.tests.p3_support import code_of, run_together

		sn = f"DBX-PK-RACE-{uid()[:8]}"
		cart = {"lines": [{"item_code": "DBX-0009", "qty": 1, "serial_nos": [sn]}]}

		def go():
			return park(request_id=uid(), terminal_id=TERM, opening_entry=self.oe, cart=cart)

		for _ in range(3):
			res = run_together([(OWNER, go), (OWNER, go)])
			self.assertEqual(sorted(code_of(r) for r in res), ["ValidationFailed", "ok"], res)
			err = next(r[1] for r in res if r[0] == "err")
			self.assertEqual(err.details["reason"], "serial_reserved")
			frappe.db.rollback()
			self.assertEqual(frappe.db.count("DayBox Parked Bill", {"terminal_id": TERM, "status": "parked",
				"payload": ["like", f"%{sn}%"]}), 1)
			frappe.db.sql("update `tabDayBox Parked Bill` set status='discarded' where terminal_id=%s and payload like %s",
				(TERM, f"%{sn}%"))
			frappe.db.commit()

	def test_exclude_park_ids_only_trusts_the_callers_own_bills(self):
		from daybox_adapter.api import cartbuild

		sn = f"DBX-PK-EX-{uid()[:8]}"
		b = self.mk(cart={"lines": [{"item_code": "DBX-0009", "qty": 1, "serial_nos": [sn]}]})
		self.as_(OWNER)
		self.assertEqual(cartbuild.reserved_serials([sn], TERM, [b["park_id"]]), {})  # own bill, own terminal and shift
		self.assertIn(sn, cartbuild.reserved_serials([sn], "T-ELSEWHERE", [b["park_id"]]))  # another terminal: not trusted
		self.as_(OTHER)
		self.assertIn(sn, cartbuild.reserved_serials([sn], TERM, [b["park_id"]]))  # another cashier: not trusted
		self.as_(OWNER)
		self.assertIn(sn, cartbuild.reserved_serials([sn], TERM, ["PK-not-a-bill"]))

	def test_like_wildcards_in_a_serial_match_only_themselves(self):
		from daybox_adapter.api import cartbuild

		self.assertEqual(cartbuild._like_escape('A%_\\"'), 'A\\%\\_\\\\"')
		sn = f"DBX-PK-W{uid()[:6]}"
		self.mk(cart={"lines": [{"item_code": "DBX-0009", "qty": 1, "serial_nos": [sn]}]})
		self.as_(OWNER)
		self.assertEqual(cartbuild.reserved_serials([sn[:-2] + "__", sn[:-3] + "%"], None), {})
		self.assertIn(sn, cartbuild.reserved_serials([sn], None))
