# SPDX-License-Identifier: GPL-3.0-only
"""bill_void spends exactly one single-use supervisor approval and leaves a durable audit row.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_void
"""

from daybox_adapter.tests.support import C1, C2, SUP, conf_override, uid
from daybox_adapter.tests.test_phase6 import TERM, Base6, events


class TestVoidApproval(Base6):
	LH = "sha256:" + "ab" * 32

	def void(self, rid, amount=9000, token=None, lines_hash=None):
		from daybox_adapter.api import bill_void

		self.as_(C2)
		return bill_void(request_id=rid, terminal_id=TERM, opening_entry=self.oe, amount_minor=amount, lines_hash=lines_hash or self.LH,
			reason_code="wrong_item", supervisor_token=token)

	def tok(self, rid, action="bill_void", amount=9000, lines_hash=None):
		return self.approve(C2, action, rid, SUP, {"amount_minor": amount, "lines_hash": lines_hash or self.LH, "opening_entry": self.oe})

	def test_a_supplied_token_is_spent_once_even_below_the_threshold(self):
		rid = uid()
		t = self.tok(rid)
		out = self.void(rid, token=t)
		self.assertEqual((out["voided"], out["approved_by"]), (True, SUP))
		self.assertTrue(self.row(t)["used_at"])
		self.assertEqual(len(events("supervisor.approval_used", request_id=rid)), 1)
		rows = events("bill.void", request_id=rid)
		self.assertEqual((len(rows), rows[0].approver), (1, SUP))
		self.assertTrue(self.void(rid, token=t)["replayed"])  # replay: same row, token not spent again
		self.assertEqual(len(events("supervisor.approval_used", request_id=rid)), 1)

	def test_reuse_and_wrong_bindings_are_refused(self):
		from daybox_adapter.api.errors import SupervisorTokenInvalid

		rid = uid()
		t = self.tok(rid)
		self.void(rid, token=t)
		e = self.error_of(self.void, uid(), token=t)
		self.assertEqual((type(e), e.details["reason"]), (SupervisorTokenInvalid, "used"))
		rid2 = uid()
		for kw, field in ((dict(amount=8999), "amount_minor"), (dict(lines_hash="sha256:" + "cd" * 32), "payload_hash")):
			e = self.error_of(self.void, rid2, token=self.tok(rid2), **kw)
			self.assertEqual((type(e), e.details["field"]), (SupervisorTokenInvalid, field))
		e = self.error_of(self.void, rid2, token=self.tok(uid()))  # bound to another bill (request)
		self.assertEqual(e.details["reason"], "request_id")
		self.assertFalse(events("bill.void", request_id=rid2))

	def test_above_threshold_without_token_needs_a_supervisor(self):
		from daybox_adapter.api.errors import SupervisorRequired

		with conf_override(daybox_void_approval_over_minor=5000):
			e = self.error_of(self.void, uid())
			self.assertIsInstance(e, SupervisorRequired)

	def test_replay_is_bound_to_payload_scope_and_user(self):
		import json

		from daybox_adapter.api.errors import IdempotencyKeyReused, PermissionDenied, TerminalNotRegistered

		rid = uid()
		self.void(rid)
		row = events("bill.void", request_id=rid)[0]
		self.assertEqual(row.user, C2)  # the acting user, not only the shift owner
		d = json.loads(row.details)
		self.assertEqual((d["shift_user"], bool(d["payload_hash"])), (C2, True))
		self.assertTrue(self.void(rid)["replayed"])
		for kw in (dict(lines_hash="sha256:" + "cd" * 32), dict(amount=9001)):  # same amount-class is not enough
			self.assertIsInstance(self.error_of(self.void, rid, **kw), IdempotencyKeyReused)
		from daybox_adapter.api import bill_void

		self.as_(C2)
		e = self.error_of(bill_void, request_id=rid, terminal_id="T-OTHER", opening_entry=self.oe, amount_minor=9000,
			lines_hash=self.LH, reason_code="wrong_item")
		self.assertIsInstance(e, TerminalNotRegistered)  # shift/terminal checks run before the replay answer
		self.as_(C1)
		e = self.error_of(bill_void, request_id=rid, terminal_id=TERM, opening_entry=self.oe, amount_minor=9000,
			lines_hash=self.LH, reason_code="wrong_item")
		self.assertIsInstance(e, PermissionDenied)  # another cashier cannot read the replay

	def test_pay_later_is_parsed_strictly(self):
		from daybox_adapter.api.errors import ValidationFailed
		from daybox_adapter.api.sale import _strict_bool

		for v, want in ((True, True), (False, False), (0, False), (1, True), ("false", False), ("0", False), ("true", True), ("1", True), (None, False)):
			self.assertIs(_strict_bool(v, "pay_later"), want, v)
		for bad in ("yes", 2, "", [], {}, 0.5):
			with self.assertRaises(ValidationFailed):
				_strict_bool(bad, "pay_later")
