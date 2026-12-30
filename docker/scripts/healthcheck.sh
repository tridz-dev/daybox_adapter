#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
# Healthy when the adapter answers through nginx with ok and at least the expected API level. health refuses anonymous callers, so
# this uses the key of a user that has no roles (written by the seed).
set -euo pipefail
curl -fsS -m 8 -H @/home/frappe/frappe-bench/sites/.daybox-demo/health.header \
	http://127.0.0.1:8080/api/method/daybox_adapter.api.session.health |
	jq -e --argjson level "${DAYBOX_DEMO_API_LEVEL:-7}" '.message.ok == true and .message.api_level >= $level' >/dev/null
