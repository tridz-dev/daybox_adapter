# SPDX-License-Identifier: GPL-3.0-only
"""Cross-cutting parity (docs/research/parity/04-crosscutting.md): per-profile limits, the audit report, UPI intent / webhook / poll,
GST receipt data and the receipt channels over the tenant's own configuration.

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_crosscutting -v
"""

import csv
import io
import json
import time
import unittest
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import add_days, now_datetime, today

from daybox_adapter.api import common
from daybox_adapter.api import errors as E
from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, C2, S1
from daybox_adapter.tests.p4_support import ITEM, P4A, P4B
from daybox_adapter.tests.support import conf_override, line, quote, sale, uid
from daybox_adapter.tests.test_phase4 import Base4

LIMITS_FIELD = {"POS Profile": [{"fieldname": "daybox_limits", "label": "DayBox Limits (JSON)", "fieldtype": "Code", "options": "JSON",
	"insert_after": "write_off_limit", "module": "DayBox Adapter", "no_copy": 1}]}
SECRET = "test-upi-secret"


def set_limits(profile, value):
	frappe.db.set_value("POS Profile", profile, "daybox_limits", json.dumps(value) if value is not None else None, update_modified=False)
	frappe.db.commit()
	frappe.clear_document_cache("POS Profile", profile)


def release_upi_attempts():
	"""Unconfirmed UPI attempts of these suites would fence the shift close: cancel what is still open."""
	frappe.db.sql("update `tabDayBox Payment Attempt` set state='cancelled' where attempt_id like 'upi-%%' and state in ('sent_to_device', 'unknown')")
	frappe.db.commit()


class Cross(Base4):
	shifts = {P4A: C1, P4B: C2}

	@classmethod
	def setUpClass(cls):
		release_upi_attempts()
		super().setUpClass()
		frappe.set_user("Administrator")
		create_custom_fields(LIMITS_FIELD, update=True)
		frappe.db.commit()
		frappe.clear_cache(doctype="POS Profile")

	@classmethod
	def tearDownClass(cls):
		release_upi_attempts()
		for p in (P4A, P4B):
			set_limits(p, None)
			P.close_all(p)
		frappe.db.commit()


# ---- 1. per-profile limits ---------------------------------------------------------------------------------------------


class TestProfileLimits(Cross):
	def tearDown(self):
		set_limits(P4A, None)
		set_limits(P4B, None)

	def test_a_profile_override_beats_site_config_and_other_profiles_keep_the_site_value(self):
		from daybox_adapter.api import bootstrap

		set_limits(P4A, {"max_line_discount_pct": 5, "supervisor_max_discount_pct": 30, "return_supervisor_over_minor": 7000,
			"cash_movement_supervisor_over_minor": 9000, "cash_variance_tolerance_minor": 250})
		with conf_override(daybox_max_line_discount_pct=10, daybox_max_bill_discount_pct=10, daybox_supervisor_max_discount_pct=50,
			daybox_return_supervisor_over_minor=100000, daybox_cash_movement_supervisor_over_minor=None, daybox_cash_variance_tolerance_minor=None):
			self.as_(C1)
			a = bootstrap(pos_profile=P4A)
			self.as_(C2)
			b = bootstrap(pos_profile=P4B)
		pa, pb = a["permissions"], b["permissions"]
		self.assertEqual((pa["max_line_discount_pct"], pa["max_bill_discount_pct"], pa["supervisor_max_discount_pct"]), (5, 10, 30))
		self.assertEqual((pa["return_supervisor_over_minor"], pa["cash_movement_supervisor_over_minor"]), (7000, 9000))
		self.assertEqual(a["settings"]["cash_variance_tolerance_minor"], 250)
		self.assertEqual(a["settings"]["cash_movement"]["supervisor_required_over_minor"], 9000)
		self.assertEqual((pb["max_line_discount_pct"], pb["supervisor_max_discount_pct"], pb["return_supervisor_over_minor"]), (10, 50, 100000))
		self.assertEqual((b["pos"]["bill_discount_hard_cap_bp"], a["pos"]["bill_discount_hard_cap_bp"]), (5000, 3000))
		self.assertEqual(b["settings"]["cash_variance_tolerance_minor"], 0)

	def test_the_cashier_cap_of_the_profile_is_enforced_on_the_cart(self):
		set_limits(P4A, {"max_line_discount_pct": 5})
		with conf_override(daybox_max_line_discount_pct=10, daybox_max_bill_discount_pct=10, daybox_supervisor_max_discount_pct=50):
			self.as_(C1)
			self.assertTrue(quote([line(ITEM, discount_pct=5)], profile=P4A)[0])
			with self.assertRaises(E.DiscountCapExceeded) as cm:
				quote([line(ITEM, discount_pct=8)], profile=P4A)
			self.assertEqual(cm.exception.details["cap_pct"], 5)
			self.as_(C2)  # the other store still allows 10
			self.assertTrue(quote([line(ITEM, discount_pct=8)], profile=P4B)[0])

	def test_zero_is_a_real_override_and_blank_or_bad_json_falls_back(self):
		from daybox_adapter.api import limits

		set_limits(P4A, {"return_supervisor_over_minor": 0, "max_bill_discount_pct": None, "bogus": 1})
		with conf_override(daybox_return_supervisor_over_minor=5000, daybox_max_bill_discount_pct=12):
			self.assertEqual(limits.get("return_supervisor_over_minor", 0, P4A), 0)
			self.assertEqual(limits.get("max_bill_discount_pct", 10, P4A), 12)
			self.assertEqual(limits.get("return_supervisor_over_minor", 0, None), 5000)
			frappe.db.set_value("POS Profile", P4A, "daybox_limits", "{not json", update_modified=False)
			frappe.clear_document_cache("POS Profile", P4A)
			self.assertEqual(limits.get("return_supervisor_over_minor", 0, P4A), 5000)
			with self.assertRaises(KeyError):
				limits.get("nope", 1, P4A)

	def test_a_return_above_the_profile_threshold_needs_a_supervisor(self):
		inv = self.sell(C1, P4A, [line(ITEM, 2)])["invoice"]
		rows = self.rows(inv, qty=1)
		exp = self.refund_quote(C1, inv, rows)
		set_limits(P4A, {"return_supervisor_over_minor": max(1, exp - 1)})
		with conf_override(daybox_return_supervisor_over_minor=None):
			with self.assertRaises(E.SupervisorRequired):
				self.do_return(C1, P4A, inv, rows, [], exp, mode="credit_note")


# ---- 2. audit report ---------------------------------------------------------------------------------------------------


class TestAuditReport(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		frappe.set_user("Administrator")
		cls.tag = uid()[:8]
		from daybox_adapter.api import identity

		cls.rows = [("report.void", C1, "RPT-A"), ("report.override", S1, "RPT-A"), ("report.void", C2, "RPT-B")]
		for ev, user, prof in cls.rows:
			identity.audit(f"{ev}.{cls.tag}", user=user, pos_profile=prof, amount_minor=100, details={"k": 1})
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):  # the ORM refuses deletes (append-only), the suite's own rows go by query
		frappe.db.delete("DayBox Audit Event", {"event": ["like", f"%.{cls.tag}"]})
		frappe.db.commit()

	def run_report(self, **f):
		from daybox_adapter.daybox_adapter.report.daybox_audit_events.daybox_audit_events import execute

		frappe.set_user("Administrator")
		cols, data = execute({"event": self.tag, **f})
		return cols, data

	def test_filters_by_event_user_profile_and_date(self):
		cols, data = self.run_report()
		self.assertEqual(len(data), 3)
		self.assertEqual([c["fieldname"] for c in cols][:3], ["occurred_at", "event", "user"])
		self.assertEqual(len(self.run_report(event=f"report.void.{self.tag}")[1]), 2)
		self.assertEqual([r.user for r in self.run_report(user=S1)[1]], [S1])
		self.assertEqual(len(self.run_report(pos_profile="RPT-A")[1]), 2)
		self.assertEqual(len(self.run_report(from_date=today(), to_date=today())[1]), 3)
		self.assertEqual(self.run_report(from_date=add_days(today(), 1))[1], [])
		self.assertEqual(self.run_report(to_date=add_days(today(), -1))[1], [])

	def test_the_report_is_exportable_to_csv_through_the_standard_export(self):
		if not frappe.db.exists("Report", "DayBox Audit Events"):
			self.skipTest("the Report row is created by migrate / reload-doc")
		from frappe.desk.query_report import export_query

		frappe.set_user("Administrator")
		frappe.local.form_dict.update({"report_name": "DayBox Audit Events", "file_format_type": "CSV", "visible_idx": json.dumps([]),
			"filters": json.dumps({"event": self.tag}), "include_indentation": 0})
		export_query()
		text = frappe.response["filecontent"]
		text = text.decode() if isinstance(text, bytes) else text
		table = list(csv.reader(io.StringIO(text)))
		self.assertIn("Event", table[0])
		self.assertEqual(len(table) - 1, 3)

	def test_the_supervisor_role_may_read_the_report_and_the_doctype(self):
		perms = frappe.get_meta("DayBox Audit Event").permissions
		self.assertTrue(any(p.role == "DayBox Supervisor" and p.read and p.report and p.export for p in perms))
		self.assertFalse(any(p.role == "DayBox Cashier" for p in perms))


# ---- 3. UPI ------------------------------------------------------------------------------------------------------------


class TestUpi(Cross):
	CONF = dict(daybox_upi_vpa="shop@okbank", daybox_upi_payee="Daybox Test Shop", daybox_upi_mode_of_payment="UPI",
		daybox_upi_webhook_secret=SECRET, daybox_upi_provider=None, daybox_upi_expiry_minutes=None)

	def setUp(self):
		self.sfx = uid()[:8]

	def intent(self, amount=12345, rid=None, **kw):
		from daybox_adapter.api import upi_intent_create

		self.as_(C1)
		return upi_intent_create(request_id=rid or uid(), terminal_id="T-9", opening_entry=self.oe[P4A], amount_minor=amount, **kw)

	def hook(self, ref, status, event_id=None, secret=SECRET, sig=None, ts=None, **extra):
		from daybox_adapter.api import upi

		if event_id:  # event ids are remembered across runs (cache): one suffix per test run keeps repeats within a test equal
			event_id = f"{event_id}-{self.sfx}"
		ts = str(int(time.time())) if ts is None else str(ts)
		raw = json.dumps({"txn_ref": ref, "status": status, "event_id": event_id, **extra}).encode()
		return upi.handle_webhook(raw, sig if sig is not None else upi.sign(secret, raw, ts), ts)

	def state(self, aid):
		frappe.db.rollback()
		return frappe.db.get_value("DayBox Payment Attempt", aid, "state")

	def test_intent_carries_vpa_payee_amount_and_reference_and_replays_idempotently(self):
		with conf_override(**self.CONF):
			rid = uid()
			r = self.intent(12345, rid)
			q = {k: v[0] for k, v in parse_qs(urlparse(r["intent"]).query).items()}
			self.assertEqual(urlparse(r["intent"]).scheme + "://" + urlparse(r["intent"]).netloc, "upi://pay")
			self.assertEqual((q["pa"], q["pn"], q["am"], q["cu"], q["tr"]), ("shop@okbank", "Daybox Test Shop", "123.45", "INR", r["txn_ref"]))
			self.assertRegex(r["txn_ref"], r"^[A-Z0-9]{1,35}$")
			self.assertEqual((r["attempt"]["state"], r["attempt"]["amount_minor"], r["attempt"]["mode_of_payment"], r["replayed"]),
				("sent_to_device", 12345, "UPI", False))
			again = self.intent(12345, rid)
			self.assertEqual((again["replayed"], again["attempt"]["attempt_id"], again["intent"]), (True, r["attempt"]["attempt_id"], r["intent"]))
			with self.assertRaises(E.IdempotencyKeyReused):
				self.intent(999, rid)

	def test_bootstrap_says_whether_upi_qr_works_without_the_vpa(self):
		from daybox_adapter.api import bootstrap

		self.as_(C1)
		with conf_override(**self.CONF):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertEqual(s["upi"], {"enabled": True, "payee": "Daybox Test Shop"})
			self.assertNotIn("shop@okbank", json.dumps(s))
			self.assertIs(s["customer_display"], True)
			self.assertEqual(s["customer_display_name_mode"], "first_name")
		with conf_override(**{**self.CONF, "daybox_upi_vpa": "not a vpa", "daybox_customer_display": 0, "daybox_customer_display_name_mode": "Masked_Phone"}):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertFalse(s["upi"]["enabled"])
			self.assertIs(s["customer_display"], False)
			self.assertEqual(s["customer_display_name_mode"], "masked_phone")
		with conf_override(**{**self.CONF, "daybox_customer_display_name_mode": "full_name"}):
			self.assertEqual(bootstrap(pos_profile=P4A)["settings"]["customer_display_name_mode"], "first_name")

	def test_bootstrap_appearance_defaults_and_lock(self):
		from daybox_adapter.api import bootstrap

		self.as_(C1)
		with conf_override(**self.CONF):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertNotIn("theme_default", s)
			self.assertNotIn("accent_default", s)
			self.assertIs(s["appearance_locked"], False)
		with conf_override(**{**self.CONF, "daybox_theme_default": "Dark", "daybox_accent_default": "berry", "daybox_appearance_locked": 1}):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertEqual((s["theme_default"], s["accent_default"], s["appearance_locked"]), ("dark", "berry", True))
		# red is not an accent (it reads as danger); a lock with nothing valid to enforce is no lock
		with conf_override(**{**self.CONF, "daybox_accent_default": "red", "daybox_appearance_locked": 1}):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertNotIn("accent_default", s)
			self.assertIs(s["appearance_locked"], False)

	def test_bootstrap_sell_layout_default_and_lock(self):
		from daybox_adapter.api import bootstrap

		self.as_(C1)
		with conf_override(**self.CONF):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertNotIn("sell_layout_default", s)
			self.assertIs(s["sell_layout_locked"], False)
		with conf_override(**{**self.CONF, "daybox_sell_layout_default": "Board", "daybox_sell_layout_locked": 1}):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertEqual((s["sell_layout_default"], s["sell_layout_locked"]), ("board", True))
		# an unknown layout is dropped, and a lock with nothing to enforce is no lock
		with conf_override(**{**self.CONF, "daybox_sell_layout_default": "grid", "daybox_sell_layout_locked": 1}):
			s = bootstrap(pos_profile=P4A)["settings"]
			self.assertNotIn("sell_layout_default", s)
			self.assertIs(s["sell_layout_locked"], False)

	def test_not_configured_and_bad_input_are_refused(self):
		with conf_override(**{**self.CONF, "daybox_upi_vpa": None}):
			with self.assertRaises(E.ChannelNotConfigured):
				self.intent()
		with conf_override(**self.CONF):
			with self.assertRaises(E.ValidationFailed):
				self.intent(0)

	def test_webhook_confirms_once_and_the_attempt_becomes_a_usable_tender(self):
		from daybox_adapter.api import submit_sale

		with conf_override(**self.CONF):
			lines = [line(ITEM, 1)]
			self.as_(C1)
			payable, _ = quote(lines, profile=P4A)
			r = self.intent(payable)
			aid = r["attempt"]["attempt_id"]
			self.assertEqual(self.hook(r["txn_ref"], "SUCCESS", "ev-1", utr="UTR123", amount_minor=payable), {"ok": True, "duplicate": False})
			self.assertEqual(self.state(aid), "approved")
			self.assertEqual(self.hook(r["txn_ref"], "SUCCESS", "ev-1"), {"ok": True, "duplicate": True})  # the same event again
			self.assertEqual(self.hook(r["txn_ref"], "SUCCESS", "ev-2"), {"ok": True, "duplicate": True})  # a second event, money already counted
			frappe.db.rollback()
			a = frappe.get_doc("DayBox Payment Attempt", aid)
			self.assertEqual(a.approval_code, "UTR123")
			self.as_(C1)
			out = submit_sale(**sale(uid(), self.oe[P4A], lines, [{"mode_of_payment": "UPI", "amount_minor": payable, "attempt_id": aid}], payable, profile=P4A))
			self.assertEqual(out["paid_minor"], payable)
			self.assertEqual(self.state(aid), "applied")

	def test_webhook_signature_is_verified_and_fails_closed(self):
		with conf_override(**self.CONF):
			r = self.intent()
			for sig in (None, "", "deadbeef", "sha256=00"):
				with self.assertRaises(E.AuthFailed):
					self.hook(r["txn_ref"], "SUCCESS", "x", sig=sig if sig is not None else "")
			with self.assertRaises(E.AuthFailed):
				self.hook(r["txn_ref"], "SUCCESS", "x", secret="wrong")
			self.assertEqual(self.state(r["attempt"]["attempt_id"]), "sent_to_device")
			from daybox_adapter.api import upi

			ts = str(int(time.time()))
			raw = json.dumps({"txn_ref": r["txn_ref"], "status": "success", "event_id": "p-" + self.sfx}).encode()
			with self.assertRaises(E.AuthFailed):  # the body alone signed (no timestamp in the MAC)
				upi.handle_webhook(raw, upi.sign(SECRET, raw), ts)
			with self.assertRaises(E.AuthFailed):  # no timestamp header
				upi.handle_webhook(raw, upi.sign(SECRET, raw, ts), None)
			self.assertTrue(upi.handle_webhook(raw, "sha256=" + upi.sign(SECRET, raw, ts), ts)["ok"])
		with conf_override(**{**self.CONF, "daybox_upi_webhook_secret": None}):
			with self.assertRaises(E.AuthFailed):
				self.hook(r["txn_ref"], "SUCCESS", "y", secret="")

	def test_orphans_failures_expiry_and_suspicious_confirmations(self):
		with conf_override(**self.CONF):
			self.assertEqual(self.hook("DBXUNOSUCHREF", "SUCCESS", "o1", utr="UTR-O1", amount_minor=4200), {"ok": True, "orphan": True})
			# the unmatched event is kept for reconciliation (a restore can lose the attempt it confirms)
			kept = frappe.get_all("DayBox Audit Event", filters={"event": "payment.upi_unmatched", "details": ["like", f"%o1-{self.sfx}%"]},
				fields=["name", "amount_minor", "details"])
			self.assertEqual(len(kept), 1)
			self.assertEqual(kept[0].amount_minor, 4200)
			self.assertEqual(json.loads(kept[0].details)["utr"], "UTR-O1")
			frappe.db.delete("DayBox Audit Event", {"name": kept[0].name})
			frappe.db.commit()
			bad = self.intent(500)
			self.assertEqual(self.hook(bad["txn_ref"], "FAILURE", "f1"), {"ok": True, "duplicate": False})
			self.assertEqual(self.state(bad["attempt"]["attempt_id"]), "declined")
			# money after a decline is never auto-approved: a supervisor decides
			self.hook(bad["txn_ref"], "SUCCESS", "f2")
			self.assertEqual(self.state(bad["attempt"]["attempt_id"]), "unknown")
			wrong = self.intent(700)
			self.hook(wrong["txn_ref"], "SUCCESS", "w1", amount_minor=699)
			self.assertEqual(self.state(wrong["attempt"]["attempt_id"]), "unknown")
			gone = self.intent(800)
			self.hook(gone["txn_ref"], "EXPIRED", "e1")
			self.assertEqual(self.state(gone["attempt"]["attempt_id"]), "cancelled")
			with self.assertRaises(E.ValidationFailed):
				self.hook("", "SUCCESS")

	def test_an_approved_attempt_no_sale_claimed_is_resolved_by_a_supervisor_never_lost(self):
		from daybox_adapter.api import payment_attempt_resolve, payment_attempt_status

		with conf_override(**self.CONF):
			r = self.intent(4300)
			aid = r["attempt"]["attempt_id"]
			self.hook(r["txn_ref"], "SUCCESS", "orph-1", amount_minor=4300, utr="UTRORPH")
			self.assertEqual(self.state(aid), "approved")
			self.as_(C1)
			self.assertEqual(payment_attempt_status(attempt_id=aid)["allowed_actions"], ["resolve_orphan"])
			with self.assertRaises(E.SupervisorRequired):  # the cashier cannot make the money disappear
				payment_attempt_resolve(attempt_id=aid, resolution="refunded", evidence="refunded")
			self.as_(S1)
			for bad in ("approved", "nonsense"):  # approved -> approved is no outcome; unknown words are refused
				with self.assertRaises(E.ValidationFailed):
					payment_attempt_resolve(attempt_id=aid, resolution=bad, evidence="x")
			with self.assertRaises(E.ValidationFailed):
				payment_attempt_resolve(attempt_id=aid, resolution="refunded", evidence="  ")
			res = payment_attempt_resolve(attempt_id=aid, resolution="refunded", evidence="refund RRN 991 via provider console")
			self.assertEqual((res["state"], res["resolution"]), ("refunded", "refunded"))
			again = payment_attempt_resolve(attempt_id=aid, resolution="refunded", evidence="replay")  # idempotent
			self.assertEqual((again["state"], again["resolution"]), ("refunded", "refunded"))
			with self.assertRaises(E.ValidationFailed):  # a recorded outcome is final
				payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence="changed my mind")
			frappe.db.rollback()
			doc = frappe.get_doc("DayBox Payment Attempt", aid)
			ev = json.loads(doc.evidence)
			self.assertEqual(ev["events"][0]["utr"], "UTRORPH")  # the provider's evidence is kept beside the supervisor's
			self.assertEqual((ev["resolution"]["by"], ev["resolution"]["from_state"]), (S1, "approved"))
			self.assertEqual(doc.resolved_by, S1)
			self.assertEqual([h["state"] for h in json.loads(doc.history)][-2:], ["approved", "refunded"])
			audit = frappe.get_all("DayBox Audit Event", filters={"event": "payment.orphan_resolve", "details": ["like", f"%{aid}%"]},
				fields=["approver", "amount_minor"])
			self.assertEqual([(a.approver, a.amount_minor) for a in audit], [(S1, 4300)])
			self.as_(C1)  # a resolved attempt is no tender
			with self.assertRaises(E.TenderInvalid):
				from daybox_adapter.api.payment import claim_for_tender

				claim_for_tender(aid, "UPI", 4300)
			frappe.db.rollback()
			# not_charged on an orphan voids it; a claimed (applied) or declined attempt cannot be resolved this way
			r2 = self.intent(4400)
			self.hook(r2["txn_ref"], "SUCCESS", "orph-2", amount_minor=4400)
			self.as_(S1)
			self.assertEqual(payment_attempt_resolve(attempt_id=r2["attempt"]["attempt_id"], resolution="not_charged",
				evidence="test data")["state"], "voided")
			r3 = self.intent(4500)
			self.hook(r3["txn_ref"], "FAILURE", "orph-3")
			self.as_(S1)
			with self.assertRaises(E.ValidationFailed):
				payment_attempt_resolve(attempt_id=r3["attempt"]["attempt_id"], resolution="refunded", evidence="x")

	def test_poll_through_a_provider_confirms_and_reports_the_wire_status(self):
		from daybox_adapter.api import payment_attempt_status, upi

		prov = {**self.CONF, "daybox_upi_provider": "daybox_adapter.api.upi.fake_provider"}
		with conf_override(**prov):
			r = self.intent(4200)
			aid, ref = r["attempt"]["attempt_id"], r["txn_ref"]
			self.as_(C1)
			s = payment_attempt_status(attempt_id=aid, refresh=True)
			self.assertEqual((s["provider"], s["provider_status"], s["source"], s["allowed_actions"]),
				("upi", "pending", "none", ["wait", "report_approved", "report_declined"]))
			upi.fake_set(ref, "succeeded", event_id="poll-1-" + self.sfx, utr="UTRPOLL", amount_minor=4200)
			try:
				s = payment_attempt_status(attempt_id=aid, refresh=True)
				self.assertEqual((s["attempt"]["state"], s["provider_status"], s["source"], s["provider_event_id"], s["allowed_actions"]),
					("approved", "succeeded", "poll", "poll-1-" + self.sfx, ["resolve_orphan"]))
				self.assertEqual(self.hook(ref, "SUCCESS", "poll-1"), {"ok": True, "duplicate": True})  # the webhook after the poll
				self.assertEqual(payment_attempt_status(attempt_id=aid)["attempt"]["approval_code"], "UTRPOLL")
			finally:
				upi.fake_clear(ref)
		with conf_override(**{**self.CONF, "daybox_upi_provider": "no.such.module.fn"}):
			r = self.intent(100)
			self.as_(C1)
			self.assertEqual(payment_attempt_status(attempt_id=r["attempt"]["attempt_id"], refresh=True)["provider_status"], "unreachable")
		with conf_override(**self.CONF):  # no provider configured: still pending, nothing to ask
			r = self.intent(101)
			self.as_(C1)
			self.assertEqual(payment_attempt_status(attempt_id=r["attempt"]["attempt_id"], refresh=True)["provider_status"], "pending")

	def test_a_pending_intent_past_its_expiry_is_cancelled_by_the_poll(self):
		from daybox_adapter.api import payment_attempt_status

		with conf_override(**{**self.CONF, "daybox_upi_provider": "daybox_adapter.api.upi.fake_provider"}):
			r = self.intent(321)
			aid = r["attempt"]["attempt_id"]
			ev = json.loads(frappe.db.get_value("DayBox Payment Attempt", aid, "evidence"))
			ev["expires_at"] = (now_datetime() - timedelta(minutes=1)).isoformat()
			frappe.db.set_value("DayBox Payment Attempt", aid, "evidence", json.dumps(ev))
			frappe.db.commit()
			self.as_(C1)
			s = payment_attempt_status(attempt_id=aid, refresh=True)
			self.assertEqual((s["attempt"]["state"], s["provider_status"]), ("cancelled", "expired"))

	def test_a_success_without_an_amount_goes_to_review_on_webhook_and_poll(self):
		from daybox_adapter.api import payment_attempt_status, upi

		with conf_override(**{**self.CONF, "daybox_upi_provider": "daybox_adapter.api.upi.fake_provider"}):
			a = self.intent(610)
			self.assertEqual(self.hook(a["txn_ref"], "SUCCESS", "na1"), {"ok": True, "duplicate": False})
			self.assertEqual(self.state(a["attempt"]["attempt_id"]), "unknown")
			self.assertEqual(json.loads(frappe.db.get_value("DayBox Payment Attempt", a["attempt"]["attempt_id"], "evidence"))["review"], "amount_missing")
			b = self.intent(620)
			upi.fake_set(b["txn_ref"], "succeeded", event_id="pna-" + self.sfx, utr="U1")
			try:
				self.as_(C1)
				s = payment_attempt_status(attempt_id=b["attempt"]["attempt_id"], refresh=True)
				self.assertEqual((s["attempt"]["state"], s["allowed_actions"]), ("unknown", ["resolve_supervisor"]))
			finally:
				upi.fake_clear(b["txn_ref"])

	def test_webhook_needs_event_id_a_fresh_timestamp_and_never_replays(self):
		with conf_override(**self.CONF):
			r = self.intent(630)
			aid = r["attempt"]["attempt_id"]
			with self.assertRaises(E.ValidationFailed):
				self.hook(r["txn_ref"], "SUCCESS", None, amount_minor=630)
			for ts in (int(time.time()) - 301, int(time.time()) + 301, "abc"):
				with self.assertRaises(E.AuthFailed):
					self.hook(r["txn_ref"], "SUCCESS", "t1", ts=ts, amount_minor=630)
			self.assertEqual(self.state(aid), "sent_to_device")
			self.assertEqual(self.hook(r["txn_ref"], "EXPIRED", "x1"), {"ok": True, "duplicate": False})
			self.assertEqual(self.state(aid), "cancelled")
			# a replay of the same signed event (fresh timestamp) is a duplicate and opens no review
			self.assertEqual(self.hook(r["txn_ref"], "EXPIRED", "x1"), {"ok": True, "duplicate": True})
			ok = self.intent(640)
			self.assertEqual(self.hook(ok["txn_ref"], "SUCCESS", "s1", amount_minor=640)["duplicate"], False)
			# the same event id replayed against the cancelled attempt never re-opens it into review
			self.assertEqual(self.hook(r["txn_ref"], "SUCCESS", "s1", amount_minor=630), {"ok": True, "duplicate": True})
			self.assertEqual(self.state(aid), "cancelled")

	def test_attempt_ids_are_hashed_from_the_request_id(self):
		from daybox_adapter.api import upi

		a, b = "x" * 70 + "A", "x" * 70 + "B"
		self.assertNotEqual(upi.attempt_id_for(a), upi.attempt_id_for(b))
		self.assertLessEqual(len(upi.attempt_id_for(a)), 64)
		with conf_override(**self.CONF):
			rid = uid()
			self.assertEqual(self.intent(650, rid)["attempt"]["attempt_id"], upi.attempt_id_for(rid))

	def test_another_cashier_cannot_read_the_attempt(self):
		from daybox_adapter.api import payment_attempt_status

		with conf_override(**self.CONF):
			r = self.intent(55)
			self.as_(C2)
			with self.assertRaises(E.PermissionDenied):
				payment_attempt_status(attempt_id=r["attempt"]["attempt_id"])


# ---- 4. tax payload and regional providers ------------------------------------------------------------------------------


def fake_invoice(rows=(), items=None, **kw):
	D = frappe._dict
	taxes = [D({"description": d, "account_head": d, "charge_type": "On Net Total", "rate": r, "tax_amount": a, "add_deduct_tax": "Add",
		"item_wise_tax_detail": json.dumps({"I1": [r, a]}), **x}) for d, r, a, x in rows]
	return D({"company": "C", "currency": "INR", "net_total": 100, "grand_total": 100 + sum(t.tax_amount for t in taxes), "taxes": taxes,
		"items": items or [D({"item_code": "I1", "qty": 1, "net_amount": 100})], "posting_date": "2026-12-22", **kw})


def with_company(country, tax_id="TAXID1"):
	from daybox_adapter.api import tax

	return mock.patch.object(tax, "_company", return_value={"name": "Shop", "country": country, "tax_id": tax_id})


class TestTaxPayload(Cross):
	def test_a_real_bill_has_a_core_tax_payload_and_no_regional_extras(self):
		from daybox_adapter.api import sale

		doc = self.doc(self.sell(C1, P4A, [line(ITEM, 2)])["invoice"])
		r = sale.receipt_dict(doc)
		t = r["tax"]
		self.assertEqual((t["grand_total_minor"], t["currency"]["code"]), (common.to_minor(doc.grand_total), doc.currency))
		self.assertIn("symbol", t["currency"])
		self.assertEqual(len(t["taxes"]), len(doc.taxes))
		self.assertNotIn("regional", r)  # india_compliance absent, the company country has no provider here
		self.assertEqual(sum(i["tax_minor"] for i in t["items"]), t["total_tax_minor"])

	def test_a_real_two_row_bill_reads_the_v16_item_wise_table_by_row(self):
		from daybox_adapter.api import sale, tax

		doc = self.doc(self.sell(C1, P4A, [line(ITEM, 1), line(ITEM, 3, lid="L2")])["invoice"])
		if not doc.get("taxes") or not doc.get("item_wise_tax_details"):
			self.skipTest("the test profile's invoice carries no tax rows / item-wise table")
		t = sale.receipt_dict(doc)["tax"]
		self.assertEqual([i["row"] for i in t["items"]], [i.name for i in doc.items])
		self.assertEqual(sum(i["tax_minor"] for i in t["items"]), t["total_tax_minor"])
		for i, row in zip(t["items"], doc.items):  # each line matches ERPNext's own row detail
			exp = sum(common.to_minor(d.amount) for d in doc.item_wise_tax_details if d.item_row == row.name)
			self.assertLessEqual(abs(i["tax_minor"] - exp), len(doc.taxes))
		self.assertEqual(len(tax.core(doc)["items"]), len(doc.items))

	def test_item_tax_is_keyed_by_row_and_lines_sum_to_the_total(self):
		from daybox_adapter.api import tax

		D = frappe._dict
		t1 = D({"name": "t1", "description": "VAT", "account_head": "VAT", "charge_type": "On Net Total", "rate": 5,
			"tax_amount_after_discount_amount": 10.01, "add_deduct_tax": "Add"})
		items = [D({"name": "r1", "idx": 1, "item_code": "I1", "net_amount": 66.7}), D({"name": "r2", "idx": 2, "item_code": "I1", "net_amount": 133.5})]
		detail = [D({"item_row": "r1", "tax_row": "t1", "rate": 5, "amount": 3.336}), D({"item_row": "r2", "tax_row": "t1", "rate": 5, "amount": 6.674})]
		doc = D({"company": "C", "currency": "INR", "conversion_rate": 1, "net_total": 200.2, "grand_total": 210.21, "taxes": [t1],
			"items": items, "item_wise_tax_details": detail})
		with with_company("Nowhere"):
			c = tax.core(doc)
		self.assertEqual([(i["row"], i["tax_minor"]) for i in c["items"]], [("r1", 334), ("r2", 667)])
		self.assertEqual(sum(i["tax_minor"] for i in c["items"]), c["total_tax_minor"])
		# foreign currency: the table is in the company currency, the receipt in the invoice currency
		doc.update({"conversion_rate": 3.0, "item_wise_tax_details": [D({**d, "amount": d.amount * 3}) for d in detail]})
		with with_company("Nowhere"):
			c = tax.core(doc)
		self.assertEqual(sum(i["tax_minor"] for i in c["items"]), 1001)
		# no item detail at all: the row is spread by net amount and still adds up
		doc.update({"item_wise_tax_details": []})
		with with_company("Nowhere"):
			c = tax.core(doc)
		self.assertEqual(sum(i["tax_minor"] for i in c["items"]), 1001)
		self.assertGreater(c["items"][1]["tax_minor"], c["items"][0]["tax_minor"])

	def test_india_gst_plugin_with_hsn_irn_and_qr(self):
		from daybox_adapter.api import tax

		doc = fake_invoice([("CGST", 9, 9.0, {}), ("SGST", 9, 9.0, {})], items=[frappe._dict({"item_code": "I1", "qty": 1, "gst_hsn_code": "6109",
			"taxable_value": 100.0, "cgst_amount": 9.0, "sgst_amount": 9.0})], company_gstin="29AAAAA0000A1Z5", billing_address_gstin="27BBBBB1111B1Z6",
			irn="a" * 64, signed_qr_code="signed.qr")
		with with_company("India"), mock.patch("frappe.get_installed_apps", return_value=[*frappe.get_installed_apps(), "india_compliance"]):
			core = tax.core(doc)
			reg = tax.regional(doc, core)
		self.assertEqual([x["description"] for x in core["taxes"]], ["CGST", "SGST"])  # labels from the rows
		self.assertEqual((core["total_tax_minor"], core["inclusive"]), (1800, False))
		self.assertEqual(core["items"][0]["taxes"]["CGST"], {"rate": 9.0, "amount_minor": 900})
		r = reg[0]
		self.assertEqual((r["provider"], r["qr"]["payload"]), ("india_gst", "signed.qr"))
		self.assertIn({"label": "GSTIN", "value": "29AAAAA0000A1Z5"}, r["lines"])
		self.assertEqual(r["data"]["hsn_summary"][0]["tax_minor"], 1800)

	def test_india_plugin_is_absent_without_the_app(self):
		from daybox_adapter.api import tax

		with with_company("India"):
			self.assertEqual(tax.regional(fake_invoice([("GST", 18, 18.0, {})])), [])

	def test_uae_vat_simplified_and_tax_invoice(self):
		from daybox_adapter.api import tax

		doc = fake_invoice([("VAT 5%", 5, 5.0, {})])
		with with_company("United Arab Emirates", "100123456700003"):
			r = tax.regional(doc)[0]
			self.assertEqual((r["provider"], r["data"]["invoice_type"]), ("gcc_vat", "simplified"))
			self.assertIn({"label": "TRN", "value": "100123456700003"}, r["lines"])
			self.assertNotIn("qr", r)
			doc["tax_id"] = "100999999900003"
			self.assertEqual(tax.regional(doc)[0]["data"]["invoice_type"], "tax_invoice")

	def test_saudi_zatca_tlv_qr(self):
		import base64

		from daybox_adapter.api import tax

		with with_company("Saudi Arabia", "300000000000003"):
			qr = tax.regional(fake_invoice([("VAT 15%", 15, 15.0, {})]))[0]["qr"]
		raw = base64.b64decode(qr["payload"])
		self.assertEqual((qr["format"], raw[0], raw[2:2 + raw[1]]), ("zatca_tlv", 1, b"Shop"))

	def test_zatca_utc_timestamp_vat_total_and_long_values(self):
		import base64

		from daybox_adapter.api import tax

		def tags(payload):
			b, out = base64.b64decode(payload), {}
			while b:
				out[b[0]], b = b[2:2 + b[1]].decode(), b[2 + b[1]:]
			return out

		doc = fake_invoice([("VAT 15%", 15, 15.0, {}), ("Withholding", 2, 2.0, {"add_deduct_tax": "Deduct"})], posting_time="10:30:00")
		with with_company("Saudi Arabia", "300000000000003"), conf_override(daybox_timezone="Asia/Riyadh"):
			t = tags(tax.regional(doc)[0]["qr"]["payload"])
		self.assertEqual(t[3], "2026-12-22T07:30:00Z")  # Riyadh is UTC+3
		self.assertEqual(t[5], "15.00")  # the deducted withholding is not VAT
		ret = fake_invoice([("VAT 15%", 15, -15.0, {})], posting_time="00:10:00", grand_total=-115.0)
		with with_company("Saudi Arabia", "300000000000003"), conf_override(daybox_timezone="Asia/Riyadh"):
			t = tags(tax.regional(ret)[0]["qr"]["payload"])
		self.assertEqual((t[3], t[4], t[5]), ("2026-12-21T21:10:00Z", "115.00", "15.00"))
		with mock.patch.object(tax, "_company", return_value={"name": "S" * 256, "country": "Saudi Arabia", "tax_id": "300000000000003"}):
			r = tax.regional(doc)[0]
		self.assertNotIn("qr", r)
		self.assertEqual(r["data"]["qr_omitted"], "tlv_value_too_long:tag1:256")

	def test_us_sales_tax_jurisdiction_lines_and_eu_reverse_charge(self):
		from daybox_adapter.api import tax

		with with_company("United States"):
			r = tax.regional(fake_invoice([("State 6%", 6, 6.0, {}), ("County 1%", 1, 1.0, {})]))[0]
		self.assertEqual((r["provider"], [j["name"] for j in r["data"]["jurisdictions"]]), ("us_ca_sales_tax", ["State 6%", "County 1%"]))
		with with_company("Germany", "DE123"):
			doc = fake_invoice([("VAT 0%", 0, 0.0, {})], tax_id="FR999")
			r = tax.regional(doc)[0]
			self.assertTrue(r["data"]["reverse_charge"])
			self.assertIn({"label": "Note", "value": "Reverse charge"}, r["lines"])
			self.assertFalse(tax.regional(fake_invoice([("VAT 19%", 19, 19.0, {})]))[0]["data"]["reverse_charge"])

	def test_no_tax_inclusive_withholding_and_exempt_lines(self):
		from daybox_adapter.api import tax

		with with_company("Nowhere"):
			doc = fake_invoice([])
			c = tax.core(doc)
			self.assertEqual((c["taxes"], c["total_tax_minor"], c["items"][0]["taxable"], c["items"][0]["zero_rated"]), ([], 0, False, False))
			self.assertEqual(tax.regional(doc), [])
			inc = tax.core(fake_invoice([("VAT", 10, 9.09, {"included_in_print_rate": 1})]))
			self.assertTrue(inc["inclusive"])
			wh = tax.core(fake_invoice([("VAT", 10, 10.0, {}), ("Withholding", 2, 2.0, {"add_deduct_tax": "Deduct"})]))
			self.assertEqual((wh["taxes"][1]["amount_minor"], wh["total_tax_minor"], wh["taxes"][1]["deducted"]), (-200, 800, True))
			zero = fake_invoice([("VAT", 10, 10.0, {})], items=[frappe._dict({"item_code": "I1"}), frappe._dict({"item_code": "EXEMPT"})])
			self.assertEqual([(i["taxable"], i["zero_rated"]) for i in tax.core(zero)["items"]], [(True, False), (False, True)])

	def test_generic_extra_lines_from_invoice_field_or_config(self):
		from daybox_adapter.api import tax

		with with_company("Nowhere"):
			r = tax.regional(fake_invoice([], daybox_receipt_extra_lines=json.dumps([{"label": "PAN", "value": "ABCDE1234F"}])))
			self.assertEqual((r[0]["provider"], r[0]["lines"]), ("extra_lines", [{"label": "PAN", "value": "ABCDE1234F"}]))
			with conf_override(daybox_receipt_extra_lines=["Thank you"]):
				self.assertEqual(tax.regional(fake_invoice([]))[0]["lines"], [{"label": "", "value": "Thank you"}])

	def test_a_failing_provider_never_breaks_the_receipt(self):
		from daybox_adapter.api import tax

		with with_company("Germany"), mock.patch.object(tax, "PROVIDERS", [lambda *a: 1 / 0]):
			self.assertEqual(tax.regional(fake_invoice([])), [])


# ---- 5. receipt channels -----------------------------------------------------------------------------------------------


class TestReceiptChannels(Cross):
	def bill(self):
		return self.sell(C1, P4A, [line(ITEM, 1)])["invoice"]

	def test_whatsapp_uses_the_tenant_account_when_present_and_reports_the_row(self):
		from daybox_adapter.api import bill_options, send_bill

		inv = self.bill()
		made = []

		class Row:  # a WhatsApp Message as the provider reads it
			name = "WA-MSG-1"

			def get(self, key, default=None):
				return {"status": "Success"}.get(key, default)

		Msg = Row()

		def fake_insert(row):
			made.append(row)
			return Msg

		self.as_(C1)
		self.assertEqual(bill_options(invoice=inv)["channels"]["whatsapp"]["reason"], "no_provider")  # nothing configured on this site
		with mock.patch("daybox_adapter.api.providers.whatsapp_available", return_value=True), \
			mock.patch("daybox_adapter.api.providers._insert_message", side_effect=fake_insert):
			self.as_(C1)
			self.assertTrue(bill_options(invoice=inv)["channels"]["whatsapp"]["available"])
			r = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+91 90000 11111")
			self.assertEqual((r["status"], r["provider_ref"]), ("sent", "WA-MSG-1"), r)
			self.assertEqual((made[0]["to"], made[0]["type"], made[0]["content_type"], made[0]["reference_name"]), ("919000011111", "Outgoing", "text", inv))
			self.assertIn(inv, made[0]["message"])
			with conf_override(daybox_whatsapp_template="receipt_tpl"):
				send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000011112")
			self.assertEqual((made[1]["template"], made[1]["message_type"]), ("receipt_tpl", "Template"))
			self.assertNotIn("message", made[1])

	def test_a_whatsapp_refusal_is_a_recorded_failure_not_an_exception(self):
		from daybox_adapter.api import send_bill

		inv = self.bill()
		with mock.patch("daybox_adapter.api.providers.whatsapp_available", return_value=True), \
			mock.patch("daybox_adapter.api.providers._insert_message", side_effect=frappe.ValidationError("template not approved")):
			self.as_(C1)
			r = send_bill(request_id=uid(), invoice=inv, channel="whatsapp", to="+919000011113")
		self.assertEqual(r["status"], "failed")
		self.assertIn("template not approved", r["error"])

	def test_sms_goes_through_erpnext_send_sms_when_sms_settings_is_configured(self):
		from daybox_adapter.api import send_bill

		inv = self.bill()
		sent = []

		def fake_send_sms(numbers, msg, **kw):  # what ERPNext's sender leaves behind on a 2xx from the gateway
			sent.append((numbers, msg))
			frappe.get_doc({"doctype": "SMS Log", "sent_on": today(), "sent_to": numbers[0], "message": msg, "no_of_requested_sms": 1}).insert(ignore_permissions=True)

		with mock.patch("daybox_adapter.api.bill._sms_native", return_value=True), \
			mock.patch("frappe.core.doctype.sms_settings.sms_settings.send_sms", side_effect=fake_send_sms):
			self.as_(C1)
			r = send_bill(request_id=uid(), invoice=inv, channel="sms", to="+919000011114")
		self.assertEqual(r["status"], "sent")
		self.assertTrue(frappe.db.exists("SMS Log", r["provider_ref"]))
		self.assertEqual(sent[0][0], ["+919000011114"])
		self.assertIn(inv, sent[0][1])


if __name__ == "__main__":
	unittest.main()
