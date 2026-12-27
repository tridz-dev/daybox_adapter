# SPDX-License-Identifier: GPL-3.0-only
"""Open problems of the adapter lane (parity matrix 06): request lock order of the sale, approved payments no bill
claimed at close and in the X report, closed accounting period.

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh ~/daybox-adapter-src op test_open_problems

Own shift (cashier 2 on the P2 profile, closed at the end), own attempts (``att-op-*``, resolved ``not_charged`` through
``payment_attempt_resolve`` before the close). The accounting period lives only inside a transaction that is rolled back.
"""

import threading
import time
from unittest import mock

import frappe
from frappe.utils import add_days, nowdate

from daybox_adapter.api import common
from daybox_adapter.api.errors import PaymentAttemptUnknown, ValidationFailed
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import return_kw
from daybox_adapter.tests.support import C2, SUP, in_ctx, line, sale, uid
from daybox_adapter.tests.test_review_fixes import Base

ITEM = "DBX-0011"  # 100.00


class TestOpenProblems(Base):
	def setUp(self):
		self.addCleanup(self._drop_periods)
		self.addCleanup(frappe.db.rollback)

	@staticmethod
	def _drop_periods():
		"""Backstop: a period the call committed by mistake is removed at once (it would close the day for every lane)."""
		frappe.db.rollback()
		frappe.db.sql("delete from `tabClosed Document` where parent like 'DBX-OP-%%'")
		frappe.db.sql("delete from `tabAccounting Period` where name like 'DBX-OP-%%'")
		frappe.db.commit()

	def cash(self, minor):
		return [{"mode_of_payment": "Cash", "amount_minor": minor}]

	# ---- item 2: submit_sale rolls back before it releases its request lock --------------------------------------
	def test_sale_rolls_back_before_the_lock_is_released(self):
		from daybox_adapter.api import sale as sale_mod, submit_sale

		seen, real_release = [], common.release_lock

		def spy(name):
			seen.append(frappe.db.transaction_writes)
			return real_release(name)

		def boom(doc, replayed):
			raise RuntimeError("fails after the invoice is written")

		self.as_(C2)
		kw = sale(uid(), self.oe, [line(ITEM)], self.cash(10000), 10000)
		with mock.patch.object(common, "release_lock", spy), mock.patch.object(sale_mod, "sale_result", boom), \
			self.assertRaises(Exception):
			submit_sale(**kw)
		self.assertEqual(seen, [0], "the failed sale's writes were still open when its lock was released")
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))

	def test_concurrent_replay_does_not_wait_on_the_failed_sale(self):
		"""A fails after inserting the invoice and dawdles once its lock is released; B, the replay of the same request, takes
		the lock and must not wait on A's uncommitted invoice row (B's lock wait is 2 s): it commits the sale."""
		from daybox_adapter.api import sale as sale_mod, submit_sale

		kw = sale(uid(), self.oe, [line(ITEM)], self.cash(10000), 10000)
		res, released = {}, threading.Event()
		real_release, real_result = common.release_lock, sale_mod.sale_result

		def slow_release(name):
			real_release(name)
			if threading.current_thread().name == "A":
				released.set()
				time.sleep(4)

		def result(doc, replayed):
			if threading.current_thread().name == "A":
				raise RuntimeError("A fails after the invoice is written")
			return real_result(doc, replayed)

		def a():
			threading.current_thread().name = "A"
			return submit_sale(**kw)

		def b():
			released.wait(15)
			frappe.db.sql("set session innodb_lock_wait_timeout = 2")
			return submit_sale(**kw)

		with mock.patch.object(common, "release_lock", slow_release), mock.patch.object(sale_mod, "sale_result", result):
			ta, tb = in_ctx(C2, a, res, "a"), in_ctx(C2, b, res, "b")
			ta.join(60)
			tb.join(60)
		self.assertEqual(res["a"][0], "err")
		self.assertEqual(res["b"][0], "ok", res["b"])
		self.assertFalse(res["b"][1]["replayed"])
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sales Invoice", {"daybox_request_id": kw["request_id"]}), 1)

	# ---- items 4 and 6: an approved card payment no bill claimed --------------------------------------------------
	def report(self, aid, state, **kw):
		from daybox_adapter.api import payment_attempt_report

		self.as_(C2)
		return payment_attempt_report(attempt={"attempt_id": aid, "state": state, "mode_of_payment": "Card", "amount_minor": 4200, **kw},
			opening_entry=self.oe)

	def test_unclaimed_approved_card_payment_warns_and_blocks_the_close(self):
		from daybox_adapter.api import payment_attempt_resolve, shift_close, shift_close_abort, shift_close_prepare, xreport

		aid = "att-op-" + uid()[:10]
		self.report(aid, "created")
		self.report(aid, "sent_to_device")
		self.report(aid, "approved", approval_code="AP-OP")
		want = [{"mode_of_payment": "Card", "count": 1, "amount_minor": 4200}]
		self.as_(C2)
		self.assertEqual(xreport(opening_entry=self.oe)["unclaimed_approved"], want)
		prep = shift_close_prepare(opening_entry=self.oe)  # the cashier's blind view carries it too
		self.assertEqual(prep["unclaimed_approved"], want)
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"])} for e in S.expected_rows(self.oe)]
		self.as_(SUP)
		with self.assertRaises(PaymentAttemptUnknown) as cm:
			shift_close(opening_entry=self.oe, request_id=uid(), counts=counts, variance_reason="op")
		self.assertEqual(cm.exception.details["reason"], "approved_unclaimed")
		self.assertEqual(cm.exception.details["unclaimed_approved"], want)
		self.assertEqual(frappe.db.get_value("POS Opening Entry", self.oe, "status"), "Open")
		# the cashier cannot clear it; the supervisor resolves it with evidence, then the close goes through
		self.as_(C2)
		with self.assertRaises(Exception):
			payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence="x")
		self.as_(SUP)
		r = payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence=S.TEST_ATTEMPT_EVIDENCE)
		self.assertEqual(r["state"], "voided")
		self.as_(C2)
		self.assertEqual(xreport(opening_entry=self.oe)["unclaimed_approved"], [])
		shift_close_abort(opening_entry=self.oe)

	def test_an_attempt_used_by_a_sale_is_not_unclaimed(self):
		from daybox_adapter.api import submit_sale, xreport

		aid = "att-op-" + uid()[:10]
		self.report(aid, "created", amount_minor=10000)
		self.report(aid, "sent_to_device", amount_minor=10000)
		self.report(aid, "approved", amount_minor=10000, approval_code="AP-OP2")
		self.as_(C2)
		submit_sale(**sale(uid(), self.oe, [line(ITEM)], [{"mode_of_payment": "Card", "amount_minor": 10000, "attempt_id": aid}], 10000))
		self.as_(C2)
		self.assertEqual(xreport(opening_entry=self.oe)["unclaimed_approved"], [])

	# ---- item 5: closed accounting period -----------------------------------------------------------------------
	def closed_period(self, *doctypes):
		"""An Accounting Period over today, closed for ``doctypes``, written in the open transaction and never committed (the
		sale's own fresh-transaction steps are held off so it runs inside the same transaction; its failure rolls it back)."""
		company = frappe.db.get_value("POS Profile", S.PROFILE, "company")
		name = "DBX-OP-" + uid()[:8]
		frappe.db.sql("insert into `tabAccounting Period` (name, period_name, start_date, end_date, company, disabled, creation, "
			"modified, owner, modified_by, docstatus) values (%s, %s, %s, %s, %s, 0, now(), now(), 'Administrator', 'Administrator', 0)",
			(name, name, add_days(nowdate(), -1), nowdate(), company))
		for i, dt in enumerate(doctypes):
			frappe.db.sql("insert into `tabClosed Document` (name, parent, parenttype, parentfield, idx, document_type, closed, creation, "
				"modified, owner, modified_by, docstatus) values (%s, %s, 'Accounting Period', 'closed_documents', %s, %s, 1, now(), now(), "
				"'Administrator', 'Administrator', 0)", (name + "-" + str(i), name, i + 1, dt))
		return name

	def in_one_transaction(self):
		return mock.patch.multiple(common, begin_read_committed=lambda: None, end_snapshot=lambda: None)

	def assert_refused_cleanly(self, cm, period):
		e = cm.exception
		self.assertIsInstance(e, ValidationFailed)
		self.assertFalse(e.retryable)
		self.assertEqual(e.details.get("native_exc"), "ClosedAccountingPeriod")
		self.assertFalse(frappe.db.exists("Accounting Period", period), "the failed call rolled the transaction back")

	def test_closed_accounting_period_refuses_sale_and_return(self):
		from daybox_adapter.api import submit_return, submit_sale

		self.as_(C2)
		inv = submit_sale(**sale(uid(), self.oe, [line(ITEM)], self.cash(10000), 10000))["invoice"]
		self.as_(C2)
		kw = sale(uid(), self.oe, [line(ITEM)], self.cash(10000), 10000)
		gl_before = frappe.db.count("GL Entry")
		frappe.set_user("Administrator")
		period = self.closed_period("Sales Invoice")
		frappe.set_user(C2)
		with self.in_one_transaction(), self.assertRaises(ValidationFailed) as cm:
			submit_sale(**kw)
		self.assert_refused_cleanly(cm, period)
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}), "no orphan invoice")
		self.assertEqual(frappe.db.count("GL Entry"), gl_before)
		# the return of the earlier sale, in a period closed for it
		rows = [{"row": r.name, "qty": r.qty} for r in frappe.get_doc("Sales Invoice", inv).items]
		rkw = return_kw(self.oe, inv, rows, self.cash(10000), 10000)
		frappe.set_user("Administrator")
		period = self.closed_period("Sales Invoice")
		frappe.set_user(C2)
		with self.in_one_transaction(), self.assertRaises(ValidationFailed) as cm:
			submit_return(**rkw)
		self.assert_refused_cleanly(cm, period)
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": rkw["request_id"]}), "no orphan return")
		self.assertEqual(frappe.db.count("Sales Invoice", {"return_against": inv}), 0)
		# the same requests, once the period is gone, go through: the refusal left nothing behind that blocks a retry
		self.as_(C2)
		self.assertFalse(submit_sale(**kw)["replayed"])
