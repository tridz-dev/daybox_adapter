# SPDX-License-Identifier: GPL-3.0-only
"""Lane C shift lifecycle: parked bills at close, checklist, named cash modes, shift_status by name, cancel, Z report, cash journal.

    flock ~/locks/dbxr-pos.lock bash ~/integ-run.sh ~/daybox-adapter-src lanec test_shift_lifecycle
"""

import json

import frappe

from daybox_adapter.api.errors import (
	CashMovementInvalid,
	IdempotencyKeyReused,
	ParkedBillsOpen,
	PermissionDenied,
	ShiftClosing,
	ShiftNotOpen,
	SupervisorRequired,
	ValidationFailed,
)
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, C2, SUP, conf_override, uid
from daybox_adapter.tests.test_review_fixes import Base

P = S.PROFILE2
CART = {"lines": [{"item_code": "DBX-0009", "qty": 1}]}
CHECKLIST = [
	{"id": "float_counted", "label": "Float counted", "required": True, "phase": "open"},
	{"id": "printer_ok", "label": "Printer works", "required": False, "phase": "open"},
	{"id": "drawer_locked", "label": "Drawer locked", "required": True, "phase": "close"},
	{"id": "bad", "label": "no phase", "phase": "later"},
	"junk",
	{"label": "no id", "phase": "open"},
]
MOP = "DBX Till Cash"


def cash(minor=0):
	return [{"mode_of_payment": "Cash", "amount_minor": minor}]


def counted(minor=0):
	return [{"mode_of_payment": "Cash", "counted_minor": minor}]


class TestShiftLifecycle(Base):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		try:
			S.close_stale(P)
		except Exception:  # noqa: BLE001  a leftover shift with an unconfirmed attempt: this suite needs the profile free
			frappe.db.rollback()
			frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where pos_profile=%s and status='Open' and docstatus=1", (P,))
			frappe.db.commit()
		cls._drop_own()

	@classmethod
	def tearDownClass(cls):
		cls._drop_own()

	@classmethod
	def _drop_own(cls):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.db.sql("delete from `tabDayBox Parked Bill` where terminal_id like 'T-LC-%'")
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where daybox_terminal_id like 'T-LC-%' "
			"and status='Open' and docstatus=1")
		frappe.db.commit()

	def setUp(self):
		self.addCleanup(self._drop_own)

	# helpers ---------------------------------------------------------------------------------------------
	def open(self, term, user=C1, checklist=None, balance=None):
		from daybox_adapter.api import shift_open

		self.as_(user)
		return shift_open(terminal_id=term, pos_profile=P, request_id=uid(), balance_details=balance or cash(), checklist=checklist)["shift"]

	def close(self, oe, user=C1, **kw):
		from daybox_adapter.api import shift_close, shift_close_prepare

		self.as_(user)
		shift_close_prepare(opening_entry=oe)
		counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": e["expected_minor"]} for e in S.expected_rows(oe)]
		self.as_(user)
		return shift_close(opening_entry=oe, request_id=uid(), counts=counts, variance_reason="test", **kw)

	def reason(self, exc_type, fn, **kw):
		self.as_(kw.pop("_as", C1))
		with self.assertRaises(exc_type) as cm:
			fn(**kw)
		return cm.exception

	def events(self, event, **f):
		frappe.db.rollback()
		return frappe.get_all("DayBox Audit Event", filters={"event": event, **f}, fields=["details", "request_id", "approver"])

	def park(self, term, oe):
		from daybox_adapter.api.park import park

		self.as_(C1)
		return park(request_id=uid(), terminal_id=term, opening_entry=oe, cart=CART, label="x")

	# parked bills -------------------------------------------------------------------------------------------
	def test_parked_bills_block_close_unless_carried(self):
		from daybox_adapter.api import shift_close, shift_close_prepare
		from daybox_adapter.api.park import park, park_list

		term = "T-LC-PARK"
		oe = self.open(term)["opening_entry"]
		pk = self.park(term, oe)
		self.as_(C1)
		prep = shift_close_prepare(opening_entry=oe)
		self.assertEqual(prep["parked_count"], 1)
		# park_list is read only and still works while Closing; a new park is refused
		self.as_(C1)
		self.assertEqual([b["park_id"] for b in park_list(terminal_id=term, opening_entry=oe)["parked"]], [pk["park_id"]])
		self.as_(C1)
		with self.assertRaises(ShiftClosing):
			park(request_id=uid(), terminal_id=term, opening_entry=oe, cart=CART)
		e = self.reason(ParkedBillsOpen, shift_close, opening_entry=oe, request_id=uid(), counts=counted(0))
		self.assertEqual(e.details["parked_count"], 1)
		self.as_(C1)
		shift_close(opening_entry=oe, request_id=uid(), counts=counted(0), carry_over_parked="true")
		ev = [json.loads(x.details) for x in self.events("shift.carry_over_parked", opening_entry=oe)]
		self.assertEqual((ev[0]["count"], ev[0]["park_ids"]), (1, [pk["park_id"]]))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("DayBox Parked Bill", pk["park_id"], "status"), "parked")

	def test_carried_over_bills_move_to_the_next_shift_and_hold_serials_only_while_carried(self):
		from daybox_adapter.api import cartbuild, shift_close
		from daybox_adapter.api.park import park, park_list, recall

		term = "T-LC-CARRY"
		sn, sn2 = f"DBX-LC-SN-{uid()[:8]}", f"DBX-LC-SN-{uid()[:8]}"
		oe = self.open(term)["opening_entry"]
		self.as_(C1)
		pk = park(request_id=uid(), terminal_id=term, opening_entry=oe, cart={"lines": [{"item_code": "DBX-0009", "qty": 1,
			"serial_nos": [sn]}]})
		self.as_(C1)
		shift_close(opening_entry=oe, request_id=uid(), counts=counted(0), carry_over_parked=True)
		frappe.db.rollback()
		# carried over and not yet adopted: the serial is still held
		self.assertEqual(cartbuild.reserved_serials([sn])[sn]["park_id"], pk["park_id"])
		# a parked row left on a closed shift without a carry-over (closed outside DayBox) holds nothing
		oe_x = self.open("T-LC-ORPH")["opening_entry"]
		self.as_(C1)
		park(request_id=uid(), terminal_id="T-LC-ORPH", opening_entry=oe_x, cart={"lines": [{"item_code": "DBX-0009", "qty": 1,
			"serial_nos": [sn2]}]})
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where name=%s", (oe_x,))
		frappe.db.commit()
		self.assertEqual(cartbuild.reserved_serials([sn2]), {})
		# the next shift of the terminal and profile adopts the carried bill; list and recall reach it
		oe2 = self.open(term)["opening_entry"]
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("DayBox Parked Bill", pk["park_id"], "opening_entry"), oe2)
		ev = [json.loads(x.details) for x in self.events("shift.carry_over_adopted", opening_entry=oe2)]
		self.assertEqual((ev[0]["park_ids"], ev[0]["from"]), ([pk["park_id"]], [oe]))
		self.as_(C1)
		self.assertEqual([b["park_id"] for b in park_list(terminal_id=term, opening_entry=oe2)["parked"]], [pk["park_id"]])
		self.as_(C1)
		out = recall(request_id=uid(), terminal_id=term, opening_entry=oe2, park_id=pk["park_id"])
		self.assertEqual((out["status"], out["cart"]["lines"][0]["serial_nos"]), ("recalled", [sn]))
		self.assertEqual(cartbuild.reserved_serials([sn]), {})
		self.close(oe2)

	# checklist -------------------------------------------------------------------------------------------------
	def test_checklist_open_and_close(self):
		from daybox_adapter.api import bootstrap, shift_close, shift_close_prepare, shift_open, z_report

		with conf_override(daybox_shift_checklist=CHECKLIST):
			self.as_(C1)
			b = bootstrap(pos_profile=P, terminal_id="T-LC-CL")
			self.assertEqual([(c["id"], c["required"], c["phase"]) for c in b["settings"]["shift_checklist"]],
				[("float_counted", True, "open"), ("printer_ok", False, "open"), ("drawer_locked", True, "close")])
			kw = dict(terminal_id="T-LC-CL", pos_profile=P, balance_details=cash())
			e = self.reason(ValidationFailed, shift_open, request_id=uid(), checklist=[{"id": "nope", "done": True}], **kw)
			self.assertEqual(e.details["reason"], "checklist")
			e = self.reason(ValidationFailed, shift_open, request_id=uid(), checklist=[{"id": "float_counted", "done": "yes"}], **kw)
			self.assertEqual(e.details["reason"], "checklist")
			e = self.reason(ValidationFailed, shift_open, request_id=uid(), checklist=[{"id": "printer_ok", "done": True}], **kw)
			self.assertEqual((e.details["reason"], e.details["missing"]), ("checklist_incomplete", ["float_counted"]))
			frappe.db.rollback()
			self.assertFalse(frappe.db.exists("POS Opening Entry", {"daybox_terminal_id": "T-LC-CL", "status": "Open"}))
			self.as_(C1)
			rid = uid()
			out = shift_open(request_id=rid, checklist=json.dumps([{"id": "float_counted", "done": True, "note": "ok"}]), **kw)["shift"]
			oe = out["opening_entry"]
			self.assertEqual(out["checklist"]["phase"], "open")
			self.assertEqual(out["checklist"]["by"], C1)
			self.assertEqual([(i["id"], i["done"], i["note"]) for i in out["checklist"]["items"]],
				[("float_counted", True, "ok"), ("printer_ok", False, None)])
			self.assertEqual(json.loads(self.events("shift.checklist", opening_entry=oe)[0].details)["phase"], "open")
			# close
			self.as_(C1)
			shift_close_prepare(opening_entry=oe)
			e = self.reason(ValidationFailed, shift_close, opening_entry=oe, request_id=uid(), counts=counted(0), checklist=[])
			self.assertEqual((e.details["reason"], e.details["missing"]), ("checklist_incomplete", ["drawer_locked"]))
			r = self.close(oe, checklist=[{"id": "drawer_locked", "done": True}])
			frappe.db.rollback()
			stored = json.loads(frappe.db.get_value("POS Closing Entry", r["closing_entry"], "daybox_checklist"))
			self.assertEqual((stored["phase"], stored["items"][0]["id"], stored["items"][0]["done"]), ("close", "drawer_locked", True))
			self.as_(C1)
			rep = z_report(closing_entry=r["closing_entry"])
			self.assertEqual((rep["checklist"]["open"]["phase"], rep["checklist"]["close"]["phase"]), ("open", "close"))
		# no item configured for a phase: answers are ignored
		with conf_override(daybox_shift_checklist=[]):
			s = self.open("T-LC-CL2", checklist=[{"id": "whatever", "done": False}])
			self.assertIsNone(s["checklist"])
			self.close(s["opening_entry"], checklist="garbage")

	# named cash mode ------------------------------------------------------------------------------------------
	def test_named_cash_mode_records_each_opening_amount(self):
		frappe.set_user("Administrator")
		company = frappe.db.get_value("POS Profile", P, "company")
		if not frappe.db.exists("Mode of Payment", MOP):
			m = frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": MOP, "type": "Cash", "enabled": 1})
			m.append("accounts", {"company": company,
				"default_account": frappe.db.get_value("Mode of Payment Account", {"parent": "Cash", "company": company}, "default_account")})
			m.insert(ignore_permissions=True)
		doc = frappe.get_doc("POS Profile", P)
		doc.append("payments", {"mode_of_payment": MOP})
		doc.flags.ignore_permissions = doc.flags.ignore_validate = True
		doc.save()
		frappe.db.commit()

		def restore():
			frappe.db.rollback()
			frappe.set_user("Administrator")
			d = frappe.get_doc("POS Profile", P)
			d.set("payments", [r for r in d.payments if r.mode_of_payment != MOP])
			d.flags.ignore_permissions = d.flags.ignore_validate = True
			d.save()
			frappe.db.commit()

		self.addCleanup(restore)
		s = self.open("T-LC-MOP", balance=[{"mode_of_payment": "Cash", "amount_minor": 1000}, {"mode_of_payment": MOP, "amount_minor": 2500}])
		self.assertEqual({b["mode_of_payment"]: b["amount_minor"] for b in s["opening_balances"]}, {"Cash": 1000, MOP: 2500})
		r = self.close(s["opening_entry"])
		self.assertEqual({x["mode_of_payment"]: x["expected_minor"] for x in r["rows"]}, {"Cash": 1000, MOP: 2500, **{
			x["mode_of_payment"]: 0 for x in r["rows"] if x["mode_of_payment"] not in ("Cash", MOP)}})

	# shift_status by name -----------------------------------------------------------------------------------------
	def test_shift_status_by_opening_entry(self):
		from daybox_adapter.api import shift_cancel, shift_status

		s = self.open("T-LC-ST")
		oe = s["opening_entry"]
		self.as_(C1)
		self.assertEqual(shift_status(opening_entry=oe)["shift"]["status"], "Open")
		self.reason(PermissionDenied, shift_status, opening_entry=oe, _as=C2)
		self.as_(SUP)
		self.assertEqual(shift_status(opening_entry=oe)["shift"]["opening_entry"], oe)
		self.reason(ShiftNotOpen, shift_status, opening_entry="POS-OPE-NOPE-1")
		r = self.close(oe)
		self.as_(C1)
		sh = shift_status(opening_entry=oe)["shift"]
		self.assertEqual((sh["status"], sh["closing_entry"]), ("Closed", r["closing_entry"]))
		# a cancelled one
		s2 = self.open("T-LC-ST2")
		self.as_(SUP)
		shift_cancel(opening_entry=s2["opening_entry"], request_id=uid(), reason="opened by mistake")
		self.as_(C1)
		self.assertEqual(shift_status(opening_entry=s2["opening_entry"])["shift"]["status"], "Cancelled")

	# shift_cancel ---------------------------------------------------------------------------------------------------
	def test_shift_cancel_needs_approval_is_idempotent_and_refuses_parked_and_invoices(self):
		from daybox_adapter.api import shift_cancel, submit_sale

		term = "T-LC-CAN"
		oe = self.open(term)["opening_entry"]
		rid = uid()
		# the cashier alone is not an approver
		self.reason(SupervisorRequired, shift_cancel, opening_entry=oe, request_id=rid, reason="mistake")
		self.reason(ValidationFailed, shift_cancel, opening_entry=oe, request_id=uid(), reason="", _as=SUP)
		pk = self.park(term, oe)
		self.reason(ParkedBillsOpen, shift_cancel, opening_entry=oe, request_id=uid(), reason="mistake", _as=SUP)
		frappe.db.rollback()
		frappe.db.set_value("DayBox Parked Bill", pk["park_id"], "status", "discarded")
		frappe.db.commit()
		self.as_(SUP)
		out = shift_cancel(opening_entry=oe, request_id=rid, reason="opened by mistake", terminal_id=term)
		self.assertEqual((out["replayed"], out["shift"]["status"]), (False, "Cancelled"))
		ev = self.events("shift.cancel", opening_entry=oe)
		self.assertEqual((len(ev), ev[0].approver, json.loads(ev[0].details)["reason"]), (1, SUP, "opened by mistake"))
		self.as_(SUP)
		again = shift_cancel(opening_entry=oe, request_id=rid, reason="opened by mistake")
		self.assertEqual((again["replayed"], again["shift"]["status"]), (True, "Cancelled"))
		oe2 = self.open("T-LC-CAN2")["opening_entry"]
		self.reason(IdempotencyKeyReused, shift_cancel, opening_entry=oe2, request_id=rid, reason="x", _as=SUP)
		# without the audit row the document state answers: a cancelled shift replays
		frappe.db.rollback()
		frappe.db.delete("DayBox Audit Event", {"event": "shift.cancel", "opening_entry": oe})
		frappe.db.commit()
		self.as_(SUP)
		self.assertEqual(shift_cancel(opening_entry=oe, request_id=uid(), reason="again")["replayed"], True)
		# a shift with an invoice cannot be cancelled natively
		self.as_(C1)
		submit_sale(**S.sale(uid(), oe2, [S.line("DBX-0011")], [{"mode_of_payment": "Cash", "amount_minor": 10000}], 10000,
			terminal="T-LC-CAN2", profile=P))
		e = self.reason(ValidationFailed, shift_cancel, opening_entry=oe2, request_id=uid(), reason="x", _as=SUP)
		self.assertEqual((e.details["reason"], e.details["invoice_count"]), ("has_sales", 1))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("POS Opening Entry", oe2, ["status", "docstatus"]), ("Open", 1))
		r2 = self.close(oe2, user=SUP)
		# DESIGN_REVIEW fix 4: the close result carries the shift's sales as paid (the receipt's 100.00)
		self.assertEqual((r2["sales"]["count"], r2["sales"]["total_minor"] + r2["sales"]["rounding_minor"], r2["returns"]["count"]), (1, 10000, 0))

	# closing_cancel, z_report, closing_list ----------------------------------------------------------------------------
	def test_closing_cancel_z_report_and_list(self):
		from daybox_adapter.api import closing_cancel, closing_list, z_report

		term = "T-LC-Z"
		oe = self.open(term)["opening_entry"]
		r = self.close(oe)
		ce = r["closing_entry"]
		self.assertEqual((r["sales"], r["returns"]), ({"count": 0, "total_minor": 0, "rounding_minor": 0}, {"count": 0, "total_minor": 0, "rounding_minor": 0}))
		# Z report: own or supervisor; reprint counter
		self.as_(C1)
		z = z_report(closing_entry=ce)
		self.assertEqual((z["report"], z["closing_entry"], z["opening_entry"], z["status"], z["cashier"], z["terminal_id"], z["print_count"]),
			("Z", ce, oe, "Submitted", C1, term, 0))
		for k in ("rows", "total_difference_minor", "invoice_count", "returns_count", "grand_total_minor", "net_total_minor",
			"total_quantity", "total_taxes_minor", "taxes", "cash_movements", "checklist", "period_start", "period_end", "currency", "company"):
			self.assertIn(k, z)
		self.assertEqual(set(z["rows"][0]), {"mode_of_payment", "is_cash", "class", "opening_minor", "expected_minor", "counted_minor", "difference_minor"})
		self.assertEqual(z_report(closing_entry=ce, print=True)["print_count"], 0)
		self.as_(C1)
		self.assertEqual(z_report(closing_entry=ce, print=True)["print_count"], 1)
		self.as_(C1)
		self.assertEqual(z_report(closing_entry=ce)["print_count"], 2)
		self.reason(PermissionDenied, z_report, closing_entry=ce, _as=C2)
		self.as_(SUP)
		self.assertEqual(z_report(terminal_id=term)["closing_entry"], ce)
		e = self.reason(ValidationFailed, z_report, terminal_id="T-LC-NONE", _as=SUP)
		self.assertEqual(e.details["reason"], "no_closing")
		self.as_(C1)
		ls = closing_list(terminal_id=term, limit=500)["closings"]
		self.assertEqual((ls[0]["closing_entry"], ls[0]["opening_entry"], ls[0]["status"], ls[0]["total_difference_minor"]), (ce, oe, "Submitted", 0))
		self.assertEqual(set(ls[0]), {"closing_entry", "opening_entry", "cashier", "period_start", "period_end", "status", "total_difference_minor"})
		self.assertEqual(len(closing_list(limit=1)["closings"]), 1)
		self.as_(C2)
		self.assertNotIn(ce, [c["closing_entry"] for c in closing_list(terminal_id=term)["closings"]])
		self.as_(SUP)
		self.assertIn(ce, [c["closing_entry"] for c in closing_list(terminal_id=term)["closings"]])
		# closing_cancel: refused while the profile has another open shift, works after
		oe2 = self.open("T-LC-Z2")["opening_entry"]
		self.reason(SupervisorRequired, closing_cancel, closing_entry=ce, request_id=uid(), reason="recount")
		e = self.reason(ValidationFailed, closing_cancel, closing_entry=ce, request_id=uid(), reason="recount", _as=SUP)
		self.assertEqual(e.details["reason"], "not_cancellable")
		self._drop_own()
		rid = uid()
		self.as_(SUP)
		out = closing_cancel(closing_entry=ce, request_id=rid, reason="recount")
		self.assertEqual((out["status"], out["opening_entry"], out["replayed"]), ("Cancelled", oe, False))
		self.as_(SUP)
		self.assertTrue(closing_cancel(closing_entry=ce, request_id=rid, reason="recount")["replayed"])
		self.as_(SUP)
		self.assertEqual(z_report(closing_entry=ce)["status"], "Cancelled")
		self.assertTrue(oe2)

	# cash movement journal ---------------------------------------------------------------------------------------------
	def test_cash_journal_account_config_and_unposted_count(self):
		from daybox_adapter.api import bootstrap, cash_movement, xreport

		frappe.set_user("Administrator")
		company = frappe.db.get_value("POS Profile", P, "company")
		acct = frappe.db.get_value("Account", {"company": company, "is_group": 0, "root_type": "Expense", "account_type": ["in", ["", None]]}, "name") \
			or frappe.db.get_value("Account", {"company": company, "is_group": 0, "root_type": "Expense"}, "name")
		group = frappe.db.get_value("Account", {"company": company, "is_group": 1}, "name")
		self.assertTrue(acct and group)
		term = "T-LC-CASH"
		oe = self.open(term)["opening_entry"]

		def mv(reason="float", kind="pay_in"):
			self.as_(C1)
			return cash_movement(request_id=uid(), terminal_id=term, opening_entry=oe, kind=kind, mode_of_payment="Cash",
				amount_minor=500, reason_code=reason)

		self.as_(C1)
		with conf_override(daybox_cash_movement_account=None, daybox_cash_movement_accounts=None):  # the site may configure one
			self.assertFalse(bootstrap(pos_profile=P, terminal_id=term)["settings"]["cash_movement"]["posts_journal"])
			plain = mv()
			self.assertIsNone(plain["journal_entry"])
		self.as_(C1)
		self.assertEqual(xreport(opening_entry=oe)["cash_movements"]["unposted_count"], 1)
		with conf_override(daybox_cash_movement_account=None, daybox_cash_movement_accounts={"safe_drop": "No Such Account", "default": acct}):
			self.as_(C1)
			self.assertTrue(bootstrap(pos_profile=P, terminal_id=term)["settings"]["cash_movement"]["posts_journal"])
			posted = mv()
			self.assertTrue(posted["journal_entry"])
			self.addCleanup(self._cancel_je, posted["journal_entry"])
			e = self.reason(CashMovementInvalid, mv, reason="safe_drop", kind="pay_in")
			self.assertEqual(e.details["reason"], "account_invalid")
		with conf_override(daybox_cash_movement_account=group, daybox_cash_movement_accounts=None):
			e = self.reason(CashMovementInvalid, mv)
			self.assertEqual(e.details["reason"], "account_invalid")
		with conf_override(daybox_cash_movement_account=acct, daybox_cash_movement_accounts=None):
			j = mv()["journal_entry"]
			self.assertTrue(j)
			self.addCleanup(self._cancel_je, j)
		self.as_(C1)
		self.assertEqual(xreport(opening_entry=oe)["cash_movements"]["unposted_count"], 1)
		self.close(oe)

	def _cancel_je(self, name):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		je = frappe.get_doc("Journal Entry", name)
		if je.docstatus == 1:
			je.flags.ignore_permissions = True
			je.cancel()
			frappe.db.commit()
