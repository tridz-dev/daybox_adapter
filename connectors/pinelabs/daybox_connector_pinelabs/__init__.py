# SPDX-License-Identifier: GPL-3.0-only
"""Pine Labs Plutus Cloud connector (India).

Source: "Pine Labs - Cloud Integration Guide" v1.37 (UploadBilledTransaction 5, GetStatus 6, CancelTransaction 7, linked
refund 5.4.12) and Pine Labs' cloud integration pages (hosts, ``StoreID``/``ClientID`` credentials, ``ResponseCode`` 1001
"still at the terminal", the forced cancel).

Flow: ``start`` uploads the bill (our transaction number, sequence 1, amount in paisa); Pine Labs answers a
``PlutusTransactionReferenceID`` and the bill waits on the terminal. ``status`` reads it: 0 with ``TXN APPROVED`` is approved,
``TXN VOIDED`` cancelled, 1001 still pending. ``cancel`` is ``CancelTransactionForced``. ``refund`` uploads a linked refund
(``TxnType`` 3 naming the sale's ``TransactionLogId``), completed on the terminal and read like a sale.

The Plutus hosts answer only from India (and Malaysia): a server elsewhere sets ``base_url`` to a proxy.

Site config ``daybox_card_terminal``::

    {"connector": "pinelabs_cloud", "test_mode": true, "merchant_id": "1234", "security_token": "...",
     "store_id": "...", "client_id": "...",                       # newer cloud credentials, or
     "store_pos_code": "MP123015", "imei": "<till id>",           # the guide's store POS code and device id
     "allowed_payment_mode": "1", "auto_cancel_minutes": 10}
"""

from __future__ import annotations

__version__ = "0.1.0"

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError,
	Result, TransportError)

UAT = "https://www.plutuscloudserviceuat.in:8201"
LIVE = "https://www.plutuscloudservice.in:8201"
PATH = "/API/CloudBasedIntegration/V1/"
# AllowedPaymentMode codes (guide 5.1); "0" lets the terminal offer everything it has enabled.
MODES = {"all": "0", "card": "1", "upi": "10", "bharat_qr": "11", "brand_emi": "6", "bank_emi": "20", "wallet": "4"}
PENDING_CODES = (1001,)
DECLINE_WORDS = ("DECLINE", "FAILED", "REJECT", "INVALID CARD", "INSUFFICIENT")


def _evidence(data):
	rows = data.get("TransactionData") or []
	ev = {r.get("Tag"): r.get("Value") for r in rows if isinstance(r, dict) and r.get("Tag")}
	for k in ("CardNumber", "Card Number"):  # masked by Pine Labs already (RBI); only the last four are kept
		if k in ev:
			ev["MaskedCardNumber"] = "XXXX" + str(ev.pop(k))[-4:]
	if "Approval Code" in ev and "ApprovalCode" not in ev:
		ev["ApprovalCode"] = ev.pop("Approval Code")
	return ev


def _num(v):
	return int(v) if str(v).isdigit() else v


class PineLabsCloud(Connector):
	name = "pinelabs_cloud"
	label = "Pine Labs (Plutus cloud)"
	countries = ("IN",)
	can_cancel = True
	can_refund = True
	required = ("merchant_id", "security_token")
	secret_keys = ("security_token",)

	def validate(self):
		super().validate()
		if not (self.cfg.get("store_id") or self.cfg.get("store_pos_code")):
			raise ConnectorError("pinelabs_cloud: set store_id (and client_id) or store_pos_code")

	def _url(self, endpoint):
		base = (self.cfg.get("base_url") or (UAT if self.cfg.get("test_mode") else LIVE)).rstrip("/")
		if "/API/" not in base:
			base += PATH.rstrip("/")
		return f"{base}/{endpoint}"

	def _auth(self):
		body = {"MerchantID": _num(self.cfg["merchant_id"]), "SecurityToken": self.cfg["security_token"]}
		if self.cfg.get("store_id"):
			body["StoreID"] = self.cfg["store_id"]
		if self.cfg.get("client_id"):
			body["ClientID"] = self.cfg["client_id"]
		if self.cfg.get("store_pos_code"):
			body["MerchantStorePosCode"] = self.cfg["store_pos_code"]
		if self.cfg.get("imei"):
			body["IMEI"] = self.cfg["imei"]
		return body

	def _post(self, endpoint, body):
		code, data = self.http.post(self._url(endpoint), {"Content-Type": "application/json"}, {**self._auth(), **body})
		if code >= 500:
			raise TransportError(f"Pine Labs HTTP {code}")
		return data if isinstance(data, dict) else {}

	def _upload(self, charge, extra, waiting_text):
		currencies = tuple(self.cfg.get("currencies") or ("INR",))
		if charge.currency not in currencies:
			raise ConnectorError(f"Pine Labs: currency {charge.currency} not enabled (currencies: {', '.join(currencies)})")
		body = {"TransactionNumber": charge.attempt_id, "SequenceNumber": 1, "Amount": int(charge.amount_minor),
			"AutoCancelDurationInMinutes": int(self.cfg.get("auto_cancel_minutes") or 10), **extra}
		if charge.cashier:
			body["UserID"] = charge.cashier[:30]
		try:
			data = self._post("UploadBilledTransaction", body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"upload not confirmed: {e}")
		ref = data.get("PlutusTransactionReferenceID")
		if data.get("ResponseCode") == 0 and ref:
			return Result(PENDING, str(ref), message="sent to the Pine Labs terminal", display={"text": waiting_text.format(ref=ref)})
		# a refusal with no reference never reached a terminal (credentials, store, device): nothing to pay
		return Result(DECLINED, None, message=str(data.get("ResponseMessage") or "refused by Pine Labs"))

	def start(self, charge: Charge) -> Result:
		mode = self.cfg.get("allowed_payment_mode") or MODES.get(charge.mode_hint or "card", "1")
		extra = {"AllowedPaymentMode": str(mode)}
		if self.cfg.get("force_cancel_on_back") is not None:
			extra["ForceCancelOnBack"] = bool(self.cfg["force_cancel_on_back"])
		return self._upload(charge, extra, "Reference {ref}")

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			data = self._post("GetCloudBasedTxnStatus", {"PlutusTransactionReferenceID": _num(terminal_ref)})
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		code = data.get("ResponseCode")
		msg = str(data.get("ResponseMessage") or "").upper().replace(" ", "")
		ev = _evidence(data)
		if code == 0 and "APPROVED" in msg:
			return Result(APPROVED, terminal_ref, approval_code=ev.get("ApprovalCode") or ev.get("RRN"), message="approved", evidence=ev)
		if "VOID" in msg or "CANCEL" in msg:
			return Result(CANCELLED, terminal_ref, message=data.get("ResponseMessage"), evidence=ev)
		if code in PENDING_CODES:
			return Result(PENDING, terminal_ref, message=data.get("ResponseMessage") or "waiting at the terminal")
		if code not in (0, None) and any(w.replace(" ", "") in msg for w in DECLINE_WORDS):
			return Result(DECLINED, terminal_ref, message=data.get("ResponseMessage"), evidence=ev)
		return Result(PENDING, terminal_ref, message=data.get("ResponseMessage") or "waiting at the terminal")

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		body = {"PlutusTransactionReferenceID": _num(terminal_ref), "Amount": int(charge.amount_minor), "TakeToHomeScreen": True,
			"ConfirmationRequired": True}
		try:
			data = self._post(self.cfg.get("cancel_endpoint") or "CancelTransactionForced", body)
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if data.get("ResponseCode") == 0:
			# accepted, but a card may have been tapped in the same second: the outcome still comes from status
			return Result(PENDING, terminal_ref, message="cancel requested")
		return Result(PENDING, terminal_ref, message=str(data.get("ResponseMessage") or "cancel refused: it may be paid already"))

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		txn_id = (original or {}).get("TransactionLogId")
		if not txn_id:
			raise ConnectorError("Pine Labs refund: the sale's TransactionLogId was not recorded; refund on the terminal")
		return self._upload(charge, {"AllowedPaymentMode": "1", "TxnType": 3, "TransactionId": str(txn_id)}, "Refund reference {ref}")
