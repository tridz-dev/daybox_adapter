# SPDX-License-Identifier: GPL-3.0-only
"""Lane FA, U1-2: the one-open-shift-per-person index (R2-07) on a site that holds two open shifts of one person.

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh <adapter copy> fa test_fa_open_shift_guard

The real ``tabPOS Opening Entry`` keeps its index: the cases run on a copy of its structure (``CREATE TABLE ... LIKE``, so the
virtual column and the index come along; the index is dropped on the copy), filled with three rows of one made-up person
(two open, one closed). The copy and the Error Log rows this test writes are removed at the end.
"""

import unittest
from unittest import mock

import frappe

from daybox_adapter.patches import add_open_shift_user_guard as G
from daybox_adapter.tests import support as S

COPY = "tabDBX FA Guard Probe"
WHO = "fa.guard.person@example.test"


class TestOpenShiftGuard(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		frappe.db.sql_ddl(f"drop table if exists `{COPY}`")
		frappe.db.sql_ddl(f"create table `{COPY}` like `{G.TABLE}`")

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		frappe.db.sql_ddl(f"drop table if exists `{COPY}`")
		frappe.db.sql("delete from `tabError Log` where method = 'daybox_adapter open shift guard skipped' and error like %s",
			(f"%{WHO}%",))
		frappe.db.commit()
		frappe.cache.delete_value(f"daybox_open_shift_guard_try:{COPY}")

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.cache.delete_value(f"daybox_open_shift_guard_try:{COPY}")
		if G.present(COPY):
			frappe.db.sql_ddl(f"alter table `{COPY}` drop index `{G.COLUMN}`")
		frappe.db.sql(f"delete from `{COPY}`")
		for name, status in (("FA-OE-1", "Open"), ("FA-OE-2", "Open"), ("FA-OE-3", "Closed")):
			frappe.db.sql(f"insert into `{COPY}` (name, `user`, status, docstatus, pos_profile) values (%s, %s, %s, 1, 'FA Counter')",
				(name, WHO, status))
		frappe.db.commit()

	def warnings(self, force=True):
		return G.health_warnings(COPY, force=force)

	def test_the_patch_skips_loudly_naming_the_shifts_and_the_fix(self):
		self.assertEqual(G.apply(COPY), "skipped_duplicates")
		frappe.db.commit()
		row = frappe.get_all("Error Log", filters={"method": "daybox_adapter open shift guard skipped", "error": ["like", f"%{WHO}%"]},
			fields=["error"], order_by="creation desc", limit=1)
		self.assertTrue(row, "an Error Log row names the person")
		self.assertIn("FA-OE-1", row[0].error)
		self.assertIn("FA-OE-2", row[0].error)
		self.assertNotIn("FA-OE-3", row[0].error)
		self.assertIn("add_open_shift_user_guard.apply", row[0].error)
		self.assertFalse(G.present(COPY))

	def test_health_reports_the_missing_guard_without_a_log_row_a_minute(self):
		before = frappe.db.count("Error Log", {"method": "daybox_adapter open shift guard skipped"})
		w = self.warnings()
		self.assertEqual(len(w), 1)
		self.assertEqual(w[0]["kind"], "open_shift_guard")
		self.assertEqual([s["name"] for s in w[0]["duplicates"][0]["shifts"]], ["FA-OE-1", "FA-OE-2"])
		self.assertEqual(w[0]["duplicates"][0]["user"], WHO)
		self.assertIn("close or cancel", w[0]["fix"])
		self.assertEqual(frappe.db.count("Error Log", {"method": "daybox_adapter open shift guard skipped"}), before)
		# within the retry window: still reported, no new attempt (apply is not called)
		with mock.patch.object(G, "apply", side_effect=AssertionError("retried inside the window")):
			self.assertEqual(self.warnings(force=False)[0]["kind"], "open_shift_guard")

	def test_the_index_comes_back_once_the_extra_shift_is_closed(self):
		self.assertTrue(self.warnings())
		frappe.db.sql(f"update `{COPY}` set status='Closed' where name='FA-OE-2'")
		frappe.db.commit()
		self.assertEqual(self.warnings(), [], "the re-attempt added the index")
		self.assertTrue(G.present(COPY))
		self.assertEqual(G.apply(COPY), "present")
		with self.assertRaises(Exception) as cm:  # the guard holds: a second open entry of the person is refused
			frappe.db.sql(f"insert into `{COPY}` (name, `user`, status, docstatus) values ('FA-OE-4', %s, 'Open', 1)", (WHO,))
		self.assertIn(G.COLUMN, str(cm.exception))
		frappe.db.rollback()

	def test_health_and_every_migrate_carry_it(self):
		from daybox_adapter.api import common, session

		real = G.health_warnings
		with mock.patch.object(G, "health_warnings", lambda: real(COPY, force=True)):
			h = session.health()
		self.assertIn("open_shift_guard", [w["kind"] for w in h["config_warnings"]])
		calls = []
		with mock.patch.object(G, "apply", lambda *a, **k: calls.append(a) or "present"):
			common.ensure_indexes()
		self.assertEqual(calls, [()], "after_migrate (ensure_indexes) tries the guard again")


if __name__ == "__main__":
	unittest.main()
