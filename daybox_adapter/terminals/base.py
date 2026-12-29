# SPDX-License-Identifier: GPL-3.0-only
"""Card-terminal connector contract (docs/research/PAYMENT_TERMINALS_UAE_INDIA.md section 5.2, CARD_TERMINALS.md).

A connector turns "charge this attempt" into one vendor's API calls and answers in the same states as the till's
``PayOutcome``: ``approved``, ``declined``, ``cancelled``, ``pending`` (still at the terminal) or ``unknown`` (cannot tell
whether money moved). Rules every connector keeps:

- a transport error after a request may have left this server is ``unknown``, never ``declined``;
- ``status`` is read-only and idempotent;
- ``cancel`` is a request; the final state still comes from ``status``;
- no card number, expiry or CVV is ever stored or returned (only a masked PAN the vendor already masked).

This module imports nothing from Frappe, so connectors are unit-tested with plain ``python3 -m unittest``.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field

APPROVED, DECLINED, CANCELLED, PENDING, UNKNOWN = "approved", "declined", "cancelled", "pending", "unknown"
STATES = (APPROVED, DECLINED, CANCELLED, PENDING, UNKNOWN)
# What a connector may keep from a vendor answer as evidence; anything else is dropped (no PAN, no expiry).
EVIDENCE_KEYS = ("TID", "MID", "RRN", "ApprovalCode", "PaymentMode", "CardType", "MaskedCardNumber", "AcquirerName",
	"BatchNumber", "Invoice", "TransactionDate", "TransactionTime", "state", "reference", "orderReference", "paymentUrl",
	"TransactionLogId",
	# set on an ``unknown`` that is an outcome, not a failed read: money moved but not as asked (a supervisor decides)
	"review")


class ConnectorError(Exception):
	"""Raised before anything was sent (bad config, refused locally). Safe to retry; the attempt never reached the vendor."""


class TransportError(Exception):
	"""The request may have reached the vendor. Callers map it to ``unknown``."""


@dataclass
class Charge:
	attempt_id: str
	amount_minor: int
	currency: str
	cashier: str | None = None
	mode_hint: str | None = None  # e.g. "card", "upi", "all"


@dataclass
class Result:
	state: str
	terminal_ref: str | None = None  # the vendor's id for this attempt (Plutus reference id, N-Genius order ref)
	approval_code: str | None = None
	message: str | None = None
	evidence: dict = field(default_factory=dict)
	# What the till shows the customer while waiting, e.g. a pay-by-link URL rendered as a QR on the customer display.
	display: dict = field(default_factory=dict)

	def __post_init__(self):
		if self.state not in STATES:
			raise ValueError(f"unknown state {self.state!r}")
		self.evidence = {k: v for k, v in (self.evidence or {}).items() if k in EVIDENCE_KEYS}


class Http:
	"""Smallest JSON-over-HTTPS client. Tests pass a recorded fake with the same ``post``/``get`` signature."""

	def __init__(self, timeout_s: float = 15.0):
		self.timeout_s = timeout_s

	def _send(self, method, url, headers, body):
		data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
		req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
		try:
			with urllib.request.urlopen(req, timeout=self.timeout_s) as r:  # noqa: S310  vendor host from site config
				raw = r.read()
		except urllib.error.HTTPError as e:
			raw = e.read()
			try:
				return e.code, json.loads(raw or b"{}")
			except ValueError:
				return e.code, {"raw": raw[:500].decode("utf-8", "replace")}
		except (urllib.error.URLError, TimeoutError, OSError) as e:
			raise TransportError(str(e)) from e
		try:
			return 200, json.loads(raw or b"{}")
		except ValueError as e:
			raise TransportError(f"not JSON: {raw[:200]!r}") from e

	def post(self, url, headers=None, body=None):
		return self._send("POST", url, headers, body)

	def get(self, url, headers=None):
		return self._send("GET", url, headers, None)


class Connector:
	"""Base class. ``name`` is what ``daybox_card_terminal.connector`` names in site config."""

	name = ""
	label = ""
	countries: tuple = ()
	can_cancel = False
	# Fields of ``daybox_card_terminal`` this connector needs; checked by ``validate``.
	required: tuple = ()
	secret_keys: tuple = ()  # never echoed by ``describe``

	def __init__(self, cfg: dict, http: Http | None = None):
		self.cfg = dict(cfg or {})
		self.http = http or Http(float(self.cfg.get("timeout_s") or 15))
		self.validate()

	def validate(self):
		missing = [k for k in self.required if not str(self.cfg.get(k) or "").strip()]
		if missing:
			raise ConnectorError(f"{self.name}: missing config {', '.join(missing)}")

	def describe(self) -> dict:
		return {"connector": self.name, "label": self.label, "countries": list(self.countries), "can_cancel": self.can_cancel,
			"config": {k: ("***" if k in self.secret_keys else v) for k, v in self.cfg.items()}}

	def start(self, charge: Charge) -> Result:
		raise NotImplementedError

	def status(self, charge: Charge, terminal_ref: str) -> Result:
		raise NotImplementedError

	def cancel(self, charge: Charge, terminal_ref: str) -> Result:
		return Result(UNKNOWN, terminal_ref, message="cancel not supported: cancel on the terminal, then refresh the status")

	# Refunds of an approved payment (a return). ``charge`` is the refund (its own transaction number and amount);
	# ``original_ref`` and ``original`` are the sale's vendor reference and kept evidence. Same states and rules as a sale:
	# ``pending`` while the terminal completes it, ``unknown`` when the answer is lost, never ``declined`` for a transport error.
	can_refund = False

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		raise ConnectorError(f"{self.name}: refunds are not supported; refund on the terminal and key its reference")

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		return self.status(charge, refund_ref)
