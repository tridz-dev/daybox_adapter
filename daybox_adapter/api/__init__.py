# SPDX-License-Identifier: GPL-3.0-only
"""Whitelisted DayBox methods: /api/method/daybox_adapter.api.<name> (docs/research/erpnext-v16/22)."""

from daybox_adapter.api.catalogue import catalogue_delta, serial_autofill  # noqa: F401
from daybox_adapter.api.sale import bill_void, find_sale, receipt_data, submit_sale  # noqa: F401
from daybox_adapter.api.session import bootstrap, health, session_start  # noqa: F401
from daybox_adapter.api.shift import (  # noqa: F401
	shift_close,
	shift_close_prepare,
	shift_open,
	shift_status,
)
from daybox_adapter.api.catalogue import catalogue_reconcile, lookup_item, stock_availability  # noqa: F401,E402
from daybox_adapter.api.customer import customer_create, customer_search, customer_update  # noqa: F401,E402
from daybox_adapter.api.payment import payment_attempt_report, payment_attempt_resolve, payment_attempts_open  # noqa: F401,E402
from daybox_adapter.api.pricing import coupon_check, loyalty_preview, price_check, price_preview  # noqa: F401,E402
from daybox_adapter.api.session import pin_set, session_end, session_lock, supervisor_approve, supervisors_available  # noqa: F401,E402
from daybox_adapter.api.shift import cash_reconciliation, shift_close_abort  # noqa: F401,E402
from daybox_adapter.api.bill import bill_options, bill_preview, bill_send_status, send_bill  # noqa: F401,E402
from daybox_adapter.api.cash import cash_movement  # noqa: F401,E402
from daybox_adapter.api.returns import recent_sales, return_prepare, submit_return  # noqa: F401,E402
from daybox_adapter.api.park import held_discard, held_review, held_transfer, park, park_discard, park_list, recall  # noqa: F401,E402
from daybox_adapter.api.xreport import xreport  # noqa: F401,E402
from daybox_adapter.api.day_summary import day_summary  # noqa: F401,E402
from daybox_adapter.api.upi import payment_attempt_status, payment_webhook, upi_intent_create  # noqa: F401,E402
from daybox_adapter.api.cardterm import card_terminal_batch_total, card_terminal_cancel, card_terminal_start, card_terminal_webhook  # noqa: F401,E402
from daybox_adapter.api.shift import closing_cancel, closing_list, shift_cancel, z_report  # noqa: F401,E402
from daybox_adapter.api.shift import card_batch_settled  # noqa: F401,E402
from daybox_adapter.api.payment import invoice_payment  # noqa: F401,E402
from daybox_adapter.api.returns import exchange_submit, invoice_amend_check, invoice_cancel  # noqa: F401,E402
from daybox_adapter.api.lookup import shift_hourly_sales, shift_item_sales, stock_elsewhere  # noqa: F401,E402
from daybox_adapter.api.catalogue import cart_validate, catalogue_version, catalogue_wait  # noqa: F401,E402
from daybox_adapter.api.omni import return_lookup  # noqa: F401,E402
from daybox_adapter.api.desk import desk_login, desk_login_mint  # noqa: F401,E402
