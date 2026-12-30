# SPDX-License-Identifier: GPL-3.0-only
"""Phase 4 (docs/research/ui-framework/ADAPTER_REVIEW_3.md): D1 to D6, the Medium items, N11, N13, N14, on the real site.
Own profiles ``DBX P4 Counter`` and ``DBX P4 Counter 2`` (``p4_support``); plain ``unittest``:

    cd <bench> && PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_phase4 -v

The earlier phase 3 suites rerun on the same profiles with DAYBOX_P3A="DBX P4 Counter" DAYBOX_P3B="DBX P4 Counter 2"
DAYBOX_P3A_SERIES=ACC-SINV-P4A-.YYYY.- DAYBOX_P3B_SERIES=ACC-SINV-P4B-.YYYY.-.
"""

import contextlib
import unittest
from unittest import mock

import frappe

from daybox_adapter.api import common
from daybox_adapter.api import errors as E
from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import p4_support as P4
from daybox_adapter.tests import stub_hooks as stub
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, C2, S1, S2, code_of, return_kw, run_together
from daybox_adapter.tests.p4_support import ITEM, P4A, P4B
from daybox_adapter.tests.support import conf_override, line, quote, sale, uid
from daybox_adapter.tests.test_phase3 import Base3
from daybox_adapter.tests.test_phase3_latency import GROUPS, OPTIMISATIONS, diff, rows, snapshot


class Base4(Base3):
	shifts = {P4A: C1, P4B: C2}

	@classmethod
	def setUpClass(cls):
		S.init_site()
		P4.ensure_p4()
		P.close_all(P4A)
		P.close_all(P4B)
		cls.oe = {}
		for profile, user in cls.shifts.items():
			if user:
				cls.oe[profile] = S.open_shift(user, profile=profile)

	def make_note(self, customer, cashier=C1, profile=P4A, qty=2):
		"""A credit note for ``customer``: a sale of ``qty`` units and a credit-note return of one unit."""
		inv = self.sell(cashier, profile, [line(ITEM, qty)], customer=customer)["invoice"]
		rws = self.rows(inv, qty=1)
		exp = self.refund_quote(cashier, inv, rws)
		out = self.do_return(cashier, profile, inv, rws, [], exp, mode="credit_note")
		return out["invoice"], out["credit_note"]["balance_minor"]

	def tender_sale(self, user, profile, customer, notes, lines=None):
		from daybox_adapter.api import submit_sale

		lines = lines or [line(ITEM, 2)]
		self.as_(user)
		payable, _ = quote(lines, profile=profile, customer=customer)
		credit = [{"credit_note": n, "amount_minor": a} for n, a in notes]
		rest = payable - sum(a for _, a in notes)
		tenders = credit + ([{"mode_of_payment": "Card", "amount_minor": rest}] if rest > 0 else [])
		return submit_sale(**sale(uid(), self.oe[profile], lines, tenders, payable, profile=profile, customer=customer))


def ensure_item(code, rate, stock=400):
	frappe.set_user("Administrator")
	if not frappe.db.exists("Item", code):
		it = frappe.new_doc("Item")
		it.update({"item_code": code, "item_name": code, "item_group": "Grocery", "stock_uom": "Nos", "is_stock_item": 1, "is_sales_item": 1})
		it.flags.ignore_permissions = True
		it.insert()
		ip = frappe.new_doc("Item Price")
		ip.update({"item_code": code, "price_list": "Standard Selling", "price_list_rate": rate, "selling": 1})
		ip.insert()
	if stock:
		S.set_stock(code, stock)
	frappe.db.commit()


# ---- D4: the credit note tender's ledgers belong to the cashier ----------------------------------------------------------------


class TestCreditLedgers(Base4):
	def audit(self, invoice):
		frappe.db.rollback()
		jes = frappe.db.sql_list("select distinct parent from `tabJournal Entry Account` where reference_type='Sales Invoice' and reference_name=%s", (invoice,))
		out = {}
		for je in jes:
			out[f"JE {je}"] = frappe.db.sql("select distinct owner, modified_by from `tabJournal Entry` where name=%s", (je,))
			out[f"JE accounts {je}"] = frappe.db.sql("select distinct owner, modified_by from `tabJournal Entry Account` where parent=%s", (je,))
			for t in ("GL Entry", "Payment Ledger Entry"):
				out[f"{t} {je}"] = frappe.db.sql(f"select distinct owner, modified_by from `tab{t}` where voucher_type='Journal Entry' and voucher_no=%s", (je,))
		return jes, out

	def test_the_reconciliation_journal_and_its_ledger_rows_belong_to_the_cashier(self):
		cust = S.new_customer("P4 CN")
		note, bal = self.make_note(cust)
		out = self.tender_sale(C1, P4A, cust, [(note, bal)])
		jes, owners = self.audit(out["invoice"])
		self.assertTrue(jes, "a credit note reconciliation posts a Journal Entry")
		self.assertTrue(any(k.startswith("GL Entry") and v for k, v in owners.items()))
		self.assertTrue(any(k.startswith("Payment Ledger Entry") and v for k, v in owners.items()))
		for key, rws in owners.items():
			self.assertTrue(rws, key)
			self.assertEqual({tuple(r) for r in rws}, {(C1, C1)}, key)

	def test_without_the_stamp_those_rows_would_belong_to_administrator(self):
		"""The control: the rows are not the cashier's by themselves, the stamp is what makes them so."""
		cust = S.new_customer("P4 CN")
		note, bal = self.make_note(cust)
		with mock.patch.object(common, "stamp_credit_rows", lambda *a, **k: []):
			out = self.tender_sale(C1, P4A, cust, [(note, bal)])
		_, owners = self.audit(out["invoice"])
		self.assertTrue(any(("Administrator", "Administrator") in {tuple(r) for r in rws} for rws in owners.values()), owners)

	def test_the_parity_snapshot_carries_the_credit_note_rows(self):
		cust = S.new_customer("P4 CN")
		note, bal = self.make_note(cust)
		out = self.tender_sale(C1, P4A, cust, [(note, bal)])
		snap = snapshot(out)
		self.assertTrue(snap["credit"] and snap["credit"][0]["gl"] and snap["credit"][0]["ple"] and snap["credit"][0]["accounts"])
		self.assertEqual({r[-2] for r in snap["credit"][0]["gl"]}, {C1})


# ---- D5: the pricing rule relink -------------------------------------------------------------------------------------------


class TestRelink(unittest.TestCase):
	D = frappe._dict

	@classmethod
	def setUpClass(cls):
		S.init_site()

	def doc(self):
		D = self.D
		items = [D(name="r1", item_code="A", pricing_rules='["PRLE-00012"]'), D(name="r2", item_code="A", pricing_rules='["PRLE-0001"]'),
			D(name="r3", item_code="B", pricing_rules='["PRLE-0001"]'), D(name="r4", item_code="A", pricing_rules='["PRLE-0001"]')]
		rules = [D(name="p1", pricing_rule="PRLE-0001", item_code="A", child_docname=None),
			D(name="p2", pricing_rule="PRLE-0001", item_code="B", child_docname=None),
			D(name="p3", pricing_rule="PRLE-00012", item_code="A", child_docname=None),
			D(name="p4", pricing_rule="PRLE-0001", item_code="A", child_docname=None)]
		return D(items=items, pricing_rules=rules)

	def test_exact_rule_name_and_each_item_row_used_once(self):
		doc = self.doc()
		with mock.patch.object(frappe.db, "set_value") as sv:
			common._link_pricing_rule_rows(doc)
		got = {r.name: r.child_docname for r in doc.pricing_rules}
		# PRLE-0001 is not a prefix match of PRLE-00012's row r1; it priced two lines of item A (r2, r4) and one of B (r3)
		self.assertEqual(got, {"p1": "r2", "p2": "r3", "p3": "r1", "p4": "r4"})
		self.assertEqual(sv.call_count, 4)

	def test_a_row_without_the_rule_is_left_unlinked(self):
		D = self.D
		doc = D(items=[D(name="r1", item_code="A", pricing_rules='["PRLE-00012"]')], pricing_rules=[D(name="p1", pricing_rule="PRLE-0001", item_code="A", child_docname=None)])
		with mock.patch.object(frappe.db, "set_value"):
			common._link_pricing_rule_rows(doc)
		self.assertIsNone(doc.pricing_rules[0].child_docname)


class Parity(Base4):
	"""The corpus runner of test_phase3_latency, with a hook context and an extra snapshot section."""

	maxDiff = None

	def variant(self, make, legacy, extra=None, ctx=None):
		fn, user = make
		frappe.db.rollback()
		names = {f"daybox_legacy_{n}": True for n in legacy}
		frappe.flags.update(names)
		real = frappe.db.commit
		frappe.db.commit = lambda *a, **k: None
		stub.reset()
		frappe.db.after_commit.reset()
		try:
			frappe.set_user(user)
			with (ctx() if ctx else contextlib.nullcontext()):
				return snapshot(fn(), extra=extra)
		finally:
			frappe.db.commit = real
			for k in names:
				frappe.flags.pop(k, None)
			frappe.db.rollback()
			frappe.db.after_commit.reset()

	def parity(self, label, runner):
		base = runner(OPTIMISATIONS)
		self.assertTrue(base["gl"] and base["response"], label)
		problems = {}
		for group in GROUPS:
			d = diff(base, runner(tuple(o for o in OPTIMISATIONS if o not in group)))
			if d:
				problems["+".join(group)] = d[:12]
		d = diff(base, runner(()))
		if d:
			problems["all"] = d[:6]
		self.assertEqual(problems, {}, label)
		return base

	def build(self, user, profile, lines, customer=None, **extra):
		from daybox_adapter.api import submit_sale

		self.as_(user)
		payable, prev = quote(lines, profile=profile, customer=customer, **extra)
		due = prev["totals"]["tender_due_minor"]
		kw = sale(uid(), self.oe[profile], lines, [{"mode_of_payment": "Card", "amount_minor": due}], payable, profile=profile, customer=customer, **extra)
		return (lambda: submit_sale(**kw)), user


class TestPricingRuleParity(Parity):
	PA, PB = "DBX-P4PA", "DBX-P4PB"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_item(cls.PA, 100)
		ensure_item(cls.PB, 80)
		frappe.set_user("Administrator")
		cls.rule = frappe.db.get_value("Pricing Rule", {"title": "DBX P4 two lines"})
		if not cls.rule:
			pr = frappe.get_doc({"doctype": "Pricing Rule", "title": "DBX P4 two lines", "apply_on": "Item Code", "selling": 1,
				"items": [{"item_code": cls.PA}, {"item_code": cls.PB}], "price_or_product_discount": "Price",
				"rate_or_discount": "Discount Percentage", "discount_percentage": 10, "company": "DayBox Test Co"})
			pr.flags.ignore_permissions = True
			pr.insert()
			cls.rule = pr.name
		frappe.db.set_value("Pricing Rule", cls.rule, "disable", 0)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		super().tearDownClass()
		frappe.set_user("Administrator")
		frappe.db.set_value("Pricing Rule", cls.rule, "disable", 1)  # only these two items are priced by it
		frappe.db.commit()

	def test_one_rule_pricing_two_lines_links_each_row_to_its_own_line_in_every_variant(self):
		lines = [line(self.PA, 2), line(self.PB, 1, lid="L2")]
		make = self.build(C1, P4A, lines)
		base = self.parity("one rule, two lines", lambda legacy: self.variant(make, legacy))
		rws = base["invoice"]["pricing_rules"]
		self.assertGreaterEqual(len(rws), 2, rws)
		self.assertEqual(sorted(r["child_docname"] for r in rws if r["pricing_rule"] == self.rule), [f"{self.PA}#1", f"{self.PB}#2"])

	def test_the_old_first_item_substring_relink_is_caught_by_the_corpus(self):
		def old(doc):
			for pr in doc.get("pricing_rules") or []:
				if not pr.get("child_docname") and pr.get("pricing_rule"):
					for it in doc.get("items") or []:
						if pr.pricing_rule in str(it.get("pricing_rules") or ""):
							pr.child_docname = it.name
							frappe.db.set_value("Pricing Rule Detail", pr.name, "child_docname", it.name, update_modified=False)
							break

		make = self.build(C1, P4A, [line(self.PA, 2), line(self.PB, 1, lid="L2")])
		with mock.patch.object(common, "_link_pricing_rule_rows", old):
			d = diff(self.variant(make, OPTIMISATIONS), self.variant(make, ()))
		self.assertTrue([x for x in d if "child_docname" in x], d)


# ---- D6: discount defaults -------------------------------------------------------------------------------------------------


class TestDiscountDefaults(Base4):
	shifts = {P4A: C1, P4B: S1}  # a cashier on A, a supervisor with their own shift on B; S2 is the second supervisor

	def defaults(self):
		return conf_override(daybox_max_line_discount_pct=None, daybox_max_bill_discount_pct=None, daybox_supervisor_max_discount_pct=None)

	def test_documented_defaults_leave_room_between_the_cashier_caps_and_the_supervisor_ceiling(self):
		from daybox_adapter.api import bootstrap

		with self.defaults():
			self.as_(C1)
			perm = bootstrap(pos_profile=P4A)["permissions"]
		self.assertEqual((perm["max_line_discount_pct"], perm["max_bill_discount_pct"], perm["supervisor_max_discount_pct"]), (10, 10, 50))

	def test_a_cashier_is_refused_above_the_default_caps(self):
		with self.defaults():
			self.as_(C1)
			self.assertTrue(quote([line(ITEM, discount_pct=10)], profile=P4A)[0])
			with self.assertRaises(E.DiscountCapExceeded) as cm:
				quote([line(ITEM, discount_pct=11)], profile=P4A)
			self.assertEqual(cm.exception.details["cap_pct"], 10)
			self.assertTrue(quote([line(ITEM)], profile=P4A, additional_discount_pct=10)[0])
			with self.assertRaises(E.DiscountCapExceeded) as cm:
				quote([line(ITEM)], profile=P4A, additional_discount_pct=11)
			self.assertEqual(cm.exception.details["cap_pct"], 10)

	def test_the_second_supervisor_rule_applies_out_of_the_box(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM, discount_pct=20)]
		with self.defaults():
			self.as_(S2)
			payable, _ = quote(lines, profile=P4A)
			out = submit_sale(**sale(uid(), self.oe[P4A], lines, self.card(payable), payable, profile=P4A))
			inv = self.doc(out["invoice"])
			self.assertEqual((inv.owner, inv.daybox_approved_by), (C1, S2))
			# a supervisor on their own shift approves nothing of their own
			self.as_(S1)
			payable, _ = quote(lines, profile=P4B)
			with self.assertRaises(E.SupervisorRequired) as cm:
				submit_sale(**sale(uid(), self.oe[P4B], lines, self.card(payable), payable, profile=P4B))
			self.assertEqual(cm.exception.details["reason"], "self_approval")
			# and above the ceiling nobody may go
			self.as_(S2)
			with self.assertRaises(E.DiscountCapExceeded):
				quote([line(ITEM, discount_pct=60)], profile=P4A)

	def test_the_supervisor_ceiling_is_never_below_the_cashier_caps(self):
		from daybox_adapter.api import bootstrap, cartbuild

		with conf_override(daybox_max_line_discount_pct=70, daybox_max_bill_discount_pct=None, daybox_supervisor_max_discount_pct=50):
			self.assertEqual(cartbuild.supervisor_pct(), 70)
			self.as_(C1)
			self.assertEqual(bootstrap(pos_profile=P4A)["permissions"]["supervisor_max_discount_pct"], 70)
		with conf_override(daybox_max_line_discount_pct=5, daybox_max_bill_discount_pct=5, daybox_supervisor_max_discount_pct=0):
			self.assertEqual(cartbuild.supervisor_pct(), 5)


# ---- D10, D11: the return attempt ------------------------------------------------------------------------------------------------


class TestReturnAttempt(Base4):
	def no_table(self):
		real = frappe.db.table_exists
		return mock.patch.object(frappe.db, "table_exists", lambda dt, *a, **k: False if dt == "DayBox Return Attempt" else real(dt, *a, **k))

	def attempt(self, rid):
		frappe.db.rollback()
		return frappe.db.exists("DayBox Return Attempt", rid)

	def test_find_sale_of_an_absent_request_works_on_a_site_that_has_not_migrated(self):
		from daybox_adapter.api import find_sale

		self.as_(C1)
		with self.no_table():
			out = find_sale(request_id=uid())
		self.assertEqual((out["found"], out["state"]), (False, "absent"))

	def test_a_return_works_without_the_table_and_records_nothing(self):
		inv = self.sell(C1, P4A, [line(ITEM)])["invoice"]
		rws = self.rows(inv)
		exp = self.refund_quote(C1, inv, rws)
		rid = uid()
		with self.no_table():
			out = self.do_return(C1, P4A, inv, rws, [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], exp, rid=rid)
		self.assertTrue(out["invoice"])

	def test_health_reports_a_site_that_has_not_migrated(self):
		from daybox_adapter.api import health

		frappe.set_user("Administrator")  # R4-12: the deploy gate is in a supervisor's or an administrator's view only
		ok = health()
		self.as_(C1)
		self.assertNotIn("deploy_gate", health())
		gate = ok["deploy_gate"]
		self.assertEqual(gate["migrated"], not (gate["missing_doctypes"] or gate["missing_custom_fields"] or gate["pending_patches"]))
		self.assertEqual(ok["ok"], ok["db_ok"] and gate["migrated"])
		import daybox_adapter
		from daybox_adapter import hooks
		from daybox_adapter.api import bootstrap

		# one version source; the till compares the API level and the capabilities (absent on 0.1.0: level 1)
		self.assertEqual((ok["adapter_version"], hooks.app_version), (daybox_adapter.__version__, daybox_adapter.__version__))
		self.assertEqual((ok["api_level"], ok["min_client_api_level"], ok["capabilities"]), (10, 1, ["return_line_ref", "card_approval_code", "payment_resolve", "supervisor_list", "close_not_counted", "card_batch_per_mode", "card_batch_settled", "omni_returns", "card_terminal", "desk_handoff"]))
		b = bootstrap(pos_profile=P4A)
		self.assertEqual((b["api_level"], b["min_client_api_level"], b["capabilities"]), (10, 1, ["return_line_ref", "card_approval_code", "payment_resolve", "supervisor_list", "close_not_counted", "card_batch_per_mode", "card_batch_settled", "omni_returns", "card_terminal", "desk_handoff"]))
		self.assertNotIn("Sales Invoice Item.daybox_line_ref", gate["missing_custom_fields"])
		frappe.set_user("Administrator")
		with self.no_table():
			bad = health()
		self.assertEqual(bad["deploy_gate"]["missing_doctypes"], ["DayBox Return Attempt"])
		self.assertFalse(bad["deploy_gate"]["migrated"])
		self.assertFalse(bad["ok"])

	def test_backup_files_are_made_private(self):
		"""bench backup and ERPNext's scheduled backups write mode 644; the scheduled hardening closes them (R4)."""
		import os
		import tempfile

		from daybox_adapter import hooks
		from daybox_adapter.api import common

		self.assertIn("daybox_adapter.api.common.harden_backups", hooks.scheduler_events["cron"]["*/15 * * * *"])
		with tempfile.TemporaryDirectory() as d:
			b = os.path.join(d, "backups")
			os.mkdir(b, 0o755)
			os.chmod(b, 0o755)
			for f in ("x-database.sql.gz", "x-site_config_backup.json"):
				with open(os.path.join(b, f), "w") as fh:
					fh.write("secret")
				os.chmod(os.path.join(b, f), 0o644)
			self.assertEqual(common.harden_backups(b), 3)
			self.assertEqual({oct(os.stat(os.path.join(b, f)).st_mode & 0o777) for f in os.listdir(b)}, {"0o600"})
			self.assertEqual(oct(os.stat(b).st_mode & 0o777), "0o700")
			self.assertEqual(common.harden_backups(b), 0)  # idempotent
		self.assertEqual(common.harden_backups("/nonexistent/daybox"), 0)

	def test_a_refusal_before_the_authorisation_leaves_no_attempt(self):
		inv = self.sell(C1, P4A, [line(ITEM)])["invoice"]
		rws = self.rows(inv)
		exp = self.refund_quote(C1, inv, rws)
		rid = uid()
		with self.assertRaises(E.PermissionDenied):  # a cashier on another cashier's shift
			self.do_return(C2, P4A, inv, rws, [{"mode_of_payment": "Card", "amount_minor": exp}], exp, rid=rid)
		self.assertFalse(self.attempt(rid))

	def test_a_refusal_after_the_authorisation_keeps_a_committed_attempt(self):
		inv = self.sell(C1, P4A, [line(ITEM)])["invoice"]
		rws = self.rows(inv)
		exp = self.refund_quote(C1, inv, rws)
		card = [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}]
		first = uid()
		self.do_return(C1, P4A, inv, rws, card, exp, rid=first)
		second = uid()
		with self.assertRaises(E.ReturnCapExceeded):
			self.do_return(C1, P4A, inv, rws, card, exp, rid=second)
		self.assertTrue(self.attempt(second), "committed although the request was refused")
		# and the signal does its job: the second key is answered as committed elsewhere
		from daybox_adapter.api import find_sale

		self.as_(C1)
		self.assertEqual(find_sale(request_id=second)["state"], "committed_elsewhere")

	def test_a_successful_return_records_its_attempt_in_its_own_transaction(self):
		inv = self.sell(C1, P4A, [line(ITEM)])["invoice"]
		rws = self.rows(inv)
		exp = self.refund_quote(C1, inv, rws)
		rid = uid()
		self.do_return(C1, P4A, inv, rws, [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], exp, rid=rid)
		self.assertTrue(self.attempt(rid))

	def test_recording_an_attempt_commits_nothing_of_the_callers(self):
		from daybox_adapter.api import returns

		frappe.db.rollback()
		frappe.set_user("Administrator")
		note = frappe.get_doc({"doctype": "Note", "title": "dbx p4 pending " + uid()[:8]}).insert()
		rid = uid()
		returns._record_attempt(rid, "ACC-SINV-X", [{"row": "x", "qty": 1}])
		self.assertTrue(frappe.db.exists("DayBox Return Attempt", rid))  # visible in the transaction
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Note", note.name))
		self.assertFalse(frappe.db.exists("DayBox Return Attempt", rid))


# ---- N11: the bill preview ---------------------------------------------------------------------------------------------------


class TestBillPreview(Base4):
	LH = "DBX P4 Letter Head"

	def setUp(self):
		# get_assets_json reads "assets/assets.json" relative to the working directory: the bench root in this run, sites/ in a
		# gunicorn. The template only builds asset links from it
		p = mock.patch.object(frappe.utils, "get_assets_json", lambda: {})
		p.start()
		self.addCleanup(p.stop)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		if not frappe.db.exists("Letter Head", cls.LH):
			frappe.get_doc({"doctype": "Letter Head", "letter_head_name": cls.LH, "source": "HTML", "content": "<div>DBX P4 HEAD MARK</div>",
				"is_default": 0, "disabled": 0}).insert(ignore_permissions=True)
		if not frappe.db.exists("Letter Head", "DBX P4 Off Head"):
			frappe.get_doc({"doctype": "Letter Head", "letter_head_name": "DBX P4 Off Head", "source": "HTML", "content": "<div>OFF</div>",
				"is_default": 0, "disabled": 1}).insert(ignore_permissions=True)
		if not frappe.db.exists("Print Format", "DBX P4 Off Format"):
			frappe.get_doc({"doctype": "Print Format", "name": "DBX P4 Off Format", "doc_type": "Sales Invoice", "disabled": 1,
				"custom_format": 1, "print_format_type": "Jinja", "html": "<p>off</p>"}).insert(ignore_permissions=True)
		frappe.db.commit()

	def refused(self, reason, **kw):
		from daybox_adapter.api import bill_preview

		with self.assertRaises(E.ValidationFailed) as cm:
			bill_preview(**kw)
		self.assertEqual(cm.exception.details["reason"], reason, kw)

	def test_only_an_enabled_sales_invoice_format_a_known_language_and_a_real_letter_head_are_accepted(self):
		from daybox_adapter.api import bill_preview

		inv = self.sell(C1, P4A, [line(ITEM)])["invoice"]
		self.as_(C1)
		other = frappe.db.get_value("Print Format", {"doc_type": ["!=", "Sales Invoice"], "disabled": 0}, "name")
		if other:
			self.refused("print_format", invoice=inv, print_format=other)
		self.refused("print_format", invoice=inv, print_format="DBX P4 Off Format")
		self.refused("print_format", invoice=inv, print_format="No Such Format")
		self.refused("language", invoice=inv, language="zz-nonexistent")
		self.refused("letterhead", invoice=inv, letterhead="No Such Head")
		self.refused("letterhead", invoice=inv, letterhead="DBX P4 Off Head")
		# a cart is checked the same way
		cart = {"pos_profile": P4A, "lines": [line(ITEM)]}
		self.refused("letterhead", cart=cart, pos_profile=P4A, letterhead="No Such Head")
		ok = bill_preview(invoice=inv, letterhead=self.LH)  # as the cashier
		self.assertIn("DBX P4 HEAD MARK", ok["html"])
		self.assertTrue(bill_preview(invoice=inv)["html"])


# ---- N13: two first sales of an item that has no Bin yet -----------------------------------------------------------------------


class TestFirstBin(Base4):
	def test_two_first_sales_at_once_both_end_up_sold_and_there_is_one_bin(self):
		if not frappe.get_meta("Item").has_field("allow_negative_stock"):
			self.skipTest("this ERPNext has no item-level allow_negative_stock")
		from daybox_adapter.api import submit_sale

		code = "DBX-P4BIN-" + uid()[:8].upper()
		frappe.set_user("Administrator")
		it = frappe.new_doc("Item")
		it.update({"item_code": code, "item_name": code, "item_group": "Grocery", "stock_uom": "Nos", "is_stock_item": 1, "is_sales_item": 1,
			"allow_negative_stock": 1, "valuation_rate": 20})
		it.flags.ignore_permissions = True
		it.insert()
		ip = frappe.new_doc("Item Price")
		ip.update({"item_code": code, "price_list": "Standard Selling", "price_list_rate": 30, "selling": 1})
		ip.insert()
		frappe.db.commit()
		self.assertFalse(frappe.db.exists("Bin", {"item_code": code, "warehouse": S.WH}))
		kws = {}
		for user, profile in ((C1, P4A), (C2, P4B)):
			self.as_(user)
			payable, _ = quote([line(code)], profile=profile)
			kws[profile] = sale(uid(), self.oe[profile], [line(code)], self.card(payable), payable, profile=profile)
		res = run_together([(C1, lambda: submit_sale(**kws[P4A])), (C2, lambda: submit_sale(**kws[P4B]))])
		codes = sorted(code_of(r) for r in res)
		self.assertTrue(set(codes) <= {"ok", "Unavailable"}, [(r[0], str(r[1])[:200], getattr(r[1], "details", None)) for r in res])  # a collision is the retryable Unavailable, never an error of another kind
		self.assertIn("ok", codes)
		for r in res:
			if r[0] == "err":
				self.assertEqual(r[1].details["reason"], "bin_race")
				profile = P4A if r is res[0] else P4B
				self.as_(C1 if profile == P4A else C2)
				self.assertTrue(submit_sale(**kws[profile])["invoice"])  # the same request, retried
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Bin", {"item_code": code, "warehouse": S.WH}), 1)
		self.assertEqual(frappe.db.get_value("Bin", {"item_code": code, "warehouse": S.WH}, "actual_qty"), -2)


# ---- N14: item groups expand ------------------------------------------------------------------------------------------------------


class TestCatalogueGroups(Base4):
	def test_a_parent_item_group_on_the_profile_brings_in_the_items_of_its_children_and_nothing_else(self):
		from daybox_adapter.api import catalogue_delta

		frappe.set_user("Administrator")
		for g, parent, is_group in (("DBX P4 Parent", "All Item Groups", 1), ("DBX P4 Child", "DBX P4 Parent", 0)):
			if not frappe.db.exists("Item Group", g):
				ig = frappe.get_doc({"doctype": "Item Group", "item_group_name": g, "parent_item_group": parent, "is_group": is_group})
				ig.flags.ignore_permissions = True
				ig.insert()
		for code, group in (("DBX-P4GRP-IN", "DBX P4 Child"), ("DBX-P4GRP-OUT", "Grocery")):
			if not frappe.db.exists("Item", code):
				it = frappe.new_doc("Item")
				it.update({"item_code": code, "item_name": code, "item_group": group, "stock_uom": "Nos", "is_stock_item": 0, "is_sales_item": 1})
				it.flags.ignore_permissions = True
				it.insert()
		frappe.db.commit()
		doc = frappe.get_doc("POS Profile", P4A)
		old = [r.item_group for r in doc.item_groups]
		doc.set("item_groups", [{"item_group": "DBX P4 Parent"}])
		doc.flags.ignore_permissions = True
		doc.flags.ignore_validate = True
		doc.save()
		frappe.clear_document_cache("POS Profile", P4A)
		frappe.db.commit()
		try:
			self.as_(C1)
			cur, seen = None, []
			for _ in range(200):
				d = catalogue_delta(cursor=cur, pos_profile=P4A, limit=500) if cur else catalogue_delta(pos_profile=P4A, limit=500)
				seen += [i["item_code"] for i in d["items"]]
				cur = d.get("next_cursor") or d.get("cursor")
				if not d.get("has_more"):
					break
			self.assertIn("DBX-P4GRP-IN", seen)  # expanded: the child group of the profile's group
			self.assertNotIn("DBX-P4GRP-OUT", seen)  # another group is not
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()
			doc = frappe.get_doc("POS Profile", P4A)
			doc.set("item_groups", [{"item_group": g} for g in old])
			doc.flags.ignore_permissions = True
			doc.flags.ignore_validate = True
			doc.save()
			frappe.clear_document_cache("POS Profile", P4A)
			frappe.db.commit()


# ---- D1 to D3: other apps' hooks ---------------------------------------------------------------------------------------------------


class HookCase:
	"""The stand-in app's Sales Invoice hooks, registered for the duration of a ``with self.hooks(...)``."""

	def hooks(self, reprice=0, events=("validate", "before_submit", "after_insert", "on_update", "on_submit"), **mode):
		real = frappe.get_doc_hooks
		merged = {k: {e: list(h) for e, h in v.items()} for k, v in real().items()}
		si = merged.setdefault("Sales Invoice", {})
		for ev in events:
			si.setdefault(ev, []).extend(stub.HOOKS[ev])
		stack = contextlib.ExitStack()
		stack.enter_context(mock.patch.object(frappe, "get_doc_hooks", lambda: merged))
		stack.enter_context(mock.patch.object(common, "CORE_APPS", ("erpnext.", "frappe.")))  # the stub lives in this app's package
		stub.reset(reprice, **mode)
		stack.callback(stub.reset)
		return stack


class TestHookGuards(HookCase, Base4):
	def names(self):
		return {c[0] for c in stub.CALLS}

	def test_a_hook_that_reprices_a_sale_is_refused_before_the_submit_hooks_run(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM, 2)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)  # what the till was quoted: no other app involved
		kw = sale(uid(), self.oe[P4A], lines, self.card(payable), payable, profile=P4A)
		with self.hooks(reprice=5):
			with self.assertRaises(E.TotalsMismatch) as cm:
				submit_sale(**kw)
			called = self.names()
		d = cm.exception.details
		self.assertEqual(d["reason"], "hook_changed_total")
		self.assertEqual(d["hooks"], [stub.REPRICE])  # the hook that changed the total, by name
		self.assertIn(stub.REPRICE, d["candidate_hooks"])
		self.assertEqual(d["external_pricing_engine"], "daybox")
		self.assertEqual(d["expected_minor"], payable)
		self.assertLess(d["got_minor"], payable)
		self.assertIn(d["stage"], ("before_save", "before_submit"))
		self.assertTrue({"validate", "reprice"} <= called)
		self.assertFalse({"before_submit", "on_submit"} & called, called)  # none of the submit hooks fired: no side effect to undo
		self.assertEqual(len(frappe.db.after_commit), 0)  # no job waiting for a commit that will not come
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))
		self.assertFalse(frappe.db.exists("Brand", {"brand": ["like", "DBX P4 %"]}))

	def test_the_same_sale_passes_when_the_hooks_do_not_touch_the_total(self):
		with self.hooks(reprice=0):
			out = self.sell(C1, P4A, [line(ITEM)])
			called = self.names()
		self.assertTrue(out["invoice"])
		self.assertTrue({"validate", "before_submit", "on_submit"} <= called)
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.sql("delete from `tabBrand` where name like 'DBX P4 %'")
		frappe.db.commit()

	def test_a_hook_that_reprices_a_return_is_refused_and_rolled_back(self):
		inv = self.sell(C1, P4A, [line(ITEM, 2)])["invoice"]
		rws = self.rows(inv, qty=1)
		exp = self.refund_quote(C1, inv, rws)
		card = [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}]
		rid = uid()
		with self.hooks(reprice=1):
			with self.assertRaises(E.TotalsMismatch) as cm:
				self.do_return(C1, P4A, inv, rws, card, exp, rid=rid)
			called = self.names()
		d = cm.exception.details
		self.assertEqual((d["reason"], d["expected_refund_minor"]), ("return_changed_on_submit", exp))
		self.assertNotEqual(d["total_minor"], exp)
		self.assertIn(stub.REPRICE, d["hooks"])
		self.assertFalse({"before_submit", "on_submit"} & called, called)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": rid}))
		# the row is still fully returnable
		self.assertTrue(self.do_return(C1, P4A, inv, rws, card, exp)["invoice"])

	def test_bootstrap_refuses_an_app_that_reprices_with_the_daybox_engine_and_accepts_it_with_the_erpnext_engine(self):
		from daybox_adapter.api import bootstrap

		self.as_(C1)
		self.assertEqual(bootstrap(pos_profile=P4A)["settings"]["external_pricing_engine"], "daybox")  # the default
		with self.hooks(), conf_override(daybox_repricing_apps=["daybox_adapter"]):
			with self.assertRaises(E.ValidationFailed) as cm:
				bootstrap(pos_profile=P4A)
			d = cm.exception.details
			self.assertEqual((d["reason"], d["apps"], d["external_pricing_engine"]), ("external_pricing_engine", ["daybox_adapter"], "daybox"))
			self.assertIn(stub.REPRICE, d["hooks"])
			old = P4.set_engine(P4A, "erpnext")
			try:
				self.as_(C1)
				self.assertEqual(bootstrap(pos_profile=P4A)["settings"]["external_pricing_engine"], "erpnext")
			finally:
				P4.set_engine(P4A, old or "daybox")
		self.as_(C1)
		self.assertEqual(bootstrap(pos_profile=P4A)["settings"]["external_pricing_engine"], "daybox")

	def test_with_the_erpnext_engine_the_guard_still_compares_after_the_hooks(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		kw = sale(uid(), self.oe[P4A], lines, self.card(payable), payable, profile=P4A)
		old = P4.set_engine(P4A, "erpnext")
		try:
			with self.hooks(reprice=2):
				self.as_(C1)
				with self.assertRaises(E.TotalsMismatch) as cm:
					submit_sale(**kw)
		finally:
			P4.set_engine(P4A, old or "daybox")
		self.assertEqual((cm.exception.details["reason"], cm.exception.details["external_pricing_engine"]), ("hook_changed_total", "erpnext"))

	def test_legacy_smv_alone_inserts_elevated_so_a_walk_in_sale_does_not_need_account_permission(self):
		frappe.flags.daybox_legacy_smv = True
		try:
			out = self.sell(C1, P4A, [line(ITEM)])
		finally:
			frappe.flags.daybox_legacy_smv = False
		self.assertEqual(self.doc(out["invoice"]).owner, C1)


class TestHookCorpus(HookCase, Parity):
	"""The corpus entry for a custom app: ``fetch_from`` field, an insert without ignore_permissions, an enqueue after the commit.
	The optimised path must produce what the legacy path produces."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		P4.add_stub_fields()

	@classmethod
	def tearDownClass(cls):
		try:
			super().tearDownClass()
		finally:
			P4.drop_stub_fields()
			frappe.set_user("Administrator")
			frappe.db.rollback()
			frappe.db.sql("delete from `tabBrand` where name like 'DBX P4 %'")
			frappe.db.commit()

	def extra(self):
		return {"brand": rows("select name, owner from tabBrand where name like 'DBX P4 %%' order by name"),
			"enqueued": len(frappe.db.after_commit), "calls": [c[0] for c in stub.CALLS]}

	def test_a_sale_through_a_custom_apps_hooks_is_identical_on_the_optimised_and_the_legacy_path(self):
		cust = S.new_customer("P4 Hook")
		make = self.build(C1, P4A, [line(ITEM, 2)], customer=cust)
		base = self.parity("custom app hooks", lambda legacy: self.variant(make, legacy, extra=self.extra, ctx=lambda: self.hooks()))
		inv = base["invoice"]
		self.assertEqual(inv["dbx_p4_group"], "Individual")  # fetch_from: filled although link validation could have been skipped
		self.assertEqual(inv["dbx_p4_seen"], "validated")
		self.assertEqual(len(base["extra"]["brand"]), 1)  # the hook's insert without ignore_permissions went through
		self.assertGreaterEqual(base["extra"]["enqueued"], 1)  # the job waits for the commit (the count is compared across the variants)
		self.assertEqual(base["extra"]["calls"].count("on_submit"), 1)

	def test_a_return_through_a_custom_apps_hooks_is_identical_too(self):
		from daybox_adapter.api import return_prepare, submit_return

		cust = S.new_customer("P4 Hook")
		inv = self.sell(C1, P4A, [line(ITEM, 2)], customer=cust)["invoice"]  # committed without the hooks
		rws = self.rows(inv, qty=1)
		self.as_(C1)
		exp = return_prepare(invoice=inv, rows=rws)["quote"]["refund_minor"]
		kw = return_kw(self.oe[P4A], inv, rws, [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], exp)
		self.parity("custom app hooks, return", lambda legacy: self.variant((lambda: submit_return(**kw), C1), legacy, extra=self.extra, ctx=lambda: self.hooks()))

	def test_the_old_behaviour_is_what_the_corpus_catches(self):
		"""Controls: without the two fixes the optimised path differs (an empty fetch_from field; a PermissionDenied)."""
		from daybox_adapter.api import submit_sale

		cust = S.new_customer("P4 Hook")
		make = self.build(C1, P4A, [line(ITEM)], customer=cust)
		with mock.patch.object(common, "links_skippable", lambda doc=None: True):
			snap = self.variant(make, (), ctx=lambda: self.hooks())
		self.assertEqual(snap["invoice"]["dbx_p4_group"], "")
		with mock.patch.object(common, "needs_elevation", lambda doc: False):
			self.as_(C1)
			payable, _ = quote([line(ITEM)], profile=P4A, customer=cust)
			kw = sale(uid(), self.oe[P4A], [line(ITEM)], self.card(payable), payable, profile=P4A, customer=cust)
			with self.hooks():
				with self.assertRaises(E.PermissionDenied):
					submit_sale(**kw)
		frappe.db.rollback()


if __name__ == "__main__":
	unittest.main()
