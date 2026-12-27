# SPDX-License-Identifier: GPL-3.0-only
"""Phase 5 (docs/research/ui-framework/ADAPTER_REVIEW_4.md): R4-1 to R4-5, R4-7 to R4-9, R4-11 and N12 on the real site.
Plain ``unittest``; the profiles come from ``p4_support`` (env ``DAYBOX_P4A`` / ``DAYBOX_P4B`` and their ``_SERIES``), the run uses
``DBX P5 Counter`` and ``DBX P5 Counter 2``:

    cd <bench> && DAYBOX_P4A="DBX P5 Counter" DAYBOX_P4B="DBX P5 Counter 2" DAYBOX_P4A_SERIES=ACC-SINV-P5A-.YYYY.- \
      DAYBOX_P4B_SERIES=ACC-SINV-P5B-.YYYY.- PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_phase5 -v
"""

import time
import unittest
from unittest import mock

import frappe

from daybox_adapter.api import common, extension
from daybox_adapter.api import errors as E
from daybox_adapter.tests import stub_hooks as stub
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p3_support import C1, return_kw
from daybox_adapter.tests import p4_support as P4
from daybox_adapter.tests.p4_support import ITEM, P4A
from daybox_adapter.tests.support import conf_override, line, quote, sale, uid
from daybox_adapter.tests.test_phase4 import Base4, HookCase


class FakeQueue:
	"""Stands in for the RQ queue: records the jobs that would reach Redis."""

	def __init__(self):
		self.jobs = []
		self.count = 0

	def enqueue_call(self, *a, **k):
		self.jobs.append(k)


def fake_queue():
	q = FakeQueue()
	import contextlib

	stack = contextlib.ExitStack()
	stack.enter_context(mock.patch("frappe.utils.background_jobs.get_queue", lambda *a, **k: q))
	stack.enter_context(mock.patch("frappe.utils.background_jobs._check_queue_size", lambda *a, **k: None))
	return q, stack


class TestRowGuard(HookCase, Base4):
	"""R4-1: a hook that adds or changes a row passes every total check unless the rows are compared too."""

	def test_row_signature_sees_item_qty_free_flag_uom_and_warehouse(self):
		base = frappe._dict(items=[frappe._dict(item_code="A", qty=1, is_free_item=0, uom="Nos", warehouse="W")])
		sig = common.row_signature(base)
		for change in ({"item_code": "B"}, {"qty": 2}, {"is_free_item": 1}, {"uom": "Box"}, {"warehouse": "W2"}):
			other = frappe._dict(items=[frappe._dict({**base["items"][0], **change})])
			self.assertNotEqual(common.row_signature(other), sig, change)
		extra = frappe._dict(items=[*base["items"], frappe._dict(item_code="A", qty=1, is_free_item=1, uom="Nos", warehouse="W")])
		self.assertNotEqual(common.row_signature(extra), sig)
		self.assertEqual(common.row_signature(frappe._dict(items=list(base["items"]))), sig)

	def test_a_hook_that_adds_a_free_row_is_refused_and_rolled_back(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM, 2)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		kw = sale(uid(), self.oe[P4A], lines, self.card(payable), payable, profile=P4A)
		with self.hooks(free_row=1):
			with self.assertRaises(E.TotalsMismatch) as cm:
				submit_sale(**kw)
			called = {c[0] for c in stub.CALLS}
		d = cm.exception.details
		self.assertIn("free_row", called)  # the hook ran
		self.assertEqual(d["reason"], "hook_changed_rows")
		self.assertEqual(d["expected_minor"], d["got_minor"])  # the total did not move: only the rows did
		self.assertIn(stub.FREE_ROW, d["candidate_hooks"])
		self.assertFalse({"before_submit", "on_submit"} & called, called)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))

	def test_the_same_sale_without_the_free_row_commits(self):
		with self.hooks(free_row=0):
			out = self.sell(C1, P4A, [line(ITEM, 2)])
		self.assertTrue(out["invoice"])
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.sql("delete from `tabBrand` where name like 'DBX P4 %'")
		frappe.db.commit()

	def test_a_hook_that_adds_a_free_row_to_a_return_is_refused_and_the_row_stays_returnable(self):
		inv = self.sell(C1, P4A, [line(ITEM, 2)])["invoice"]
		rws = self.rows(inv, qty=1)
		exp = self.refund_quote(C1, inv, rws)
		card = [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}]
		rid = uid()
		with self.hooks(free_row=1):
			with self.assertRaises(E.TotalsMismatch) as cm:
				self.do_return(C1, P4A, inv, rws, card, exp, rid=rid)
		self.assertEqual(cm.exception.details["reason"], "hook_changed_rows")
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": rid}))
		self.assertTrue(self.do_return(C1, P4A, inv, rws, card, exp)["invoice"])


class TestGuardStages(HookCase, Base4):
	"""R4-2: Frappe's insert runs validate, before_submit, db_insert, after_insert, on_update, on_submit."""

	def test_the_hooks_of_a_passing_sale_run_in_frappes_order(self):
		with self.hooks():
			self.sell(C1, P4A, [line(ITEM)])
			order = [c[0] for c in stub.CALLS]
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.sql("delete from `tabBrand` where name like 'DBX P4 %'")
		frappe.db.commit()
		picked = [n for n in order if n in ("validate", "before_submit", "after_insert", "on_update", "on_submit")]
		self.assertEqual(picked, ["validate", "before_submit", "after_insert", "on_update", "on_submit"])

	def test_a_total_changed_in_a_before_submit_hook_is_caught_before_after_insert_and_on_update_hooks_run(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM, 2)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		kw = sale(uid(), self.oe[P4A], lines, self.card(payable), payable, profile=P4A)
		with self.hooks(late=3):
			with self.assertRaises(E.TotalsMismatch) as cm:
				submit_sale(**kw)
			called = {c[0] for c in stub.CALLS}
		d = cm.exception.details
		self.assertEqual((d["reason"], d["stage"]), ("hook_changed_total", "after_insert"))
		self.assertTrue({"before_submit", "reprice_late"} <= called, called)  # the hook that changed it ran
		self.assertFalse({"after_insert", "on_update", "on_submit"} & called, called)  # no later hook fired
		self.assertIn(stub.REPRICE_LATE, d["hooks"])
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))

	def test_a_return_changed_in_a_before_submit_hook_is_caught_before_after_insert_hooks(self):
		inv = self.sell(C1, P4A, [line(ITEM, 2)])["invoice"]
		rws = self.rows(inv, qty=1)
		exp = self.refund_quote(C1, inv, rws)
		card = [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}]
		with self.hooks(late=1):
			with self.assertRaises(E.TotalsMismatch) as cm:
				self.do_return(C1, P4A, inv, rws, card, exp)
			called = {c[0] for c in stub.CALLS}
		self.assertEqual((cm.exception.details["reason"], cm.exception.details["stage"]), ("return_changed_on_submit", "after_insert"))
		self.assertFalse({"after_insert", "on_update", "on_submit"} & called, called)


class TestEnqueuedJobs(HookCase, Base4):
	"""What a refused sale does with jobs a hook enqueued before the refusal (DEVIATIONS 65)."""

	def refused_sale(self):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		kw = sale(uid(), self.oe[P4A], lines, self.card(payable), payable, profile=P4A)
		with self.assertRaises(E.TotalsMismatch):
			submit_sale(**kw)

	def test_an_after_commit_job_does_not_survive_the_rollback(self):
		q, stack = fake_queue()
		with stack, self.hooks(reprice=5, enqueue="after_commit"):
			self.refused_sale()
			jobs = list(stub.JOBS)
		self.assertTrue(jobs and jobs[0][2] >= 1, jobs)  # the job was waiting for a commit when the sale was refused: the check means something
		self.assertEqual(len(frappe.db.after_commit), 0)
		frappe.db.commit()  # nothing is left to run
		self.assertEqual(q.jobs, [])

	def test_the_same_job_runs_after_the_commit_of_a_sale_that_is_accepted(self):
		q, stack = fake_queue()
		with stack, self.hooks(reprice=0, enqueue="after_commit"):
			self.sell(C1, P4A, [line(ITEM)])
		frappe.db.commit()
		self.assertGreaterEqual(len(q.jobs), 1)  # the control: the queue records what a commit releases
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.sql("delete from `tabBrand` where name like 'DBX P4 %'")
		frappe.db.commit()

	def test_a_plain_enqueue_leaks_for_a_refused_sale_which_is_why_the_contract_forbids_it(self):
		q, stack = fake_queue()
		with stack, self.hooks(reprice=5, enqueue="plain"):
			self.refused_sale()
		frappe.db.rollback()
		self.assertGreaterEqual(len(q.jobs), 1)  # pinned: a rollback cannot take back a job that reached the queue


class TestClassOverride(HookCase, Base4):
	"""R4-3: an app that overrides the Sales Invoice class is a foreign hook."""

	PATH = "some_other_app.overrides.SalesInvoice"

	def override(self, doctype="Sales Invoice", path=None):
		real = frappe.get_hooks

		def get_hooks(hook=None, default=None, app_name=None):
			out = real(hook, default, app_name)
			if hook == "override_doctype_class":
				out = {**(out or {}), doctype: [*((out or {}).get(doctype) or []), path or self.PATH]}
			return out

		return mock.patch.object(frappe, "get_hooks", get_hooks)

	def invoice(self):
		doc = frappe.new_doc("Sales Invoice")
		doc.customer = S.new_customer("P5 Override")
		return doc

	def test_the_override_is_a_foreign_hook_that_elevates_and_keeps_both_optimisations_off(self):
		doc = self.invoice()
		self.assertEqual(common.class_overridden(), [])
		self.assertTrue(common.optimisations(doc)["smv"])
		self.assertFalse(common.needs_elevation(doc))  # the control: a walk-in sale with no other app runs as the cashier
		with self.override():
			self.assertEqual(common.class_overridden(), [self.PATH])
			self.assertEqual(common.foreign_hooks(), [common.OVERRIDE_PREFIX + self.PATH])
			self.assertTrue(common.needs_elevation(doc))
			self.assertEqual(common.optimisations(doc), {"smv": False, "links": False})
			self.assertEqual(common.hook_names(doc)["candidate_hooks"], [common.OVERRIDE_PREFIX + self.PATH])

	def test_another_doctypes_override_and_a_core_apps_override_are_not_foreign(self):
		doc = self.invoice()
		with self.override(doctype="Purchase Invoice"):
			self.assertEqual(common.foreign_hooks(), [])
			self.assertTrue(common.optimisations(doc)["smv"])
		with self.override(path="erpnext.accounts.doctype.sales_invoice.sales_invoice.SalesInvoice"):
			self.assertEqual(common.class_overridden(), [])

	def test_the_daybox_engine_refuses_a_repricing_app_that_only_overrides_the_class(self):
		with self.override(path="daybox_adapter.tests.stub_hooks.SalesInvoice"), mock.patch.object(common, "CORE_APPS", ("erpnext.", "frappe.")):
			with conf_override(daybox_repricing_apps=["daybox_adapter"]):
				self.as_(C1)
				profile = frappe.get_doc("POS Profile", P4A)
				with self.assertRaises(E.ValidationFailed) as cm:
					common.check_pricing_engine(profile)
		self.assertEqual(cm.exception.details["apps"], ["daybox_adapter"])

	def test_a_sale_commits_with_the_override_registered(self):
		# only the adapter's view is patched: Frappe would import the override for real and cache the class for the process
		with mock.patch.object(common, "class_overridden", lambda doctype="Sales Invoice": [self.PATH]):
			self.assertEqual(common.optimisations(self.invoice()), {"smv": False, "links": False})
			out = self.sell(C1, P4A, [line(ITEM)])
		self.assertTrue(out["invoice"])
		self.assertEqual(self.doc(out["invoice"]).owner, C1)


class TestFetchFromPropertySetter(Base4):
	"""R4-4: a fetch_from set through a Property Setter keeps link validation on."""

	def make(self, value):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		ps = frappe.get_doc({"doctype": "Property Setter", "doc_type": "Sales Invoice", "field_name": "customer_name", "doctype_or_field": "DocField", "property": "fetch_from",
			"property_type": "Small Text", "value": value})
		ps.flags.ignore_permissions = True
		ps.insert()
		return ps

	def test_a_property_setter_with_fetch_from_switches_link_skipping_off(self):
		frappe.db.rollback()
		before = common.links_skippable()
		self.make("")  # no value: nothing to fetch
		self.assertEqual(common.links_skippable(), before)
		frappe.db.rollback()
		self.make("customer.customer_name")
		self.assertFalse(common.links_skippable())
		frappe.db.rollback()
		self.assertEqual(common.links_skippable(), before)

	def test_a_property_setter_on_another_doctype_is_ignored(self):
		frappe.db.rollback()
		before = common.links_skippable()
		ps = frappe.get_doc({"doctype": "Property Setter", "doc_type": "Customer", "field_name": "customer_name", "doctype_or_field": "DocField", "property": "fetch_from",
			"property_type": "Small Text", "value": "x.y"})
		ps.flags.ignore_permissions = True
		ps.insert()
		self.assertEqual(common.links_skippable(), before)
		frappe.db.rollback()


class TestShiftOpenEngine(HookCase, Base4):
	"""R4-5: the refusal of bootstrap is repeated at shift_open."""

	def test_shift_open_refuses_an_app_that_reprices_with_the_daybox_engine(self):
		from daybox_adapter.api import shift_open

		self.as_(C1)
		with self.hooks(), conf_override(daybox_repricing_apps=["daybox_adapter"]):
			with self.assertRaises(E.ValidationFailed) as cm:
				shift_open(terminal_id="T-P5", pos_profile=P4A, request_id=uid())
			self.assertEqual(cm.exception.details["reason"], "external_pricing_engine")
			old = P4.set_engine(P4A, "erpnext")
			try:
				self.as_(C1)
				try:
					shift_open(terminal_id="T-P5", pos_profile=P4A, request_id=uid())
				except E.DayBoxError as e:  # a shift is already open on this profile: any other refusal is fine
					self.assertNotEqual(e.details.get("reason"), "external_pricing_engine")
			finally:
				P4.set_engine(P4A, old or "daybox")


class TestCreditStamp(Base4):
	"""R4-7: the credit note and the invoice end with modified_by = the cashier."""

	def test_the_credit_note_and_the_invoice_are_modified_by_the_cashier(self):
		cust = S.new_customer("P5 CN")
		note, bal = self.make_note(cust)
		out = self.tender_sale(C1, P4A, cust, [(note, bal)])
		frappe.db.rollback()
		for name in (note, out["invoice"]):
			self.assertEqual(frappe.db.get_value("Sales Invoice", name, "modified_by"), C1, name)
		self.assertEqual(frappe.db.get_value("Sales Invoice", out["invoice"], "owner"), C1)


class TestReturnAttempts(Base4):
	"""R4-8 and R4-9."""

	def attempt(self, rid):
		frappe.db.rollback()
		return frappe.db.exists("DayBox Return Attempt", rid)

	def test_a_refusal_that_is_not_a_daybox_error_still_records_the_attempt(self):
		from daybox_adapter.api import returns

		inv = self.sell(C1, P4A, [line(ITEM)])["invoice"]
		rws = self.rows(inv)
		exp = self.refund_quote(C1, inv, rws)
		rid = uid()
		with mock.patch.object(returns, "build_return", side_effect=KeyError("a hook broke")):
			with self.assertRaises(Exception) as cm:
				self.do_return(C1, P4A, inv, rws, [{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], exp, rid=rid)
		self.assertNotIsInstance(cm.exception, E.ReturnCapExceeded)
		self.assertTrue(self.attempt(rid), "committed although the request failed with a non-adapter error")
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": rid}))

	def fake_get_doc(self, boom):
		"""``frappe.get_doc`` whose ``DayBox Return Attempt`` insert writes its row and then raises ``boom``."""
		real = frappe.get_doc

		def get_doc(*a, **k):
			doc = real(*a, **k)
			if isinstance(a[0], dict) and a[0].get("doctype") == "DayBox Return Attempt":
				real_insert = doc.insert

				def insert(*ia, **ik):
					real_insert(*ia, **ik)
					raise boom

				doc.insert = insert
			return doc

		return mock.patch.object(frappe, "get_doc", get_doc)

	def test_a_failed_attempt_write_takes_back_only_its_own_rows_and_keeps_the_transaction_alive(self):
		from daybox_adapter.api import returns

		frappe.db.rollback()
		frappe.set_user("Administrator")
		first, second = uid(), uid()
		returns._record_attempt(first, "ACC-SINV-X", [{"row": "x", "qty": 1}])
		with self.fake_get_doc(RuntimeError("insert failed")):
			returns._record_attempt(second, "ACC-SINV-X", [{"row": "x", "qty": 1}])  # swallowed
		self.assertTrue(frappe.db.exists("DayBox Return Attempt", first))  # the caller's earlier work is still there
		self.assertFalse(frappe.db.exists("DayBox Return Attempt", second))  # the failed write is not
		self.assertEqual(frappe.db.sql("select 1")[0][0], 1)
		frappe.db.rollback()

	def test_a_deadlock_or_a_lock_wait_timeout_is_not_swallowed_inside_the_return(self):
		from daybox_adapter.api import returns

		frappe.db.rollback()
		frappe.set_user("Administrator")
		for boom in (frappe.QueryDeadlockError("deadlock"), frappe.QueryTimeoutError("lock wait")):
			with self.fake_get_doc(boom):
				with self.assertRaises(type(boom)):
					returns._record_attempt(uid(), "ACC-SINV-X", [{"row": "x", "qty": 1}])
			frappe.db.rollback()

	def test_after_a_refusal_the_same_error_is_swallowed_because_the_rollback_is_already_done(self):
		from daybox_adapter.api import returns

		frappe.db.rollback()
		frappe.set_user("Administrator")
		with self.fake_get_doc(frappe.QueryDeadlockError("deadlock")):
			returns._record_attempt_after_refusal(uid(), "ACC-SINV-X", [{"row": "x", "qty": 1}])  # must not raise
		frappe.db.rollback()


class TestExtensionProviders(Base4):
	"""N12: a hard timeout on a provider call inside the sale, and the policy that keeps providers off."""

	PROVIDERS = {"slow_ext": {"confirm": "daybox_adapter.tests.stub_ext.slow", "mode": "in_transaction"},
		"txn_ext": {"confirm": "daybox_adapter.tests.stub_ext.confirm", "mode": "in_transaction"}}

	def held_sale(self, ext):
		from daybox_adapter.api import submit_sale

		lines = [line(ITEM)]
		self.as_(C1)
		payable, _ = quote(lines, profile=P4A)
		kw = sale(uid(), self.oe[P4A], lines, self.card(payable), payable, profile=P4A)
		kw = S.rehash(kw, hold_ids=[{"hold_id": "h-" + uid()[:6], "ext": ext}])
		return kw, (lambda: submit_sale(**kw))

	def test_a_provider_that_does_not_answer_ends_the_sale_at_the_timeout(self):
		with conf_override(daybox_extension_providers=self.PROVIDERS, daybox_extension_policy="providers", daybox_extension_timeout_s=0.5):
			kw, go = self.held_sale("slow_ext")
			t0 = time.monotonic()
			with self.assertRaises(E.ExtensionUnavailable) as cm:
				go()
			took = time.monotonic() - t0
		self.assertEqual(cm.exception.details["reason"], "provider_timeout")
		self.assertLess(took, 5, took)  # the provider sleeps 8 s
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))
		self.assertFalse(frappe.db.exists("DayBox Extension Commit", {"request_id": kw["request_id"]}))

	def test_a_provider_that_answers_in_time_confirms(self):
		with conf_override(daybox_extension_providers=self.PROVIDERS, daybox_extension_policy="providers", daybox_extension_timeout_s=2):
			kw, go = self.held_sale("txn_ext")
			out = go()
		self.assertTrue(out["invoice"])

	def test_the_alarm_is_cleared_and_the_handler_restored(self):
		import signal

		before = signal.getsignal(signal.SIGALRM)
		with self.assertRaises(extension._ProviderTimeout):
			extension.call_with_timeout(lambda: time.sleep(3), 0.2)
		self.assertEqual(signal.getsignal(signal.SIGALRM), before)
		self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)
		self.assertEqual(extension.call_with_timeout(lambda x: x + 1, 1, x=1), 2)

	def test_the_timeout_is_bounded(self):
		for given, want in ((None, 3.0), (0, 3.0), (0.01, 0.1), (500, 30.0), (2, 2.0)):
			with conf_override(daybox_extension_timeout_s=given):
				self.assertEqual(extension.timeout_s(), want, given)

	def test_a_provider_cannot_be_enabled_while_the_policy_says_none(self):
		from daybox_adapter.api import bootstrap, health

		with conf_override(daybox_extension_providers=self.PROVIDERS):  # no daybox_extension_policy: the default is none
			self.assertEqual(extension.policy(), "none")
			kw, go = self.held_sale("txn_ext")
			with self.assertRaises(E.ValidationFailed) as cm:
				go()
			self.assertEqual(cm.exception.details["reason"], "extension_policy")
			frappe.db.rollback()
			self.assertFalse(frappe.db.exists("Sales Invoice", {"daybox_request_id": kw["request_id"]}))
			self.as_(C1)
			with self.assertRaises(E.ValidationFailed) as cm:
				bootstrap(pos_profile=P4A)
			self.assertEqual(cm.exception.details["reason"], "extension_policy")
			frappe.set_user("Administrator")  # R4-12: the posture is a supervisor's or an administrator's view
			h = health()
			self.assertFalse(h["ok"])
			self.assertFalse(h["extension_config"]["ok"])
			frappe.set_user("Administrator")
			self.assertEqual(extension.deliver_pending_commits(), 0)
		with conf_override(daybox_extension_providers=self.PROVIDERS, daybox_extension_policy="providers"):
			self.as_(C1)
			self.assertIsNone(extension.config_problem())
			self.assertTrue(bootstrap(pos_profile=P4A))
		with conf_override(daybox_extension_policy="none"):  # none and no provider: fine
			self.assertIsNone(extension.config_problem())

	def test_an_unknown_policy_value_means_none(self):
		with conf_override(daybox_extension_policy="anything", daybox_extension_providers=self.PROVIDERS):
			self.assertEqual(extension.policy(), "none")
			self.assertIsNotNone(extension.config_problem())


if __name__ == "__main__":
	unittest.main()
