# SPDX-License-Identifier: GPL-3.0-only
"""OI-92: under ``developer_mode = 1`` the bench log line Frappe writes for a failed request (``log_error_snapshot`` ->
``frappe.logger(with_more_info=True)`` -> ``SiteContextFilter`` appends ``Form Dict: sanitized_dict(form_dict)``) keeps
no PIN, payment reference or till key, also for errors raised before any adapter method runs: a bad API key
(``validate_auth``), an unknown method, a wrong HTTP verb.

The request is served in-process the way ``frappe.app.application`` serves it: the form dict as ``make_form_dict``
builds it, the site's ``before_request`` hooks (the adapter's guard among them), then the failing step and Frappe's
``handle_exception``. The lines are captured from the logger's own handlers (their ``emit``), formatted as they would be
written to ``logs/frappe.log``. A control run without the adapter's filter shows the leak the test guards against.

    cd ~/frappe/benches/cmp && PYTHONPATH=<adapter copy> env/bin/python -m unittest daybox_adapter.tests.test_oi92_request_log
"""

import json
import os
import unittest
from contextlib import contextmanager
from unittest import mock

import frappe

from daybox_adapter.api import logscrub
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import conf_override

# distinctive values: none can occur in a log by chance
PIN, SUP_PIN, TILL_KEY, UTR, REF = "64029175", "81734092", "tk_oi92_Zq7Wm3Lp9Xv2", "UTROI92Q7734012", "APOI92X5"
SECRETS = (PIN, SUP_PIN, TILL_KEY, UTR, REF)
BODY = {"pin": PIN, "supervisor_pin": SUP_PIN, "till_key": TILL_KEY, "terminal_id": "TOI92",
	"tenders": json.dumps([{"mode_of_payment": "UPI", "utr": UTR, "reference_no": REF}])}


class TestOI92RequestLog(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()

	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	# ---- helpers -------------------------------------------------------------------------------

	@contextmanager
	def captured(self):
		"""Every line the request logger's handlers would write, formatted, after their filters ran."""
		out = []
		patches = []
		for h in logscrub._request_logger().handlers:
			p = mock.patch.object(h, "emit", side_effect=lambda r, h=h: out.append(h.format(r)))
			p.start()
			patches.append(p)
		try:
			yield out
		finally:
			for p in patches:
				p.stop()

	@contextmanager
	def unguarded(self):
		"""The logger as Frappe leaves it: the adapter's filter taken off (and put back afterwards)."""
		taken = []
		for h in logscrub._request_logger().handlers:
			for f in list(h.filters):
				if getattr(f, "daybox_oi92", False):
					h.removeFilter(f)
					taken.append((h, f))
		try:
			yield
		finally:
			for h, f in taken:
				h.addFilter(f)

	def serve(self, path, verb="POST", headers=None, run_hooks=True):
		"""``application``'s order: the form dict, the before_request hooks, the failing step, ``handle_exception``. Returns
		the exception Frappe handled."""
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		from frappe.app import handle_exception, make_form_dict

		kw = {"path": path, "method": verb, "base_url": f"http://{S.SITE}", "headers": {"Accept": "application/json", **(headers or {})}}
		if verb == "POST":
			kw["json"] = BODY
		else:
			kw["query_string"] = BODY
		loc = frappe.local
		saved = (getattr(loc, "request", None), loc.form_dict)
		loc.request = Request(EnvironBuilder(**kw).get_environ())
		loc.is_ajax = False
		loc.response = frappe._dict({"docs": []})
		loc.message_log = []
		make_form_dict(loc.request)
		err = None
		try:
			if run_hooks:
				for task in frappe.get_hooks("before_request"):
					frappe.call(task)
			from frappe.auth import validate_auth

			validate_auth()
			if path.startswith("/api/method/"):
				from frappe.api.v1 import handle_rpc_call

				handle_rpc_call(path.removeprefix("/api/method/"))
		except Exception as e:  # noqa: BLE001
			err = e
			handle_exception(e)
		finally:
			frappe.db.rollback()
			loc.request, loc.form_dict = saved
			frappe.set_user("Administrator")
		return err

	def assert_clean(self, lines, tag, line_expected=True):
		text = "\n".join(lines)
		for s in SECRETS:
			self.assertNotIn(s, text, f"{tag}: {s} reached the bench log line")
		if not line_expected and not lines:
			return
		self.assertTrue(lines, f"{tag}: Frappe wrote no log line (the path under test did not run)")
		self.assertIn("Form Dict", text, f"{tag}: the line carries the form dict (masked)")
		for s in SECRETS:
			self.assertNotIn(s, text, f"{tag}: {s} reached the bench log line")
		self.assertIn(logscrub.MASK, text, tag)

	# ---- tests ---------------------------------------------------------------------------------

	def test_the_adapters_guard_is_a_before_request_hook_and_attaches_once(self):
		self.assertIn("daybox_adapter.api.logscrub.guard_request_logs", frappe.get_hooks("before_request", app_name="daybox_adapter"))
		logscrub.guard_request_logs()
		logscrub.guard_request_logs()
		for h in logscrub._request_logger().handlers:
			self.assertEqual(sum(1 for f in h.filters if getattr(f, "daybox_oi92", False)), 1, "one filter per handler")
		self.assertTrue(logscrub.request_logs_guarded())

	def test_errors_before_any_adapter_method_leave_no_secret_in_the_bench_log(self):
		cases = (
			# a bad API key: validate_auth refuses before dispatch (Frappe 16.68 marks it skip_error_log: no line at all)
			("bad key", "/api/method/daybox_adapter.api.session_start", "POST", {"Authorization": "token nokey:nosecret"}),
			# an unknown method: dispatch fails before any adapter code
			("unknown method", "/api/method/daybox_adapter.api.no_such_method_oi92", "POST", None),
			# a wrong verb: health is GET only
			("wrong verb", "/api/method/daybox_adapter.api.health", "POST", None),
			# the PIN in a query string (GET)
			("query string", "/api/method/daybox_adapter.api.no_such_method_oi92", "GET", None),
		)
		with conf_override(developer_mode=1):
			for tag, path, verb, headers in cases:
				with self.subTest(tag), self.captured() as lines:
					err = self.serve(path, verb, headers)
					self.assertIsNotNone(err, f"{tag}: the request failed")
					self.assert_clean(lines, tag, line_expected=tag != "bad key")

	def test_control_without_the_filter_the_line_keeps_the_pin(self):
		"""What OI-92 was: Frappe's own filter leaves ``pin`` and the payment references in the line."""
		with conf_override(developer_mode=1), self.unguarded(), self.captured() as lines:
			self.serve("/api/method/daybox_adapter.api.no_such_method_oi92", run_hooks=False)
		text = "\n".join(lines)
		self.assertIn("Form Dict", text)
		self.assertIn(PIN, text, "the control must show the leak, or the test above proves nothing")

	def test_a_line_that_cannot_be_scrubbed_is_withheld(self):
		logscrub.guard_request_logs()
		with conf_override(developer_mode=1), mock.patch.object(logscrub, "_keys_only", side_effect=RuntimeError("x")), \
			self.captured() as lines:
			self.serve("/api/method/daybox_adapter.api.no_such_method_oi92")
		text = "\n".join(lines)
		self.assertIn(logscrub.LINE_WITHHELD, text)
		for s in SECRETS:
			self.assertNotIn(s, text)

	def test_other_lines_of_the_request_logger_are_masked_too(self):
		"""A line with arguments and a traceback, written while a request that carries a PIN is served."""
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		logscrub.guard_request_logs()
		loc = frappe.local
		saved = (getattr(loc, "request", None), loc.form_dict)
		loc.request = Request(EnvironBuilder(path="/api/method/x", method="POST", json=BODY).get_environ())
		loc.form_dict = frappe._dict(BODY)
		try:
			with self.captured() as lines:
				try:
					raise ValueError(f"bad pin {PIN}")
				except ValueError:
					logscrub._request_logger().error("Could not take error snapshot: %s", f"pin={PIN}", exc_info=True)
		finally:
			loc.request, loc.form_dict = saved
		text = "\n".join(lines)
		self.assertTrue(lines)
		for s in SECRETS:
			self.assertNotIn(s, text)

	def test_health_says_when_the_bench_log_is_not_guarded(self):
		from daybox_adapter.api.session import log_problems

		logscrub.guard_request_logs()
		with conf_override(developer_mode=1):
			kinds = [w["kind"] for w in log_problems()]
			self.assertIn("developer_mode", kinds)
			self.assertNotIn("request_log_unguarded", kinds)
			with self.unguarded():
				self.assertFalse(logscrub.request_logs_guarded())
				self.assertIn("request_log_unguarded", [w["kind"] for w in log_problems()])
		with conf_override(developer_mode=0), self.unguarded():
			self.assertEqual([w["kind"] for w in log_problems() if w["kind"] in ("developer_mode", "request_log_unguarded")], [])


if __name__ == "__main__":
	os.environ.setdefault("DAYBOX_SITE", S.SITE)
	unittest.main()
