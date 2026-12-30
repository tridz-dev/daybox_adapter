<!-- SPDX-License-Identifier: GPL-3.0-only -->
# DayBox demo server

A complete ERPNext v16 with the DayBox adapter and demo data, on your own computer. For trying DayBox when you have no
ERPNext site. **Not for production:** plain http, a fixed database password, and it treats every client as local.

## Start

You need Docker with Compose v2 (Docker Desktop, OrbStack, Colima or Docker Engine), about 8 GB of free disk and 2 GB of
free memory. The image is published as `ghcr.io/tridz-dev/daybox-demo` for `linux/amd64` and `linux/arm64` (Apple
silicon). [`docker-compose.yml`](docker-compose.yml) is the only file you need:

```sh
mkdir -p credentials
docker compose up -d --wait
```

The command returns when the server is healthy. Then open <http://localhost:8080>, or point a DayBox till at it.
Passwords and PINs are in `credentials/demo.env` (created on the first start, readable only by you):

```sh
cat credentials/demo.env
```

| Setting (environment) | Default | Meaning |
|---|---|---|
| `DAYBOX_DEMO_PORT` | `8080` | Port on `127.0.0.1`. Set it on every later `up` too. |
| `DAYBOX_DEMO_CREDENTIALS_DIR` | `./credentials` | Host folder that receives `demo.env`. Create it first. |
| `DAYBOX_DEMO_IMAGE` | `ghcr.io/tridz-dev/daybox-demo:0.9.0-beta.2` | Another image or tag. |

To choose the passwords and PINs yourself, set any of these before the **first** start (the rest are random):
`DAYBOX_DEMO_ADMIN_PASSWORD`, `DAYBOX_DEMO_MANAGER_PASSWORD` (8 characters or more), `DAYBOX_DEMO_CASHIER_PIN`,
`DAYBOX_DEMO_SUPERVISOR_PIN` (6 to 8 digits, different from each other, no repeats or counting runs). Later changes are
ignored until you delete the demo.

## Connect a till

In the till's setup wizard:

| Field | Value |
|---|---|
| Server address | `http://localhost:8080` |
| Manager sign-in | `DAYBOX_DEMO_MANAGER_USER` and `DAYBOX_DEMO_MANAGER_PASSWORD` |
| POS Profile | `Demo Counter` |

Cashiers and supervisors then sign in with their PIN. A UPI payment asks for its transaction reference: type 6 to 22 letters or digits.

From a terminal on Linux (without the `.deb`, the till cannot write `/etc/daybox`, so give it a folder you own):

```sh
set -a; . credentials/demo.env; set +a
export DAYBOX_ENV_FILE="$HOME/.config/daybox/daybox.env" DAYBOX_SECRET_STORE=file
mkdir -p -m 700 "$HOME/.config/daybox"; touch "$DAYBOX_ENV_FILE"; chmod 600 "$DAYBOX_ENV_FILE"
DAYBOX_ENROL_PASSWORD="$DAYBOX_DEMO_MANAGER_PASSWORD" daybox-app enrol --config "$HOME/.config/daybox/config.toml" \
  --url "$DAYBOX_DEMO_URL" --user "$DAYBOX_DEMO_MANAGER_USER" --terminal T1 --profile "$DAYBOX_DEMO_POS_PROFILE" --label local
daybox-app config test --config "$HOME/.config/daybox/config.toml"
```

`DAYBOX_SECRET_STORE=file` is for a machine without a keychain; leave it out on a desktop.

## Stop or remove

```sh
docker compose stop             # stop, keep the data
docker compose up -d --wait     # start again (under a minute)
docker compose down -v          # delete the demo and all its data
rm -f credentials/demo.env      # the old sign-in details
docker image rm ghcr.io/tridz-dev/daybox-demo:0.9.0-beta.2 mariadb:11.8 redis:6.2-alpine  # free the disk
```

## Time and disk

Measured on 2026-12-27 with the published image.

| What | Apple silicon Mac, OrbStack | Linux x86_64 server |
|---|---|---|
| Download | 23 min (on a link of about 1 MB/s) | 2 min 14 s |
| First start after the download | 73 s | 149 s |
| Start again after `stop` | 23 s | not measured |
| Demo image: download / on disk | 1.46 GB / 7.0 GB | 1.53 GB / 7.5 GB |

MariaDB and Redis add about 0.1 GB to the download.

## What is inside

- `frappe/erpnext:v16.64.1` (pinned by digest) plus `daybox_adapter` from the commit the image was built from (label
  `org.opencontainers.image.revision`), adapter API level 7.
- MariaDB 11.8, two Redis, and the usual Frappe services: backend, nginx frontend, websocket, one queue worker, scheduler.
- Company **DayBox Demo** (India, INR), warehouse `Stores - DBD`, 20 items with barcodes, `Standard Selling` prices and
  100 of each in stock, `Walk-in Customer`.
- Modes of Payment Cash (type Cash), Card (Bank) and UPI (Phone), each on its own account.
- POS Settings invoice type Sales Invoice; POS Profile **Demo Counter** with the DayBox series `ACC-SINV-DEMO-.YYYY.-`.
  The card slip's approval code is optional here.
- Users: a manager (DayBox Enroller), a cashier and a supervisor with PINs, and `health@daybox-demo.test` (no roles) for
  the container healthcheck.
- No outgoing email, SMS or WhatsApp is configured, so bills cannot be sent.

Healthy means `daybox_adapter.api.session.health` answers `ok: true` with `api_level: 7` through nginx.

## Things to know

- The port is published on `127.0.0.1` only. The image tells Frappe every request is local, because the adapter allows till
  enrolment over plain http only from this computer. Do not publish it on a network or behind a public proxy.
- The site is called `daybox-demo.localhost`. It needs a dot: the adapter names each till's user `till-<id>@<site name>`.

## Build and publish

To build from a checkout instead of pulling, from the repository root:

```sh
docker compose -f docker/docker-compose.yml -f docker/docker-compose.build.yml up -d --wait
```

`.github/workflows/demo-image.yml` publishes the image (tags `<adapter version>` and `latest`) when a `v*` tag is pushed
or the workflow is run by hand.
