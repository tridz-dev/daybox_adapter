# SPDX-License-Identifier: GPL-3.0-only
"""Example connector: a terminal whose vendor SDK only runs on the shop PC (a Windows DLL such as the Pine Labs wired
integration DLL or a Magnati ECR DLL, or a Java socket JAR).

The SDK is wrapped by a tiny "bridge" service on the till PC (any language; it is the only piece that links the vendor
binary). The adapter reaches it over the shop LAN or a tunnel and speaks this JSON protocol:

    POST {bridge_url}/sale    {"ref": "PA-0001", "amount_minor": 100000, "currency": "INR"}  -> {"ref": "...", "state": "pending"}
    GET  {bridge_url}/status/PA-0001                                                       -> {"state": "approved", "approval_code": "..", "rrn": "..", "tid": "..", "last4": "1234"}
    POST {bridge_url}/cancel/PA-0001                                                       -> {"ok": true}

``state`` is one of approved, declined, cancelled, pending, unknown. The bridge authenticates the adapter with the
``X-Bridge-Key`` header and keeps its own record by ``ref`` so ``status`` survives a bridge restart.
"""

from daybox_adapter.terminals.base import (APPROVED, CANCELLED, DECLINED, PENDING, STATES, UNKNOWN, Charge, Connector, Result,
	TransportError)


class LocalBridge(Connector):
	name = "local_bridge"
	label = "Card machine through a local bridge"
	countries = ("IN", "AE")
	can_cancel = True
	required = ("bridge_url", "bridge_key")
	secret_keys = ("bridge_key",)

	def _h(self):
		return {"X-Bridge-Key": self.cfg["bridge_key"], "Content-Type": "application/json"}

	def _url(self, path):
		return self.cfg["bridge_url"].rstrip("/") + path

	@staticmethod
	def _result(ref, data):
		state = data.get("state") if data.get("state") in STATES else UNKNOWN
		ev = {"RRN": data.get("rrn"), "TID": data.get("tid")}
		if data.get("last4"):
			ev["MaskedCardNumber"] = "XXXX" + str(data["last4"])[-4:]
		return Result(state, ref, approval_code=data.get("approval_code"), message=data.get("message"),
			evidence={k: v for k, v in ev.items() if v})

	def start(self, charge: Charge) -> Result:
		try:
			code, data = self.http.post(self._url("/sale"), self._h(),
				{"ref": charge.attempt_id, "amount_minor": charge.amount_minor, "currency": charge.currency})
		except TransportError as e:
			return Result(UNKNOWN, charge.attempt_id, message=str(e))
		if code != 200:
			return Result(UNKNOWN, charge.attempt_id, message=f"bridge HTTP {code}")
		return self._result(charge.attempt_id, data)

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			code, data = self.http.get(self._url(f"/status/{terminal_ref}"), self._h())
		except TransportError as e:
			return Result(UNKNOWN, terminal_ref, message=str(e))
		return self._result(terminal_ref, data) if code == 200 else Result(UNKNOWN, terminal_ref, message=f"bridge HTTP {code}")

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		try:
			self.http.post(self._url(f"/cancel/{terminal_ref}"), self._h(), {})
		except TransportError:
			pass
		return Result(PENDING, terminal_ref, message="cancel requested")


__all__ = ["LocalBridge", "APPROVED", "DECLINED", "CANCELLED"]
