# SPDX-License-Identifier: GPL-3.0-only
"""Pine Labs Plutus Cloud connector (India; worth asking Pine Labs whether UAE terminals take the same API).

Source: "Pine Labs - Cloud Integration Guide" v1.37 (UploadBilledTransaction section 5, GetStatus section 6,
CancelTransaction section 7, post-back section 8). Flow:

1. ``start``: UploadBilledTransaction with our attempt id as ``TransactionNumber`` and ``SequenceNumber`` 1. Pine Labs answers
   a numeric ``PlutusTransactionReferenceID``; the bill now waits on the Plutus terminal linked to the store POS code
   (the cashier picks it on the terminal, or it pops up when the IMEI/terminal mapping is one to one).
2. ``status``: GetStatus with that reference id. ``ResponseCode`` 0 and ``TXN APPROVED`` is approved; ``TXN VOIDED`` is
   cancelled; any other answer is still pending until the till's deadline, after which the till records ``unknown``.
3. ``cancel``: CancelTransaction (only while the transaction is still open on the terminal).

Amounts are in paisa (minor units), which is what the till already sends.

Site config ``daybox_card_terminal`` (per POS Profile under ``profiles``)::

    {"connector": "pinelabs_cloud", "base_url": "https://www.plutuscloudserviceuat.in:8201",
     "merchant_id": "1234", "security_token": "...", "store_pos_code": "MP123015", "imei": "<till id registered with Pine Labs>",
     "allowed_payment_mode": "1", "auto_cancel_minutes": 5}

The UAT host is from the guide. The endpoint paths are not printed in the guide's text (they are in its flow figure and in the
onboarding pack), so they are configurable; the defaults below are the paths Pine Labs issues for cloud integration and must be
checked against the onboarding pack before go-live.
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TransportError)

UPLOAD = "/API/CloudBasedIntegration/V1/UploadBilledTransaction"
STATUS = "/API/CloudBasedIntegration/V1/GetCloudBasedTxnStatus"
CANCEL = "/API/CloudBasedIntegration/V1/CancelTransaction"
# AllowedPaymentMode codes from the guide (section 5.1); "0" lets the terminal offer everything it has enabled.
MODES = {"all": "0", "card": "1", "cash": "2", "points": "3", "wallet": "4", "brand_emi": "6", "upi": "10", "bharat_qr": "11",
	"bank_emi": "20"}
DECLINE_WORDS = ("DECLINE", "FAILED", "REJECT", "INVALID CARD", "INSUFFICIENT")


def _evidence(data):
	rows = data.get("TransactionData") or []
	ev = {r.get("Tag"): r.get("Value") for r in rows if isinstance(r, dict) and r.get("Tag")}
	for k in ("CardNumber", "Card Number"):  # the guide's samples are already masked (RBI); keep only the last four
		if k in ev:
			ev["MaskedCardNumber"] = "XXXX" + str(ev.pop(k))[-4:]
	return ev


class PineLabsCloud(Connector):
	name = "pinelabs_cloud"
	label = "Pine Labs (Plutus cloud)"
	countries = ("IN",)
	can_cancel = True
	can_refund = True
	required = ("base_url", "merchant_id", "security_token", "store_pos_code")
	secret_keys = ("security_token",)

	def _url(self, key, default):
		return self.cfg["base_url"].rstrip("/") + (self.cfg.get(key) or default)

	def _auth(self):
		body = {"MerchantID": int(self.cfg["merchant_id"]) if str(self.cfg["merchant_id"]).isdigit() else self.cfg["merchant_id"],
			"SecurityToken": self.cfg["security_token"], "MerchantStorePosCode": self.cfg["store_pos_code"]}
		if self.cfg.get("imei"):
			body["IMEI"] = self.cfg["imei"]
		return body

	def _post(self, key, default, body):
		code, data = self.http.post(self._url(key, default), {"Content-Type": "application/json"}, body)
		if code >= 500:
			raise TransportError(f"Pine Labs HTTP {code}")
		return data if isinstance(data, dict) else {}

	def start(self, charge: Charge) -> Result:
		if charge.currency not in ("INR", "AED"):
			raise ConnectorError(f"Pine Labs cloud: currency {charge.currency} not supported")
		mode = self.cfg.get("allowed_payment_mode") or MODES.get(charge.mode_hint or "card", "1")
		body = {**self._auth(), "TransactionNumber": charge.attempt_id, "SequenceNumber": 1, "AllowedPaymentMode": str(mode),
			"Amount": int(charge.amount_minor), "AutoCancelDurationInMinutes": int(self.cfg.get("auto_cancel_minutes") or 5)}
		if charge.cashier:
			body["UserID"] = charge.cashier[:30]
		if self.cfg.get("force_cancel_on_back") is not None:
			body["ForceCancelOnBack"] = bool(self.cfg["force_cancel_on_back"])
		try:
			data = self._post("upload_path", UPLOAD, body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"upload not confirmed: {e}")
		ref = data.get("PlutusTransactionReferenceID")
		if data.get("ResponseCode") == 0 and ref:
			return Result(PENDING, str(ref), message="sent to the Pine Labs terminal",
				display={"text": f"Pay on the card machine. Reference {ref}"})
		# A refusal with no reference never reached a terminal (bad IMEI, token, store code): nothing to pay.
		return Result(DECLINED, None, message=str(data.get("ResponseMessage") or "refused by Pine Labs"))

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		body = {**self._auth(), "PlutusTransactionReferenceID": int(terminal_ref) if str(terminal_ref).isdigit() else terminal_ref,
			"TransactionNumber": charge.attempt_id}
		try:
			data = self._post("status_path", STATUS, body)
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		msg = str(data.get("ResponseMessage") or "").upper().replace(" ", "")
		ev = _evidence(data)
		if data.get("ResponseCode") == 0 and "APPROVED" in msg:
			return Result(APPROVED, terminal_ref, approval_code=ev.get("ApprovalCode") or ev.get("RRN"), message="approved",
				evidence=ev)
		if "VOID" in msg or "CANCEL" in msg:
			return Result(CANCELLED, terminal_ref, message=data.get("ResponseMessage"), evidence=ev)
		if data.get("ResponseCode") not in (0, None) and any(w.replace(" ", "") in msg for w in DECLINE_WORDS):
			return Result(DECLINED, terminal_ref, message=data.get("ResponseMessage"), evidence=ev)
		return Result(PENDING, terminal_ref, message=data.get("ResponseMessage") or "waiting at the terminal")

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		"""Linked refund of a card sale (guide 5.4.12): an upload with ``TxnType`` 3 naming the sale's ``TransactionId``
		(its ``TransactionLogId``). The cashier completes it on the terminal; ``refund_status`` reads it like a sale."""
		txn_id = (original or {}).get("TransactionLogId")
		if not txn_id:
			raise ConnectorError("Pine Labs refund: the sale's TransactionLogId was not recorded; refund on the terminal")
		body = {**self._auth(), "TransactionNumber": charge.attempt_id, "SequenceNumber": 1, "AllowedPaymentMode": "1",
			"Amount": int(charge.amount_minor), "AutoCancelDurationInMinutes": int(self.cfg.get("auto_cancel_minutes") or 5),
			"TxnType": 3, "TransactionId": str(txn_id)}
		if charge.cashier:
			body["UserID"] = charge.cashier[:30]
		try:
			data = self._post("upload_path", UPLOAD, body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"refund upload not confirmed: {e}")
		ref = data.get("PlutusTransactionReferenceID")
		if data.get("ResponseCode") == 0 and ref:
			return Result(PENDING, str(ref), message="refund sent to the Pine Labs terminal",
				display={"text": f"Complete the refund on the card machine. Reference {ref}"})
		return Result(DECLINED, None, message=str(data.get("ResponseMessage") or "refund refused by Pine Labs"))

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		body = {**self._auth(), "PlutusTransactionReferenceID": int(terminal_ref) if str(terminal_ref).isdigit() else terminal_ref,
			"Amount": int(charge.amount_minor)}
		if self.cfg.get("force_cancel"):
			body["IsForceCancel"] = True
		try:
			data = self._post("cancel_path", CANCEL, body)
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if data.get("ResponseCode") == 0:
			# Cancel accepted, but a card may have been tapped in the same second: the till still reads status.
			return Result(PENDING, terminal_ref, message="cancel requested")
		return Result(PENDING, terminal_ref, message=str(data.get("ResponseMessage") or "cancel refused: it may be paid already"))
