# SPDX-License-Identifier: GPL-3.0-only
"""Tap Payments pay-by-QR across the GCC: a charge on Tap's hosted page (cards, mada, Apple Pay, KNET, Benefit, QPay, as
enabled for the merchant), shown as a QR on the customer display.

Tap API v2 (``Authorization: Bearer <secret key>``, developers.tap.company):

    charge  POST https://api.tap.company/v2/charges/  {amount (decimal), currency, source: {id: "src_all"}, reference:
            {transaction, order}, customer: {first_name, phone?}, redirect: {url}, post: {url}?, description}
            -> id (chg_...), status INITIATED, transaction.url (the hosted page: the QR)
    status  GET  https://api.tap.company/v2/charges/{id} -> CAPTURED (paid) | INITIATED / IN_PROGRESS (waiting) |
            DECLINED / RESTRICTED / FAILED (refused) | CANCELLED / ABANDONED / VOID / TIMEDOUT (not paid)
    refund  POST https://api.tap.company/v2/refunds/  {charge_id, amount, currency, reason}  -> status PENDING | REFUNDED

Three-decimal currencies (KWD, BHD, OMR) are refused while DayBox keeps two minor digits.

Site config::  {"connector": "tap_checkout", "secret_key": "sk_test_...", "redirect_url": "https://<shop>/thanks"}
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, THREE_DECIMAL, UNKNOWN, Charge, Connector,
	ConnectorError, Result, TransportError, decimal_amount, masked)

__version__ = "0.1.0"
API = "https://api.tap.company/v2"
WAITING = {"INITIATED", "IN_PROGRESS", "PENDING", "AUTHORIZED"}
REFUSED = {"DECLINED", "RESTRICTED", "FAILED", "UNKNOWN"}
NOT_PAID = {"CANCELLED", "ABANDONED", "VOID", "TIMEDOUT"}


class TapCheckout(Connector):
	name = "tap_checkout"
	label = "Tap pay by QR"
	countries = ("SA", "AE", "KW", "BH", "QA", "OM", "EG", "JO")
	shows_qr = True
	can_refund = True
	required = ("secret_key",)
	secret_keys = ("secret_key",)

	def _h(self):
		return {"Authorization": f"Bearer {self.cfg['secret_key']}", "Content-Type": "application/json", "Accept": "application/json"}

	def start(self, charge: Charge) -> Result:
		if charge.currency in THREE_DECIMAL:
			raise ConnectorError(f"Tap: {charge.currency} has three decimals; DayBox keeps two")
		body = {"amount": decimal_amount(charge), "currency": charge.currency, "source": {"id": self.cfg.get("source") or "src_all"},
			"reference": {"transaction": charge.attempt_id, "order": charge.attempt_id}, "description": f"DayBox {charge.attempt_id}",
			"customer": {"first_name": "Customer"}, "redirect": {"url": self.cfg.get("redirect_url") or "https://example.invalid/daybox"}}
		if self.cfg.get("post_url"):
			body["post"] = {"url": self.cfg["post_url"]}
		try:
			code, data = self.call("POST", f"{API}/charges/", self._h(), body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"charge not confirmed: {e}")
		if code in (401, 403):
			raise ConnectorError("Tap refused the secret key")
		url = (data.get("transaction") or {}).get("url")
		if code >= 400 or not data.get("id") or not url:
			raise ConnectorError(f"Tap refused the charge: {(data.get('errors') or [{}])[0].get('description') if data.get('errors') else code}")
		return Result(PENDING, data["id"], message="waiting for the customer to pay", display={"qr": url, "text": "Scan to pay"})

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self.call("GET", f"{API}/charges/{terminal_ref}", self._h())
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code >= 400:
			return Result(UNKNOWN, terminal_ref, message=f"Tap HTTP {code}")
		st = str(data.get("status") or "").upper()
		if st == "CAPTURED":
			if round(float(data.get("amount") or 0) * 100) != charge.amount_minor:
				return Result(UNKNOWN, terminal_ref, message="paid another amount", evidence={"review": "amount_mismatch"})
			card = data.get("card") or {}
			return Result(APPROVED, terminal_ref, approval_code=(data.get("reference") or {}).get("payment") or terminal_ref, message="paid",
				evidence={"reference": terminal_ref, "TransactionLogId": terminal_ref, "CardType": card.get("brand"),
					"MaskedCardNumber": masked(card.get("last_four")), "PaymentMode": (data.get("source") or {}).get("payment_method")})
		if st in REFUSED:
			return Result(DECLINED, terminal_ref, message=(data.get("response") or {}).get("message") or st)
		if st in NOT_PAID:
			return Result(CANCELLED, terminal_ref, message=st)
		return Result(PENDING, terminal_ref, message=st.lower() or "waiting")

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		try:
			code, data = self.call("POST", f"{API}/refunds/", self._h(), {"charge_id": original_ref, "amount": decimal_amount(charge),
				"currency": charge.currency, "reason": "requested_by_customer", "reference": {"merchant": charge.attempt_id}})
		except TransportError as e:
			return Result(UNKNOWN, original_ref, message=f"refund not confirmed: {e}")
		st = str(data.get("status") or "").upper()
		if code < 400 and st in ("REFUNDED", "SUCCESS"):
			return Result(APPROVED, data.get("id") or original_ref, approval_code=data.get("id"), message="refunded")
		if code < 400 and st in ("PENDING", "IN_PROGRESS", "INITIATED"):
			return Result(PENDING, data.get("id"), message="refund pending")
		return Result(DECLINED, None, message=str((data.get("response") or {}).get("message") or st or f"refund refused ({code})"))

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		try:
			code, data = self.call("GET", f"{API}/refunds/{refund_ref}", self._h())
		except TransportError as e:
			return Result(UNKNOWN, refund_ref, message=str(e))
		st = str(data.get("status") or "").upper()
		if st in ("REFUNDED", "SUCCESS"):
			return Result(APPROVED, refund_ref, approval_code=refund_ref, message="refunded")
		if st in ("FAILED", "DECLINED", "CANCELLED"):
			return Result(DECLINED, refund_ref, message=st)
		return Result(PENDING, refund_ref, message=st.lower() or "pending")
