# SPDX-License-Identifier: GPL-3.0-only
"""An in-memory toy card-terminal provider, used by the template's tests. It has the same ``post``/``get``/``delete``
signatures as ``daybox_adapter.terminals.base.Http`` and a ``script`` method that sets how the next payment behaves, so every
conformance scenario runs without a network or credentials. A real connector's tests replay recorded vendor answers instead
(``daybox_adapter.terminals.testing.Recorded``).

Toy API (all JSON, ``X-Api-Key`` header):

    POST /v1/payments               {"ref", "amount_minor", "currency"}   -> 201 {"id", "state"}   (id == ref: replays are safe)
    GET  /v1/payments/{id}                                                -> {"id", "state", "paid_minor", "auth", "rrn", "tid", "card"}
    POST /v1/payments/{id}/cancel                                         -> 202 {"ok": true}
    POST /v1/payments/{id}/refund   {"ref", "amount_minor"}               -> 201 {"id", "state"}
    POST /v1/payments/{id}/void     {"ref"}                               -> 200 {"id", "state"} or 409 when already settled
    GET  /v1/batch?currency=AED                                           -> {"batch", "count", "total_minor", "closed"}
    GET  /v1/ping                                                         -> {"ok": true}

Payment ``state`` is one of ``pending``, ``approved``, ``declined``, ``cancelled``.
Callbacks carry ``X-Signature: hex(hmac_sha256(webhook_secret, body))`` and body ``{"event", "id", "state"}``.
"""

from __future__ import annotations

import hashlib
import hmac
import json

from daybox_adapter.terminals.base import TransportError

SCENARIOS = ("approve", "decline", "lost_reply", "cancel_race", "late_approval", "wrong_amount", "refund", "void", "batch_total")


def sign(secret: str, body: bytes) -> str:
	return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class FakeProvider:
	def __init__(self, api_key="test-key"):
		self.api_key = api_key
		self.payments: dict = {}
		self.mode = "approve"
		self.calls: list = []
		self.batch = {"batch": "B-001", "count": 0, "total_minor": 0, "closed": False}

	def script(self, scenario: str):
		if scenario not in SCENARIOS:
			raise ValueError(scenario)
		self.mode = scenario
		if scenario == "batch_total":
			self.batch.update(count=3, total_minor=45000)
		return self

	# ---- transport ---------------------------------------------------------------------------------------------------
	def post(self, url, headers=None, body=None):
		return self._route("POST", url, headers, body)

	def get(self, url, headers=None):
		return self._route("GET", url, headers, None)

	def delete(self, url, headers=None):
		return self._route("DELETE", url, headers, None)

	def _route(self, method, url, headers, body):
		self.calls.append((method, url, headers, body))
		if (headers or {}).get("X-Api-Key") != self.api_key:
			return 401, {"error": "bad key"}
		path = url.split("/v1", 1)[1]
		parts = [p for p in path.split("?")[0].split("/") if p]
		if parts == ["ping"]:
			return 200, {"ok": True}
		if parts == ["batch"]:
			return 200, dict(self.batch)
		if parts[:1] != ["payments"]:
			return 404, {"error": "no route"}
		if method == "POST" and len(parts) == 1:
			return self._create(body or {})
		p = self.payments.get(parts[1]) if len(parts) > 1 else None
		if p is None:
			return 404, {"error": "unknown payment"}
		if method == "GET":
			return self._read(p)
		action = parts[2] if len(parts) > 2 else ""
		return getattr(self, f"_{action}", lambda *_: (404, {"error": "no route"}))(p, body or {})

	# ---- behaviour ---------------------------------------------------------------------------------------------------
	def _create(self, body):
		ref = body["ref"]
		if ref not in self.payments:  # a repeated ref is the same payment, never a second charge
			self.payments[ref] = {"id": ref, "state": "pending", "amount": body["amount_minor"], "paid": body["amount_minor"],
				"reads": 0, "mode": self.mode, "cancelled": False, "refunds": {}, "voided": False}
			if self.mode == "wrong_amount":
				self.payments[ref]["paid"] = body["amount_minor"] - 100
			if self.mode == "lost_reply":
				raise TransportError("connection reset after the request was sent")
		return 201, {"id": ref, "state": "pending"}

	def _read(self, p):
		p["reads"] += 1
		mode, reads = p["mode"], p["reads"]
		if mode == "decline":
			p["state"] = "declined" if reads >= 2 else "pending"
		elif mode == "cancel_race":
			p["state"] = "approved"  # the card was tapped in the same second the cancel went in
		elif mode == "late_approval":
			if not p["cancelled"]:
				p["state"] = "pending"
			elif not p.get("seen_cancelled"):
				p["seen_cancelled"], p["state"] = True, "cancelled"
			else:
				p["state"] = "approved"  # the card was tapped after the provider had already said "cancelled"
		else:
			p["state"] = "approved" if reads >= 2 or mode in ("refund", "void", "batch_total") else "pending"
		out = {"id": p["id"], "state": p["state"]}
		if p["state"] == "approved":
			out.update({"paid_minor": p["paid"], "auth": "A" + p["id"][-5:], "rrn": "R" + p["id"][-8:], "tid": "TID0001", "card": "************4242"})
		return 200, out

	def _cancel(self, p, body):
		p["cancelled"] = True
		return 202, {"ok": True}

	def _refund(self, p, body):
		rid = body["ref"]
		p["refunds"][rid] = {"state": "approved", "amount": body["amount_minor"]}
		return 201, {"id": rid, "state": "approved"}

	def _void(self, p, body):
		if self.batch["closed"]:
			return 409, {"error": "settled"}
		p["voided"] = True
		return 200, {"id": body.get("ref", p["id"]), "state": "approved"}

	def webhook(self, secret: str, event: str, payment_id: str, state: str):
		"""A signed callback, as ``(headers, body)``."""
		body = json.dumps({"event": event, "id": payment_id, "state": state}).encode()
		return {"X-Signature": sign(secret, body)}, body
