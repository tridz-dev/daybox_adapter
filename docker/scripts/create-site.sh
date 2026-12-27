#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
# One-shot site setup, run on every `docker compose up`. First run: new site, ERPNext, DayBox adapter, demo data. Later runs:
# config and migrate only. Safe to run again after an interrupted first start.
set -euo pipefail
cd /home/frappe/frappe-bench

# the name must contain a dot: the adapter names each till's user till-<id>@<site name>, which has to be a valid email
SITE=daybox-demo.localhost
STATE=sites/.daybox-demo  # outside every site's public folder
log() { echo "[daybox-demo +${SECONDS}s] $*"; }

umask 077
mkdir -p "$STATE"
umask 002

ls -1 apps > sites/apps.txt
bench set-config -g db_host db
bench set-config -gp db_port 3306
bench set-config -g redis_cache redis://redis-cache:6379
bench set-config -g redis_queue redis://redis-queue:6379
bench set-config -g redis_socketio redis://redis-queue:6379
bench set-config -gp socketio_port 9000
bench set-config -g webserver_host backend
bench set-config -gp webserver_port 8000
wait-for-it -q -t 120 db:3306
wait-for-it -q -t 120 redis-cache:6379
wait-for-it -q -t 120 redis-queue:6379

# fail on a bad password or PIN now, not after several minutes of site creation
env/bin/python /opt/daybox/seed.py preflight "$STATE"

if [ ! -f "$STATE/installed" ]; then
	log "creating the site and installing ERPNext (first start: several minutes)"
	admin_password="$(env/bin/python /opt/daybox/seed.py admin-password "$STATE")"
	bench new-site "$SITE" --force --mariadb-user-host-login-scope='%' --admin-password="$admin_password" \
		--db-root-username=root --db-root-password="$DB_ROOT_PASSWORD" --install-app erpnext --set-default
	log "installing daybox_adapter"
	bench --site "$SITE" install-app daybox_adapter
	touch "$STATE/installed"
fi

log "migrating"
bench --site "$SITE" migrate
bench --site "$SITE" set-config host_name "http://localhost:${DAYBOX_DEMO_PORT}"

log "demo data"
(cd sites && ../env/bin/python /opt/daybox/seed.py seed "../$STATE" "$SITE")
bench --site "$SITE" enable-scheduler
log "site ready"
