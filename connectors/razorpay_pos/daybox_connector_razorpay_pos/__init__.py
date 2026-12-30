# SPDX-License-Identifier: GPL-3.0-only
"""Razorpay POS (Ezetap Android devices), India: a payment pushed to the device by its id ("P2P" API).

Ezetap API (credentials from the Razorpay POS team: username, app key, device id):

    pay     POST {host}/api/3.0/p2padapter/pay     {username, appKey, pushTo: {deviceId: "<id>|ezetap_android"}, mode, amount,
                                                    externalRefNumber}                     -> success, p2pRequestId
    status  POST {host}/api/3.0/p2padapter/status  {username, appKey, origP2pRequestId}
            -> status AUTHORIZED + messageCode P2P_DEVICE_TXN_DONE: paid (authCode, txnId, cardLastFourDigit);
               FAILED or P2P_DEVICE_CANCELED: not paid; P2P_DEVICE_RECEIVED | P2P_DEVICE_SENT | P2P_STATUS_QUEUED: waiting
    cancel  POST {host}/api/3.0/p2padapter/cancel  {username, appKey, pushTo, origP2pRequestId}
    refund  POST {host}/api/2.0/payment/unified/refund {username, appKey, amount, originalTransactionId, externalRefNumber}

Hosts: ``https://demo.ezetap.com`` (test), ``https://www.ezetap.com`` (live). Amounts are rupees.

Site config::  {"connector": "razorpay_pos", "test_mode": true, "username": "...", "app_key": "...", "device_id": "...",
                "mode": "ALL" | "CARD" | "UPI"}
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TransportError, decimal_amount, masked)

__version__ = "0.1.0"
WAITING = ("P2P_DEVICE_RECEIVED", "P2P_DEVICE_SENT", "P2P_STATUS_QUEUED")


class RazorpayPos(Connector):
	name = "razorpay_pos"
	label = "Razorpay POS"
	countries = ("IN",)
	can_cancel = True
	can_refund = True
	required = ("username", "app_key", "device_id")
	secret_keys = ("app_key",)

	def _url(self, path):
		host = self.cfg.get("base_url") or ("https://demo.ezetap.com" if self.cfg.get("test_mode") else "https://www.ezetap.com")
		return f"{host.rstrip('/')}{path}"

	def _auth(self):
		return {"username": self.cfg["username"], "appKey": self.cfg["app_key"]}

	def _push(self):
		return {"pushTo": {"deviceId": f"{self.cfg['device_id']}|ezetap_android"}}

	def _post(self, path, body):
		return self.call("POST", self._url(path), {"Content-Type": "application/json"}, {**self._auth(), **body})

	def start(self, charge: Charge) -> Result:
		if charge.currency != "INR":
			raise ConnectorError(f"Razorpay POS takes INR, not {charge.currency}")
		body = {**self._push(), "mode": str(self.cfg.get("mode") or "ALL").upper(), "amount": decimal_amount(charge),
			"externalRefNumber": charge.attempt_id[:40]}
		try:
			code, data = self._post("/api/3.0/p2padapter/pay", body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"push not confirmed: {e}")
		if data.get("success") and not data.get("errorCode") and data.get("p2pRequestId"):
			return Result(PENDING, str(data["p2pRequestId"]), message="sent to the device", display={"text": "Pay on the Razorpay POS device"})
		return Result(DECLINED, None, message=str(data.get("errorMessage") or "refused by Razorpay POS"))

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self._post("/api/3.0/p2padapter/status", {"origP2pRequestId": terminal_ref})
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if not data.get("success") or data.get("errorCode"):
			return Result(UNKNOWN, terminal_ref, message=str(data.get("errorMessage") or "status not read"))
		st, mc = data.get("status"), data.get("messageCode")
		if st == "AUTHORIZED" and mc == "P2P_DEVICE_TXN_DONE":
			amt = data.get("amount")
			if amt not in (None, "") and round(float(amt) * 100) != charge.amount_minor:
				return Result(UNKNOWN, terminal_ref, message=f"paid {amt}", evidence={"review": "amount_mismatch"})
			return Result(APPROVED, terminal_ref, approval_code=data.get("authCode") or data.get("txnId"), message="approved",
				evidence={"reference": data.get("txnId"), "TransactionLogId": data.get("txnId"), "RRN": data.get("reverseReferenceNumber"),
					"PaymentMode": data.get("paymentMode"), "CardType": data.get("paymentCardBrand"),
					"MaskedCardNumber": masked(data.get("cardLastFourDigit"))})
		if st in ("VOIDED", "AUTHORIZED_REFUNDED"):
			return Result(CANCELLED, terminal_ref, message=st)
		if mc == "P2P_DEVICE_CANCELED":
			return Result(CANCELLED, terminal_ref, message="cancelled on the device")
		if st == "FAILED":
			return Result(DECLINED, terminal_ref, message=data.get("message") or "failed")
		return Result(PENDING, terminal_ref, message=(mc or "waiting").replace("_", " ").lower())

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			self._post("/api/3.0/p2padapter/cancel", {**self._push(), "origP2pRequestId": terminal_ref})
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		return Result(PENDING, terminal_ref, message="cancel requested")

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		txn = (original or {}).get("TransactionLogId")
		if not txn:
			raise ConnectorError("Razorpay POS refund: the sale's transaction id was not recorded; refund on the device")
		try:
			code, data = self._post("/api/2.0/payment/unified/refund", {"amount": decimal_amount(charge), "originalTransactionId": txn,
				"externalRefNumber": charge.attempt_id[:40]})
		except TransportError as e:
			return Result(UNKNOWN, original_ref, message=f"refund not confirmed: {e}")
		if data.get("success") and not data.get("errorCode"):
			return Result(APPROVED, data.get("txnId") or original_ref, approval_code=data.get("authCode") or data.get("txnId"), message="refunded")
		return Result(DECLINED, None, message=str(data.get("errorMessage") or "refund refused"))
