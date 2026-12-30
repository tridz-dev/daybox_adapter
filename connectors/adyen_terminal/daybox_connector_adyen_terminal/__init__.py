# SPDX-License-Identifier: GPL-3.0-only
"""Adyen Terminal API in cloud mode (nexo Retailer, ProtocolVersion 3.0): Europe, the UK, the UAE, Saudi Arabia and more.

One standard message set for every Adyen terminal; the request goes through Adyen's cloud to the terminal named by its POIID
(``<model>-<serial>``). The payment is sent to ``/async`` (the answer is only "ok") and
its outcome is read with a ``TransactionStatusRequest`` on ``/sync``; the cancel is an ``AbortRequest``; a refund of a sale is
a referenced ``ReversalRequest``. ``X-API-Key`` authenticates; hosts ``terminal-api-test.adyen.com`` and, live, the region's
``terminal-api-live[-us|-au|-apse].adyen.com``.

Site config ``daybox_card_terminal``::

    {"connector": "adyen_terminal", "api_key": "...", "poiid": "V400m-123456789", "test_mode": true, "region": "eu",
     "sale_id": "DayBox-<store>"}
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TransportError)

__version__ = "0.1.0"
LIVE = {"eu": "terminal-api-live.adyen.com", "us": "terminal-api-live-us.adyen.com", "au": "terminal-api-live-au.adyen.com",
	"apse": "terminal-api-live-apse.adyen.com"}
THREE_DECIMAL = {"BHD", "KWD", "OMR", "JOD", "TND", "LYD", "IQD"}


def service_id(ref: str, kind: str) -> str:
	"""A ServiceID (10 characters at most) that is stable per attempt and kind, so a replay asks about the same message."""
	return hashlib.sha1(f"{kind}:{ref}".encode()).hexdigest()[:10]


def _amount(charge):
	"""Terminal API amounts are decimals in the currency's own unit. DayBox keeps two minor digits."""
	return round(charge.amount_minor / 100, 2)


class AdyenTerminal(Connector):
	name = "adyen_terminal"
	label = "Adyen terminal"
	countries = ("GB", "IE", "NL", "DE", "FR", "BE", "ES", "IT", "PT", "AT", "SE", "DK", "FI", "NO", "CH", "PL", "AE", "SA", "US", "AU", "SG")
	can_cancel = True
	can_refund = True
	required = ("api_key", "poiid")
	secret_keys = ("api_key",)

	def _url(self, mode):
		host = self.cfg.get("host") or ("terminal-api-test.adyen.com" if self.cfg.get("test_mode") else LIVE.get(self.cfg.get("region") or "eu"))
		return f"https://{host}/{mode}"

	def _sale_id(self):
		return (self.cfg.get("sale_id") or "DayBox")[:32]

	def _header(self, category, sid):
		return {"ProtocolVersion": "3.0", "MessageClass": "Service", "MessageCategory": category, "MessageType": "Request",
			"SaleID": self._sale_id(), "ServiceID": sid, "POIID": self.cfg["poiid"]}

	def _send(self, mode, request):
		code, data = self.http.post(self._url(mode), {"X-API-Key": self.cfg["api_key"], "Content-Type": "application/json"},
			{"SaleToPOIRequest": request})
		if code in (401, 403):
			raise ConnectorError("Adyen refused the API key")
		if code >= 500:
			raise TransportError(f"Adyen HTTP {code}")
		return code, data

	@staticmethod
	def _now():
		return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

	def start(self, charge: Charge) -> Result:
		if charge.currency in THREE_DECIMAL:
			raise ConnectorError(f"Adyen: {charge.currency} has three decimals; DayBox keeps two")
		sid = service_id(charge.attempt_id, "pay")
		req = {"MessageHeader": self._header("Payment", sid), "PaymentRequest": {
			"SaleData": {"SaleTransactionID": {"TransactionID": charge.attempt_id, "TimeStamp": self._now()}},
			"PaymentTransaction": {"AmountsReq": {"Currency": charge.currency, "RequestedAmount": _amount(charge)}}}}
		try:
			code, data = self._send("async", req)
		except TransportError as e:
			return Result(UNKNOWN, sid, message=f"payment not confirmed: {e}")
		if code >= 400:
			return Result(DECLINED, None, message=f"Adyen refused the request (HTTP {code})")
		return Result(PENDING, sid, message="sent to the terminal", display={"text": f"Terminal {self.cfg['poiid']}"})

	def _status(self, ref, category):
		req = {"MessageHeader": self._header("TransactionStatus", service_id(ref, "status")), "TransactionStatusRequest": {
			"ReceiptReprintFlag": False, "MessageReference": {"MessageCategory": category, "SaleID": self._sale_id(), "ServiceID": ref}}}
		code, data = self._send("sync", req)
		resp = ((data or {}).get("SaleToPOIResponse") or {}).get("TransactionStatusResponse") or {}
		return resp

	def _outcome(self, charge, ref, resp, response_key):
		head = resp.get("Response") or {}
		if head.get("Result") != "Success":
			if head.get("ErrorCondition") == "InProgress":
				return Result(PENDING, ref, message="waiting at the terminal")
			if head.get("ErrorCondition") in ("NotFound",):
				return Result(PENDING, ref, message="not on the terminal yet")
			return Result(UNKNOWN, ref, message=f"status: {head.get('ErrorCondition') or head.get('AdditionalResponse') or 'unknown'}")
		pr = ((resp.get("RepeatedMessageResponse") or {}).get("RepeatedResponseMessageBody") or {}).get(response_key) or {}
		res = pr.get("Response") or {}
		poi = ((pr.get("POIData") or {}).get("POITransactionID")) or {}
		if res.get("Result") in ("Success", "Partial"):
			pay = pr.get("PaymentResult") or {}
			amt = ((pay.get("AmountsResp") or {}).get("AuthorizedAmount"))
			if amt is not None and round(float(amt) * 100) != charge.amount_minor:
				return Result(UNKNOWN, ref, message=f"authorised {amt}", evidence={"review": "amount_mismatch"})
			acq = pay.get("PaymentAcquirerData") or {}
			card = (pay.get("PaymentInstrumentData") or {}).get("CardData") or {}
			pan = str(card.get("MaskedPan") or "")
			return Result(APPROVED, ref, approval_code=(acq.get("ApprovalCode") or poi.get("TransactionID")),
				message="approved", evidence={"reference": poi.get("TransactionID"), "TransactionLogId": poi.get("TransactionID"),
					"TransactionDate": poi.get("TimeStamp"), "CardType": card.get("PaymentBrand"),
					"MaskedCardNumber": f"XXXX{pan[-4:]}" if pan else None})
		cond = res.get("ErrorCondition")
		if cond in ("Aborted", "Cancel"):
			return Result(CANCELLED, ref, message=cond)
		return Result(DECLINED, ref, message=cond or res.get("AdditionalResponse") or "refused")

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			return self._outcome(charge, terminal_ref, self._status(terminal_ref, "Payment"), "PaymentResponse")
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		req = {"MessageHeader": self._header("Abort", service_id(terminal_ref, "abort")), "AbortRequest": {"AbortReason": "MerchantAbort",
			"MessageReference": {"MessageCategory": "Payment", "SaleID": self._sale_id(), "ServiceID": terminal_ref}}}
		try:
			self._send("async", req)
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		return Result(PENDING, terminal_ref, message="cancel requested")

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		tid, ts = (original or {}).get("TransactionLogId"), (original or {}).get("TransactionDate")
		if not tid:
			raise ConnectorError("Adyen refund: the sale's PSP reference was not recorded; refund in the Customer Area")
		sid = service_id(charge.attempt_id, "refund")
		req = {"MessageHeader": self._header("Reversal", sid), "ReversalRequest": {"ReversalReason": "MerchantCancel",
			"ReversedAmount": _amount(charge), "OriginalPOITransaction": {"POITransactionID": {"TransactionID": tid, "TimeStamp": ts or self._now()}},
			"SaleData": {"SaleTransactionID": {"TransactionID": charge.attempt_id, "TimeStamp": self._now()}}}}
		try:
			code, data = self._send("sync", req)
		except TransportError as e:
			return Result(UNKNOWN, sid, message=f"refund not confirmed: {e}")
		res = (((data or {}).get("SaleToPOIResponse") or {}).get("ReversalResponse") or {}).get("Response") or {}
		if res.get("Result") == "Success":
			return Result(APPROVED, sid, approval_code=sid, message="refunded")
		return Result(DECLINED, sid, message=res.get("ErrorCondition") or res.get("AdditionalResponse") or "refund refused")

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		try:
			resp = self._status(refund_ref, "Reversal")
		except (TransportError, ConnectorError) as e:
			return Result(UNKNOWN, refund_ref, message=str(e))
		return self._outcome(charge, refund_ref, resp, "ReversalResponse")
