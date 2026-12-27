# SPDX-License-Identifier: GPL-3.0-only
"""Shared helpers for the phase 2 suites: site fixtures, shifts, wire-shaped sale and return calls."""

import os
import threading
import uuid

import frappe

from daybox_adapter.api import identity

SITE = os.environ.get("DAYBOX_SITE", "dbxr-pos.localhost")
# Own profiles for these suites: "DBX Adapter Counter" belongs to the HTTP e2e lane and its client
PROFILE = os.environ.get("DAYBOX_PROFILE", "DBX P2 Counter")
PROFILE2 = os.environ.get("DAYBOX_PROFILE2", "DBX P2 Counter 2")
SOURCE_PROFILE = "DBX Adapter Counter"
C1 = os.environ.get("DAYBOX_C1", "daybox.cashier1@dbxr.test")
C2 = os.environ.get("DAYBOX_C2", "daybox.cashier2@dbxr.test")
SUP = os.environ.get("DAYBOX_SUP", "daybox.supervisor@dbxr.test")
# series of the two profiles (a run on other profiles sets these so it never shares a counter row with the default ones)
SERIES_A = os.environ.get("DAYBOX_SERIES_A", "ACC-SINV-P2A-.YYYY.-")
SERIES_B = os.environ.get("DAYBOX_SERIES_B", "ACC-SINV-P2B-.YYYY.-")
WH = "Stores - DBX"

# ---- identity layer in the suites (phase 6) ---------------------------------------------------------------------
# Every suite runs with the session layer ON: a DayBox user's calls carry that user's terminal-agnostic test session token
# (``identity.request_token`` falls back to it while ``TEST_SESSIONS`` is set; ``seed_test_sessions`` stores the rows), the way a till
# holds the token from ``session_start``. The legacy
# second-person scenarios (a supervisor logged in on another cashier's shift) run under ``daybox_role_approval_compat``, forced
# here for the whole process; ``test_phase6`` turns it off and covers the token flow. ``DAYBOX_ROLE_COMPAT=0`` turns it off.
identity.TEST_SESSIONS = True
identity.COMPAT_OVERRIDE["role_approval"] = os.environ.get("DAYBOX_ROLE_COMPAT", "1") == "1"
_DAYBOX_ROLES = {"DayBox Cashier", "DayBox Supervisor"}


def seed_test_sessions():
	"""One committed terminal-agnostic session row per DayBox user, so threads and the first call need no insert."""
	for u in frappe.get_all("Has Role", filters={"role": ["in", list(_DAYBOX_ROLES)], "parenttype": "User"}, pluck="parent", distinct=True):
		if u != "Administrator" and frappe.db.get_value("User", u, "enabled"):
			identity.test_token(u)
	frappe.db.commit()


def uid():
	return str(uuid.uuid4())


# Site config the suites pin in every frappe context they open: live lanes toggle these keys in site_config.json, so a test
# that needs one sets it with ``conf_override`` instead of depending on what the site holds at that moment.
PINNED_CONF = {"daybox_shift_checklist": []}
# The release-blocker defaults fail closed (api/security.py, limits.threshold, OI-01/OI-02): every terminal enrolled, every cash
# movement and any refund above 500.00 needs a supervisor. The legacy suites predate them and use ad-hoc terminal ids and
# unsupervised movements, so they pin the explicit dev values; test_security covers the closed defaults themselves.
PINNED_CONF.update({"daybox_terminal_enrolment": "optional", "daybox_cash_movement_supervisor_over_minor": 0,
	"daybox_return_supervisor_over_minor": 0})
# A keyed card tender with no validated approval code needs a supervisor (cardbatch.no_code_approval, default ``required``). The
# legacy suites sell on card with no code and no supervisor, so they pin ``optional``; test_pilot_fix and test_money_f1 set
# ``required`` themselves where they cover the policy.
PINNED_CONF["daybox_card_approval_code"] = "optional"
# The per-user money-write limits (security.RATE_LIMITS) would stop the fuzzing and load suites, which send hundreds of sales a
# minute as one user; they run without them. test_security covers the limits.
from daybox_adapter.api.security import RATE_LIMITS as _RL  # noqa: E402

PINNED_CONF["daybox_rate_limits"] = {k: None for k in _RL}


def pin_conf():
	frappe.local.conf.update(PINNED_CONF)


def checklist_done(phase):
	"""Every configured checklist item of ``phase`` answered done (an empty list when none is configured)."""
	from daybox_adapter.api.shift import checklist_config

	return [{"id": c["id"], "done": True} for c in checklist_config(phase)]


def in_ctx(user, fn, results, key):
	"""Run fn in a fresh frappe context (own DB connection) on a thread."""

	def run():
		frappe.init(site=SITE, sites_path="sites")
		frappe.connect()
		pin_conf()
		frappe.set_user(user)
		try:
			results[key] = ("ok", fn())
		except Exception as e:  # noqa: BLE001
			frappe.db.rollback()
			results[key] = ("err", e)
		finally:
			frappe.destroy()

	t = threading.Thread(target=run)
	t.start()
	return t


def init_site():
	frappe.init(site=SITE, sites_path="sites")
	frappe.connect()
	pin_conf()
	frappe.set_user("Administrator")


def ensure_fixtures():
	"""Idempotent test data, as Administrator. Commits."""
	frappe.set_user("Administrator")
	for name in (PROFILE, PROFILE2):
		if not frappe.db.exists("POS Profile", name):
			p = frappe.copy_doc(frappe.get_doc("POS Profile", SOURCE_PROFILE if frappe.db.exists("POS Profile", SOURCE_PROFILE) else "Main Counter"))
			p.__newname = name
			p.set("applicable_for_users", [])
			for u in (C1, C2, SUP, "daybox.cashier3@dbxr.test"):
				if frappe.db.exists("User", u):
					p.append("applicable_for_users", {"user": u})
			p.flags.ignore_permissions = True
			p.insert()
		# refunds in every mode of the test profiles
		frappe.db.sql("update `tabPOS Payment Method` set allow_in_returns=1 where parent=%s", (name,))
	ensure_series(PROFILE, SERIES_A)
	ensure_series(PROFILE2, SERIES_B)
	seed_test_sessions()
	for n, prog, mobile, email in (("DBX T Loyal", "DBX Loyalty", "+91 98765 43210", "tloyal@example.test"),
		("DBX T Plain", None, "+91 90000 11111", None), ("DBX T Credit", None, "+91 90000 22222", "tcredit@example.test"),
		("DBX T Race", "DBX Loyalty", None, None), ("DBX T Block", "DBX Loyalty", None, None)):
		if not frappe.db.exists("Customer", n):
			c = frappe.new_doc("Customer")
			c.update({"customer_name": n, "customer_group": "Individual", "customer_type": "Individual", "territory": "All Territories",
				"mobile_no": mobile, "email_id": email, "loyalty_program": prog})
			c.flags.ignore_permissions = True
			c.insert()
	for n in ("DBX T Loyal", "DBX T Race"):
		have = frappe.db.sql("select coalesce(sum(loyalty_points),0) from `tabLoyalty Point Entry` where customer=%s and docstatus<2 "
			"and (expiry_date is null or expiry_date>=curdate())", (n,))[0][0]
		if have < 100:
			e = frappe.new_doc("Loyalty Point Entry")
			e.update({"loyalty_program": "DBX Loyalty", "customer": n, "invoice_type": "Sales Invoice", "invoice": "TEST-SEED",
				"loyalty_points": 100 - have, "purchase_amount": 1000, "expiry_date": frappe.utils.add_days(frappe.utils.nowdate(), 300),
				"posting_date": frappe.utils.nowdate(), "company": "DayBox Test Co", "loyalty_program_tier": "Base"})
			e.flags.ignore_permissions = True
			e.flags.ignore_links = True
			e.insert()
	if not frappe.db.exists("Item", "DBX-LAST1"):
		it = frappe.new_doc("Item")
		it.update({"item_code": "DBX-LAST1", "item_name": "DBX last unit", "item_group": "Grocery", "stock_uom": "Nos", "is_stock_item": 1,
			"is_sales_item": 1})
		it.flags.ignore_permissions = True
		it.insert()
		ip = frappe.new_doc("Item Price")
		ip.update({"item_code": "DBX-LAST1", "price_list": "Standard Selling", "price_list_rate": 50, "selling": 1})
		ip.insert()
	set_stock("DBX-LAST1", 1)
	for code in ("DBX-0002", "DBX-0003", "DBX-0006", "DBX-0007", "DBX-0009", "DBX-0011", "DBX-0012"):  # the suites sell these
		have = frappe.db.get_value("Bin", {"item_code": code, "warehouse": WH}, "actual_qty") or 0
		if have < 150:
			set_stock(code, 400)
	frappe.db.commit()


def ensure_series(profile, series):
	"""Add ``series`` to Sales Invoice.naming_series (Property Setter) and set it on the profile."""
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	opts = [o for o in (frappe.get_meta("Sales Invoice").get_field("naming_series").options or "").split("\n") if o]
	if series not in opts:
		make_property_setter("Sales Invoice", "naming_series", "options", "\n".join([*opts, series]), "Text")
		frappe.clear_cache(doctype="Sales Invoice")
	if frappe.db.get_value("POS Profile", profile, "daybox_naming_series") != series:
		frappe.db.set_value("POS Profile", profile, "daybox_naming_series", series)
		frappe.clear_document_cache("POS Profile", profile)
	frappe.db.commit()


def set_stock(item, qty):
	have = frappe.db.get_value("Bin", {"item_code": item, "warehouse": WH}, "actual_qty") or 0
	if have == qty:
		return
	se = frappe.new_doc("Stock Entry")
	se.update({"stock_entry_type": "Material Receipt" if qty > have else "Material Issue", "company": "DayBox Test Co"})
	se.append("items", {"item_code": item, "qty": abs(qty - have), "t_warehouse": WH if qty > have else None,
		"s_warehouse": WH if qty < have else None, "basic_rate": 40})
	se.flags.ignore_permissions = True
	se.insert()
	se.submit()
	frappe.db.commit()


def profile_doc(name=PROFILE):
	return frappe.get_doc("POS Profile", name)


def sale(rid, oe, lines, tenders, expected, terminal="T-9", profile=PROFILE, customer=None, **cart_extra):
	"""Wire-shaped submit_sale kwargs with the server's own hash: the wire hash of the request itself (doc 22 1.1)."""
	cart = {"pos_profile": profile, "lines": lines, **cart_extra}
	extra = {}
	if customer:
		extra["customer"] = customer
		cart["customer"] = customer
	kw = dict(request_id=rid, terminal_id=terminal, opening_entry=oe, cart=cart, tenders=tenders, expected_total_minor=expected, **extra)
	return {**kw, "payload_hash": wire_hash(kw)}


def rehash(kw, **changes):
	"""``kw`` with ``changes`` applied and the payload_hash recomputed over the changed request."""
	out = {**kw, **changes}
	return {**out, "payload_hash": wire_hash(out)}


def wire_hash(kw):
	"""``sha256:<hex>`` of the call's keyword arguments minus request_id and payload_hash (what the adapter hashes)."""
	from daybox_adapter.api import common

	return "sha256:" + common.wire_payload_hash({k: v for k, v in kw.items() if k not in ("request_id", "payload_hash")})


def line(code, qty=1, lid="L1", **kw):
	return {"line_id": lid, "item_code": code, "qty": qty, **kw}


def open_shift(user, terminal="T-9", profile=PROFILE, cash=0):
	from daybox_adapter.api import shift_open

	frappe.set_user(user)
	return shift_open(terminal_id=terminal, pos_profile=profile, request_id=uid(), checklist=checklist_done("open"),
		balance_details=[{"mode_of_payment": "Cash", "amount_minor": cash}])["shift"]["opening_entry"]


def expected_rows(oe):
	"""The per-mode expected figures of a shift, read the way the server computes them (a cashier's ``shift_close_prepare`` no
	longer returns them: blind count), for tests that count exactly the expectation."""
	from daybox_adapter.api.shift import expected_figures

	return expected_figures(frappe.get_doc("POS Opening Entry", oe))["expected"]


TEST_ATTEMPT_EVIDENCE = "adapter test data, no real money"


def resolve_test_attempts(oe, user=SUP):
	"""Approved payment attempts of the shift that no bill claimed are resolved ``not_charged`` through the supported
	``payment_attempt_resolve`` (a test charges no real money), so a suite leaves no approved unused attempt behind and the
	close (which refuses while one is left) goes through. A resolver who ran the attempt is replaced by the other supervisor."""
	from daybox_adapter.api import payment_attempt_resolve

	who = frappe.session.user
	for aid, owner in frappe.db.sql("select name, owner from `tabDayBox Payment Attempt` where opening_entry=%s and state='approved' "
		"and ifnull(invoice, '')=''", (oe,)):
		frappe.set_user(user if owner != user else os.environ.get("DAYBOX_SUP2", "daybox.p3s1@dbxr.test"))
		payment_attempt_resolve(attempt_id=aid, resolution="not_charged", evidence=TEST_ATTEMPT_EVIDENCE)
	frappe.set_user(who)


def close_shift(oe, user=SUP):
	from daybox_adapter.api import shift_close, shift_close_prepare

	if frappe.db.get_value("POS Opening Entry", oe, "status") != "Open":
		return None
	resolve_test_attempts(oe, user)
	frappe.set_user(user)
	shift_close_prepare(opening_entry=oe)
	counts = [{"mode_of_payment": e["mode_of_payment"], "counted_minor": max(0, e["expected_minor"])} for e in expected_rows(oe)]
	return shift_close(opening_entry=oe, request_id=uid(), counts=counts, variance_reason="test cleanup",
		checklist=checklist_done("close"))


def close_stale(profile=PROFILE):
	frappe.db.rollback()
	for stale in frappe.db.get_all("POS Opening Entry", filters={"pos_profile": profile, "status": "Open", "docstatus": 1}, pluck="name"):
		close_shift(stale, SUP)


def quote(lines, profile=PROFILE, customer=None, **cart_extra):
	"""price_preview as the current user -> (payable_minor, result)."""
	from daybox_adapter.api import price_preview

	r = price_preview(lines=lines, pos_profile=profile, customer=customer, **cart_extra)
	return r["totals"]["payable_minor"], r


def set_profile(name=PROFILE, **fields):
	"""Change POS Profile fields as Administrator through save() (clears the document cache). Returns the old values."""
	user = frappe.session.user
	frappe.set_user("Administrator")
	doc = frappe.get_doc("POS Profile", name)
	old = {k: doc.get(k) for k in fields}
	for k, v in fields.items():
		doc.set(k, v)
	doc.flags.ignore_permissions = True
	doc.flags.ignore_validate = True
	doc.save()
	frappe.db.commit()
	frappe.set_user(user)
	return old


class conf_override:
	"""Temporarily set site config keys on the running request context."""

	def __init__(self, **kv):
		self.kv = kv

	def __enter__(self):
		self.old = {k: frappe.local.conf.get(k, "__unset__") for k in self.kv}
		frappe.local.conf.update(self.kv)

	def __exit__(self, *a):
		for k, v in self.old.items():
			if v == "__unset__":
				frappe.local.conf.pop(k, None)
			else:
				frappe.local.conf[k] = v


class fresh_coupon:
	"""A seed coupon made usable for the block (``used`` 0, committed) whatever live runs left it at; the old count is
	put back on exit, so the test neither depends on nor changes the shared seed state."""

	def __init__(self, name):
		self.name = name

	def __enter__(self):
		self.old = frappe.db.get_value("Coupon Code", self.name, "used") or 0
		frappe.db.set_value("Coupon Code", self.name, "used", 0, update_modified=False)
		frappe.db.commit()
		return self

	def __exit__(self, *a):
		frappe.db.rollback()
		frappe.db.set_value("Coupon Code", self.name, "used", self.old, update_modified=False)
		frappe.db.commit()


def new_customer(prefix, program=None):
	"""A fresh customer (own credit and points history), committed. Returns its name."""
	user = frappe.session.user
	frappe.set_user("Administrator")
	c = frappe.new_doc("Customer")
	c.update({"customer_name": f"{prefix} {uid()[:8]}", "customer_group": "Individual", "customer_type": "Individual", "territory": "All Territories",
		"loyalty_program": program})
	c.flags.ignore_permissions = True
	c.insert()
	frappe.db.commit()
	frappe.set_user(user)
	return c.name
