# SPDX-License-Identifier: GPL-3.0-only
"""Integration live check through the running adapter (gunicorn on DAYBOX_BASE, default port 8662): the bootstrap keys the
till maps into its tenant features (invoice fields, write-off limit, pay later, UPI QR, customer display) are on the wire.

    flock ~/locks/dbxr-pos.lock bash -c 'DAYBOX_BASE=http://127.0.0.1:8662 bash ~/integ-run.sh ~/daybox-adapter-src int test_integration_http'
"""

import json
import os
import unittest

import frappe

from daybox_adapter.tests import test_phase4_http as H
from daybox_adapter.tests.p4_support import P4A

H.BASE = os.environ.get("DAYBOX_BASE", "http://127.0.0.1:8662")
TERM = "T-INT"


class TestTenantKeysOverHttp(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		H.TestSessionOverHttp.setUpClass()

	def tearDown(self):
		frappe.db.rollback()
		H.SESSION["token"] = None

	def test_bootstrap_carries_the_tenant_keys(self):
		H.start_session(TERM, P4A)
		r = H.post("bootstrap", {"terminal_id": TERM, "pos_profile": P4A})
		self.assertEqual(r.status_code, 200, r.text[:400])
		s = r.json()["message"]["settings"]
		self.assertEqual(s["extensions"], [])
		self.assertIsInstance(s["invoice_fields"], list)
		for f in s["invoice_fields"]:
			self.assertTrue({"fieldname", "label", "fieldtype", "reqd", "read_only"} <= set(f), f)
		self.assertIsInstance(s["write_off_limit_minor"], int)
		self.assertIsInstance(s["partial_payment_allowed"], bool)
		self.assertEqual(set(s["upi"]), {"enabled", "payee"})
		self.assertIsInstance(s["upi"]["enabled"], bool)
		vpa = frappe.conf.get("daybox_upi_vpa")
		if vpa:
			self.assertNotIn(vpa, json.dumps(s), "the payee VPA stays on the server")
		self.assertIsInstance(s["customer_display"], bool)
