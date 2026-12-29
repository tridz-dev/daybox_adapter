# SPDX-License-Identifier: GPL-3.0-only
"""Stripe Terminal, server-driven (smart readers such as the BBPOS WisePOS E, Stripe S700, Verifone).

The server creates a PaymentIntent and hands it to the reader; Stripe forwards it and the reader takes the card. No SDK on
the till. Stripe API (form-encoded, ``Authorization: Bearer <secret key>``):

    POST /v1/payment_intents   amount, currency, payment_method_types[]=card_present, capture_method, metadata[...]
                               (Idempotency-Key: our transaction number, so a replay never makes a second intent)
    POST /v1/terminal/readers/{reader}/process_payment_intent   payment_intent
    GET  /v1/payment_intents/{id}       succeeded | requires_capture (captured here) | canceled | requires_payment_method
    GET  /v1/terminal/readers/{reader}  action.status failed + failure_message: the reader refused the card
    POST /v1/terminal/readers/{reader}/cancel_action
    POST /v1/payment_intents/{id}/capture  (regions where card_present must be captured manually)
    POST /v1/refunds   payment_intent, amount

A sandbox key with a simulated reader (``registration_code=simulated-wpe``) runs the whole flow; the test helper
``present_payment_method`` stands in for the card.

Site config ``daybox_card_terminal``::

    {"connector": "stripe_terminal", "secret_key": "sk_test_...", "reader": "tmr_...", "capture": "automatic" | "manual"}
"""

from __future__ import annotations

from urllib.parse import quote, urlencode

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TransportError)

__version__ = "0.1.0"
API = "https://api.stripe.com/v1"
ZERO_DECIMAL = {"BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"}


class StripeTerminal(Connector):
	name = "stripe_terminal"
	label = "Stripe Terminal"
	countries = ("GB", "IE", "FR", "DE", "NL", "BE", "ES", "IT", "PT", "AT", "SE", "DK", "FI", "NO", "CH", "US", "CA", "AU", "NZ", "SG", "MY", "JP")
	can_cancel = True
	can_refund = True
	required = ("secret_key", "reader")
	secret_keys = ("secret_key",)

	def _h(self, idem=None):
		h = {"Authorization": f"Bearer {self.cfg['secret_key']}", "Content-Type": "application/x-www-form-urlencoded"}
		if idem:
			h["Idempotency-Key"] = idem
		return h

	def _post(self, path, params, idem=None):
		code, data = self.http.post(f"{API}{path}", self._h(idem), urlencode(params).encode())
		if code >= 500:
			raise TransportError(f"Stripe HTTP {code}")
		return code, data or {}

	def _get(self, path):
		code, data = self.http.get(f"{API}{path}", self._h())
		if code >= 500:
			raise TransportError(f"Stripe HTTP {code}")
		return code, data or {}

	@staticmethod
	def _amount(charge):
		# DayBox keeps two minor digits; a zero-decimal currency is sent in whole units
		return charge.amount_minor // 100 if charge.currency.upper() in ZERO_DECIMAL else charge.amount_minor

	def _reader(self):
		return quote(str(self.cfg["reader"]), safe="")

	def start(self, charge: Charge) -> Result:
		params = [("amount", self._amount(charge)), ("currency", charge.currency.lower()), ("payment_method_types[]", "card_present"),
			("capture_method", "manual" if self.cfg.get("capture") == "manual" else "automatic"),
			("metadata[daybox_ref]", charge.attempt_id), ("description", f"DayBox {charge.attempt_id}")]
		try:
			code, pi = self._post("/payment_intents", params, idem=f"daybox-{charge.attempt_id}")
		except TransportError as e:
			raise ConnectorError(f"Stripe unreachable: {e}") from e  # nothing is on the reader yet
		if code >= 400 or not pi.get("id"):
			raise ConnectorError(f"Stripe refused the payment: {(pi.get('error') or {}).get('message') or code}")
		try:
			code, reader = self._post(f"/terminal/readers/{self._reader()}/process_payment_intent", [("payment_intent", pi["id"])],
				idem=f"daybox-{charge.attempt_id}-reader")
		except TransportError as e:
			return Result(UNKNOWN, pi["id"], message=f"reader hand-off not confirmed: {e}")
		if code >= 400:
			# the reader is offline or busy: the intent was never presented, nothing can be paid
			self._try_cancel_intent(pi["id"])
			return Result(DECLINED, None, message=f"reader: {(reader.get('error') or {}).get('message') or code}")
		return Result(PENDING, pi["id"], message="sent to the reader", display={"text": reader.get("label") or "Tap, insert or swipe the card"})

	def _try_cancel_intent(self, pi):
		try:
			self._post(f"/payment_intents/{pi}/cancel", [])
		except TransportError:
			pass

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, pi = self._get(f"/payment_intents/{terminal_ref}?expand%5B%5D=latest_charge")
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code >= 400:
			return Result(UNKNOWN, terminal_ref, message=f"Stripe HTTP {code}")
		st = pi.get("status")
		if st == "requires_capture":
			try:
				code, pi = self._post(f"/payment_intents/{terminal_ref}/capture", [], idem=f"daybox-{charge.attempt_id}-capture")
			except TransportError as e:
				return Result(UNKNOWN, terminal_ref, message=f"capture not confirmed: {e}")
			st = pi.get("status")
		if st == "succeeded":
			if int(pi.get("amount_received") or pi.get("amount") or 0) != self._amount(charge):
				return Result(UNKNOWN, terminal_ref, message="paid another amount", evidence={"review": "amount_mismatch"})
			ch = pi.get("latest_charge") if isinstance(pi.get("latest_charge"), dict) else {}
			card = ((ch.get("payment_method_details") or {}).get("card_present")) or {}
			return Result(APPROVED, terminal_ref, approval_code=(card.get("receipt") or {}).get("authorization_code") or terminal_ref,
				message="approved", evidence={"reference": terminal_ref, "CardType": card.get("brand"),
					"MaskedCardNumber": f"XXXX{card['last4']}" if card.get("last4") else None})
		if st == "canceled":
			return Result(CANCELLED, terminal_ref, message=pi.get("cancellation_reason") or "canceled")
		# still requires a payment method: the reader may have refused a card (then it waits for another) or still waits
		try:
			code, reader = self._get(f"/terminal/readers/{self._reader()}")
		except TransportError:
			return Result(PENDING, terminal_ref, message="waiting for the card")
		action = reader.get("action") or {}
		if action.get("status") == "failed" and (action.get("process_payment_intent") or {}).get("payment_intent") == terminal_ref:
			return Result(DECLINED, terminal_ref, message=action.get("failure_message") or "declined at the reader")
		return Result(PENDING, terminal_ref, message="waiting for the card")

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			self._post(f"/terminal/readers/{self._reader()}/cancel_action", [])
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		self._try_cancel_intent(terminal_ref)  # fails harmlessly if the card went through in the same second
		return Result(PENDING, terminal_ref, message="cancel requested")

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		try:
			code, rf = self._post("/refunds", [("payment_intent", original_ref), ("amount", self._amount(charge))], idem=f"daybox-{charge.attempt_id}")
		except TransportError as e:
			return Result(UNKNOWN, original_ref, message=f"refund not confirmed: {e}")
		if code >= 400:
			return Result(DECLINED, None, message=(rf.get("error") or {}).get("message") or f"refund refused ({code})")
		st = rf.get("status")
		if st == "succeeded":
			return Result(APPROVED, rf.get("id"), approval_code=rf.get("id"), message="refunded")
		if st in ("failed", "canceled"):
			return Result(DECLINED, rf.get("id"), message=rf.get("failure_reason") or st)
		return Result(PENDING, rf.get("id"), message=st or "refund pending")

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		try:
			code, rf = self._get(f"/refunds/{refund_ref}")
		except TransportError as e:
			return Result(UNKNOWN, refund_ref, message=str(e))
		st = rf.get("status")
		if st == "succeeded":
			return Result(APPROVED, refund_ref, approval_code=refund_ref, message="refunded")
		if st in ("failed", "canceled"):
			return Result(DECLINED, refund_ref, message=rf.get("failure_reason") or st)
		return Result(PENDING, refund_ref, message=st or "refund pending")
