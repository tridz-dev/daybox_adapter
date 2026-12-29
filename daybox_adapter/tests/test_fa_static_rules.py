# SPDX-License-Identifier: GPL-3.0-only
"""Lane FA: code rules of the adapter that a grep can hold (OPEN_ITEMS OI-57). No site needed:

    python -m unittest daybox_adapter.tests.test_fa_static_rules

The error wall's commit tracker (``common.api``) sees ``frappe.db.commit()`` only. A raw ``frappe.db.sql("commit")`` in an
endpoint would commit without the wall knowing, and a later failure would then be reported as a clean refusal instead of
``Unavailable reason=committed`` (replay to read the outcome). The one raw transaction statement allowed is
``common.begin_read_committed`` (rollback of an empty transaction, then a READ COMMITTED start, right after the request lock).

No SQL in an endpoint dates with the database clock (``curdate()``, ``now()``, ``current_date``...): MariaDB runs in its
own time zone (UTC on the test server) while ERPNext writes dates and times in the site's (System Settings, Asia/Kolkata), so
for 5.5 hours a night an Item Price valid from today was not found. Pass ``nowdate()`` / ``now_datetime()`` instead.
"""

import pathlib
import re
import unittest

API = pathlib.Path(__file__).resolve().parent.parent / "api"
RAW_TXN = re.compile(r"""\bsql\(\s*[fr]?["']\s*(commit|start\s+transaction|begin|rollback|set\s+autocommit)\b""", re.I)
ALLOWED = {("common.py", "rollback"), ("common.py", "start transaction")}
DB_CLOCK = re.compile(r"\b(curdate|current_date|current_timestamp|now|sysdate|utc_date|utc_timestamp)\s*\(\s*\)", re.I)


class TestStaticRules(unittest.TestCase):
	def test_no_endpoint_commits_or_opens_a_transaction_behind_the_wall(self):
		found = []
		for p in sorted(API.glob("*.py")):
			for n, text in enumerate(p.read_text().splitlines(), 1):
				m = RAW_TXN.search(text)
				if m and (p.name, re.sub(r"\s+", " ", m.group(1).lower())) not in ALLOWED:
					found.append(f"{p.name}:{n}: {text.strip()}")
		self.assertEqual(found, [], "use frappe.db.commit() / frappe.db.rollback() so the error wall sees the commit")

	def test_the_allowed_raw_statements_are_only_in_begin_read_committed(self):
		src = (API / "common.py").read_text()
		body = src.split("def begin_read_committed", 1)[1].split("\ndef ", 1)[0]
		outside = src.replace(body, "")
		self.assertIn('frappe.db.sql("start transaction")', body)
		self.assertNotRegex(outside, r"""sql\(\s*["'](rollback|start transaction)""")

	def test_no_sql_dates_with_the_database_clock(self):
		found = []
		for p in sorted(API.glob("*.py")):
			for n, text in enumerate(p.read_text().splitlines(), 1):
				code = text.split("#", 1)[0]
				for m in DB_CLOCK.finditer(code):
					if not re.search(r"[\w.]$", code[: m.start()]):  # frappe.utils.now(), datetime.now(): Python, not SQL
						found.append(f"{p.name}:{n}: {text.strip()}")
		self.assertEqual(found, [], "date with the site's clock: pass nowdate() / now_datetime() as a parameter")

	def test_the_clock_rule_catches_sql_but_not_python(self):
		code = '"and valid_from <= curdate()"'
		m = DB_CLOCK.search(code)
		self.assertTrue(m and not re.search(r"[\w.]$", code[: m.start()]))
		for py in ("frappe.utils.now()", "datetime.now()", "time.time()", "nowdate()"):
			m = DB_CLOCK.search(py)
			self.assertTrue(m is None or re.search(r"[\w.]$", py[: m.start()]), py)

	def test_the_rule_catches_a_raw_commit(self):
		self.assertTrue(RAW_TXN.search('frappe.db.sql("commit")'))
		self.assertTrue(RAW_TXN.search("frappe.db.sql( 'COMMIT' )"))
		self.assertFalse(RAW_TXN.search("frappe.db.commit()"))
		self.assertFalse(RAW_TXN.search('frappe.db.sql("select commit_id from x")'))


if __name__ == "__main__":
	unittest.main()
