# SPDX-License-Identifier: GPL-3.0-only
"""One open shift per person, enforced by the database (review R2-07).

``shift_open`` already serialises on a named lock per person and one per POS Profile. This adds the DB-level guard: a virtual
column ``daybox_open_user`` that holds the owner while the entry is a submitted Open one and NULL otherwise, with a unique index
on it (NULLs never collide). A second open entry of the same person then fails with a duplicate-key error, which ``shift_open``
answers as ``ShiftAlreadyOpen``.

A site that already holds two open entries of one person cannot take the index, and a migrate must not fail on old data. So
the patch then says so loudly (the migrate's console and an Error Log row, both naming the shifts and how to close them),
and the guard stays reported until it exists (U1_UPGRADE_REHEARSAL U1-2, lane FA): ``health`` lists it in
``config_warnings`` (kind ``open_shift_guard``) and tries again at most once a minute, and every migrate tries again
(``common.ensure_indexes``), so the index is added as soon as the extra shifts are closed. The named lock still protects
the site until then."""

import frappe
from frappe.utils import cint

TABLE = "tabPOS Opening Entry"
COLUMN = "daybox_open_user"
RETRY_S = 60
FIX = ("close or cancel every open POS Opening Entry of that person but one: the DayBox close on the till (Ctrl+M C, or a "
	"supervisor's Ctrl+T), or an ERPNext POS Closing Entry; an entry with no invoices can be cancelled. The index is then added "
	"by the next health check or migrate, or at once with: bench --site <site> execute "
	"daybox_adapter.patches.add_open_shift_user_guard.apply")


def execute():
	r = apply()
	if r == "skipped_duplicates":
		dups = duplicates()
		print(f"\nDAYBOX WARNING: the one-open-shift-per-person index was NOT added: {describe(dups)}. Fix: {FIX}\n")


def present(table: str = TABLE) -> bool:
	return bool(frappe.db.sql(f"show index from `{table}` where Key_name='{COLUMN}'"))


def duplicates(table: str = TABLE) -> list:
	"""[{user, shifts: [{name, pos_profile, period_start_date}]}] for every person with more than one open entry."""
	users = [r[0] for r in frappe.db.sql(f"select `user` from `{table}` where status='Open' and docstatus=1 group by `user` "
		"having count(*) > 1 order by `user`")]
	out = []
	for u in users:
		rows = frappe.db.sql(f"select name, pos_profile, period_start_date from `{table}` where status='Open' and docstatus=1 "
			"and `user`=%s order by name", (u,), as_dict=True)
		out.append({"user": u, "shifts": [{"name": r.name, "pos_profile": r.pos_profile,
			"period_start_date": str(r.period_start_date) if r.period_start_date else None} for r in rows]})
	return out


def describe(dups: list) -> str:
	return "; ".join(f"{d['user']} has {len(d['shifts'])} open shifts ({', '.join(s['name'] for s in d['shifts'])})" for d in dups)


def apply(table: str = TABLE, log: bool = True) -> str:
	"""Idempotent: ``present``, ``added`` or ``skipped_duplicates`` (with ``log``, an Error Log row naming the shifts and the
	fix; the health re-attempt passes ``log=False`` so a site with duplicates does not get a row a minute)."""
	if present(table):
		return "present"
	dups = duplicates(table)
	if dups:
		if log:
			frappe.log_error(title="daybox_adapter open shift guard skipped",
				message=f"The unique index {COLUMN} on {table} was not added: {describe(dups)}.\nFix: {FIX}")
		return "skipped_duplicates"
	if not frappe.db.sql(f"show columns from `{table}` like '{COLUMN}'"):
		frappe.db.sql_ddl(f"alter table `{table}` add column `{COLUMN}` varchar(140) as "
			"(case when `status`='Open' and `docstatus`=1 then `user` else null end) virtual")
	frappe.db.sql_ddl(f"alter table `{table}` add unique index `{COLUMN}` (`{COLUMN}`)")
	return "added"


def health_warnings(table: str = TABLE, force: bool = False) -> list:
	"""``config_warnings`` rows while the guard is missing; tries ``apply`` again at most every RETRY_S seconds (a named lock
	keeps two health calls from both running the DDL). Never raises: health must answer."""
	try:
		if present(table):
			return []
		key = f"daybox_open_shift_guard_try:{table}"
		due = force or not frappe.cache.get_value(key)
		if due:
			frappe.cache.set_value(key, 1, expires_in_sec=RETRY_S)
			lock = f"dbx:{frappe.local.site}:open_shift_guard"
			if cint(frappe.db.sql("select get_lock(%s, 0)", (lock,))[0][0]) == 1:
				try:
					if apply(table, log=False) in ("added", "present"):
						return []
				finally:
					frappe.db.sql("select release_lock(%s)", (lock,))
		dups = duplicates(table)
		return [{"kind": "open_shift_guard", "missing": f"unique index {COLUMN} on {table}",
			"duplicates": dups, "problem": describe(dups) or "the index is missing", "fix": FIX}]
	except Exception as e:  # noqa: BLE001
		return [{"kind": "open_shift_guard", "missing": f"unique index {COLUMN} on {table}", "problem": f"check failed: {type(e).__name__}",
			"fix": FIX}]
