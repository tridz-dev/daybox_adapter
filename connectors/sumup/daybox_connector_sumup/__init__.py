# SPDX-License-Identifier: GPL-3.0-only
"""SumUp Solo readers through the SumUp Cloud API (UK and EU).

From SumUp's API reference (``Authorization: Bearer <API key>``):

    checkout  POST https://api.sumup.com/v0.1/merchants/{merchant}/readers/{reader}/checkout
              {"total_amount": {"currency", "minor_unit": 2, "value"}} -> data.client_transaction_id, data.checkout_id
    status    GET  .../readers/{reader}/checkout/{checkout_id} -> data.status pending | successful | failed
    cancel    POST .../readers/{reader}/terminate
    refund    GET  /v2.1/merchants/{merchant}/transactions?client_transaction_id=... -> id;
              POST /v1.0/merchants/{merchant}/payments/{id}/refunds {"amount": <major units, decimal>}

Site config::  {"connector": "sumup_reader", "api_key": "sup_sk_...", "merchant_code": "MC...", "reader_id": "rdr_..."}
"""

from __future__ import annotations

from daybox_adapter.terminals.base import (APPROVED, DECLINED, PENDING, UNKNOWN, Charge, Connector, ConnectorError, Result,
	TransportError)

__version__ = "0.1.0"
API = "https://api.sumup.com"


class SumUpReader(Connector):
	name = "sumup_reader"
	label = "SumUp reader"
	countries = ("GB", "IE", "FR", "DE", "NL", "BE", "ES", "IT", "PT", "AT", "PL", "CH", "SE", "DK", "FI", "NO")
	can_cancel = True
	can_refund = True
	required = ("api_key", "merchant_code", "reader_id")
	secret_keys = ("api_key",)

	def _h(self):
		return {"Authorization": f"Bearer {self.cfg['api_key']}", "Content-Type": "application/json"}

	def _reader(self, tail=""):
		return f"{API}/v0.1/merchants/{self.cfg['merchant_code']}/readers/{self.cfg['reader_id']}{tail}"

	def start(self, charge: Charge) -> Result:
		body = {"total_amount": {"currency": charge.currency, "minor_unit": 2, "value": int(charge.amount_minor)}}
		if self.cfg.get("return_url"):
			body["return_url"] = self.cfg["return_url"]
		try:
			code, data = self.http.post(self._reader("/checkout"), self._h(), body)
		except TransportError as e:
			return Result(UNKNOWN, message=f"checkout not confirmed: {e}")
		if code >= 500:
			return Result(UNKNOWN, message=f"SumUp HTTP {code}")
		d = (data or {}).get("data") or {}
		if code >= 400 or not (d.get("checkout_id") or d.get("client_transaction_id")):
			err = (data or {}).get("errors") or (data or {}).get("detail") or (data or {}).get("message")
			return Result(DECLINED, None, message=str(err or f"refused ({code})"))
		ref = d.get("checkout_id") or d.get("client_transaction_id")
		return Result(PENDING, ref, message="sent to the reader", evidence={"reference": d.get("client_transaction_id")},
			display={"text": "Tap, insert or swipe on the SumUp reader"})

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self.http.get(self._reader(f"/checkout/{terminal_ref}"), self._h())
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		if code >= 400:
			return Result(UNKNOWN, terminal_ref, message=f"SumUp HTTP {code}")
		d = (data or {}).get("data") or data or {}
		st = str(d.get("status") or "").lower()
		if st == "successful":
			return Result(APPROVED, terminal_ref, approval_code=d.get("client_transaction_id") or terminal_ref, message="approved",
				evidence={"reference": d.get("client_transaction_id"), "TransactionLogId": d.get("client_transaction_id")})
		if st == "failed":
			return Result(DECLINED, terminal_ref, message=d.get("failure_reason") or "failed")
		return Result(PENDING, terminal_ref, message="waiting for the card")

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			self.http.post(self._reader("/terminate"), self._h(), {})
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		return Result(PENDING, terminal_ref, message="cancel requested")

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		ctid = (original or {}).get("TransactionLogId") or (original or {}).get("reference")
		if not ctid:
			raise ConnectorError("SumUp refund: the sale's transaction id was not recorded; refund in the SumUp app")
		try:
			code, tx = self.http.get(f"{API}/v2.1/merchants/{self.cfg['merchant_code']}/transactions?client_transaction_id={ctid}", self._h())
		except TransportError as e:
			raise ConnectorError(f"SumUp refund: the sale could not be read ({e}); nothing was sent") from e
		txid = (tx or {}).get("id")
		if code >= 400 or not txid:
			raise ConnectorError("SumUp refund: the sale was not found at SumUp")
		try:
			code, data = self.http.post(f"{API}/v1.0/merchants/{self.cfg['merchant_code']}/payments/{txid}/refunds", self._h(),
				{"amount": round(charge.amount_minor / 100, 2)})
		except TransportError as e:
			return Result(UNKNOWN, txid, message=f"refund not confirmed: {e}")
		if code in (200, 201, 204):
			return Result(APPROVED, txid, approval_code=txid, message="refunded")
		if code >= 500:
			return Result(UNKNOWN, txid, message=f"SumUp HTTP {code}")
		return Result(DECLINED, None, message=str((data or {}).get("message") or f"refund refused ({code})"))
