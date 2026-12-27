# SPDX-License-Identifier: GPL-3.0-only
# DayBox demo image: the official ERPNext v16 image plus the DayBox adapter. For local evaluation only, never production.
# Build from the repository root: docker build -f docker/Dockerfile .
ARG ERPNEXT_IMAGE=frappe/erpnext:v16.64.1@sha256:a6335ceb06598790c437f34c56e3feb4b959800e553a562859e28383660ef6e9
FROM ${ERPNEXT_IMAGE}

# The adapter is taken from this checkout, so the image always matches its commit. It ships no JS or CSS bundle, so there
# are no assets to build.
COPY --chown=frappe:frappe pyproject.toml license.txt README.md /home/frappe/frappe-bench/apps/daybox_adapter/
COPY --chown=frappe:frappe daybox_adapter /home/frappe/frappe-bench/apps/daybox_adapter/daybox_adapter
RUN cd /home/frappe/frappe-bench \
 && env/bin/pip install --no-cache-dir --editable apps/daybox_adapter \
 && ls -1 apps > sites/apps.txt \
 && env/bin/python -c 'import daybox_adapter'

# Demo only. The adapter accepts a till enrolment over plain http only from a loopback client, but behind Docker's port
# publishing nginx sees the bridge gateway as the client. docker-compose.yml publishes the port on 127.0.0.1 only, so every
# request from outside the stack is from this computer: tell Frappe so. Never reuse this image behind a public address.
USER root
RUN t=/templates/nginx/frappe.conf.template \
 && sed -i 's/proxy_set_header X-Forwarded-For \$remote_addr;/proxy_set_header X-Forwarded-For 127.0.0.1;/' "$t" \
 && grep -q 'proxy_set_header X-Forwarded-For 127\.0\.0\.1;' "$t"
COPY --chmod=755 docker/scripts/ /opt/daybox/
USER frappe

LABEL org.opencontainers.image.title="daybox-demo" \
      org.opencontainers.image.description="Local DayBox demo server: ERPNext v16, the DayBox adapter and demo data. Not for production." \
      org.opencontainers.image.source="https://github.com/tridz-dev/daybox_adapter" \
      org.opencontainers.image.url="https://github.com/tridz-dev/daybox_adapter" \
      org.opencontainers.image.licenses="GPL-3.0-only"
