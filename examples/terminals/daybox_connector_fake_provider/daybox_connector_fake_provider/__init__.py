# SPDX-License-Identifier: GPL-3.0-only
"""Template connector: ``fake_provider``, a complete contract v2 connector for the toy API in ``provider.py``.

Copy this package to start a real one. The pieces to replace are marked ``PROVIDER``: URLs, field names and the state map.
Everything else (error handling, evidence, amount checks) is what the conformance kit expects of every connector:

- a request that may have reached the provider and got no answer is ``unknown``, never ``declined`` (``call`` raises
  ``TransportError`` for a lost connection and for a 5xx; ``start`` and ``status`` turn it into ``unknown``);
- the provider's transaction id is our attempt id, so a replayed ``start`` never charges twice;
- an approval of another amount is ``unknown`` with ``evidence={"review": "amount_mismatch"}``, never ``approved``;
- ``status`` is read-only; ``cancel`` is a request and its answer is never final;
- the connector keeps only the allowed evidence keys and the last four card digits.

Site config ``daybox_card_terminal``::

    {"connector": "fake_provider", "base_url": "https://pay.example", "api_key": "...", "webhook_secret": "..."}
"""

from __future__ import annotations

import hashlib
import hmac
import json

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, BatchTotal, Charge, Connector,
	ConnectorError, Result, TransportError, WebhookEvent, masked)

# PROVIDER: the provider's payment states on our five
STATE_MAP = {"pending": PENDING, "approved": APPROVED, "declined": DECLINED, "cancelled": CANCELLED}


class FakeProviderConnector(Connector):
	name = "fake_provider"
	label = "Fake provider (template)"
	countries = ("AE", "IN")
	can_cancel = True
	can_refund = True
	can_void = True
	has_batch_total = True
	has_webhook = True
	has_ping = True
	contract = 2
	min_contract = 2
	required = ("base_url", "api_key", "webhook_secret")
	secret_keys = ("api_key", "webhook_secret")

	# ---- plumbing ----------------------------------------------------------------------------------------------------
	def _h(self):
		return {"X-Api-Key": self.cfg["api_key"], "Content-Type": "application/json"}  # PROVIDER: its auth header

	def _url(self, path):
		return self.cfg["base_url"].rstrip("/") + "/v1" + path  # PROVIDER: its base path

	def _read(self, ref, data, charge) -> Result:
		"""A provider payment record as a ``Result``."""
		state = STATE_MAP.get(data.get("state"), UNKNOWN)
		if state != APPROVED:
			return Result(state, ref, message=data.get("message"))
		paid = data.get("paid_minor")
		if paid is not None and int(paid) != charge.amount_minor:
			# money moved, but not what the bill asked for: a supervisor decides, the bill is never settled by it
			return Result(UNKNOWN, ref, message=f"paid {paid}, expected {charge.amount_minor}", evidence={"review": "amount_mismatch"})
		ev = {"TID": data.get("tid"), "RRN": data.get("rrn"), "ApprovalCode": data.get("auth"), "MaskedCardNumber": masked(data.get("card"))}
		return Result(APPROVED, ref, approval_code=data.get("auth"), evidence={k: v for k, v in ev.items() if v})

	# ---- contract v1 ---------------------------------------------------------------------------------------------------
	def start(self, charge: Charge) -> Result:
		body = {"ref": charge.attempt_id, "amount_minor": charge.amount_minor, "currency": charge.currency}
		try:
			code, data = self.call("POST", self._url("/payments"), self._h(), body)
		except TransportError as e:
			return Result(UNKNOWN, charge.attempt_id, message=f"no answer: {e}")  # it may have reached the terminal
		if code in (400, 401, 403, 422):  # refused before a payment existed: nothing was charged
			raise ConnectorError(f"{self.label} refused the payment (HTTP {code})")
		if code not in (200, 201):
			return Result(UNKNOWN, charge.attempt_id, message=f"unexpected HTTP {code}")
		return Result(PENDING, data.get("id") or charge.attempt_id, message="sent to the terminal", display={"text": "Tap or insert the card"})

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self.call("GET", self._url(f"/payments/{terminal_ref}"), self._h())
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=f"no answer: {e}")
		if code != 200:
			return Result(UNKNOWN, terminal_ref, message=f"HTTP {code}")
		return self._read(terminal_ref, data, charge)

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			self.call("POST", self._url(f"/payments/{terminal_ref}/cancel"), self._h(), {})
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=f"no answer: {e}")
		return Result(PENDING, terminal_ref, message="cancel requested")  # the final state comes from status

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		try:
			code, data = self.call("POST", self._url(f"/payments/{original_ref}/refund"), self._h(),
				{"ref": charge.attempt_id, "amount_minor": charge.amount_minor})
		except TransportError as e:
			return Result(UNKNOWN, charge.attempt_id, message=f"no answer: {e}")
		if code in (200, 201) and data.get("state") == "approved":
			return Result(APPROVED, data.get("id") or charge.attempt_id, approval_code="R" + charge.attempt_id[-6:], message="refunded")
		return Result(UNKNOWN, charge.attempt_id, message=f"refund HTTP {code}")  # never "declined" on a guess

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		return Result(APPROVED, refund_ref, message="refunded")  # PROVIDER: read the refund record instead

	# ---- contract v2 ---------------------------------------------------------------------------------------------------
	def void(self, charge: Charge, original_ref: str, original: dict) -> Result:
		try:
			code, data = self.call("POST", self._url(f"/payments/{original_ref}/void"), self._h(), {"ref": charge.attempt_id})
		except TransportError as e:
			return Result(UNKNOWN, charge.attempt_id, message=f"no answer: {e}")
		if code == 200 and data.get("state") == "approved":
			return Result(APPROVED, original_ref, message="voided")
		if code == 409:  # settled already: the cashier refunds instead
			return Result(DECLINED, original_ref, message="already settled: refund instead")
		return Result(UNKNOWN, original_ref, message=f"void HTTP {code}")

	def batch_total(self, currency: str, batch_ref: str | None = None) -> BatchTotal:
		code, data = self.call("GET", self._url(f"/batch?currency={currency}"), self._h())  # TransportError propagates: not a zero
		if code != 200:
			raise TransportError(f"batch HTTP {code}")
		return BatchTotal(int(data["count"]), int(data["total_minor"]), currency, data.get("batch"), bool(data.get("closed")))

	def parse_webhook(self, headers: dict, body: bytes) -> WebhookEvent | None:
		given = {k.lower(): v for k, v in (headers or {}).items()}.get("x-signature", "")
		good = hmac.new(self.cfg["webhook_secret"].encode(), body, hashlib.sha256).hexdigest()
		if not hmac.compare_digest(str(given), good):
			raise ConnectorError("webhook signature does not match")
		try:
			data = json.loads(body)
		except ValueError as e:
			raise ConnectorError("webhook body is not JSON") from e
		if data.get("event") != "payment.updated":
			return None
		# a hint only: the adapter confirms it with ``status`` before settling anything
		return WebhookEvent(data["id"], Result(STATE_MAP.get(data.get("state"), UNKNOWN), data["id"]))

	def ping(self) -> dict:
		try:
			code, _ = self.call("GET", self._url("/ping"), self._h())
		except TransportError as e:
			return {"ok": False, "message": f"unreachable: {e}"}
		return {"ok": code == 200, "message": "reachable" if code == 200 else f"HTTP {code}"}
