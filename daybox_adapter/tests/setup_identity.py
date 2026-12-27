# SPDX-License-Identifier: GPL-3.0-only
"""Create the phase 6 identity tables on a site that has not run ``bench migrate`` for this version (the scratch site is shared,
so no migrate): ``bench --site <site> execute daybox_adapter.tests.setup_identity.create_tables`` (run with this source first
on ``PYTHONPATH``). The same thing ``bench migrate`` does for these four DocTypes. Idempotent."""

import frappe

DOCTYPES = ("daybox_cashier_pin", "daybox_session", "daybox_approval_token", "daybox_audit_event")


def create_tables():
	frappe.set_user("Administrator")
	for d in DOCTYPES:
		frappe.reload_doc("daybox_adapter", "doctype", d, force=True)
	frappe.db.commit()
	print({dt: frappe.db.table_exists(dt) for dt in ("DayBox Cashier PIN", "DayBox Session", "DayBox Approval Token", "DayBox Audit Event")})
