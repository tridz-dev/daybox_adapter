# SPDX-License-Identifier: GPL-3.0-only
"""Index on tabItem.modified (catalogue_delta and catalogue_reconcile page by it)."""

from daybox_adapter.api.common import ensure_indexes


def execute():
	ensure_indexes()
