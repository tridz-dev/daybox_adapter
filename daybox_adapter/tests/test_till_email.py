# SPDX-License-Identifier: GPL-3.0-only
"""The till user's address is a valid email on every site name, also one without a dot (frappe_docker's "frontend")."""
import os
import unittest
from unittest import mock

import frappe
from frappe.utils import validate_email_address

from daybox_adapter.api import enrol as E


class TestTillEmail(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.init(site=os.environ.get("DAYBOX_SITE", "dbxr-pos.localhost"), sites_path="sites")

	@classmethod
	def tearDownClass(cls):
		frappe.destroy()

	def _email(self, site, tid="T1"):
		with mock.patch.object(frappe.local, "site", site, create=True):
			return E._till_email(tid)

	def test_dotted_site_unchanged(self):
		self.assertEqual(self._email("dbxr-pos.localhost"), "till-t1@dbxr-pos.localhost")

	def test_dotless_site_gets_invalid_tld(self):
		self.assertEqual(self._email("frontend"), "till-t1@frontend.invalid")
		self.assertEqual(self._email("My_Shop", "Lane 2"), "till-lane-2@my-shop.invalid")

	def test_every_form_is_a_valid_address(self):
		for site in ("frontend", "demo", "a.b", "erp.myshop.com", "x_y"):
			self.assertTrue(validate_email_address(self._email(site)), site)


if __name__ == "__main__":
	unittest.main()
