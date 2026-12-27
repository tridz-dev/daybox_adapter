# SPDX-License-Identifier: GPL-3.0-only
"""DBX-12 customer_search, DBX-13 customer_create, DBX-27 customer_update (R1 sections 2 and 4)."""

import frappe
from frappe.utils import cint, flt

from daybox_adapter.api import common
from daybox_adapter.api.errors import fail

CU = "Customer"
PHONE_CHARS = " -()+."


def _profile(pos_profile=None):
	if not pos_profile:
		pos_profile = frappe.db.get_value("POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "pos_profile")
	if not pos_profile:  # an unscoped search or edit would reach every customer of every company (review N9)
		fail("ShiftNotOpen", "Open a shift or name a pos_profile first", reason="profile")
	return common.profile_for_user(pos_profile)


def _allowed_groups(profile):
	groups = [r.customer_group for r in (profile.get("customer_groups") if profile else None) or [] if r.customer_group]
	return common.expand_groups("Customer Group", groups) if groups else None


def in_scope(customer, profile) -> bool:
	"""R4-07: the customer exists, is enabled and is one ``customer_search`` on this profile could return (the profile's
	customer groups with their descendants, or the profile's own default customer; every customer when it lists no group)."""
	if not isinstance(customer, str) or not customer:
		return False
	row = frappe.db.get_value("Customer", customer, ["disabled", "customer_group"], as_dict=True)
	if not row or row.disabled:
		return False
	groups = _allowed_groups(profile)
	return not groups or row.customer_group in groups or (profile is not None and customer == profile.get("customer"))


def credit_notes(customer, company=None) -> list:
	"""Open credit notes (submitted returns with a negative outstanding) of the customer."""
	rows = frappe.db.sql(
		"select name, outstanding_amount, posting_date, return_against, company from `tabSales Invoice` where customer=%s "
		"and docstatus=1 and is_return=1 and outstanding_amount < 0 " + ("and company=%s " if company else "") + "order by posting_date, name",
		(customer, company) if company else (customer,), as_dict=True)
	return [{"invoice": r.name, "balance_minor": -common.to_minor(r.outstanding_amount), "posting_date": str(r.posting_date),
		"return_against": r.return_against} for r in rows]


def customer_dict(name, profile=None, balances=True) -> dict:
	c = frappe.get_doc(CU, name)
	group_list = frappe.db.get_value("Customer Group", c.customer_group, "default_price_list")
	d = {
		"name": c.name, "customer_name": c.customer_name, "mobile_no": c.mobile_no, "email_id": c.email_id,
		"customer_group": c.customer_group,
		"default_price_list": c.default_price_list or group_list,
		"tax_id": c.tax_id, "loyalty_program": c.loyalty_program,
		"tax_category": c.tax_category or None,
		"is_default": bool(profile and c.name == profile.customer),
		"default_payment_mode": c.get("daybox_default_payment_mode"),
		"modified": common.iso(c.modified),
	}
	if balances:
		company = profile.company if profile else frappe.defaults.get_user_default("Company")
		d["loyalty_points"], d["loyalty_conversion_factor"] = 0, 0.0
		if c.loyalty_program and common.loyalty_provider() == "erpnext_native":
			from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_program_details_with_points

			try:
				with common.elevated():  # native has_permission(Customer) is a user check
					det = get_loyalty_program_details_with_points(c.name, c.loyalty_program, company=company, silent=True)
				d["loyalty_points"] = cint(det.get("loyalty_points"))
				d["loyalty_conversion_factor"] = flt(det.get("conversion_factor"))
			except Exception:  # noqa: BLE001  a programme of another company has no balance here
				pass
		cn = credit_notes(c.name, company)
		d["credit_balance_minor"] = sum(x["balance_minor"] for x in cn)
		d["credit_notes"] = cn
	return d


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def customer_search(term: str, limit: int = 10, include_balances: bool = False, pos_profile: str | None = None):
	"""Name, phone (digits only, any formatting), email and code search. The profile's customer groups
	apply (enforced here: native POS only filters client-side, R1)."""
	common.require_cashier()
	if not isinstance(term, str) or not term.strip() or len(term) > 140:
		fail("ValidationFailed", "term is required (at most 140 characters)", reason="term")
	limit = max(1, min(common.minor(limit, "limit", minimum=1), 50))
	profile = _profile(pos_profile)
	term = term.strip()
	like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	digits = common.only_digits(term)
	clauses = ["c.name like %s", "c.customer_name like %s", "c.email_id like %s"]
	vals = [like, like, like]
	if len(digits) >= 3 and len(digits) >= len(term) * 0.6:  # mostly digits: a phone search
		stripped = "c.mobile_no"
		for ch in PHONE_CHARS:
			stripped = f"replace({stripped}, '{ch}', '')"
		clauses.append(f"{stripped} like %s")
		vals.append("%" + digits + "%")
	where = "c.disabled = 0 and (" + " or ".join(clauses) + ")"
	groups = _allowed_groups(profile)
	if groups:
		where += " and (c.customer_group in (" + ",".join(["%s"] * len(groups)) + ")" + (" or c.name=%s" if profile else "") + ")"
		vals += sorted(groups) + ([profile.customer] if profile else [])
	rows = frappe.db.sql(
		f"select c.name from `tabCustomer` c where {where} order by (c.mobile_no = %s) desc, (c.name = %s) desc, "
		f"(c.customer_name like %s) desc, c.customer_name limit %s",
		(*vals, term, term, term.replace("%", "") + "%", limit), as_dict=True)
	return {"meta": common.meta(), "customers": [customer_dict(r.name, profile, balances=bool(include_balances)) for r in rows]}


def _default_group(profile):
	groups = [r.customer_group for r in (profile.get("customer_groups") if profile else None) or [] if r.customer_group]
	return frappe.db.get_single_value("Selling Settings", "customer_group") or (groups[0] if groups else "Individual")


def _valid_phone(v):
	d = common.only_digits(v)
	if not (6 <= len(d) <= 15) or any(ch not in "0123456789 -()+." for ch in v):
		fail("ValidationFailed", "mobile_no must be a phone number of 6 to 15 digits", reason="mobile_no")
	return v.strip()


def _valid_email(v):
	if not frappe.utils.validate_email_address(v):
		fail("ValidationFailed", "email_id is not a valid address", reason="email_id")
	return v.strip()


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def customer_create(request_id: str, customer_name: str, mobile_no: str | None = None, email_id: str | None = None,
	customer_group: str | None = None, pos_profile: str | None = None, payload_hash: str | None = None):
	"""Create a customer at the till, idempotent by request_id. A mobile number already on another
	customer is refused with that customer in the details (no silent duplicate)."""
	common.require_cashier()
	request_id = common.check_request_id(request_id)
	if not isinstance(customer_name, str) or not customer_name.strip() or len(customer_name) > 140:
		fail("ValidationFailed", "customer_name is required (at most 140 characters)", reason="customer_name")
	profile = _profile(pos_profile)
	common.check_wire_hash(payload_hash)
	mobile = _valid_phone(mobile_no) if mobile_no else None
	email = _valid_email(email_id) if email_id else None
	with common.request_lock(request_id):
		existing = frappe.db.get_value(CU, {"daybox_request_id": request_id}, "name")
		if existing:
			return {"meta": common.meta(), "replayed": True, "customer": customer_dict(existing, profile)}
		group = customer_group or _default_group(profile)
		if not frappe.db.exists("Customer Group", group) or frappe.db.get_value("Customer Group", group, "is_group"):
			fail("ValidationFailed", "Unknown or non-leaf customer group", reason="customer_group", customer_group=group)
		allowed = _allowed_groups(profile)
		if allowed and group not in allowed:
			fail("ValidationFailed", "Customer group is not allowed on this POS Profile", reason="customer_group", customer_group=group)
		if mobile:
			digits = common.only_digits(mobile)
			stripped = "mobile_no"
			for ch in PHONE_CHARS:
				stripped = f"replace({stripped}, '{ch}', '')"
			dup = frappe.db.sql(f"select name from `tabCustomer` where disabled=0 and {stripped} = %s limit 1", (digits,))
			if dup:
				fail("ValidationFailed", "Another customer already has this mobile number", reason="duplicate_mobile",
					customer=dup[0][0])
		doc = frappe.new_doc(CU)
		doc.update({"customer_name": customer_name.strip(), "customer_type": "Individual", "customer_group": group,
			"territory": frappe.db.get_single_value("Selling Settings", "territory") or "All Territories",
			"mobile_no": mobile, "email_id": email, "daybox_request_id": request_id})
		actor = frappe.session.user
		common.stamp(doc, actor)
		doc.flags.ignore_permissions = True
		try:
			with common.elevated():
				doc.insert()
		except frappe.UniqueValidationError:
			frappe.db.rollback()
			existing = frappe.db.get_value(CU, {"daybox_request_id": request_id}, "name")
			if existing:
				return {"meta": common.meta(), "replayed": True, "customer": customer_dict(existing, profile)}
			raise
		frappe.db.commit()
		return {"meta": common.meta(), "replayed": False, "customer": customer_dict(doc.name, profile)}


def _set_primary_contact(customer, mobile=None, email=None):
	"""The Customer's mobile_no and email_id are fetched from its primary Contact on save, so edit
	the Contact (created when the customer has none)."""
	cname = frappe.db.get_value(CU, customer, "customer_primary_contact")
	if cname:
		contact = frappe.get_doc("Contact", cname)
	else:
		contact = frappe.new_doc("Contact")
		contact.first_name = frappe.db.get_value(CU, customer, "customer_name")
		contact.append("links", {"link_doctype": CU, "link_name": customer})
	if mobile is not None:
		for p in contact.get("phone_nos") or []:
			p.is_primary_mobile_no = 0
		contact.append("phone_nos", {"phone": mobile, "is_primary_mobile_no": 1})
	if email is not None:
		for e in contact.get("email_ids") or []:
			e.is_primary = 0
		contact.append("email_ids", {"email_id": email, "is_primary": 1})
	contact.flags.ignore_permissions = True
	with common.elevated():
		contact.save()
	vals = {"customer_primary_contact": contact.name}
	if mobile is not None:
		vals["mobile_no"] = mobile
	if email is not None:
		vals["email_id"] = email
	frappe.db.set_value(CU, customer, vals, update_modified=True)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def customer_update(request_id: str, customer: str, email_id: str | None = None, mobile_no: str | None = None,
	loyalty_program: str | None = None, default_payment_mode: str | None = None, expected_modified: str | None = None,
	pos_profile: str | None = None, customer_name: str | None = None):
	"""Edit name, email, phone, loyalty programme (enrol) and default payment mode. ``expected_modified`` is an
	optimistic lock (ValidationFailed reason=stale). Idempotent by request_id (the last one is stored)."""
	common.require_cashier()
	request_id = common.check_request_id(request_id)
	profile = _profile(pos_profile)
	if not frappe.db.exists(CU, customer):
		fail("ValidationFailed", "Customer not found", reason="customer", customer=customer)
	if profile and customer == profile.customer:
		fail("ValidationFailed", "The walk-in customer cannot be edited", reason="customer", customer=customer)
	with common.request_lock(request_id):
		frappe.db.sql("select name from `tabCustomer` where name=%s for update", (customer,))
		cur = frappe.db.get_value(CU, customer, ["modified", "daybox_last_update_id", "loyalty_program", "disabled", "customer_group"], as_dict=True)
		if cur.daybox_last_update_id == request_id:
			return {"meta": common.meta(), "replayed": True, "customer": customer_dict(customer, profile)}
		if cur.disabled:
			fail("ValidationFailed", "Customer is disabled", reason="customer", customer=customer)
		allowed = _allowed_groups(profile)
		if allowed and cur.customer_group not in allowed:
			fail("ValidationFailed", "Customer group is not allowed on this POS Profile", reason="customer_group")
		if expected_modified and common.iso(cur.modified) != common.iso(expected_modified):
			fail("ValidationFailed", "The customer changed since it was read", reason="stale", modified=common.iso(cur.modified))
		changes = {"daybox_last_update_id": request_id}
		if customer_name is not None:
			if not isinstance(customer_name, str) or not customer_name.strip() or len(customer_name.strip()) > 140:
				fail("ValidationFailed", "customer_name must be 1 to 140 characters", reason="customer_name")
			changes["customer_name"] = customer_name.strip()
		if loyalty_program is not None:
			if loyalty_program == "":
				changes["loyalty_program"] = None
			else:
				company = profile.company if profile else None
				prog = frappe.db.get_value("Loyalty Program", loyalty_program, ["company", "to_date"], as_dict=True)
				if not prog or (company and prog.company != company):
					fail("ValidationFailed", "Loyalty program not found for this company", reason="loyalty_program",
						loyalty_program=loyalty_program)
				if prog.to_date and prog.to_date < frappe.utils.getdate():
					fail("ValidationFailed", "Loyalty program has ended", reason="loyalty_program")
				changes["loyalty_program"] = loyalty_program
		if default_payment_mode is not None:
			if default_payment_mode and not frappe.db.exists("Mode of Payment", default_payment_mode):
				fail("ModeNotMapped", f"Mode of Payment {default_payment_mode} not found", mode=default_payment_mode)
			changes["daybox_default_payment_mode"] = default_payment_mode or None
		mobile = _valid_phone(mobile_no) if mobile_no else None
		email = _valid_email(email_id) if email_id else None
		if mobile:
			stripped = "mobile_no"
			for ch in PHONE_CHARS:
				stripped = f"replace({stripped}, '{ch}', '')"
			dup = frappe.db.sql(f"select name from `tabCustomer` where disabled=0 and name != %s and {stripped} = %s limit 1",
				(customer, common.only_digits(mobile)))
			if dup:
				fail("ValidationFailed", "Another customer already has this mobile number", reason="duplicate_mobile", customer=dup[0][0])
		frappe.db.set_value(CU, customer, changes, update_modified=True)
		if mobile or email:
			_set_primary_contact(customer, mobile, email)
		frappe.db.commit()
		return {"meta": common.meta(), "replayed": False, "customer": customer_dict(customer, profile)}
