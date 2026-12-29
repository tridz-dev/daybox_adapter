# SPDX-License-Identifier: GPL-3.0-only
"""Viva.com Cloud Terminal API (``/ecr/v1``): Viva card terminals and Viva's Android Tap-on-Phone app, EU and UK.

From Viva's developer portal (Cloud Terminal API):

    token   POST {accounts}/connect/token  grant_type=client_credentials, Basic client_id:client_secret
    sale    POST {api}/ecr/v1/transactions:sale  {sessionId, terminalId, cashRegisterId, amount (minor), currencyCode (ISO
            numeric), merchantReference, customerTrns, preauth: false, maxInstalments: 0, tipAmount: 0}
    status  GET  {api}/ecr/v1/sessions/{sessionId}   no answer yet (404) while the terminal works; then success true|false,
            eventId (0 = ok), transactionId, authorizationId, primaryAccountNumberMasked, amount, abortOperation
    abort   DELETE {api}/ecr/v1/sessions/{sessionId}?cashRegisterId=...
    refund  POST {api}/ecr/v1/transactions:refund  {sessionId, parentSessionId, terminalId, cashRegisterId, amount, currencyCode}

Hosts: demo ``demo-accounts.vivapayments.com`` / ``demo-api.vivapayments.com``; live ``accounts.vivapayments.com`` /
``api.vivapayments.com``. Site config::

    {"connector": "viva_terminal", "test_mode": true, "client_id": "...", "client_secret": "...", "terminal_id": "16000123",
     "cash_register_id": "DAYBOX01"}
"""

from __future__ import annotations

import uuid

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TokenCache, TransportError, numeric_currency)

__version__ = "0.1.0"


def session_id(ref: str, kind: str = "sale") -> str:
	"""A stable UUID per attempt, so a replay asks about the same session."""
	return str(uuid.uuid5(uuid.NAMESPACE_URL, f"daybox:{kind}:{ref}"))


class VivaCloudTerminal(Connector):
	name = "viva_terminal"
	label = "Viva.com terminal"
	countries = ("GR", "CY", "IT", "ES", "PT", "FR", "DE", "NL", "BE", "IE", "AT", "PL", "RO", "BG", "CZ", "HR", "GB")
	can_cancel = True
	can_refund = True
	required = ("client_id", "client_secret", "terminal_id")
	secret_keys = ("client_secret",)

	def __init__(self, cfg, http=None, clock=None):
		super().__init__(cfg, http)
		self.tokens = TokenCache(lambda: self.basic_token(f"{self._hosts()[0]}/connect/token", self.cfg["client_id"],
			self.cfg["client_secret"], form=b"grant_type=client_credentials"), clock)

	def _hosts(self):
		demo = self.cfg.get("test_mode")
		return ("https://demo-accounts.vivapayments.com" if demo else "https://accounts.vivapayments.com",
			"https://demo-api.vivapayments.com" if demo else "https://api.vivapayments.com")

	def _bearer(self):
		return self.tokens.get()

	def _h(self):
		return {"Authorization": f"Bearer {self._bearer()}", "Content-Type": "application/json"}

	def _register(self):
		return self.cfg.get("cash_register_id") or "DAYBOX"

	def _body(self, charge, sid):
		num = numeric_currency(charge.currency)
		return {"sessionId": sid, "terminalId": str(self.cfg["terminal_id"]), "cashRegisterId": self._register(),
			"amount": int(charge.amount_minor), "currencyCode": num, "merchantReference": charge.attempt_id[:50]}

	def start(self, charge: Charge) -> Result:
		sid = session_id(charge.attempt_id)
		body = {**self._body(charge, sid), "customerTrns": " ", "preauth": False, "maxInstalments": 0, "tipAmount": 0}
		try:
			h = self._h()
		except TransportError as e:
			raise ConnectorError(f"Viva.com unreachable: {e}") from e
		try:
			code, data = self.http.post(f"{self._hosts()[1]}/ecr/v1/transactions:sale", h, body)
		except TransportError as e:
			return Result(UNKNOWN, sid, message=f"sale not confirmed: {e}")
		if code >= 500:
			return Result(UNKNOWN, sid, message=f"Viva.com HTTP {code}")
		if code >= 400:
			return Result(DECLINED, None, message=str((data or {}).get("detail") or (data or {}).get("message") or f"refused ({code})"))
		return Result(PENDING, sid, message="sent to the terminal", display={"text": f"Terminal {self.cfg['terminal_id']}"})

	def _session(self, charge, sid):
		try:
			code, data = self.http.get(f"{self._hosts()[1]}/ecr/v1/sessions/{sid}", self._h())
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, sid, message=str(e))
		if code in (404, 202, 204) or (code == 200 and "success" not in (data or {})):
			return Result(PENDING, sid, message="waiting at the terminal")
		if code != 200:
			return Result(UNKNOWN, sid, message=f"Viva.com HTTP {code}")
		if data.get("success"):
			amt = data.get("amount")
			if amt is not None and int(amt) != int(charge.amount_minor):
				return Result(UNKNOWN, sid, message=f"paid {amt}", evidence={"review": "amount_mismatch"})
			pan = str(data.get("primaryAccountNumberMasked") or "")
			return Result(APPROVED, sid, approval_code=data.get("authorizationId") or data.get("transactionId"), message="approved",
				evidence={"reference": data.get("transactionId"), "RRN": data.get("retrievalReferenceNumber"),
					"CardType": data.get("applicationLabel"), "MaskedCardNumber": f"XXXX{pan[-4:]}" if pan else None})
		if data.get("abortOperation") or data.get("abortSuccess"):
			return Result(CANCELLED, sid, message=data.get("message") or "aborted")
		return Result(DECLINED, sid, message=data.get("message") or f"declined (event {data.get('eventId')})")

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		return self._session(charge, terminal_ref)

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			self.call("DELETE", f"{self._hosts()[1]}/ecr/v1/sessions/{terminal_ref}?cashRegisterId={self._register()}", self._h())
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		return Result(PENDING, terminal_ref, message="cancel requested")

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		sid = session_id(charge.attempt_id, "refund")
		body = {**self._body(charge, sid), "parentSessionId": original_ref}
		try:
			code, data = self.http.post(f"{self._hosts()[1]}/ecr/v1/transactions:refund", self._h(), body)
		except TransportError as e:
			return Result(UNKNOWN, sid, message=f"refund not confirmed: {e}")
		if code >= 500:
			return Result(UNKNOWN, sid, message=f"Viva.com HTTP {code}")
		if code >= 400:
			return Result(DECLINED, None, message=str((data or {}).get("detail") or f"refund refused ({code})"))
		return Result(PENDING, sid, message="refund sent to the terminal", display={"text": "Complete the refund on the terminal"})

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		return self._session(charge, refund_ref)
