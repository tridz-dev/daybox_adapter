# SPDX-License-Identifier: GPL-3.0-only
"""In-memory terminal for tests and the demo shop. Amounts ending in 13 paisa/fils decline, 99 stay unknown, others approve on
the second status read (so the till's waiting screen is seen)."""

from __future__ import annotations

from daybox_adapter.terminals.base import APPROVED, CANCELLED, DECLINED, PENDING, UNKNOWN, Charge, Connector, Result

_STATE: dict = {}


class FakeTerminal(Connector):
	name = "fake"
	label = "Demo card machine"
	countries = ("IN", "AE")
	can_cancel = True
	can_refund = True

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		return Result(APPROVED, f"FAKE-R-{charge.attempt_id}", approval_code="R" + charge.attempt_id[-6:], message="refunded")

	def start(self, charge: Charge) -> Result:
		ref = f"FAKE-{charge.attempt_id}"
		_STATE.setdefault(ref, {"reads": 0, "cancelled": False})
		return Result(PENDING, ref, message="sent to the demo card machine", display={"text": "Tap or insert the card"})

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		s = _STATE.get(terminal_ref)
		if s is None:
			return Result(UNKNOWN, terminal_ref, message="no such attempt on the demo machine")
		if s["cancelled"]:
			return Result(CANCELLED, terminal_ref)
		s["reads"] += 1
		cents = charge.amount_minor % 100
		if s["reads"] < 2:
			return Result(PENDING, terminal_ref)
		if cents == 13:
			return Result(DECLINED, terminal_ref, message="DECLINED BY BANK")
		if cents == 99:
			return Result(UNKNOWN, terminal_ref, message="terminal went silent")
		return Result(APPROVED, terminal_ref, approval_code=f"A{sum(map(ord, terminal_ref)) % 1_000_000:06d}",
			evidence={"TID": "DEMO0001", "PaymentMode": "CARD", "MaskedCardNumber": "XXXX4242", "TransactionLogId": terminal_ref})

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		s = _STATE.get(terminal_ref)
		if s and s["reads"] < 2:
			s["cancelled"] = True
		return Result(PENDING, terminal_ref, message="cancel requested")
