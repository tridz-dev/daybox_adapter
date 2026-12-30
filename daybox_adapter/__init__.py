# SPDX-License-Identifier: GPL-3.0-only
# The release version. It must equal [workspace.package] version in the repository's root Cargo.toml
# (`python3 packaging/stage.py check-version`); `health` and `bootstrap` report it as `adapter_version`.
__version__ = "0.9.0-beta.2"

# What a till compares, not the release version: API_LEVEL goes up by one whenever a method or a request field a till may
# rely on is added (an adapter without `api_level` is level 1). CAPABILITIES names the level-2+ features one by one.
#   1  everything up to 0.1.0
#   2  returns name original lines by `line_ref` (stable across a restore, docs/BACKUP_RESTORE.md 6); `api_level` itself
#   3  keyed card proof on a tender (`approval_code`, `card_last4`, `card_rrn`, `card_no_code`; `settings.card_approval_code`),
#      `payment_attempts_open`, and `payment_attempt_resolve` from the till with a `payment_resolve` approval and `invoice`
#   4  `supervisors_available` (U14: who may approve on this till now, names only, for the approval's pick list)
#   5  `shift_close` `counts[].not_counted` on the shift basis (OI-94: a mode the close did not ask for is sent as not counted,
#      not with the till's own figure; the result and the Z report name it in `not_counted`)
#   6  `shift_close` `card_batch_per_mode` (OI-97: on the running card basis only the modes `settings.card_batch_running_modes`
#      names are running totals, card modes by ERPNext type Bank unless `card_batch_mode_basis` says otherwise; a till that
#      does not send it keys every non-cash mode as a running total and is closed that way); bootstrap `modes[]` `class`,
#      `enabled`, `card_batch_running`
#   7  `shift_close` `terminal_settled`, `terminal_batch_no` and `card_batch_settled` (OI-96: on the running card basis the
#      running total is the batch since the card machine's last settlement, across midnight; a till that does not send
#      `terminal_settled` is chained by opening date, as before); close result `card_settled`, Z report `card_batch_settled`
#   8  omni-channel returns (DayBox Return Policy, docs/research/parity/OMNI_RETURNS.md): `return_lookup` (any store's or an
#      online order's bill by number, request id, order number, scan or phone); `return_prepare` `opening_entry`,
#      `terminal_id`, `customer_mobile`, `window_override` and the answer's `origin`, `approvals_needed`,
#      `refund_modes_allowed`, rows' `row_reason`/`last_day`; `submit_return`/`exchange_submit` `customer_mobile`. An older
#      till keeps working: it finds its own store's bills as before and may now return another store's bill by number
#   9  connected card terminals (docs/CARD_TERMINALS.md): `card_terminal_start`, `card_terminal_cancel`; bootstrap
#      `settings.card_terminal`; `payment_attempt_status` with `refresh` asks the card connector for `crd-` attempts
#  10  desk hand-off (api/desk.py): `supervisor_approve` action `desk_handoff` (a cashier session opens the ERPNext links
#      sheet), `desk_login_mint` / `desk_login` (one-click desk sign-in, off unless `daybox_desk_login_enabled`), bootstrap and
#      health `desk` {login_enabled, login_configured, https}
API_LEVEL = 10
# The oldest till API level this adapter still serves. Raise it only when an old till would book wrongly against this
# adapter; such a till then shows "update DayBox on this till" (docs/TROUBLESHOOTING.md, adapter_too_new).
MIN_CLIENT_API_LEVEL = 1
CAPABILITIES = ("return_line_ref", "card_approval_code", "payment_resolve", "supervisor_list", "close_not_counted",
	"card_batch_per_mode", "card_batch_settled", "omni_returns", "card_terminal", "desk_handoff")
