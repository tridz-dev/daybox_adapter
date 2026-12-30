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

# Connector contract version this adapter speaks. v1: ``start``, ``status``, ``cancel``, ``refund``, ``refund_status``.
# v2 adds ``void``, ``batch_total``, ``parse_webhook``, ``ping`` and ``capabilities()``, all optional: a connector written
# for v1 keeps working unchanged. A connector sets ``contract`` to the version it was written for and ``min_contract`` to
# the oldest adapter contract it can run on; the registry refuses one that needs a newer contract than this.
CONNECTOR_CONTRACT = 2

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
	# The customer's mobile, when the bill names a customer (mobile money push such as M-Pesa needs it).
	phone: str | None = None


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


@dataclass
class BatchTotal:
	"""The acquirer's running or closed batch: what the terminal says it took, to compare with the till's card count at shift close."""

	count: int
	amount_minor: int
	currency: str
	batch_ref: str | None = None
	closed: bool = False


@dataclass
class WebhookEvent:
	"""A provider callback after its signature was checked. ``result`` is a hint: the adapter confirms it with ``status``."""

	terminal_ref: str
	result: Result
	kind: str = "payment"  # payment, refund or void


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

	def delete(self, url, headers=None):
		return self._send("DELETE", url, headers, None)

	def put(self, url, headers=None, body=None):
		return self._send("PUT", url, headers, body)


# ---- shared helpers every connector uses (one way to do each thing) ----------------------------------------------------

# ISO 4217 numeric codes, for providers that want them (terminal push APIs, Viva.com).
NUMERIC_CURRENCY = {"AED": "784", "SAR": "682", "QAR": "634", "OMR": "512", "BHD": "048", "KWD": "414", "JOD": "400", "EGP": "818",
	"INR": "356", "IDR": "360", "KES": "404", "TZS": "834", "UGX": "800", "RWF": "646", "ZMW": "967", "MWK": "454", "BWP": "072",
	"ZAR": "710", "NGN": "566", "GHS": "936", "ETB": "230", "MUR": "480", "USD": "840", "EUR": "978", "GBP": "826", "PLN": "985",
	"RON": "946", "BGN": "975", "CZK": "203", "HUF": "348", "DKK": "208", "SEK": "752", "NOK": "578", "CHF": "756", "MYR": "458",
	"SGD": "702", "AUD": "036", "NZD": "554", "CAD": "124", "JPY": "392"}
# Currencies a provider counts in whole units (DayBox always keeps two minor digits) and in three decimals.
ZERO_DECIMAL = {"BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"}
THREE_DECIMAL = {"BHD", "KWD", "OMR", "JOD", "TND", "LYD", "IQD"}


def numeric_currency(code: str) -> str:
	try:
		return NUMERIC_CURRENCY[code.upper()]
	except KeyError:
		raise ConnectorError(f"currency {code} has no ISO numeric code in NUMERIC_CURRENCY") from None


def decimal_amount(charge) -> float:
	"""The amount in the currency's own unit (12.50), for providers that take decimals."""
	return round(charge.amount_minor / 100, 2)


def masked(pan) -> str | None:
	"""Only the last four digits of a card number the provider already masked, as ``XXXX1234``."""
	digits = "".join(c for c in str(pan or "") if c.isdigit())
	return f"XXXX{digits[-4:]}" if len(digits) >= 4 else None


def stable_id(ref: str, kind: str = "pay", length: int = 32, alnum: bool = False) -> str:
	"""An id derived from our transaction number and the step, so a replay of the same step names the same thing."""
	import hashlib

	h = hashlib.sha256(f"{kind}:{ref}".encode()).hexdigest()
	out = h.upper() if alnum else h
	return out[:length]


class TokenCache:
	"""An OAuth or provider access token, fetched with ``fetch() -> (token, expires_in_seconds)`` and reused until a minute
	before it expires. One per connector instance."""

	def __init__(self, fetch, clock=None):
		import time

		self._fetch = fetch
		self._clock = clock or time.monotonic
		self._token = None
		self._until = 0.0

	def get(self, renew: bool = False) -> str:
		if self._token and not renew and self._clock() < self._until:
			return self._token
		token, ttl = self._fetch()
		self._token, self._until = token, self._clock() + max(30, int(ttl or 300) - 60)
		return token


class Connector:
	"""Base class. ``name`` is what ``daybox_card_terminal.connector`` names in site config."""

	name = ""
	label = ""
	countries: tuple = ()
	can_cancel = False
	# The customer pays by scanning a QR on the customer display (a pay link) rather than on a card machine.
	shows_qr = False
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

	# ---- calls: one way to talk to a provider --------------------------------------------------------------------------

	def call(self, method: str, url: str, headers: dict | None = None, body=None) -> tuple:
		"""``(status, json)`` of one request. A 5xx is a ``TransportError`` (the request may have been processed); 4xx comes back
		for the connector to read. Lost connections raise ``TransportError`` from ``Http``."""
		fn = {"GET": self.http.get, "DELETE": getattr(self.http, "delete", None)}.get(method.upper())
		code, data = fn(url, headers) if fn else self.http.post(url, headers, body)
		if code >= 500:
			raise TransportError(f"{self.label or self.name} HTTP {code}")
		return code, (data if isinstance(data, (dict, list)) else {} if data in (None, "") else data)

	def basic_token(self, url: str, user: str, secret: str, form: bytes | None = None, method: str = "POST",
		token_key: str = "access_token") -> tuple:
		"""Client-credentials sign-in with HTTP Basic: ``(token, expires_in)``. 400/401/403 is a ``ConnectorError`` (bad keys:
		nothing was sent), anything else unexpected a ``TransportError``."""
		import base64

		basic = base64.b64encode(f"{user}:{secret}".encode()).decode()
		headers = {"Authorization": f"Basic {basic}"}
		if form is not None:
			headers["Content-Type"] = "application/x-www-form-urlencoded"
		code, data = self.http.get(url, headers) if method == "GET" else self.http.post(url, headers, form if form is not None else b"")
		if code in (400, 401, 403):
			raise ConnectorError(f"{self.label or self.name} refused the credentials")
		if code != 200 or not isinstance(data, dict) or not data.get(token_key):
			raise TransportError(f"{self.label or self.name} sign-in HTTP {code}")
		return data[token_key], data.get("expires_in") or 300

	# Refunds of an approved payment (a return). ``charge`` is the refund (its own transaction number and amount);
	# ``original_ref`` and ``original`` are the sale's vendor reference and kept evidence. Same states and rules as a sale:
	# ``pending`` while the terminal completes it, ``unknown`` when the answer is lost, never ``declined`` for a transport error.
	can_refund = False

	def refund(self, charge: Charge, original_ref: str, original: dict) -> Result:
		raise ConnectorError(f"{self.name}: refunds are not supported; refund on the terminal and key its reference")

	def refund_status(self, charge: Charge, refund_ref: str, original_ref: str) -> Result:
		return self.status(charge, refund_ref)

	# ---- contract v2 (all optional; the defaults keep a v1 connector working) -----------------------------------------------
	# A connector turns a capability on by setting its flag and overriding the method. Unsupported calls raise
	# ``ConnectorError`` (never ``NotImplementedError``), so callers handle "not supported" the same way as a refusal.
	contract = 1  # the contract version this connector was written for
	min_contract = 1  # the oldest adapter contract it runs on
	can_void = False
	has_batch_total = False
	has_webhook = False
	has_ping = False

	def capabilities(self) -> dict:
		"""What this connector can do, for the till's setup screen and the conformance kit."""
		return {"contract": self.contract, "cancel": bool(self.can_cancel), "refund": bool(self.can_refund),
			"void": bool(self.can_void), "batch_total": bool(self.has_batch_total), "webhook": bool(self.has_webhook),
			"ping": bool(self.has_ping), "qr": bool(self.shows_qr)}

	def void(self, charge: Charge, original_ref: str, original: dict) -> Result:
		"""Reverse an approved payment before the acquirer settles it (no money leaves the shop's account). ``APPROVED`` means
		voided, ``PENDING`` the terminal is completing it, ``DECLINED`` the provider refused (already settled: use ``refund``),
		``UNKNOWN`` the answer was lost. Never ``DECLINED`` for a transport error."""
		raise ConnectorError(f"{self.name}: void is not supported; use refund")

	def batch_total(self, currency: str, batch_ref: str | None = None) -> BatchTotal:
		"""The terminal's batch total. A lost answer raises ``TransportError``; it is never reported as a total of zero."""
		raise ConnectorError(f"{self.name}: batch total is not supported; key the terminal's settlement slip")

	def parse_webhook(self, headers: dict, body: bytes) -> WebhookEvent | None:
		"""Check the provider's signature and read its callback. ``None`` for an event this connector ignores; a bad or missing
		signature raises ``ConnectorError`` so the endpoint answers 4xx and stores nothing."""
		raise ConnectorError(f"{self.name}: webhooks are not supported; the till polls status")

	def ping(self) -> dict:
		"""A read-only reachability and credentials check, ``{"ok": bool, "message": str}``. A transport error is
		``ok: False``, not an exception."""
		raise ConnectorError(f"{self.name}: ping is not supported")
