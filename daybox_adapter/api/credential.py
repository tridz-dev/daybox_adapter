# SPDX-License-Identifier: GPL-3.0-only
"""What proves a person at a till (``session_start`` ``credential_kind``).

Only ``pin`` exists: the claim is the person's ERPNext user id, the secret their PIN, checked under the PIN lockout and rate
limits (``identity.verify_pin``). Every kind answers the same question, "which ERPNext user is this?", and everything after
that (roster, roles, shift rules, audit) works on the user, never on the credential. A card or phone-wallet tap later is one
more class registered here (claim = the card uid, secret = the reader's signed proof, resolved through a table that maps it to
a user); no endpoint, shift rule or audit event changes. Not built: ``card_uid``."""

from daybox_adapter.api.errors import fail


class Credential:
	kind = ""
	#: True when the caller names the user (a PIN needs the username); False when the credential itself names them (a card).
	claim_is_user = True
	#: What the lockout counts a failure against (R2-12): a kind must name it, so a weaker proof cannot ride the PIN's tally.
	lockout_key = "user+terminal"

	def revoke(self, user):
		"""End what this kind issued for ``user`` (a lost card): required of every kind registered."""
		raise NotImplementedError

	def resolve(self, claim, secret, terminal_id, pos_profile, purpose="session_start"):
		"""The ERPNext user this credential proves. Raises ``AuthFailed`` (one body for every cause) when it proves nobody."""
		raise NotImplementedError


class PinCredential(Credential):
	kind = "pin"

	def revoke(self, user):
		from daybox_adapter.api import identity

		return identity.revoke_person(user, "pin_changed")

	def resolve(self, claim, secret, terminal_id, pos_profile, purpose="session_start"):
		from daybox_adapter.api import identity

		identity.verify_pin(claim, secret, terminal_id, pos_profile, purpose=purpose)
		return claim


KINDS = {"pin": PinCredential()}


def register(handler: Credential):
	"""Add a credential kind (a card reader's module calls this at import: code only, nothing whitelisted reaches it, and
	``kinds()`` lists what is registered in ``health``). A kind must have its own lockout key and a revocation path (R2-12)."""
	if not handler.kind or handler.kind in KINDS:
		raise ValueError(f"credential kind {handler.kind!r} is empty or already registered")
	if not isinstance(handler, Credential) or type(handler).revoke is Credential.revoke or not handler.lockout_key:
		raise ValueError(f"credential kind {handler.kind!r} needs a lockout_key and a revoke() (lost credential)")
	KINDS[handler.kind] = handler


def normalise(kind) -> str:
	"""The kind a request names: absent (``None`` or ``""``) is ``pin``; anything else must be a registered kind, spelled
	exactly (R4-01: a caller that sent ``""`` or ``null`` used to get the PIN check without the PIN policy)."""
	if kind is None or kind == "":
		return "pin"
	if not isinstance(kind, str) or kind not in KINDS:
		fail("ValidationFailed", "Unknown credential kind", reason="credential_kind", allowed=sorted(KINDS))
	return kind


def get(kind) -> Credential:
	return KINDS[normalise(kind)]


def kinds() -> list:
	return sorted(KINDS)
