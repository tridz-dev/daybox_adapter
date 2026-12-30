# SPDX-License-Identifier: GPL-3.0-only
"""N-Genius (Network International, UAE) pay-by-link / QR connector.

Network does not publish an ECR or cloud API for pushing an amount to a physical N-Genius POS terminal: its in-person docs
describe the terminal and the My Network app as stand-alone tools and send integrators to the account team. What is public is
N-Genius Online. So this connector takes the card without a terminal:

1. ``start``: get an access token (``POST /identity/auth/access-token``, ``Authorization: Basic <service account API key>``,
   ``Content-Type: application/vnd.ni-identity.v1+json``; the token lives 300 s) and create a PURCHASE order on the outlet
   (``POST /transactions/outlets/{outlet}/orders``). The order's hosted payment link goes to the till as ``display.qr``; the
   customer display shows it as a QR, the customer pays on their phone (card, Apple Pay, Google Pay).
2. ``status``: ``GET /transactions/outlets/{outlet}/orders/{ref}``; the payment state PURCHASED or CAPTURED is approved,
   FAILED or DECLINED is declined, REVERSED/CANCELLED is cancelled, anything else (STARTED, AWAIT_3DS) is pending.
3. ``cancel``: none for an unpaid order (it simply expires). The till marks the attempt cancelled; a payment that still lands
   afterwards becomes ``unknown`` for a supervisor, exactly as for a late UPI success.

Amounts are minor units (``100`` is AED 1.00). Hosts: sandbox ``https://api-gateway.sandbox.ngenius-payments.com`` (public docs);
the live host is issued with the live account, so ``base_url`` is required.

Site config ``daybox_card_terminal``::

    {"connector": "ngenius_link", "base_url": "https://api-gateway.sandbox.ngenius-payments.com",
     "api_key": "<service account key>", "outlet_ref": "<outlet reference>", "redirect_url": "https://shop.example/thanks"}

Contract v2: ``ping`` signs in (the access-token call is the only read-only check the API has) and ``void`` reverses an
AUTHORISED payment through the payment's own void link (``cnp:void``, then ``cnp:cancel``) with a PUT. UNVERIFIED against Network's
live docs: the link names and the PUT verb come from the public N-Genius Online reference as remembered, and this connector
creates PURCHASE orders, which have no void (only a refund), so a void of one is refused with "refund instead". Check both in the
sandbox before relying on them.

When Network issues an ECR or terminal API to the merchant, it becomes a second connector (``ngenius_ecr``) beside this one.
"""

from __future__ import annotations

__version__ = "0.1.0"

import time

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TransportError, masked)

APPROVED_STATES = {"PURCHASED", "CAPTURED", "AUTHORISED"}
DECLINED_STATES = {"FAILED", "DECLINED"}
CANCELLED_STATES = {"REVERSED", "CANCELLED", "VOIDED"}


class NGeniusLink(Connector):
	name = "ngenius_link"
	label = "N-Genius pay by QR (Network International)"
	countries = ("AE",)
	can_cancel = False
	can_refund = True
	can_void = True
	has_ping = True
	contract = 2
	min_contract = 2
	shows_qr = True
	required = ("base_url", "api_key", "outlet_ref")
	secret_keys = ("api_key",)

	def __init__(self, cfg, http=None, clock=time.monotonic):
		super().__init__(cfg, http)
		self._clock = clock
		self._token = None
		self._token_until = 0.0

	def _base(self):
		return self.cfg["base_url"].rstrip("/")

	def _bearer(self):
		if self._token and self._clock() < self._token_until:
			return self._token
		code, data = self.http.post(self._base() + "/identity/auth/access-token",
			{"Authorization": f"Basic {self.cfg['api_key']}", "Content-Type": "application/vnd.ni-identity.v1+json",
				"Accept": "application/vnd.ni-identity.v1+json"}, b"")
		if code in (400, 401, 403):
			raise ConnectorError("N-Genius refused the API key (check api_key and the outlet's service account)")
		if code != 200 or not data.get("access_token"):
			raise TransportError(f"N-Genius token HTTP {code}")
		self._token = data["access_token"]
		self._token_until = self._clock() + max(30, int(data.get("expires_in") or 300) - 30)
		return self._token

	def start(self, charge: Charge) -> Result:
		try:
			token = self._bearer()  # before anything is charged: a failure here is safe to retry
		except TransportError as e:
			raise ConnectorError(f"N-Genius unreachable: {e}") from e
		body = {"action": "PURCHASE", "amount": {"currencyCode": charge.currency, "value": int(charge.amount_minor)},
			"merchantOrderReference": charge.attempt_id, "merchantAttributes": {"skipConfirmationPage": True}}
		if self.cfg.get("redirect_url"):
			body["merchantAttributes"]["redirectUrl"] = self.cfg["redirect_url"]
		try:
			code, data = self.http.post(f"{self._base()}/transactions/outlets/{self.cfg['outlet_ref']}/orders",
				{"Authorization": f"Bearer {token}", "Content-Type": "application/vnd.ni-payment.v2+json",
					"Accept": "application/vnd.ni-payment.v2+json"}, body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"order not confirmed: {e}")
		ref = data.get("reference")
		link = ((data.get("_links") or {}).get("payment") or {}).get("href")
		if code in (200, 201) and ref and link:
			return Result(PENDING, ref, message="waiting for the customer to pay by QR",
				evidence={"orderReference": ref, "paymentUrl": link},
				display={"qr": link, "text": "Scan to pay by card, Apple Pay or Google Pay"})
		if code >= 500:
			return Result(UNKNOWN, ref, message=f"N-Genius HTTP {code}")
		return Result(DECLINED, None, message=str(data.get("message") or data.get("errors") or f"refused (HTTP {code})"))

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			token = self._bearer()
			code, data = self.http.get(f"{self._base()}/transactions/outlets/{self.cfg['outlet_ref']}/orders/{terminal_ref}",
				{"Authorization": f"Bearer {token}", "Accept": "application/vnd.ni-payment.v2+json"})
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code != 200:
			return Result(UNKNOWN, terminal_ref, message=f"N-Genius HTTP {code}")
		payments = ((data.get("_embedded") or {}).get("payment")) or []
		states = {str(p.get("state") or "").upper() for p in payments}
		paid = [p for p in payments if str(p.get("state") or "").upper() in APPROVED_STATES]
		if paid:
			p = paid[0]
			amt = (p.get("amount") or {}).get("value")
			if amt is not None and int(amt) != int(charge.amount_minor):
				return Result(UNKNOWN, terminal_ref, message=f"paid {amt}, expected {charge.amount_minor}: supervisor review",
					evidence={"review": "amount_mismatch", "state": p.get("state"), "reference": p.get("reference")})
			auth = p.get("authResponse") or {}
			return Result(APPROVED, terminal_ref, approval_code=auth.get("authorizationCode") or p.get("reference"),
				message="paid", evidence={"state": p.get("state"), "reference": p.get("reference"), "orderReference": terminal_ref,
					"PaymentMode": (p.get("paymentMethod") or {}).get("name"),
					"MaskedCardNumber": masked((p.get("paymentMethod") or {}).get("pan"))})
		if states & CANCELLED_STATES:
			return Result(CANCELLED, terminal_ref, message=",".join(sorted(states)))
		if states and states <= DECLINED_STATES:
			return Result(DECLINED, terminal_ref, message=",".join(sorted(states)))
		return Result(PENDING, terminal_ref, message=",".join(sorted(states)) or "STARTED")

	def _order(self, ref):
		token = self._bearer()
		code, data = self.http.get(f"{self._base()}/transactions/outlets/{self.cfg['outlet_ref']}/orders/{ref}",
			{"Authorization": f"Bearer {token}", "Accept": "application/vnd.ni-payment.v2+json"})
		if code != 200:
			raise TransportError(f"N-Genius HTTP {code}")
		return token, ((data.get("_embedded") or {}).get("payment")) or []

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		"""Refund the paid order: the payment's ``cnp:refund`` link (Retrieve Order Status) with the amount. Answers at once."""
		try:
			token, payments = self._order(original_ref)
		except (TransportError, ConnectorError) as e:
			raise ConnectorError(f"N-Genius refund: the order could not be read ({e}); nothing was sent") from e
		link = next((((p.get("_links") or {}).get("cnp:refund") or {}).get("href") for p in payments
			if ((p.get("_links") or {}).get("cnp:refund") or {}).get("href")), None)
		if not link:
			raise ConnectorError("N-Genius refund: the order has no refundable payment (only PURCHASED or CAPTURED can be refunded)")
		try:
			code, data = self.http.post(link, {"Authorization": f"Bearer {token}", "Content-Type": "application/vnd.ni-payment.v2+json",
				"Accept": "application/vnd.ni-payment.v2+json"}, {"amount": {"currencyCode": charge.currency, "value": int(charge.amount_minor)}})
		except TransportError as e:
			return Result(UNKNOWN, original_ref, message=f"refund not confirmed: {e}")
		if code >= 500:
			return Result(UNKNOWN, original_ref, message=f"N-Genius HTTP {code}")
		refunds = (data.get("_embedded") or {}).get("cnp:refund") or []
		state = str((refunds[-1] if refunds else data).get("state") or "").upper()
		if code in (200, 201) and state in ("SUCCESS", "REFUNDED", "PARTIALLY_REFUNDED"):
			return Result(APPROVED, original_ref, approval_code=(refunds[-1] if refunds else data).get("reference") or original_ref,
				message="refunded", evidence={"state": state, "orderReference": original_ref})
		if code in (200, 201):
			return Result(PENDING, original_ref, message=state or "refund requested")
		return Result(DECLINED, original_ref, message=str(data.get("message") or f"refund refused (HTTP {code})"))

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		try:
			_, payments = self._order(original_ref)
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, original_ref, message=str(e))
		states = {str(p.get("state") or "").upper() for p in payments}
		if states & {"REFUNDED", "PARTIALLY_REFUNDED"}:
			return Result(APPROVED, original_ref, message="refunded", evidence={"state": ",".join(sorted(states))})
		return Result(PENDING, original_ref, message=",".join(sorted(states)))

	# ---- contract v2 -------------------------------------------------------------------------------------------------------
	def ping(self) -> dict:
		self._token = None  # a real sign-in, not the cached token
		try:
			self._bearer()
		except ConnectorError as e:
			return {"ok": False, "message": str(e)}
		except TransportError as e:
			return {"ok": False, "message": f"N-Genius unreachable: {e}"}
		return {"ok": True, "message": "signed in"}

	def void(self, charge: Charge, original_ref: str, original: dict) -> Result:
		"""Reverse an AUTHORISED payment (UNVERIFIED verb and link names, see the module docstring). A paid order is refunded."""
		try:
			token, payments = self._order(original_ref)
		except (TransportError, ConnectorError) as e:
			raise ConnectorError(f"N-Genius void: the order could not be read ({e}); nothing was sent") from e
		link = next((href for p in payments for k in ("cnp:void", "cnp:cancel")
			if (href := ((p.get("_links") or {}).get(k) or {}).get("href"))), None)
		put = getattr(self.http, "put", None)
		if not link or put is None:
			raise ConnectorError("N-Genius void: the order has no void link (only an authorisation can be voided): refund instead")
		try:
			code, data = put(link, {"Authorization": f"Bearer {token}", "Content-Type": "application/vnd.ni-payment.v2+json",
				"Accept": "application/vnd.ni-payment.v2+json"}, {})
		except TransportError as e:
			return Result(UNKNOWN, original_ref, message=f"void not confirmed: {e}")
		if code >= 500:
			return Result(UNKNOWN, original_ref, message=f"N-Genius HTTP {code}")
		state = str(data.get("state") or "").upper()
		if code in (200, 201) and state in ("VOIDED", "REVERSED", "CANCELLED", "SUCCESS", ""):
			return Result(APPROVED, original_ref, message="voided", evidence={"state": state or "VOIDED", "orderReference": original_ref})
		return Result(DECLINED, original_ref, message=str(data.get("message") or f"void refused (HTTP {code})"))
