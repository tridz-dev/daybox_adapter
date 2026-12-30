# SPDX-License-Identifier: GPL-3.0-only
"""Helpers for connector tests: a recorded vendor transport. Connector packages use it from their own tests."""


class Recorded:
	"""Answers in order; an answer that is an exception class is raised (a lost connection). ``calls`` keeps
	``(method, url, headers, body)`` of every request."""

	def __init__(self, *answers):
		self.answers = list(answers)
		self.calls = []

	def _next(self, method, url, headers, body):
		self.calls.append((method, url, headers, body))
		if not self.answers:
			raise AssertionError(f"unexpected vendor call {method} {url}")
		a = self.answers.pop(0)
		if isinstance(a, type) and issubclass(a, Exception):
			raise a("connection reset")
		return a

	def post(self, url, headers=None, body=None):
		return self._next("POST", url, headers, body)

	def get(self, url, headers=None):
		return self._next("GET", url, headers, None)

	def delete(self, url, headers=None):
		return self._next("DELETE", url, headers, None)

	def put(self, url, headers=None, body=None):
		return self._next("PUT", url, headers, body)
