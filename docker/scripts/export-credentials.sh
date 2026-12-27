#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
# Copy the demo sign-in details to the host folder, readable only by that folder's owner.
set -euo pipefail
src=/home/frappe/frappe-bench/sites/.daybox-demo/demo.env
tmp=/credentials/.demo.env.tmp
rm -f "$tmp"
install -m 600 "$src" "$tmp"
# Linux: hand the file to the owner of the folder. Docker Desktop and OrbStack map bind mounts to the host user and may
# refuse chown there, which is harmless.
chown --reference=/credentials "$tmp" 2>/dev/null || echo "[daybox-demo] left the file's owner as the Docker host mapped it"
mv -f "$tmp" /credentials/demo.env  # in one step: a program waiting for the file never reads half of it
echo "[daybox-demo] sign-in details written to demo.env in the credentials folder"
