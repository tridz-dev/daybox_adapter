# SPDX-License-Identifier: GPL-3.0-only
"""Paymob pay-by-QR (Egypt; also Saudi Arabia, the UAE and Oman on their own hosts): an Intention whose Unified Checkout link
the customer display shows as a QR; the customer pays by card or wallet on their phone.

Paymob API (``developers.paymob.com``):

    intention  POST {host}/v1/intention/   Authorization: Token <secret key>
               {amount (cents), currency, payment_methods: [<integration ids>], items: [], billing_data: {...},
                special_reference: <our transaction number>, notification_url?}         -> client_secret, id
    checkout   {host}/unifiedcheckout/?publicKey=<public key>&clientSecret=<client secret>   (the QR)
    status     POST {host}/api/auth/tokens {api_key} -> token;
               POST {host}/api/ecommerce/orders/transaction_inquiry {merchant_order_id: <special_reference>}
               -> success (paid), pending, is_voided / is_refunded, amount_cents, id

Hosts: ``accept.paymob.com`` (Egypt), ``ksa.paymob.com``, ``uae.paymob.com``, ``oman.paymob.com``. Run it against the
merchant's test keys before go-live: the inquiry fields come from Paymob's Accept (v2) reference.

Site config::  {"connector": "paymob_checkout", "host": "accept.paymob.com", "secret_key": "egy_sk_test_...",
                "public_key": "egy_pk_test_...", "api_key": "...", "integration_ids": [123456]}
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TokenCache, TransportError)

__version__ = "0.1.0"


class PaymobCheckout(Connector):
	name = "paymob_checkout"
	label = "Paymob pay by QR"
	countries = ("EG", "SA", "AE", "OM")
	shows_qr = True
	required = ("secret_key", "public_key", "api_key", "integration_ids")
	secret_keys = ("secret_key", "api_key")

	def __init__(self, cfg, http=None, clock=None):
		super().__init__(cfg, http)
		self.tokens = TokenCache(self._sign_in, clock)

	def _host(self):
		return f"https://{(self.cfg.get('host') or 'accept.paymob.com').strip('/')}"

	def _sign_in(self):
		code, data = self.call("POST", f"{self._host()}/api/auth/tokens", {"Content-Type": "application/json"}, {"api_key": self.cfg["api_key"]})
		if code in (400, 401, 403) or not data.get("token"):
			raise ConnectorError("Paymob refused the API key")
		return data["token"], 3000

	def start(self, charge: Charge) -> Result:
		body = {"amount": int(charge.amount_minor), "currency": charge.currency, "payment_methods": list(self.cfg["integration_ids"]),
			"items": [], "special_reference": charge.attempt_id,
			"billing_data": {"first_name": "Walk-in", "last_name": "Customer", "email": "na@example.invalid",
				"phone_number": charge.phone or "NA"}}
		if self.cfg.get("notification_url"):
			body["notification_url"] = self.cfg["notification_url"]
		try:
			code, data = self.call("POST", f"{self._host()}/v1/intention/", {"Authorization": f"Token {self.cfg['secret_key']}",
				"Content-Type": "application/json"}, body)
		except TransportError as e:
			return Result(UNKNOWN, charge.attempt_id, message=f"checkout not confirmed: {e}")
		if code in (401, 403):
			raise ConnectorError("Paymob refused the secret key")
		if code >= 400 or not data.get("client_secret"):
			raise ConnectorError(f"Paymob refused the checkout: {data.get('detail') or data.get('message') or code}")
		link = f"{self._host()}/unifiedcheckout/?publicKey={self.cfg['public_key']}&clientSecret={data['client_secret']}"
		return Result(PENDING, charge.attempt_id, message="waiting for the customer to pay", evidence={"reference": str(data.get("id") or "")},
			display={"qr": link, "text": "Scan to pay by card or wallet"})

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			token = self.tokens.get()
			code, data = self.call("POST", f"{self._host()}/api/ecommerce/orders/transaction_inquiry",
				{"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, {"merchant_order_id": terminal_ref})
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code == 404:
			return Result(PENDING, terminal_ref, message="not paid yet")
		if code >= 400:
			return Result(UNKNOWN, terminal_ref, message=f"Paymob HTTP {code}")
		if data.get("is_voided") or data.get("is_refunded"):
			return Result(CANCELLED, terminal_ref, message="voided or refunded")
		if data.get("pending"):
			return Result(PENDING, terminal_ref, message="pending")
		if data.get("success"):
			if int(data.get("amount_cents") or 0) != charge.amount_minor:
				return Result(UNKNOWN, terminal_ref, message="paid another amount", evidence={"review": "amount_mismatch"})
			return Result(APPROVED, terminal_ref, approval_code=str(data.get("id") or terminal_ref), message="paid",
				evidence={"reference": str(data.get("id") or ""), "TransactionLogId": str(data.get("id") or "")})
		# a failed card on the checkout page is not final: the customer may try again on the same link until the deadline
		return Result(PENDING, terminal_ref, message="not paid yet")
