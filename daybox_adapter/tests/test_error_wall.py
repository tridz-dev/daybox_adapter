# SPDX-License-Identifier: GPL-3.0-only
"""Error wall commit semantics, request-lock ordering and serial-lock ordering (review findings 3, 8, 9).

Nothing here commits: ``db.commit`` is replaced by a no-op on the class for the calls that would commit, and every test
rolls back. The threads take named locks only (GET_LOCK), never rows that outlive the test.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_error_wall -v
"""

import threading
import time
import unittest
from unittest import mock

import frappe
import pymysql

from daybox_adapter.api import common
from daybox_adapter.api.errors import DayBoxError, fail
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C2, in_ctx, uid
from daybox_adapter.tests.test_review_fixes import Base


def no_commit():
	return mock.patch.object(type(frappe.local.db), "commit", lambda self, *a, **k: None)


def walled(body):
	return common.api(lambda: body())


class TestWall(unittest.TestCase):
	"""The wall on a stand-in method: which exception, at which stage, leaves as which code."""

	@classmethod
	def setUpClass(cls):
		S.init_site()

	def tearDown(self):
		frappe.db.rollback()

	def outcome(self, body):
		with self.assertRaises(DayBoxError) as cm:
			walled(body)()
		e = cm.exception
		return e.code, e.retryable, (e.details or {}).get("reason")

	def test_malformed_only_while_parsing(self):
		def parse_stage():
			{}["missing"]

		self.assertEqual(self.outcome(parse_stage), ("ValidationFailed", False, "malformed"))

		rid = uid()

		def work_stage():
			with common.request_lock(rid):
				{}["missing"]

		self.assertEqual(self.outcome(work_stage), ("ValidationFailed", False, "internal"))
		self.assertFalse(common.lock_in_use(common.lock_name(rid)))

	def test_a_write_ends_the_parse_stage(self):
		def body():
			frappe.db.sql("update `tabDefaultValue` set defvalue=defvalue where 1=0")
			frappe.db.transaction_writes += 1  # a write that touched no row still counts
			raise TypeError("x")

		self.assertEqual(self.outcome(body), ("ValidationFailed", False, "internal"))

	def test_unexpected_is_logged_and_not_retryable(self):
		def body():
			raise RuntimeError("boom /home/secret")

		with mock.patch.object(frappe, "log_error") as log:
			code = self.outcome(body)
		self.assertEqual(code, ("ValidationFailed", False, "internal"))
		self.assertTrue(log.called)

	def test_transient_db_errors_stay_retryable(self):
		for exc in (pymysql.err.OperationalError(2013, "Lost connection"), pymysql.err.OperationalError(2006, "gone away"),
				pymysql.err.InterfaceError(0, "")):
			with self.subTest(exc=exc.args):
				self.assertEqual(self.outcome(lambda exc=exc: (_ for _ in ()).throw(exc)), ("Unavailable", True, "db"))
		# a non-transient OperationalError (bad field) is a bug, not a retry
		self.assertEqual(self.outcome(lambda: (_ for _ in ()).throw(pymysql.err.OperationalError(1054, "Unknown column"))),
			("ValidationFailed", False, "internal"))

	def test_deadlock_victim_is_rerun_inside_the_adapter(self):
		"""A marked method (submit_sale) is run again on a deadlock, so the till sees success; an unmarked one, or a marked
		one still losing after DEADLOCK_RETRIES reruns, leaves as the retryable Unavailable (5-till load test, 2026-12-23)."""
		from frappe.exceptions import QueryDeadlockError

		calls = []

		def flaky(fails):
			def body():
				calls.append(1)
				if len(calls) <= fails:
					raise QueryDeadlockError("Deadlock found when trying to get lock")
				return "ok"
			return body

		self.assertEqual(common.api(common.retry_deadlock(flaky(1)))(), "ok")
		self.assertEqual(len(calls), 2)
		calls.clear()
		self.assertEqual(common.api(common.retry_deadlock(flaky(common.DEADLOCK_RETRIES)))(), "ok")
		calls.clear()
		with self.assertRaises(DayBoxError) as cm:
			common.api(common.retry_deadlock(flaky(common.DEADLOCK_RETRIES + 1)))()
		self.assertEqual((cm.exception.code, (cm.exception.details or {}).get("reason")), ("Unavailable", "lock"))
		self.assertEqual(len(calls), common.DEADLOCK_RETRIES + 1)
		calls.clear()
		self.assertEqual(self.outcome(flaky(1)), ("Unavailable", True, "lock"))  # unmarked: no rerun
		self.assertEqual(len(calls), 1)
		from daybox_adapter.api import sale

		self.assertTrue(getattr(sale.submit_sale, "daybox_retry_deadlock", False))

	def test_exception_after_commit_is_replayable_not_a_refusal(self):
		for exc in (RuntimeError("after-commit hook"), KeyError("k"), frappe.ValidationError("hook said no"),
				frappe.PermissionError("p")):
			def body(exc=exc):
				frappe.db.commit()
				raise exc

			with self.subTest(exc=type(exc).__name__), no_commit():
				self.assertEqual(self.outcome(body), ("Unavailable", True, "committed"))

	def test_commit_inside_a_refusal_handler_does_not_count(self):
		def body():
			try:
				raise RuntimeError("refused")
			except RuntimeError:
				frappe.db.commit()  # records the attempt, as returns does after a refusal
				raise

		with no_commit():
			self.assertEqual(self.outcome(body), ("ValidationFailed", False, "internal"))

	def test_daybox_error_after_commit_is_unchanged_and_commit_is_restored(self):
		def body():
			frappe.db.commit()
			fail("ShiftNotOpen", "x")

		with no_commit():
			self.assertEqual(self.outcome(body)[0], "ShiftNotOpen")
		self.assertNotIn("commit", frappe.local.db.__dict__)


class TestPaymentCommitSemantics(Base):
	"""payment_attempt_report commits and then builds its answer: a failure there is a replay, before it a refusal."""

	def report(self, aid, state="created"):
		from daybox_adapter.api import payment_attempt_report

		return payment_attempt_report(attempt={"attempt_id": aid, "state": state, "mode_of_payment": "Card", "amount_minor": 10000},
			opening_entry=self.oe)

	def test_before_and_after_commit(self):
		from daybox_adapter.api import payment

		self.as_(C2)
		aid = "att-" + uid()[:12]
		with no_commit(), mock.patch.object(payment.common, "open_shift_for_caller", side_effect=RuntimeError("before")):
			with self.assertRaises(DayBoxError) as cm:
				self.report(aid)
		self.assertEqual((cm.exception.code, cm.exception.retryable, cm.exception.details["reason"]), ("ValidationFailed", False, "internal"))
		self.assertFalse(frappe.db.exists(payment.DT, aid))
		self.as_(C2)
		with no_commit(), mock.patch.object(payment, "attempt_dict", side_effect=RuntimeError("after")):
			with self.assertRaises(DayBoxError) as cm:
				self.report(aid)
		self.assertEqual((cm.exception.code, cm.exception.retryable, cm.exception.details["reason"]), ("Unavailable", True, "committed"))
		frappe.db.rollback()


class TestInTransactionHoldCompensation(unittest.TestCase):
	PROVIDERS = {"txn_ext": {"confirm": "daybox_adapter.tests.stub_ext.confirm", "release": "daybox_adapter.tests.stub_ext.release",
		"mode": "in_transaction"}, "bare_ext": {"confirm": "daybox_adapter.tests.stub_ext.confirm", "mode": "in_transaction"}}

	@classmethod
	def setUpClass(cls):
		S.init_site()

	def tearDown(self):
		frappe.db.rollback()

	def test_a_rolled_back_sale_releases_the_confirmed_holds(self):
		from daybox_adapter.api import extension
		from daybox_adapter.api.errors import ExtensionUnavailable
		from daybox_adapter.tests import stub_ext

		rid = uid()
		inv = frappe.db.get_value("Sales Invoice", {"docstatus": 1}, "name")  # the outbox row links an invoice; nothing is saved
		del stub_ext.RELEASED[:]
		with S.conf_override(daybox_extension_providers=self.PROVIDERS, daybox_extension_policy="providers"):
			frappe.db.rollback()
			with self.assertRaises(ExtensionUnavailable):  # the second hold fails after the first was confirmed
				extension.confirm_holds(rid, [{"hold_id": "good-1", "ext": "txn_ext"}, {"hold_id": "bad-2", "ext": "txn_ext"}], inv)
			frappe.db.rollback()  # what the wall does
			self.assertEqual(stub_ext.RELEASED, [("good-1", rid, inv)])
			# a provider without release: logged for an operator
			with mock.patch.object(frappe, "log_error") as log:
				extension.confirm_holds(rid, [{"hold_id": "good-3", "ext": "bare_ext"}], inv)
				frappe.db.rollback()
			self.assertTrue(log.called)
			self.assertEqual(len(stub_ext.RELEASED), 1)
			# a commit drops the compensation
			extension.confirm_holds(uid(), [{"hold_id": "good-4", "ext": "txn_ext"}], inv)
			frappe.db.after_rollback.reset()  # stands for COMMIT, which resets it (no state is committed here)
			frappe.db.rollback()
			self.assertEqual(len(stub_ext.RELEASED), 1)


class TestRequestLockOrder(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()

	def tearDown(self):
		frappe.db.rollback()

	def test_rollback_happens_before_the_lock_is_released(self):
		seen = []
		real_release = common.release_lock

		def spy(name):
			seen.append(frappe.db.transaction_writes)
			return real_release(name)

		rid = uid()
		with mock.patch.object(common, "release_lock", spy), self.assertRaises(RuntimeError):
			with common.request_lock(rid):
				frappe.db.sql("update `tabDefaultValue` set defvalue=defvalue where 1=0")
				frappe.db.transaction_writes += 1
				raise RuntimeError("x")
		self.assertEqual(seen, [0])

	def test_concurrent_replay_does_not_wait_on_the_failed_attempt(self):
		"""A takes the request lock, inserts the request's unique row, fails, and dawdles after releasing the lock. B, the replay,
		takes the lock and inserts the same key at once: it must not wait on A's uncommitted row (B's lock wait is 2 s)."""
		from daybox_adapter.api import extension

		rid, res, released = uid(), {}, threading.Event()
		key = f"{rid}:h"
		real_release = common.release_lock

		def slow_release(name):
			real_release(name)
			if threading.current_thread().name == "A":
				released.set()
				time.sleep(4)

		def row():
			d = frappe.new_doc(extension.DT)
			d.update({"commit_key": key, "request_id": rid, "hold_id": "h", "provider": "x", "status": "Pending"})
			d.flags.ignore_permissions = True
			d.insert()

		def a():
			threading.current_thread().name = "A"
			with common.request_lock(rid):
				row()
				raise RuntimeError("A fails")

		def b():
			released.wait(10)
			frappe.db.sql("set session innodb_lock_wait_timeout = 2")
			with common.request_lock(rid):
				row()
				ok = frappe.db.exists(extension.DT, key)
			frappe.db.rollback()
			return ok

		with mock.patch.object(common, "release_lock", slow_release):
			ta, tb = in_ctx("Administrator", a, res, "a"), in_ctx("Administrator", b, res, "b")
			ta.join(30)
			tb.join(30)
		self.assertEqual(res["a"][0], "err")
		self.assertEqual(res["b"][0], "ok", res["b"])
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists(extension.DT, key))

	def test_request_id_columns_are_unique(self):
		for dt in ("Sales Invoice", "POS Opening Entry", "POS Closing Entry", "Customer"):
			with self.subTest(dt=dt):
				self.assertTrue(frappe.db.sql(f"show index from `tab{dt}` where Column_name='daybox_request_id' and Non_unique=0"),
					f"{dt}.daybox_request_id has no UNIQUE index")


class TestSerialLocks(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()

	def tearDown(self):
		frappe.db.rollback()

	def test_check_lines_locks_every_serial_once(self):
		from daybox_adapter.api import cartbuild
		from daybox_adapter.api.errors import ItemNotFound

		lines = [{"item_code": "NOPE-1", "qty": 1, "serial_nos": ["SN-B", "SN-A"]}, {"item_code": "NOPE-2", "qty": 1, "serial_nos": ["SN-0"]}]
		with mock.patch.object(cartbuild, "lock_serials") as ls, self.assertRaises(ItemNotFound):
			cartbuild.check_lines(lines, frappe._dict(warehouse=None), False, lock=True)
		self.assertEqual(ls.call_count, 1)
		self.assertEqual(sorted(ls.call_args.args[0]), ["SN-0", "SN-A", "SN-B"])

	def test_opposite_orders_do_not_deadlock(self):
		"""Two requests with the same two serials in opposite line order: one waits for the other, neither deadlocks."""
		from daybox_adapter.api import cartbuild

		a, b, res, go = f"SN-{uid()[:8]}", f"SN-{uid()[:8]}", {}, threading.Barrier(2)

		def run(order):
			def fn():
				go.wait(10)
				cartbuild.lock_serials(order, timeout=3)
				time.sleep(0.5)
				frappe.db.rollback()  # releases them
				return True

			return fn

		t1, t2 = in_ctx("Administrator", run([a, b]), res, 1), in_ctx("Administrator", run([b, a]), res, 2)
		t1.join(30)
		t2.join(30)
		self.assertEqual((res[1][0], res[2][0]), ("ok", "ok"), res)

	def test_a_user_lock_deadlock_is_serial_busy(self):
		"""Out-of-order acquisition (two calls per request, the old per-line path) closes a wait cycle: the server's deadlock
		answer is ``serial_busy``, not a generic Unavailable."""
		from daybox_adapter.api import cartbuild

		a, b, res = f"SN-{uid()[:8]}", f"SN-{uid()[:8]}", {}
		have = threading.Barrier(2)

		def run(first, second):
			def fn():
				cartbuild.lock_serials([first], timeout=3)
				have.wait(10)
				try:
					cartbuild.lock_serials([second], timeout=4)
					return "got"
				finally:
					frappe.db.rollback()

			return fn

		t1, t2 = in_ctx("Administrator", run(a, b), res, 1), in_ctx("Administrator", run(b, a), res, 2)
		t1.join(30)
		t2.join(30)
		outs = [r for r in res.values()]
		errs = [e for k, e in outs if k == "err"]
		self.assertTrue(errs, outs)
		for e in errs:
			self.assertIsInstance(e, DayBoxError, repr(e))
			self.assertEqual((e.code, e.details.get("reason")), ("ValidationFailed", "serial_busy"))


if __name__ == "__main__":
	unittest.main()
