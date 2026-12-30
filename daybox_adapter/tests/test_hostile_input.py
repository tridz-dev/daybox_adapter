# SPDX-License-Identifier: GPL-3.0-only
"""Every whitelisted adapter method against hostile or odd input (edge-case lane ADAPTER-INPUT).

Each call must leave as a DayBox Error body: a ``DayBoxError`` whose code is a typed one, never a raw exception, never a
retryable ``Unavailable`` caused by the input itself (that is the error wall's "unexpected server error" path, so it is a
bug), never a message carrying a traceback or a server path, and never a document left behind. Nothing commits: the
methods' own ``db.commit`` is swallowed for the call and the transaction is rolled back after it.

    cd <bench> && env/bin/python -m unittest daybox_adapter.tests.test_hostile_input -v
"""

import inspect
import json
import unittest
from unittest import mock

import frappe

from daybox_adapter import api as A
from daybox_adapter.api import common
from daybox_adapter.api.errors import CODES, DayBoxError
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, PROFILE, uid

# The DB conditions the wall maps to the retryable Unavailable on purpose (busy database, not the input).
DB_BUSY = {"QueryDeadlockError", "QueryTimeoutError"}
# The input-shaped exceptions; a native exception of these types behind an Unavailable means the wall missed a case.
LEAK_MARKERS = ("Traceback", 'File "', "/home/", "/frappe-bench/", "site-packages", "apps/frappe")

HOSTILE = [
	None,
	"",
	" ",
	"x" * 20000,
	"‮RTL‏\u0000\u0007ctrl😀emojié",
	"'; drop table `tabItem`; --",
	"NaN",
	"Infinity",
	"-1",
	"1e400",
	"[{]",
	'{"a":',
	0,
	-1,
	1.5,
	-0.0,
	10**15,
	10**15 + 1,
	10**30,
	-(10**30),
	True,
	False,
	[],
	{},
	[None],
	{"a": None},
	[{"qty": "NaN", "item_code": None}],
	{"lines": [{"qty": 10**30, "item_code": "\u0000"}]},
	[[[[[]]]]],
]

# How a sensible base value looks per parameter name (other params get "x"); the hostile value then replaces one.
def _base(name, oe):
	if name == "request_id":
		return uid()
	if name == "terminal_id":
		return "T-9"
	if name == "opening_entry":
		return oe
	if name == "pos_profile":
		return PROFILE
	if name.endswith("_minor"):
		return 100
	if name in ("limit", "bucket_prefix_len", "redeem_points"):
		return 2
	return "x"


def _methods():
	seen = {}
	for name in sorted(dir(A)):
		fn = getattr(A, name)
		if callable(fn) and getattr(fn, "__module__", "").startswith("daybox_adapter.api") and hasattr(fn, "__wrapped__"):
			seen[name] = fn
	return seen


SKIP = {"payment_webhook", "card_terminal_webhook"}  # reads the raw request body and signature, covered by test_phase4_http / the UPI suites
# desk_login is the browser end of a one-click sign-in: a guest GET whose single-use token is the credential, and every
# refusal is a redirect to the login page (test_desk_login covers it)
GUEST_BY_DESIGN = {"desk_login"}


class TestHostileInput(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		cls.conf = S.conf_override(daybox_shift_checklist=[])  # a live checklist on the site must not block the fixture shift
		cls.conf.__enter__()
		S.ensure_fixtures()
		S.seed_test_sessions()
		S.close_stale(PROFILE)
		cls.oe = S.open_shift(C1)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		S.close_shift(cls.oe)
		S.close_stale(PROFILE)
		frappe.db.commit()
		cls.conf.__exit__()

	def _counts(self):
		return {dt: frappe.db.count(dt) for dt in ("Sales Invoice", "Payment Entry", "Customer", "DayBox Parked Bill",
			"DayBox Payment Attempt", "DayBox Cash Movement", "POS Opening Entry", "POS Closing Entry", "DayBox Bill Send")}

	def call(self, fn, kwargs, user=C1):
		"""One call with commits swallowed and a rollback after. Returns ("ok", result) or ("err", exc)."""
		frappe.db.rollback()
		frappe.set_user(user)
		frappe.local.response = frappe._dict()
		frappe.local.message_log = []
		try:
			with mock.patch.object(frappe.db, "commit", lambda *a, **k: None):
				return "ok", fn(**kwargs)
		except Exception as e:  # noqa: BLE001
			return "err", e
		finally:
			frappe.db.rollback()
			frappe.local.message_log = []

	def check(self, label, outcome, bugs):
		kind, val = outcome
		if kind == "ok":
			try:
				json.dumps(val, default=str, allow_nan=False)
			except ValueError as e:
				bugs.append(f"{label}: response not JSON-safe ({e})")
			return
		if not isinstance(val, DayBoxError):
			bugs.append(f"{label}: raw {type(val).__name__}: {str(val)[:160]}")
			return
		if val.code not in CODES:
			bugs.append(f"{label}: unknown code {val.code}")
		details = getattr(val, "details", {}) or {}
		native = details.get("native_exc")
		if val.code == "Unavailable" and native and native not in DB_BUSY:
			bugs.append(f"{label}: input reached the unexpected-error path ({native}) and is marked retryable")
		text = str(val) + json.dumps(details, default=str)
		for m in LEAK_MARKERS:
			if m in text:
				bugs.append(f"{label}: error leaks internals ({m!r})")
				break

	def test_every_method_every_param_hostile(self):
		before = self._counts()
		bugs, calls = [], 0
		for name, fn in _methods().items():
			if name in SKIP:
				continue
			params = [p for p in inspect.signature(fn).parameters.values() if p.kind == p.POSITIONAL_OR_KEYWORD]
			base = {p.name: _base(p.name, self.oe) for p in params}
			for p in params:
				for v in HOSTILE:
					kw = dict(base, **{p.name: v})
					if "request_id" in kw and p.name != "request_id":
						kw["request_id"] = uid()
					calls += 1
					self.check(f"{name}({p.name}={v!r:.40})", self.call(fn, kw), bugs)
			# missing every argument, and an unknown extra argument
			calls += 2
			self.check(f"{name}()", self.call(fn, {}), bugs)
			self.check(f"{name}(+extra)", self.call(fn, dict(base, zzz_extra=1)), bugs)
		self.assertEqual(self._counts(), before, "a hostile call left a document behind")
		self.assertGreater(calls, 1000)
		self.assertEqual(bugs, [], "\n" + "\n".join(sorted(set(bugs))[:200]))

	def test_guest_and_no_role_get_auth_errors(self):
		for user, codes in (("Guest", {"AuthRequired", "SessionInvalid", "AuthFailed", "TerminalNotRegistered",
				"ValidationFailed", "ProfileAccessDenied"}),
			("Administrator", {"PermissionDenied", "AuthFailed", "SessionInvalid", "AuthRequired", "ValidationFailed",
				"ProfileAccessDenied", "TerminalNotRegistered"})):
			bugs = []
			for name, fn in _methods().items():
				if name in SKIP or name in GUEST_BY_DESIGN or name == "health":
					continue
				params = [p for p in inspect.signature(fn).parameters.values() if p.kind == p.POSITIONAL_OR_KEYWORD]
				kw = {p.name: _base(p.name, self.oe) for p in params}
				outcome = self.call(fn, kw, user=user)
				self.check(f"{user}:{name}", outcome, bugs)
				if outcome[0] == "ok" and name not in ("session_lock", "session_end"):
					bugs.append(f"{user}:{name} succeeded without a DayBox role")
				elif outcome[0] == "err" and isinstance(outcome[1], DayBoxError) and outcome[1].code not in codes:
					bugs.append(f"{user}:{name} -> {outcome[1].code}")
			self.assertEqual(bugs, [], "\n".join(bugs))

	def test_db_busy_maps_to_retryable_and_other_db_errors_do_not_leak(self):
		from frappe.exceptions import QueryDeadlockError, QueryTimeoutError

		for exc, code, retry in ((QueryDeadlockError("deadlock"), "Unavailable", True),
				(QueryTimeoutError("lock wait"), "Unavailable", True),
				(frappe.TimestampMismatchError("modified"), "Unavailable", True),
				(RecursionError("deep"), "ValidationFailed", False),
				(OverflowError("int too large"), "ValidationFailed", False)):
			with mock.patch.object(common, "parse", side_effect=exc):
				kind, e = self.call(A.price_preview, {"lines": "[]", "pos_profile": PROFILE})
			self.assertEqual(kind, "err", exc)
			self.assertIsInstance(e, DayBoxError, exc)
			self.assertEqual((e.code, e.retryable), (code, retry), type(exc).__name__)


class TestHostileSale(unittest.TestCase):
	"""submit_sale with a valid wire hash and hostile content. ``begin_read_committed`` and ``db.commit`` are switched off for
	the test, so fixtures made inside the transaction (a disabled item, a frozen-accounts date, a closed period) are seen by
	the sale and everything, the sale included, is rolled back afterwards."""

	ITEM = "DBX-0011"

	@classmethod
	def setUpClass(cls):
		S.init_site()
		cls.conf = S.conf_override(daybox_shift_checklist=[])  # a live checklist on the site must not block the fixture shift
		cls.conf.__enter__()
		S.ensure_fixtures()
		S.seed_test_sessions()
		S.close_stale(PROFILE)
		cls.oe = S.open_shift(C1)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		S.close_shift(cls.oe)
		S.close_stale(PROFILE)
		frappe.db.commit()
		cls.conf.__exit__()

	def setUp(self):
		frappe.db.rollback()
		frappe.set_user(C1)
		self.commits = []
		for target in (mock.patch.object(common, "begin_read_committed", lambda: None),
				mock.patch.object(frappe.db, "commit", lambda *a, **k: self.commits.append(1))):
			target.start()
			self.addCleanup(target.stop)
		self.addCleanup(frappe.db.rollback)
		self.price = S.quote([S.line(self.ITEM)])[0]
		self.sinv = frappe.db.count("Sales Invoice")

	def submit(self, lines, expected=None, tenders=None, customer=None, rid=None, top=None, **extra):
		"""``extra`` goes into the cart, ``top`` beside it (note, remarks)."""
		expected = self.price if expected is None else expected
		kw = S.sale(rid or uid(), self.oe, lines, tenders or [{"mode_of_payment": "Card", "amount_minor": expected}], expected,
			customer=customer, **extra)
		if top:
			kw = S.rehash(kw, **top)
		frappe.set_user(C1)
		frappe.local.response = frappe._dict()
		return A.submit_sale(**kw)

	def refused(self, lines, codes=("ValidationFailed",), **kw):
		"""The sale is refused with one of ``codes``, not retryable, and nothing was committed on the way (a commit before the
		error is how an orphan survives the request rollback; without one, the HTTP layer's rollback takes everything)."""
		del self.commits[:]
		with self.assertRaises(DayBoxError) as cm:
			self.submit(lines, **kw)
		e = cm.exception
		self.assertIn(e.code, codes, (e.code, str(e), e.details))
		self.assertFalse(e.retryable, (e.code, e.details))
		self.assertEqual(self.commits, [], "a refused sale committed before failing")
		for m in LEAK_MARKERS:
			self.assertNotIn(m, str(e) + json.dumps(e.details, default=str))
		return e

	def as_admin(self, fn):
		frappe.set_user("Administrator")
		try:
			return fn()
		finally:
			frappe.set_user(C1)

	def test_quantities(self):
		L = S.line
		for qty in (0, -1, -0.5, 10**15, 10**30, "NaN", "1e400", "abc", None, True, [], {"x": 1}, 1e-9):
			with self.subTest(qty=qty):
				self.refused([L(self.ITEM, qty)], codes=("ValidationFailed", "StockInsufficient", "TotalsMismatch",
					"ReturnNotAllowed", "RateNotAllowed"))

	def test_line_shapes(self):
		L = S.line
		for lines in ([], None, "[{]", [None], [{}], [{"item_code": self.ITEM, "qty": None}],
				[L(self.ITEM, 1, lid=str(i)) for i in range(5000)],
				[L("NO-SUCH-ITEM-‮😀")], [L("")], [L(None)], [L(["x"])], [L(self.ITEM, rate_minor=-5)],
				[L(self.ITEM, rate_minor=10**30)], [L(self.ITEM, discount_pct=101)], [L(self.ITEM, discount_pct="NaN")], [L(self.ITEM, discount_pct=-5)],
				[L(self.ITEM, discount_amount_minor=10**30)], [L(self.ITEM, note="n" * 501)], [L(self.ITEM, note={"x": 1})]):
			with self.subTest(lines=str(lines)[:60]):
				self.refused(lines, codes=("ValidationFailed", "ItemNotFound", "NotAnItem", "TotalsMismatch", "RateNotAllowed",
					"DiscountCapExceeded", "SupervisorRequired"))

	def test_duplicate_item_on_two_lines_sells_both(self):
		lines = [S.line(self.ITEM, 1, lid="A"), S.line(self.ITEM, 1, lid="B")]
		out = self.submit(lines, expected=S.quote(lines)[0])
		inv = out.get("invoice") or out.get("sale", {}).get("invoice")
		self.assertTrue(inv, out)
		self.assertEqual(frappe.db.count("Sales Invoice Item", {"parent": inv}), 2)

	def test_money_and_tenders(self):
		L = [S.line(self.ITEM)]
		for expected, tenders in ((-1, None), (10**30, None), ("NaN", None), (1.5, None), (None, None),
				(self.price, [{"mode_of_payment": "Card", "amount_minor": -1}]),
				(self.price, [{"mode_of_payment": "No Such Mode", "amount_minor": self.price}]),
				(self.price, [{"mode_of_payment": None, "amount_minor": self.price}]),
				(self.price, [{"mode_of_payment": "Card", "amount_minor": 10**30}]),
				(self.price, [{"mode_of_payment": "Card"}]),
				(self.price, [{"mode_of_payment": "Card", "amount_minor": self.price // 2}])):
			with self.subTest(expected=expected, tenders=tenders):
				kw = {"tenders": tenders} if tenders else {}
				if expected is None:
					with self.assertRaises(DayBoxError) as cm:
						kwx = S.sale(uid(), self.oe, L, [{"mode_of_payment": "Card", "amount_minor": 1}], None)
						A.submit_sale(**kwx)
					self.assertEqual(cm.exception.code, "ValidationFailed")
					continue
				self.refused(L, expected=expected, codes=("ValidationFailed", "TotalsMismatch", "TenderInvalid", "TenderShort",
					"ModeNotMapped"), **kw)

	def test_unicode_rtl_control_and_huge_note(self):
		L = [S.line(self.ITEM)]
		for top in ({"note": "n" * 100000}, {"note": "n" * 501}, {"note": ["x"]}, {"remarks": "r" * 501}, {"remarks": {"a": 1}}):
			with self.subTest(top=str(top)[:30]):
				self.refused(L, top=top)
		out = self.submit(L, top={"note": "‮RTL‏ emoji 😀 tab\t ünï \u0007"})
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "remarks"), "‮RTL‏ emoji 😀 tab\t ünï \u0007")

	def test_disabled_and_non_sales_item(self):
		self.as_admin(lambda: frappe.db.set_value("Item", self.ITEM, "disabled", 1))
		self.refused([S.line(self.ITEM)], codes=("ItemDisabled", "ItemNotFound", "NotAnItem", "ValidationFailed"))
		frappe.db.rollback()
		self.as_admin(lambda: frappe.db.set_value("Item", self.ITEM, "is_sales_item", 0))
		self.refused([S.line(self.ITEM)], codes=("ItemDisabled", "ItemNotFound", "NotAnItem", "ValidationFailed"))

	def test_disabled_customer(self):
		cust = S.new_customer("DBX HI Cust")  # commits a customer: harmless fixture like the other suites' customers
		frappe.db.commit = lambda *a, **k: None
		self.as_admin(lambda: frappe.db.set_value("Customer", cust, "disabled", 1))
		self.refused([S.line(self.ITEM)], customer=cust)

	def test_frozen_accounts(self):
		from frappe.utils import add_days, today

		company = frappe.db.get_value("POS Profile", PROFILE, "company")
		self.as_admin(lambda: frappe.db.set_value("Company", company, "accounts_frozen_till_date", add_days(today(), 1)))
		frappe.clear_cache(doctype="Company")
		self.refused([S.line(self.ITEM)])
		frappe.db.rollback()
		frappe.clear_cache(doctype="Company")

	def test_replayed_request_id_with_a_different_body(self):
		rid = uid()
		two = S.quote([S.line(self.ITEM, 2)])[0]  # before the first sale: a preview ends the transaction that holds it
		self.submit([S.line(self.ITEM)], rid=rid)
		with self.assertRaises(DayBoxError) as cm:
			self.submit([S.line(self.ITEM, 2)], rid=rid, expected=two)
		self.assertEqual(cm.exception.code, "IdempotencyKeyReused")
		self.assertFalse(cm.exception.retryable)
		for bad in ("", "x" * 300, "../../etc", "rid with space", None, 12345):
			with self.subTest(rid=bad), self.assertRaises(DayBoxError) as cm:
				kw = S.sale(uid(), self.oe, [S.line(self.ITEM)], [{"mode_of_payment": "Card", "amount_minor": self.price}], self.price)
				kw["request_id"] = bad
				A.submit_sale(**kw)
			self.assertEqual(cm.exception.code, "ValidationFailed", bad)

	def test_db_errors_mid_transaction_roll_back_with_the_right_retry_flag(self):
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
		from frappe.exceptions import QueryDeadlockError, QueryTimeoutError

		for exc, code, retry in ((QueryDeadlockError("Deadlock found"), "Unavailable", True),
				(QueryTimeoutError("Lock wait timeout exceeded"), "Unavailable", True),
				(frappe.DuplicateEntryError("Sales Invoice", "X", None), "ValidationFailed", False),
				(frappe.TimestampMismatchError("modified"), "Unavailable", True),
				(RuntimeError("boom /home/secret/path"), "ValidationFailed", False)):  # internal, not retryable (review finding 3)
			with self.subTest(exc=type(exc).__name__):
				frappe.db.rollback()
				gl = frappe.db.count("GL Entry")
				with mock.patch.object(SalesInvoice, "on_submit", side_effect=exc), self.assertRaises(DayBoxError) as cm:
					self.submit([S.line(self.ITEM)])
				e = cm.exception
				self.assertEqual((e.code, e.retryable), (code, retry))
				self.assertNotIn("/home/", str(e) + json.dumps(e.details, default=str))
				self.assertEqual(frappe.db.count("Sales Invoice"), self.sinv, "partial invoice left behind")
				self.assertEqual(frappe.db.count("GL Entry"), gl)
				self.assertFalse(common.lock_in_use(common.lock_name("x")))


class TestHostileOverHttp(unittest.TestCase):
	"""Through gunicorn (DAYBOX_BASE): a wrong-typed argument, an unknown one, a missing one and a revoked or bogus session token
	each come back as a DayBox Error body (``daybox_error``), never a 500 and never a traceback (``exc``)."""

	@classmethod
	def setUpClass(cls):
		import os

		if not os.environ.get("DAYBOX_BASE"):
			raise unittest.SkipTest("DAYBOX_BASE is not set")
		from daybox_adapter.tests import test_phase4_http as H

		cls.H = H
		H.BASE = os.environ["DAYBOX_BASE"]
		H.TestSessionOverHttp.setUpClass()
		cls.term = "T-HI"
		H.start_session(cls.term, H.P4A)

	@classmethod
	def tearDownClass(cls):
		if getattr(cls, "H", None) and cls.H.SESSION.get("token"):
			cls.H.post("session_end", {})
			cls.H.SESSION["token"] = None
		frappe.db.rollback()

	def body(self, r, status, code):
		self.assertNotEqual(r.status_code, 500, r.text[:300])
		self.assertNotIn("Traceback", r.text)
		self.assertNotIn('"exc"', r.text)
		b = r.json()
		self.assertEqual(r.status_code, status, r.text[:300])
		self.assertEqual(b.get("daybox_error", {}).get("code"), code, r.text[:300])
		return b["daybox_error"]

	def test_wrong_types_unknown_and_missing_arguments(self):
		P = self.H.P4A
		for method, args in (("lookup_item", {"term": [1, 2], "pos_profile": P}), ("lookup_item", {"term": {"a": 1}, "pos_profile": P}),
				("customer_search", {"term": "x", "limit": "many", "pos_profile": P}), ("shift_status", {"opening_entry": ["x"]}),
				("price_check", {"code": "‮😀\u0000" * 50, "pos_profile": [P]}), ("lookup_item", {"pos_profile": P}),
				("submit_sale", {"request_id": "x"})):
			with self.subTest(method=method, args=str(args)[:50]):
				e = self.body(self.H.post(method, args), 417, "ValidationFailed")
				self.assertFalse(e["retryable"])

	def test_unicode_search_terms_are_plain_results(self):
		for term in ("‮RTL", "😀", "%", "_", "\\", "' or 1=1 --", "x" * 2000):
			with self.subTest(term=term[:10]):
				r = self.H.post("lookup_item", {"term": term, "pos_profile": self.H.P4A})
				self.assertIn(r.status_code, (200, 417), r.text[:200])
				if r.status_code == 417:
					self.body(r, 417, "ValidationFailed")

	def test_bogus_and_revoked_session_tokens(self):
		saved = self.H.SESSION["token"]
		try:
			for tok in ("bogus", "", "x" * 5000, saved[:-1] + ("A" if saved[-1] != "A" else "B")):
				with self.subTest(tok=tok[:10]):
					self.H.SESSION["token"] = tok or None
					r = self.H.post("shift_status", {"pos_profile": self.H.P4A})
					self.assertIn(r.status_code, (401, 403), r.text[:200])
					self.assertIn(r.json().get("daybox_error", {}).get("code"), ("SessionInvalid", "AuthRequired"), r.text[:200])
		finally:
			self.H.SESSION["token"] = saved


if __name__ == "__main__":
	unittest.main()
