# SPDX-License-Identifier: GPL-3.0-only
"""Network International terminal push: an amount pushed to an N-Genius POS terminal by its terminal and merchant id.

Network International runs DPO Pay; its African terminals (Kenya, Tanzania, Uganda, Rwanda, Zambia and others) take card
and mobile money (M-Pesa, Airtel Money) through this push API, issued to merchants with their credentials and Chain-ID.
Whether UAE N-Genius terminals accept the same push is for the account manager to confirm.

    token   GET  https://api(-dev).network.global/v1/tokenkc/generate        Basic client_id:client_secret
    start   POST .../ngenius-webapi/payments/push/v1/tid:{tid}/mid:{mid}/start-transaction
                 {"transactionType": "pushPaymentSale" | "pushPaymentDpoMomoSale", "currency": "<ISO 4217 numeric>",
                  "amount": "<minor units>", "sourceId": "<our id, 15 alphanumeric at most>"}
    status  POST .../get-status   {"sourceId"}  -> inProgress | complete (+ success) | declined | offline
    result  POST .../get-result   {"sourceId"}  -> success, authCode, rrn, panMasked, cardType, "Acquirer Name", ...
    cancel  POST .../cancel-transaction {"sourceId"}
    headers Authorization: Bearer <token>, Chain-ID: <chain id>; a 401 with error code 999912/999913 renews the token once.

Site config ``daybox_card_terminal``::

    {"connector": "ngenius_push", "test_mode": true, "client_id": "...", "client_secret": "...", "chain_id": "...",
     "mid": "<merchant id>", "tid": "<terminal id>", "payment_mode": "card" | "momo"}
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TokenCache, TransportError, numeric_currency)

__version__ = "0.1.0"

# ISO 4217 numeric codes of the currencies these terminals take (East and Southern Africa, the Gulf, the usual others).
NUMERIC = {"KES": "404", "TZS": "834", "UGX": "800", "RWF": "646", "ZMW": "967", "MWK": "454", "BWP": "072", "ZAR": "710",
	"NGN": "566", "GHS": "936", "ETB": "230", "MUR": "480", "AED": "784", "SAR": "682", "QAR": "634", "OMR": "512", "BHD": "048",
	"KWD": "414", "JOD": "400", "EGP": "818", "USD": "840", "EUR": "978", "GBP": "826"}
RENEW_CODES = ("999912", "999913")


def source_id(attempt_ref: str) -> str:
	"""Our transaction number shortened to the 15 alphanumeric characters the terminal accepts (stable per attempt)."""
	return "".join(c for c in attempt_ref if c.isalnum())[-15:]


class NGeniusPush(Connector):
	name = "ngenius_push"
	label = "N-Genius terminal (Network International / DPO Pay)"
	countries = ("KE", "TZ", "UG", "RW", "ZM", "MW", "BW", "ZA", "NG", "GH", "AE")
	can_cancel = True
	required = ("client_id", "client_secret", "chain_id", "mid", "tid")
	secret_keys = ("client_secret",)

	def __init__(self, cfg, http=None, clock=None):
		super().__init__(cfg, http)
		self.tokens = TokenCache(lambda: self.basic_token(f"{self._host().rstrip('/')}/v1/tokenkc/generate", self.cfg["client_id"],
			self.cfg["client_secret"], method="GET"), clock)

	def _host(self):
		return self.cfg.get("base_url") or ("https://api-dev.network.global" if self.cfg.get("test_mode") else "https://api.network.global")

	def _bearer(self, renew=False):
		return self.tokens.get(renew)

	def _call(self, action, body):
		url = f"{self._host().rstrip('/')}/ngenius-webapi/payments/push/v1/tid:{self.cfg['tid']}/mid:{self.cfg['mid']}/{action}"
		for renew in (False, True):
			headers = {"Authorization": f"Bearer {self._bearer(renew)}", "Chain-ID": self.cfg["chain_id"], "Content-Type": "application/json"}
			code, data = self.http.post(url, headers, body)
			err = str((data or {}).get("error_code") or (data or {}).get("resultCode") or "")
			if code == 401 and err in RENEW_CODES and not renew:
				continue
			return code, data or {}
		return code, data or {}

	def start(self, charge: Charge) -> Result:
		num = numeric_currency(charge.currency)
		try:
			self._bearer()  # before anything is sent: a refusal here is safe
		except TransportError as e:
			raise ConnectorError(f"Network unreachable: {e}") from e
		sid = source_id(charge.attempt_id)
		mode = "pushPaymentDpoMomoSale" if self.cfg.get("payment_mode") == "momo" else "pushPaymentSale"
		try:
			code, data = self._call("start-transaction", {"transactionType": mode, "currency": num, "amount": str(int(charge.amount_minor)),
				"sourceId": sid})
		except TransportError as e:
			return Result(UNKNOWN, sid, message=f"push not confirmed: {e}")
		if code >= 500:
			return Result(UNKNOWN, sid, message=f"Network HTTP {code}")
		if code >= 400 or data.get("errorMessage"):
			# refused before the terminal took it (terminal not ready, wrong MID/TID, chain id): nothing to pay
			return Result(DECLINED, None, message=str(data.get("errorMessage") or data.get("resultDescription") or f"refused (HTTP {code})"))
		return Result(PENDING, sid, message="sent to the card machine", display={"text": f"Terminal {self.cfg['tid']}"})

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self._call("get-status", {"sourceId": terminal_ref})
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code >= 400:
			return Result(UNKNOWN, terminal_ref, message=str(data.get("errorMessage") or f"Network HTTP {code}"))
		if data.get("declined"):
			return Result(DECLINED, terminal_ref, message=str(data.get("displayText") or "declined"))
		if data.get("complete") and not data.get("success"):
			return Result(DECLINED, terminal_ref, message=str(data.get("displayText") or "not successful"))
		if not data.get("complete"):
			return Result(PENDING, terminal_ref, message=str(data.get("displayText") or ("terminal offline" if data.get("offline") else "waiting")))
		try:
			code, res = self._call("get-result", {"sourceId": terminal_ref})
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code >= 400 or not res.get("success"):
			return Result(PENDING, terminal_ref, message="completed; reading the result")
		amt = res.get("amount")
		if amt not in (None, "") and str(amt).isdigit() and int(amt) != int(charge.amount_minor):
			return Result(UNKNOWN, terminal_ref, message=f"paid {amt}, expected {charge.amount_minor}", evidence={"review": "amount_mismatch"})
		pan = str(res.get("panMasked") or "")
		ev = {"RRN": res.get("rrn"), "ApprovalCode": res.get("authCode"), "CardType": res.get("cardType"),
			"AcquirerName": res.get("Acquirer Name"), "TID": self.cfg["tid"], "MaskedCardNumber": ("XXXX" + pan[-4:]) if pan else None,
			"PaymentMode": (res.get("dataMap") or {}).get("MNO") or "CARD"}
		return Result(APPROVED, terminal_ref, approval_code=res.get("authCode") or res.get("rrn"), message="approved",
			evidence={k: v for k, v in ev.items() if v})

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			self._call("cancel-transaction", {"sourceId": terminal_ref})
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		return Result(PENDING, terminal_ref, message="cancel requested")


__all__ = ["NGeniusPush", "CANCELLED"]
