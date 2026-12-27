# SPDX-License-Identifier: GPL-3.0-only
"""Lane C live check through the running adapter (gunicorn on DAYBOX_BASE, default port 8662): bootstrap carries the
checklist and the journal flag, a shift opens with one float row per profile mode, shift_status by opening entry, the
parked-bill count of shift_close_prepare, close with the checklist, then the Z report, its reprint count and the list of
past closes, and shift_status of the closed entry.

    flock ~/locks/dbxr-pos.lock bash -c 'DAYBOX_BASE=http://127.0.0.1:8662 bash ~/integ-run.sh ~/daybox-adapter-src lanec test_shift_lifecycle_http'
"""

import os
import unittest
import uuid

import frappe

from daybox_adapter.tests import support as S
from daybox_adapter.tests import test_phase4_http as H
from daybox_adapter.tests.p4_support import P4A

H.BASE = os.environ.get("DAYBOX_BASE", "http://127.0.0.1:8662")
TERM = "T-LCH"


def ok(r):
	assert r.status_code == 200, (r.status_code, r.text[:400])
	return r.json()["message"]



def _done(boot, phase):
	"""The live site's checklist items of ``phase`` answered done: the server reads site_config, which live lanes toggle."""
	return [{"id": c["id"], "done": True} for c in boot["settings"]["shift_checklist"] if c["phase"] == phase]

class TestShiftLifecycleHttp(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		H.TestSessionOverHttp.setUpClass()  # profile access for the HTTP user, no foreign open shift touched

	def tearDown(self):
		frappe.db.rollback()
		oe = frappe.db.get_value("POS Opening Entry", {"user": H.USER, "status": "Open", "docstatus": 1, "daybox_terminal_id": TERM}, "name")
		if oe:
			S.close_shift(oe)
			frappe.db.commit()
		H.SESSION["token"] = None

	def test_open_status_close_z_report_over_http(self):
		H.start_session(TERM, P4A)
		boot = ok(H.post("bootstrap", {"terminal_id": TERM, "pos_profile": P4A}))
		self.assertIsInstance(boot["settings"]["shift_checklist"], list)
		self.assertIn("posts_journal", boot["settings"]["cash_movement"])
		modes = boot["modes"]
		cash_mode = next(m["mode_of_payment"] for m in modes if m["is_cash"])
		rows = [{"mode_of_payment": m["mode_of_payment"], "amount_minor": 5000 if m["mode_of_payment"] == cash_mode else 0} for m in modes]
		shift = ok(H.post("shift_open", {"terminal_id": TERM, "pos_profile": P4A, "request_id": str(uuid.uuid4()), "balance_details": rows,
			"checklist": _done(boot, "open")}))["shift"]
		oe = shift["opening_entry"]
		self.assertEqual(len(shift["opening_balances"]), len(modes), "one opening row per profile mode")
		self.assertFalse(shift["stale"])
		st = ok(H.post("shift_status", {"opening_entry": oe}))["shift"]
		self.assertEqual((st["status"], st["opening_entry"]), ("Open", oe))
		prep = ok(H.post("shift_close_prepare", {"opening_entry": oe}))
		self.assertEqual(prep["parked_count"], 0)
		frappe.db.rollback()
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"])} for e in S.expected_rows(oe)]
		close = ok(H.post("shift_close", {"opening_entry": oe, "request_id": str(uuid.uuid4()), "counts": counts,
			"checklist": _done(boot, "close")}))
		ce = close["closing_entry"]
		# the close revoked the session: a new one reads the report
		H.start_session(TERM, P4A)
		z1 = ok(H.post("z_report", {"closing_entry": ce, "terminal_id": TERM, "print": True}))
		z2 = ok(H.post("z_report", {"closing_entry": ce, "terminal_id": TERM, "print": True}))
		self.assertEqual((z1["report"], z1["closing_entry"], z1["opening_entry"]), ("Z", ce, oe))
		self.assertEqual((z1["print_count"], z2["print_count"]), (0, 1), "the second print is a reprint")
		self.assertTrue(z1["rows"] and all("difference_minor" in r for r in z1["rows"]))
		self.assertIn(ce, [c["closing_entry"] for c in ok(H.post("closing_list", {"terminal_id": TERM, "limit": 5}))["closings"]])
		self.assertEqual(ok(H.post("shift_status", {"opening_entry": oe}))["shift"]["status"], "Closed")


if __name__ == "__main__":
	unittest.main()
