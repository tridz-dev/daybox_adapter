# SPDX-License-Identifier: GPL-3.0-only
"""Safaricom M-Pesa Express (STK push), Kenya: the customer gets a PIN prompt on their phone for the amount.

Safaricom Daraja API:

    token   GET  {host}/oauth/v1/generate?grant_type=client_credentials      Basic consumer_key:consumer_secret
    push    POST {host}/mpesa/stkpush/v1/processrequest
            {BusinessShortCode, Password = base64(shortcode + passkey + timestamp), Timestamp (YYYYmmddHHMMSS),
             TransactionType CustomerBuyGoodsOnline (till) | CustomerPayBillOnline (paybill), Amount (whole shillings),
             PartyA = PhoneNumber (2547XXXXXXXX), PartyB (till or paybill), CallBackURL, AccountReference, TransactionDesc}
            -> ResponseCode "0", CheckoutRequestID
    query   POST {host}/mpesa/stkpushquery/v1/query {BusinessShortCode, Password, Timestamp, CheckoutRequestID}
            -> ResultCode "0" paid; "1032" cancelled by the customer; "1037" no answer from the phone; "1"/"2001" refused;
               errorCode 500.001.1001 "being processed" while the customer has not answered.

Hosts: sandbox ``https://sandbox.safaricom.co.ke``, live ``https://api.safaricom.co.ke``. The callback is not needed: the
adapter polls the query. M-Pesa takes whole shillings, so an amount with cents is refused before anything is sent.

Site config ``daybox_card_terminal`` (a POS Profile whose "card" is M-Pesa, or per profile)::

    {"connector": "mpesa_express", "test_mode": true, "consumer_key": "...", "consumer_secret": "...", "passkey": "...",
     "business_short_code": "174379", "identifier": "till" | "paybill", "party_b": "<till or paybill number>",
     "callback_url": "https://<site>/api/method/..."}
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TokenCache, TransportError)

__version__ = "0.1.0"
EAT = timezone(timedelta(hours=3))  # Daraja timestamps are Nairobi time
PAID, CANCELLED_BY_CUSTOMER, NO_ANSWER = "0", "1032", "1037"
PROCESSING = "500.001.1001"


def kenyan_msisdn(phone: str | None) -> str | None:
	digits = "".join(c for c in (phone or "") if c.isdigit())
	if digits.startswith("254"):
		digits = digits[3:]
	digits = digits.lstrip("0")
	return "254" + digits if len(digits) == 9 and digits[0] in "17" else None


class MpesaExpress(Connector):
	name = "mpesa_express"
	label = "M-Pesa Express (Safaricom)"
	countries = ("KE",)
	can_cancel = False
	required = ("consumer_key", "consumer_secret", "passkey", "business_short_code", "party_b")
	secret_keys = ("consumer_secret", "passkey")

	def __init__(self, cfg, http=None, clock=None, now=None):
		super().__init__(cfg, http)
		self._now = now or (lambda: datetime.now(EAT))
		self.tokens = TokenCache(lambda: self.basic_token(f"{self._host()}/oauth/v1/generate?grant_type=client_credentials",
			self.cfg["consumer_key"], self.cfg["consumer_secret"], method="GET"), clock)

	def _host(self):
		return (self.cfg.get("base_url") or ("https://sandbox.safaricom.co.ke" if self.cfg.get("test_mode") else "https://api.safaricom.co.ke")).rstrip("/")

	def _bearer(self):
		return self.tokens.get()

	def _signed(self):
		ts = self._now().strftime("%Y%m%d%H%M%S")
		short = str(self.cfg["business_short_code"]).split("-")[0]
		pw = base64.b64encode(f"{short}{self.cfg['passkey']}{ts}".encode()).decode()
		return {"BusinessShortCode": short, "Password": pw, "Timestamp": ts}

	def _post(self, path, body):
		token = self._bearer()
		return self.http.post(f"{self._host()}{path}", {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, body)

	def start(self, charge: Charge) -> Result:
		if charge.currency != "KES":
			raise ConnectorError(f"M-Pesa takes KES, not {charge.currency}")
		if charge.amount_minor % 100:
			raise ConnectorError("M-Pesa takes whole shillings: pay the cents another way")
		msisdn = kenyan_msisdn(charge.phone)
		if not msisdn:
			raise ConnectorError("M-Pesa needs the customer's Safaricom number: attach the customer (2547XXXXXXXX) first")
		try:
			self._bearer()
		except TransportError as e:
			raise ConnectorError(f"Safaricom unreachable: {e}") from e
		ttype = "CustomerPayBillOnline" if self.cfg.get("identifier") == "paybill" else "CustomerBuyGoodsOnline"
		body = {**self._signed(), "TransactionType": ttype, "Amount": charge.amount_minor // 100, "PartyA": msisdn,
			"PartyB": str(self.cfg["party_b"]), "PhoneNumber": msisdn,
			"CallBackURL": self.cfg.get("callback_url") or "https://example.invalid/daybox/mpesa",
			"AccountReference": (self.cfg.get("account_reference") or charge.attempt_id)[:12], "TransactionDesc": "DayBox sale"}
		try:
			code, data = self._post("/mpesa/stkpush/v1/processrequest", body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"push not confirmed: {e}")
		if code >= 500:
			return Result(UNKNOWN, message=f"Safaricom HTTP {code}")
		if str(data.get("ResponseCode")) == "0" and data.get("CheckoutRequestID"):
			return Result(PENDING, data["CheckoutRequestID"], message=data.get("CustomerMessage") or "sent to the customer's phone",
				display={"text": f"Approve on the phone ending {msisdn[-3:]}"})
		return Result(DECLINED, None, message=str(data.get("errorMessage") or data.get("ResponseDescription") or f"refused (HTTP {code})"))

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self._post("/mpesa/stkpushquery/v1/query", {**self._signed(), "CheckoutRequestID": terminal_ref})
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if str(data.get("errorCode") or "") == PROCESSING:
			return Result(PENDING, terminal_ref, message="waiting for the customer")
		if code >= 400 and "ResultCode" not in data:
			return Result(UNKNOWN, terminal_ref, message=str(data.get("errorMessage") or f"Safaricom HTTP {code}"))
		rc = str(data.get("ResultCode"))
		if rc == PAID:
			return Result(APPROVED, terminal_ref, approval_code=terminal_ref[-12:], message="paid", evidence={"reference": terminal_ref,
				"PaymentMode": "M-PESA"})
		if rc == CANCELLED_BY_CUSTOMER:
			return Result(CANCELLED, terminal_ref, message=data.get("ResultDesc") or "cancelled on the phone")
		if rc == NO_ANSWER:
			return Result(CANCELLED, terminal_ref, message=data.get("ResultDesc") or "the phone did not answer")
		return Result(DECLINED, terminal_ref, message=data.get("ResultDesc") or f"refused ({rc})")
