# SPDX-License-Identifier: GPL-3.0-only
"""CT-07: which attempts block manual approval-code entry. ``python3 -m unittest daybox_adapter.terminals.test_guard``."""

import json
import unittest

from daybox_adapter.terminals.guard import blocking, match_vendor_ref


def att(name, state, terminal="T-9", kind=None, invoice=None):
	ev = {"terminal_id": terminal, **({"kind": kind} if kind else {})}
	return {"name": name, "state": state, "invoice": invoice, "evidence": json.dumps(ev)}


class GuardTest(unittest.TestCase):
	def test_unknown_and_waiting_attempts_block(self):
		self.assertEqual(blocking([att("a", "unknown"), att("b", "sent_to_device")], "T-9"), ["a", "b"])

	def test_resolved_attempts_do_not_block(self):
		rows = [att(n, s) for n, s in (("a", "approved"), ("b", "declined"), ("c", "cancelled"), ("d", "voided"), ("e", "applied"))]
		self.assertEqual(blocking(rows, "T-9"), [])

	def test_a_refused_start_is_declined_so_manual_stays_open(self):
		self.assertEqual(blocking([att("a", "declined")], "T-9"), [])

	def test_refunds_another_till_and_claimed_attempts_do_not_block(self):
		rows = [att("r", "unknown", kind="refund"), att("o", "unknown", terminal="T-2"), att("c", "unknown", invoice="SI-1"),
			att("mine", "unknown")]
		self.assertEqual(blocking(rows, "T-9", claimed_by_this_sale=("mine",)), [])

	def test_no_terminal_in_the_evidence_blocks_conservatively(self):
		self.assertEqual(blocking([{"name": "a", "state": "unknown", "invoice": None, "evidence": "not json"}], "T-9"), ["a"])


def pl(name, state, ref="501", provider="pinelabs_cloud"):
	return {"name": name, "state": state, "evidence": json.dumps({"provider": provider, "vendor_ref": ref})}


class VendorRefTest(unittest.TestCase):
	def test_a_finished_attempt_is_found_so_a_replay_is_a_duplicate_not_an_orphan(self):
		for state in ("approved", "applied", "declined", "cancelled", "unknown", "voided"):
			self.assertEqual(match_vendor_ref([pl("crd-a", state)], "pinelabs_cloud", "501"), "crd-a", state)

	def test_no_attempt_with_the_reference_is_an_orphan(self):
		self.assertIsNone(match_vendor_ref([pl("crd-a", "approved", ref="777")], "pinelabs_cloud", "501"))
		self.assertIsNone(match_vendor_ref([], "pinelabs_cloud", "501"))

	def test_another_providers_reference_is_not_a_match(self):
		self.assertIsNone(match_vendor_ref([pl("crd-a", "approved", provider="ngenius_link")], "pinelabs_cloud", "501"))

	def test_an_open_attempt_wins_and_a_like_hit_in_another_field_is_not_a_match(self):
		rows = [pl("crd-old", "approved"), pl("crd-new", "sent_to_device")]
		self.assertEqual(match_vendor_ref(rows, "pinelabs_cloud", "501"), "crd-new")
		junk = {"name": "crd-x", "state": "approved", "evidence": json.dumps({"provider": "pinelabs_cloud", "vendor_ref": "9501", "note": "501"})}
		self.assertIsNone(match_vendor_ref([junk], "pinelabs_cloud", "501"))


if __name__ == "__main__":
	unittest.main()
