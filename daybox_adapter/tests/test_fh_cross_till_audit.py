# SPDX-License-Identifier: GPL-3.0-only
"""Lane F-H: the cross-till audit of a supervisor's forced close is not written on every poll.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_fh_cross_till_audit

F-C saw about 20 ``shift.cross_till`` rows for one forced close: the till's shift poll (``shift_status``) and the figures
(``xreport``) each wrote one, committed, every few seconds. A read is now audited once per supervisor, till, shift and read
inside ``CROSS_TILL_AUDIT_EVERY_S``; every write (``shift_close_prepare``, ``shift_close_abort``, ``shift_close``) is still
audited each time. Uses the fixtures of ``test_g12_cross_till`` and removes everything it makes."""

import frappe

from daybox_adapter.api import identity
from daybox_adapter.tests.test_b2_cashiers import SUPV
from daybox_adapter.tests.test_g12_cross_till import AUD, TestG12CrossTill as G12


class TestFHCrossTillAudit(G12):
	def rows(self, oe, action):
		got = frappe.get_all(AUD, filters={"event": "shift.cross_till", "opening_entry": oe, "user": SUPV}, fields=["details"])
		return [r for r in got if frappe.parse_json(r.details or "{}").get("action") == action]

	def test_a_polled_read_is_audited_once_per_window_and_a_write_every_time(self):
		from daybox_adapter.api import shift_close_abort, shift_close_prepare, shift_status, xreport

		a, pa, b, pb, oe = self.forgotten_shift()
		self.roster(pa["pos_profile"], SUPV)
		for _ in range(6):  # the till's poll during the close
			self.at(b)
			self.assertIn("shift", shift_status(opening_entry=oe))
			self.at(b)
			xreport(opening_entry=oe)
		self.assertEqual(len(self.rows(oe, "shift_status")), 1, "one row for six polls")
		self.assertEqual(len(self.rows(oe, "xreport")), 1)
		for _ in range(2):
			self.at(b)
			shift_close_prepare(opening_entry=oe)
			self.at(b)
			shift_close_abort(opening_entry=oe)
		self.assertEqual(len(self.rows(oe, "shift_close_prepare")), 2, "every write is audited")
		self.assertEqual(len(self.rows(oe, "shift_close_abort")), 2)
		# the window passed (its key gone): the next poll is audited again
		frappe.cache.delete_value(f"daybox:cross_till:{SUPV}:{b['terminal_id']}:{oe}:shift_status")
		self.at(b)
		shift_status(opening_entry=oe)
		self.assertEqual(len(self.rows(oe, "shift_status")), 2)
		self.assertIn("shift_status", identity.CROSS_TILL_POLLS)
		self.assertNotIn("shift_close", identity.CROSS_TILL_POLLS)
