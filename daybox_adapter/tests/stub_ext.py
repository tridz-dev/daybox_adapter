# SPDX-License-Identifier: GPL-3.0-only
"""Stub extension provider for the hold-confirmation tests."""

CALLS = []


def confirm(hold_id, request_id, invoice):
	if hold_id.startswith("bad"):
		raise RuntimeError("provider is down")
	CALLS.append((hold_id, request_id, invoice))


def slow(hold_id, request_id, invoice):
	"""A provider that does not answer: the sale's hard timeout must end it."""
	import time

	time.sleep(8)
	CALLS.append((hold_id, request_id, invoice))


RELEASED = []


def release(hold_id, request_id, invoice):
	"""Takes back a confirmation of a sale that rolled back (review finding 3)."""
	RELEASED.append((hold_id, request_id, invoice))
