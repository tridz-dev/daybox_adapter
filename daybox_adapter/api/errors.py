# SPDX-License-Identifier: GPL-3.0-only
"""DayBox error codes (docs/research/erpnext-v16/22 section 3).

Every code is an exception class (name == code) deriving from frappe.ValidationError, so Frappe
puts the class name in ``exc_type`` and the HTTP status from ``http_status_code``. The Error body
(code, message, retryable, details) is JSON in ``_server_messages`` and in ``daybox_error``.
"""

import json

import frappe

CODES = {
	"AuthRequired": (401, False),
	"AuthFailed": (401, False),  # also a bad payment webhook signature (the spec once had WebhookSignatureInvalid)
	"SessionInvalid": (401, False),
	"SupervisorTokenInvalid": (403, False),
	"PermissionDenied": (403, False),
	"TerminalNotRegistered": (403, False),
	"TerminalDisabled": (403, False),  # a revoked terminal (deny list, THREAT_MODEL T-CR1): never retry, enrol again
	"TerminalMismatch": (403, False),  # the till key, the session and the request name different terminals or profiles
	"RateLimited": (429, True),  # retry after ``retry_after_s``
	"ProfileAccessDenied": (403, False),
	"ShiftNotOpen": (409, False),
	"ShiftStale": (409, False),
	"ShiftClosing": (409, False),
	"ShiftAlreadyOpen": (409, False),
	"ParkedBillsOpen": (409, False),  # shift close refused while parked bills remain; ``details.parked_count``
	"ModeNotMapped": (422, False),
	"ItemNotFound": (404, False),
	"NotAnItem": (404, False),
	"ItemDisabled": (422, False),
	"StockInsufficient": (409, False),
	"RateNotAllowed": (422, False),
	"DiscountCapExceeded": (422, False),
	"SupervisorRequired": (403, False),
	"TotalsMismatch": (422, False),  # ``details.reason`` price_drift, price_list_changed or effects (an effect the server did not compute)
	"TenderInvalid": (422, False),
	"TenderShort": (422, False),
	"PaymentAttemptUnknown": (409, False),
	"IdempotencyKeyReused": (409, False),
	"DuplicateInFlight": (409, True),
	"ReturnCapExceeded": (422, False),
	"ReturnNotAllowed": (422, False),
	"CashMovementInvalid": (422, False),
	"MovementAccountMissing": (422, False),  # cash movement refused: no offset account while daybox_require_movement_account is set
	"RefundTenderInvalid": (422, False),
	"VarianceApprovalRequired": (403, False),
	"CursorTooOld": (410, True),
	"ValidationFailed": (417, False),  # ``details.reason`` names the case, e.g. coupon_* (coupon refused), loyalty_redeem, payload_hash_mismatch
	"ChannelNotConfigured": (422, False),
	"ExtensionUnavailable": (503, True),
	"Unavailable": (503, True),
	"EnrolRefused": (403, False),  # the signed-in account may not enrol tills
	"TerminalIdTaken": (409, False),  # another active till already uses this terminal id
	"EnrolRateLimited": (429, False),  # too many enrol attempts; ``details.retry_after_s``
	"EnrolNotFound": (404, False),  # no active till with this terminal id (rotate, status)
}


class DayBoxError(frappe.ValidationError):
	code = "ValidationFailed"
	http_status_code = 417
	retryable = False
	details: dict
	# Frappe's handler logs nothing for a DayBox refusal (``log_error_snapshot`` checks this): under developer_mode it would
	# store the request's form dict and every frame's locals, a typed PIN included (OI-89). ``fail`` logs a 5xx scrubbed.
	skip_error_log = True


def _make(code, status, retryable):
	return type(code, (DayBoxError,), {"code": code, "http_status_code": status, "retryable": retryable})


ERRORS = {c: _make(c, s, r) for c, (s, r) in CODES.items()}
globals().update(ERRORS)


def fail(code, message, **details):
	"""Raise the DayBox error ``code``. ``details`` ride in the Error body."""
	cls = ERRORS[code]
	from daybox_adapter.api.security import scrub, scrub_text  # an error body never echoes a PIN, token or card number (T-LG3)

	details, message = scrub(details), scrub_text(message)
	body = {"code": code, "message": message, "retryable": cls.retryable, "details": details}
	frappe.local.response["daybox_error"] = body
	frappe.msgprint(json.dumps(body, default=str), title=code, indicator="red", raise_exception=False)
	exc = cls(message)
	exc.details = details
	if cls.http_status_code >= 500 and getattr(frappe.local, "request", None) is not None:
		# the cases Frappe's handler logs on every site (status 500 and above), now without the request's secrets
		from daybox_adapter.api.security import log_error

		try:
			log_error(f"daybox_adapter {code}", f"{code}: {message}\n{json.dumps(details, default=str, sort_keys=True)}")
		except Exception:  # noqa: BLE001  a log row never replaces the answer
			pass
	raise exc
