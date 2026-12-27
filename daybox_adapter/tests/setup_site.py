# SPDX-License-Identifier: GPL-3.0-only
"""Idempotent test fixtures for a scratch site (dbxr-pos.localhost): run with
``bench --site <site> execute daybox_adapter.tests.setup_site.setup``.

- POS Settings invoice_type -> Sales Invoice (written directly: the validation refuses a change while
  other POS Opening Entries are open, see DEVIATIONS.md)
- POS Profile ``DBX Adapter Counter`` (copied from ``Main Counter``) assigned to the test cashiers
- users with ONLY the DayBox roles (no Sales Manager, no Accounts User) and API keys written to
  ~/daybox-adapter-test.env (mode 600)
"""

import os

import frappe

PROFILE = "DBX Adapter Counter"
USERS = {
	"daybox.cashier1@dbxr.test": ["DayBox Cashier"],
	"daybox.cashier2@dbxr.test": ["DayBox Cashier"],
	"daybox.supervisor@dbxr.test": ["DayBox Supervisor", "DayBox Cashier"],
}
ENV = os.path.expanduser("~/daybox-adapter-test.env")


def _user(email, roles):
	if frappe.db.exists("User", email):
		u = frappe.get_doc("User", email)
	else:
		u = frappe.new_doc("User")
		u.update({"email": email, "first_name": email.split("@")[0], "send_welcome_email": 0, "user_type": "System User"})
	u.set("roles", [])
	for r in roles:
		u.append("roles", {"role": r})
	u.enabled = 1
	u.flags.ignore_permissions = True
	u.save()
	if not u.api_key:
		from frappe.core.doctype.user.user import generate_keys

		generate_keys(email)
	return email


def setup():
	frappe.set_user("Administrator")
	frappe.db.set_single_value("POS Settings", "invoice_type", "Sales Invoice")
	for email, roles in USERS.items():
		_user(email, roles)
	if not frappe.db.exists("POS Profile", PROFILE):
		src = frappe.get_doc("POS Profile", "Main Counter")
		p = frappe.copy_doc(src)
		p.__newname = PROFILE
		p.set("applicable_for_users", [])
		for email in USERS:
			p.append("applicable_for_users", {"user": email})
		p.flags.ignore_permissions = True
		p.insert()
	frappe.db.commit()
	lines = []
	for email in USERS:
		u = frappe.get_doc("User", email)
		key = u.api_key
		secret = u.get_password("api_secret")
		tag = email.split("@")[0].replace(".", "_").upper()
		lines.append(f"{tag}_TOKEN={key}:{secret}")
	with open(ENV, "w") as f:
		f.write("\n".join(lines) + "\n")
	os.chmod(ENV, 0o600)
	print("setup ok; profile", PROFILE, "users", list(USERS))
