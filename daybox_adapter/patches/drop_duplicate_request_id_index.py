# SPDX-License-Identifier: GPL-3.0-only
"""Drop the non-unique ``daybox_request_id_index`` next to the unique ``daybox_request_id`` index (review H2).

Frappe made it for ``search_index``; the unique index already serves every lookup, and the duplicate only costs a
second index write per insert on Sales Invoice and POS Opening Entry (and Customer, POS Closing Entry)."""

import frappe


def execute():
	for dt in ("Sales Invoice", "POS Opening Entry", "POS Closing Entry", "Customer"):
		drop_duplicate(dt)
		frappe.db.set_value("Custom Field", f"{dt}-daybox_request_id", "search_index", 0, update_modified=False)


def drop_duplicate(dt: str) -> bool:
	"""True when the duplicate was there and is gone. The unique index must exist; it is never dropped."""
	table = f"tab{dt}"
	if not frappe.db.sql(f"show index from `{table}` where Key_name='daybox_request_id' and Non_unique=0"):
		return False
	if not frappe.db.sql(f"show index from `{table}` where Key_name='daybox_request_id_index'"):
		return False
	frappe.db.sql_ddl(f"alter table `{table}` drop index `daybox_request_id_index`")
	return True
