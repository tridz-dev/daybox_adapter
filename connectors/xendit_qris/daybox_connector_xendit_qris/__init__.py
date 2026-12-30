# SPDX-License-Identifier: GPL-3.0-only
"""Xendit QRIS, Indonesia: a dynamic (fixed amount, single use) QRIS code on the customer display, paid from any QRIS app.

Xendit QR Codes API (``Authorization: Basic base64(<secret key>:)``, ``api-version: 2022-07-31``):

    create  POST https://api.xendit.co/qr_codes {reference_id, type: "DYNAMIC", currency: "IDR", amount, channel_code: "QRIS",
            expires_at?}                                     -> id (qr_...), qr_string, status ACTIVE
    status  GET  https://api.xendit.co/qr_codes/{id}/payments -> data[] with status SUCCEEDED and amount once paid
    test    POST https://api.xendit.co/qr_codes/{id}/payments/simulate   (test keys only)

QRIS is rupiah with no minor unit in use: an amount with sen is refused before anything is sent. Xendit now also offers
the same through ``/v3/payment_requests``; this connector keeps the QR Codes API until the move is needed.

Site config::  {"connector": "xendit_qris", "secret_key": "xnd_development_..."}
"""

from __future__ import annotations

import base64

from daybox_adapter.terminals.base import APPROVED, PENDING, UNKNOWN, Charge, Connector, ConnectorError, Result, TransportError

__version__ = "0.1.0"
API = "https://api.xendit.co"


class XenditQris(Connector):
	name = "xendit_qris"
	label = "QRIS (Xendit)"
	countries = ("ID",)
	shows_qr = True
	required = ("secret_key",)
	secret_keys = ("secret_key",)

	def _h(self, idem=None):
		basic = base64.b64encode(f"{self.cfg['secret_key']}:".encode()).decode()
		h = {"Authorization": f"Basic {basic}", "Content-Type": "application/json", "api-version": "2022-07-31"}
		if idem:
			h["Idempotency-key"] = idem
		return h

	def start(self, charge: Charge) -> Result:
		if charge.currency != "IDR":
			raise ConnectorError(f"QRIS takes IDR, not {charge.currency}")
		if charge.amount_minor % 100:
			raise ConnectorError("QRIS takes whole rupiah")
		body = {"reference_id": charge.attempt_id, "type": "DYNAMIC", "currency": "IDR", "amount": charge.amount_minor // 100,
			"channel_code": "QRIS"}
		try:
			code, data = self.call("POST", f"{API}/qr_codes", self._h(f"daybox-{charge.attempt_id}"), body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"QR not confirmed: {e}")
		if code in (401, 403):
			raise ConnectorError("Xendit refused the secret key")
		if code >= 400 or not data.get("qr_string"):
			raise ConnectorError(f"Xendit refused the QR: {data.get('message') or code}")
		return Result(PENDING, data["id"], message="waiting for the customer to scan", evidence={"reference": data["id"]},
			display={"qr": data["qr_string"], "text": "Scan with any QRIS app"})

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self.call("GET", f"{API}/qr_codes/{terminal_ref}/payments", self._h())
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code >= 400:
			return Result(UNKNOWN, terminal_ref, message=f"Xendit HTTP {code}")
		paid = [p for p in (data.get("data") or []) if str(p.get("status")).upper() in ("SUCCEEDED", "COMPLETED")]
		if not paid:
			return Result(PENDING, terminal_ref, message="not paid yet")
		p = paid[0]
		if int(p.get("amount") or 0) * 100 != charge.amount_minor:
			return Result(UNKNOWN, terminal_ref, message=f"paid {p.get('amount')}", evidence={"review": "amount_mismatch"})
		return Result(APPROVED, terminal_ref, approval_code=(p.get("payment_detail") or {}).get("receipt_id") or p.get("id"),
			message="paid", evidence={"reference": p.get("id"), "PaymentMode": (p.get("payment_detail") or {}).get("source") or "QRIS"})
