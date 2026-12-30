# SPDX-License-Identifier: GPL-3.0-only
from daybox_adapter import __version__ as app_version  # noqa: F401  one version source (daybox_adapter/__init__.py)

app_name = "daybox_adapter"
app_title = "DayBox Adapter"
app_publisher = "Tridz Technologies"
app_description = "Thin server-side adapter exposing idempotent point-of-sale methods on ERPNext v16"
app_email = "info@tridz.com"
# GPL-3.0: the app imports and extends ERPNext (GPL-3.0) in the same process; see license.txt and
# docs/research/LICENSING_RECOMMENDATION.md (recommended default, pending owner confirmation).
app_license = "GNU General Public License (v3)"  # same wording as erpnext and hrms hooks.py

required_apps = ["erpnext"]

# Roles and custom fields are shipped as fixtures (docs/research/erpnext-v16/22 section 4.10).
fixtures = [
	{"dt": "Role", "filters": [["name", "in", ["DayBox Cashier", "DayBox Supervisor", "DayBox Enroller"]]]},
	{"dt": "Custom Field", "filters": [["module", "=", "DayBox Adapter"]]},
]

# "Set DayBox PIN" on the User form (System Manager; api/pinadmin.py)
doctype_js = {"User": "public/js/user.js",
	# "Back to DayBox till" (daybox:// link, api/desk.py and docs/CONFIG_REFERENCE.md "Desk hand-off")
	"DayBox Terminal": "public/js/desk_back.js", "POS Profile": "public/js/desk_back.js",
	"POS Invoice": "public/js/desk_back.js", "Sales Invoice": "public/js/desk_back.js"}

after_install = "daybox_adapter.api.common.ensure_indexes"
after_migrate = "daybox_adapter.api.common.ensure_indexes"

# Commit outbox rows for external extension providers are delivered here (DayBox Extension Commit).
# ERPNext's own scheduled backups are written world-readable (mode 644); harden_backups makes them private (BACKUP_RESTORE.md 4).
scheduler_events = {"cron": {"* * * * *": ["daybox_adapter.api.extension.deliver_pending_commits",
		"daybox_adapter.api.cardterm.poll_open_refunds"],
	"*/15 * * * *": ["daybox_adapter.api.common.harden_backups"]}}

# The stored DayBox Bill Send status follows the Email Queue row it points at (ADAPTER_REQUESTS 10); bill_send_status also
# updates it on read.
doc_events = {
	"Email Queue": {"on_update": "daybox_adapter.api.bill.on_email_queue_update"},
	# cancelling the return of a points-paid bill leaves the points restored while the bill stays points-paid
	"Sales Invoice": {"before_cancel": "daybox_adapter.api.returns.guard_points_return_cancel"},
	# a disabled or deleted person, or one who lost the DayBox role or the till roster, loses their live sessions (R2-01)
	"User": {"on_update": "daybox_adapter.api.identity.on_user_change", "on_trash": "daybox_adapter.api.identity.on_user_change"},
	"POS Profile": {"on_update": ["daybox_adapter.api.identity.on_profile_change", "daybox_adapter.api.catcache.bump"]},
	# a failed job's traceback carries frame locals under developer_mode (OI-89, api/logscrub.py)
	"Scheduled Job Log": {"before_insert": "daybox_adapter.api.logscrub.scrub_job_log",
		"on_change": "daybox_adapter.api.logscrub.scrub_job_log"},
}
# OI-89: no PIN, token, till key, password or payment reference in an Error Log row, on any error path (Frappe's own
# handler included); the row is masked before it is queued or inserted (api/logscrub.py)
override_doctype_class = {"Error Log": "daybox_adapter.api.logscrub.ScrubbedErrorLog"}
# OI-92: the bench log line Frappe writes for a failed request under developer_mode carries the form dict, also for errors
# raised before any adapter method runs; this runs after the form dict is built and before auth and dispatch
before_request = ["daybox_adapter.api.logscrub.guard_request_logs"]
# catalogue_version tokens: any change to what a till caches bumps the site counter (api/catcache.py)
_BUMP = "daybox_adapter.api.catcache.bump"
for _dt, _events in (("Item", ("on_update", "after_insert", "on_trash", "after_rename")),
	("Item Price", ("on_update", "after_insert", "on_trash", "after_rename")),
	("Item Group", ("on_update", "after_insert", "on_trash", "after_rename")),
	("Price List", ("on_update", "after_insert", "on_trash", "after_rename")),
	("Pricing Rule", ("on_update", "after_insert", "on_trash", "after_rename")),
	("Promotional Scheme", ("on_update", "after_insert", "on_trash", "after_rename")),
	("Product Bundle", ("on_update", "after_insert", "on_trash", "after_rename")),
	("Item Tax Template", ("on_update", "after_insert", "on_trash", "after_rename")),
	("UOM", ("on_update", "after_insert", "on_trash", "after_rename")),
	("UOM Conversion Factor", ("on_update", "after_insert", "on_trash")),
	("POS Profile", ("after_insert", "on_trash", "after_rename")),
	("POS Settings", ("on_update",)),
	("Coupon Code", ("on_update", "after_insert", "on_trash", "on_cancel"))):
	_h = doc_events.setdefault(_dt, {})
	for _e in _events:
		_cur = _h.get(_e, [])
		_h[_e] = [*([_cur] if isinstance(_cur, str) else _cur), _BUMP]
