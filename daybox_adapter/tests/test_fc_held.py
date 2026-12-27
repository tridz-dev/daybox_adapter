# SPDX-License-Identifier: GPL-3.0-only
"""Lane FC: a supervisor discards or moves a held bill of another person's shift (the forced close of G12 met held bills
it could only carry over).

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_fc_held

``park.held_review`` lists another person's held bills with their value; ``park.held_discard`` throws one away and
``park.held_transfer`` moves one to the supervisor's own till (same POS Profile). Both are supervisor-only, need the
supervisor's own PIN and a reason, are keyed by ``request_id`` and audited. Uses the named-cashier fixtures of
``test_b2_cashiers`` and removes everything it makes."""

import frappe

from daybox_adapter.api import enrol as E
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import uid
from daybox_adapter.tests.test_b2_cashiers import CA, CB, MGR, PINS, PWD, SUP2, SUPV
from daybox_adapter.tests import test_f2_security as F2M
from daybox_adapter.tests.test_g12_cross_till import TestG12CrossTill as G12

AUD = F2M.AUD
CART = {"lines": [{"line_id": "l1", "item_code": "DBX-0011", "qty": 2, "list_rate_minor": 10000},
	{"line_id": "l2", "item_code": "DBX-0011", "qty": 1, "list_rate_minor": 2500, "discount_amount_minor": 500}]}
VALUE = 2 * 10000 + 2500 - 500


class TestFCHeld(F2M.F2):
	roster = G12.roster

	def second_till_on(self, pr):
		"""Another till on the POS Profile ``pr`` (a counter with two tills)."""
		tid = "TB" + uid()[:6]
		self.tids.append(tid)
		frappe.set_user("Guest")
		tok = E.start(usr=MGR, pwd=PWD)["enrol_token"]
		rid = uid()
		minted = E.mint_till_key(enrol_token=tok, terminal_id=tid, pos_profile=pr["pos_profile"], request_id=rid)
		self.rids.add(rid)
		frappe.db.commit()
		return minted

	def held_shift(self, a, pa, cashier=CA):
		"""``cashier`` opens a shift on till A and holds a bill. Returns (opening entry, park id)."""
		from daybox_adapter.api import park

		self.sign_in(a, pa, cashier)
		oe = self.open_shift(a, pa)["opening_entry"]
		self.at(a)
		p = park(request_id=uid(), terminal_id=a["terminal_id"], opening_entry=oe, cart=CART, note="table 4")
		frappe.db.commit()
		return oe, p["park_id"]

	def act(self, op, b, oe, park_id, rid=None, pin=None, reason="Customer left without paying"):
		self.at(b)
		return op(request_id=rid or uid(), terminal_id=b["terminal_id"], opening_entry=oe, park_id=park_id, reason=reason,
			supervisor_pin=PINS[SUPV] if pin is None else pin)

	def status(self, park_id):
		return frappe.db.get_value("DayBox Parked Bill", park_id, ["status", "terminal_id", "opening_entry", "closed_by"], as_dict=True)

	def prepare_count(self, b, oe):
		from daybox_adapter.api import shift_close_abort, shift_close_prepare

		self.at(b)
		n = shift_close_prepare(opening_entry=oe)["parked_count"]
		self.at(b)
		shift_close_abort(opening_entry=oe)
		frappe.db.commit()
		return n

	def test_a_supervisor_on_another_till_reviews_and_discards_a_held_bill_with_their_pin_and_a_reason(self):
		from daybox_adapter.api import held_discard, held_review

		(a, pa), (b, pb) = self.two_tills()
		oe, pid = self.held_shift(a, pa)
		self.sign_in(b, pb, SUPV)
		self.at(b)
		r = held_review(opening_entry=oe, terminal_id=b["terminal_id"])
		frappe.db.commit()
		self.assertEqual((r["shift_cashier"], r["shift_terminal"]), (CA, a["terminal_id"]))
		self.assertEqual([(x["park_id"], x["value_minor"], x["line_count"], x["cashier"], x["note"]) for x in r["parked"]],
			[(pid, VALUE, 2, CA, "table 4")])
		self.assertEqual(len(r["parked"][0]["cart"]["lines"]), 2)
		self.assertEqual(self.prepare_count(b, oe), 1)
		# a wrong PIN changes nothing and is counted like any wrong PIN
		self.refused("AuthFailed", self.act, op=held_discard, b=b, oe=oe, park_id=pid, pin="000000")
		self.assertEqual(self.status(pid).status, "parked")
		self.assertTrue(frappe.db.exists(AUD, {"event": "auth.pin_failed", "user": SUPV, "terminal_id": b["terminal_id"],
			"details": ["like", "%held_discard%"]}))
		e = self.refused("ValidationFailed", self.act, op=held_discard, b=b, oe=oe, park_id=pid, reason="  ")
		self.assertEqual(e.details["reason"], "reason")
		rid = uid()
		out = self.act(held_discard, b, oe, pid, rid=rid)
		frappe.db.commit()
		self.assertEqual((out["action"], out["park_id"], out["value_minor"], out["replayed"]), ("discard", pid, VALUE, False))
		st = self.status(pid)
		self.assertEqual((st.status, st.closed_by, st.terminal_id), ("discarded", SUPV, a["terminal_id"]))
		ev = frappe.get_all(AUD, filters={"event": "park.supervisor_discard", "request_id": rid},
			fields=["terminal_id", "approver", "amount_minor", "opening_entry", "details"])
		self.assertEqual(len(ev), 1)
		self.assertEqual((ev[0].terminal_id, ev[0].approver, ev[0].amount_minor, ev[0].opening_entry), (b["terminal_id"], SUPV, VALUE, oe))
		d = frappe.parse_json(ev[0].details)
		self.assertEqual((d["reason"], d["bill_cashier"], d["shift_terminal"], d["line_count"], d["value_minor"]),
			("Customer left without paying", CA, a["terminal_id"], 2, VALUE))
		self.assertEqual(d["lines"], [{"item_code": "DBX-0011", "qty": 2}, {"item_code": "DBX-0011", "qty": 1}])
		# the replay answers the first result (the PIN is typed again); the key for another bill is refused
		self.assertTrue(self.act(held_discard, b, oe, pid, rid=rid)["replayed"])
		self.refused("IdempotencyKeyReused", self.act, op=held_discard, b=b, oe=oe, park_id="PK-" + uid(), rid=rid)
		self.refused("ValidationFailed", self.act, op=held_discard, b=b, oe=oe, park_id=pid)  # already discarded
		# nothing holds the close any more
		self.assertEqual(self.prepare_count(b, oe), 0)

	def test_a_cashier_cannot_review_discard_or_move_another_persons_held_bills(self):
		from daybox_adapter.api import held_discard, held_review, held_transfer

		(a, pa), (b, pb) = self.two_tills()
		oe, pid = self.held_shift(a, pa)
		self.sign_in(b, pb, CB)
		self.at(b)
		e = self.refused("PermissionDenied", held_review, opening_entry=oe, terminal_id=b["terminal_id"])
		self.assertEqual(e.details["reason"], "supervisor_only")
		for fn in (held_discard, held_transfer):
			self.at(b)
			e = self.refused("PermissionDenied", fn, request_id=uid(), terminal_id=b["terminal_id"], opening_entry=oe, park_id=pid,
				reason="x", supervisor_pin=PINS[CB])
			self.assertEqual(e.details["reason"], "supervisor_only")
		self.assertEqual(self.status(pid).status, "parked")

	def test_a_supervisor_not_on_the_shifts_profile_cannot_touch_its_held_bills(self):
		from daybox_adapter.api import held_discard, held_review

		(a, pa), (b, pb) = self.two_tills()
		oe, pid = self.held_shift(a, pa)
		frappe.db.delete("POS Profile User", {"parent": pa["pos_profile"], "user": SUP2})
		frappe.clear_document_cache("POS Profile", pa["pos_profile"])
		self.roster(pb["pos_profile"], SUP2)  # SUP2 works on till B's profile only
		self.sign_in(b, pb, SUP2)
		self.at(b)
		e = self.refused("PermissionDenied", held_review, opening_entry=oe, terminal_id=b["terminal_id"])
		self.assertEqual(e.details["reason"], "profile_scope")
		self.at(b)
		e = self.refused("PermissionDenied", held_discard, request_id=uid(), terminal_id=b["terminal_id"], opening_entry=oe,
			park_id=pid, reason="x", supervisor_pin=PINS[SUP2])
		self.assertEqual(e.details["reason"], "profile_scope")
		self.assertEqual(self.status(pid).status, "parked")

	def test_a_supervisors_own_held_bills_are_not_this_path(self):
		from daybox_adapter.api import held_review

		(a, pa), _ = self.two_tills()
		oe, pid = self.held_shift(a, pa, cashier=SUPV)
		self.at(a)
		e = self.refused("ValidationFailed", held_review, opening_entry=oe, terminal_id=a["terminal_id"])
		self.assertEqual(e.details["reason"], "own_shift")

	def test_a_held_bill_moves_to_the_supervisors_till_of_the_same_profile_and_the_next_shift_there_takes_it(self):
		from daybox_adapter.api import held_transfer, park_list, recall

		(a, pa), _ = self.two_tills()
		a2 = self.second_till_on(pa)
		oe, pid = self.held_shift(a, pa)
		self.sign_in(a2, pa, SUPV)
		rid = uid()
		out = self.act(held_transfer, a2, oe, pid, rid=rid, reason="Customer is at this till")
		frappe.db.commit()
		self.assertEqual((out["action"], out["to_terminal"], out["value_minor"]), ("transfer", a2["terminal_id"], VALUE))
		st = self.status(pid)
		self.assertEqual((st.status, st.terminal_id, st.opening_entry), ("parked", a2["terminal_id"], oe))
		d = frappe.parse_json(frappe.db.get_value(AUD, {"event": "park.supervisor_transfer", "request_id": rid}, "details"))
		self.assertEqual((d["to_terminal"], d["shift_terminal"], d["bill_cashier"]), (a2["terminal_id"], a["terminal_id"], CA))
		self.assertTrue(self.act(held_transfer, a2, oe, pid, rid=rid)["replayed"])
		# the forgotten shift no longer holds it (its close goes on) ...
		self.assertEqual(self.prepare_count(a2, oe), 0)
		# ... so the supervisor closes it (one open shift per POS Profile: the counter's next shift opens after that) ...
		from daybox_adapter.api import shift_close

		self.at(a2)
		shift_close(opening_entry=oe, request_id=uid(), counts=[{"mode_of_payment": "Cash", "counted_minor": 5000}],
			checklist=S.checklist_done("close"))
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("POS Opening Entry", oe, "status"), "Closed")
		# ... and the supervisor's own shift on the second till lists the bill and recalls it
		own = self.open_shift(a2, pa)["opening_entry"]
		self.at(a2)
		listed = park_list(terminal_id=a2["terminal_id"], opening_entry=own)["parked"]
		frappe.db.commit()
		self.assertEqual([x["park_id"] for x in listed], [pid])
		self.assertEqual(self.status(pid).opening_entry, own)
		self.assertTrue(frappe.db.exists(AUD, {"event": "shift.carry_over_adopted", "opening_entry": own, "details": ["like", f"%{pid}%"]}))
		self.at(a2)
		got = recall(request_id=uid(), terminal_id=a2["terminal_id"], opening_entry=own, park_id=pid)
		frappe.db.commit()
		self.assertEqual(len(got["cart"]["lines"]), 2)

	def test_a_held_bill_never_moves_to_a_till_of_another_profile_nor_to_its_own_till(self):
		from daybox_adapter.api import held_transfer

		(a, pa), (b, pb) = self.two_tills()  # two counters: a profile each
		oe, pid = self.held_shift(a, pa)
		self.sign_in(b, pb, SUPV)
		e = self.refused("ValidationFailed", self.act, op=held_transfer, b=b, oe=oe, park_id=pid)
		self.assertEqual(e.details["reason"], "other_profile")
		self.sign_in(a, pa, SUPV)  # the supervisor on the shift's own till
		e = self.refused("ValidationFailed", self.act, op=held_transfer, b=a, oe=oe, park_id=pid)
		self.assertEqual(e.details["reason"], "same_till")
		st = self.status(pid)
		self.assertEqual((st.status, st.terminal_id), ("parked", a["terminal_id"]))


for _n in dir(F2M.F2):  # the b2 and f2 tests are run by their own modules
	if _n.startswith("test") and _n not in TestFCHeld.__dict__:
		setattr(TestFCHeld, _n, None)
