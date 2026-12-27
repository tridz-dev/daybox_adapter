# SPDX-License-Identifier: GPL-3.0-only
"""Lane FA: one money write per till at a time and a 5 s lock wait (threat model T-DS1, T-DS2; OPEN_ITEMS OI-03,
BETA_RELEASE_CHECKLIST S-01).

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh <adapter copy> fa test_fa_money_guard

The guard runs on HTTP calls only (there the session user is the till's own device user); these tests switch it on with
``frappe.local.daybox_test_guard`` and hold the competing locks from a second database connection. Own shift (cashier 2 on
the P2 profile, closed at the end by ``Base``); every sale here either commits on that shift or is refused before any write.
"""

import time

import frappe
import pymysql

from daybox_adapter.api import common
from daybox_adapter.api.errors import DuplicateInFlight, Unavailable
from daybox_adapter.tests.support import C2, conf_override, line, sale, uid
from daybox_adapter.tests.test_review_fixes import Base

ITEM = "DBX-0011"  # 100.00


class TestMoneyGuard(Base):
	def setUp(self):
		frappe.local.daybox_test_guard = True
		self.addCleanup(lambda: setattr(frappe.local, "daybox_test_guard", False))
		self.addCleanup(frappe.db.rollback)
		self.other = pymysql.connect(host=frappe.conf.get("db_host") or "127.0.0.1", port=int(frappe.conf.get("db_port") or 3306),
			user=frappe.conf.db_name, password=frappe.conf.db_password, database=frappe.conf.db_name, autocommit=False)
		self.addCleanup(self.other.close)

	def hold(self, name):
		cur = self.other.cursor()
		cur.execute("select get_lock(%s, 0)", (name,))
		self.assertEqual(cur.fetchone()[0], 1, name)

	def free(self, name):
		cur = self.other.cursor()
		cur.execute("select release_lock(%s)", (name,))

	def kw(self, rid=None):
		return sale(rid or uid(), self.oe, [line(ITEM)], [{"mode_of_payment": "Cash", "amount_minor": 10000}], 10000)

	def submit(self, kw):
		from daybox_adapter.api import submit_sale

		return submit_sale(**kw)

	def used(self, name):
		return frappe.db.sql("select is_used_lock(%s)", (name,))[0][0]

	def test_a_second_money_write_of_the_same_till_is_terminal_busy_and_writes_nothing(self):
		self.as_(C2)
		term = common.terminal_lock_name(frappe.session.user)
		self.hold(term)  # another money write of this till is running
		kw = self.kw()
		try:
			with self.assertRaises(Unavailable) as cm:
				self.submit(kw)
			self.assertEqual(cm.exception.details["reason"], "terminal_busy")
			self.assertTrue(cm.exception.retryable)
			self.assertIsNone(self.used(common.lock_name(kw["request_id"])))  # its request lock went with the refusal
			self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))
		finally:
			self.free(term)
		out = self.submit(kw)  # the same request again once the till is free: it goes through once
		self.assertFalse(out["replayed"])
		self.assertEqual(frappe.db.count("Sales Invoice", {"daybox_request_id": kw["request_id"]}), 1)
		self.assertIsNone(self.used(term))
		self.assertIsNone(self.used(common.lock_name(kw["request_id"])))

	def test_the_same_request_still_running_stays_duplicate_in_flight(self):
		self.as_(C2)
		kw = self.kw()
		name = common.lock_name(kw["request_id"])
		self.hold(name)
		try:
			with self.assertRaises(DuplicateInFlight):
				self.submit(kw)
			self.assertIsNone(self.used(common.terminal_lock_name(frappe.session.user)))  # never taken
		finally:
			self.free(name)

	def test_a_read_and_another_till_are_not_held_up(self):
		from daybox_adapter.api import xreport

		self.as_(C2)
		self.hold(common.terminal_lock_name("till-someone-else"))
		self.hold(common.terminal_lock_name(frappe.session.user))
		try:
			self.assertIn("meta", xreport(opening_entry=self.oe))  # not a money write
		finally:
			self.free(common.terminal_lock_name(frappe.session.user))
		self.assertFalse(self.submit(self.kw())["replayed"])  # another till's lock is not this till's
		self.free(common.terminal_lock_name("till-someone-else"))

	def test_switched_off_by_config_and_never_on_in_process_calls(self):
		self.as_(C2)
		term = common.terminal_lock_name(frappe.session.user)
		self.hold(term)
		try:
			with conf_override(daybox_terminal_concurrency=0):
				self.assertFalse(self.submit(self.kw())["replayed"])
			frappe.local.daybox_test_guard = False  # bench console, harness, the older suites
			self.assertFalse(self.submit(self.kw())["replayed"])
		finally:
			self.free(term)

	def test_a_money_write_waits_at_most_the_lock_wait_then_answers_unavailable(self):
		"""T-DS2: the Bin row of the item is held by another connection; the sale gives its web worker back after the
		configured wait (2 s here, 5 s by default) with the retryable Unavailable, and the session value is put back."""
		self.as_(C2)
		before = frappe.db.sql("select @@session.innodb_lock_wait_timeout")[0][0]
		wh = frappe.db.get_value("POS Profile", frappe.db.get_value("POS Opening Entry", self.oe, "pos_profile"), "warehouse")
		cur = self.other.cursor()
		cur.execute("select name from `tabBin` where item_code=%s and warehouse=%s for update", (ITEM, wh))
		self.assertTrue(cur.fetchall(), "the test item has a Bin row in the profile warehouse")
		kw = self.kw()
		t0 = time.monotonic()
		try:
			with conf_override(daybox_money_lock_wait_s=2), self.assertRaises(Unavailable) as cm:
				self.submit(kw)
		finally:
			self.other.rollback()
		took = time.monotonic() - t0
		self.assertEqual(cm.exception.details["reason"], "lock")
		self.assertGreaterEqual(took, 1.5)
		self.assertLess(took, 15, "the 50 s server default was used")
		self.assertEqual(frappe.db.sql("select @@session.innodb_lock_wait_timeout")[0][0], before)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))
		self.assertIsNone(self.used(common.terminal_lock_name(frappe.session.user)))
		self.assertFalse(self.submit(kw)["replayed"])  # the retry of the same request goes through once the row is free

	def test_the_default_lock_wait_is_five_seconds_during_the_call(self):
		def wait():
			return frappe.db.sql("select @@session.innodb_lock_wait_timeout")[0][0]

		frappe.db.sql("set session innodb_lock_wait_timeout = 50")
		with conf_override(daybox_money_lock_wait_s=None):
			with common.money_write_guard("cash_movement"):
				self.assertEqual(wait(), 5)
			self.assertEqual(wait(), 50)
			with common.money_write_guard("xreport"):  # not a money write: untouched
				self.assertEqual(wait(), 50)
			with conf_override(daybox_money_lock_wait_s=0), common.money_write_guard("submit_sale"):
				self.assertEqual(wait(), 50)  # 0 keeps the server's value
