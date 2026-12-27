<p align="center"><img src="docs/images/cover.gif" alt="DayBox: a sale from scan to change in seconds" width="100%"></p>

# DayBox Adapter

A Frappe app that lets the **DayBox** point-of-sale till work with **ERPNext v16**.
DayBox is a native desktop POS (macOS today) that sells, takes payments and closes shifts live against your ERPNext site;
this app is the server side it talks to. Sales land as normal ERPNext Sales Invoices, POS Opening and Closing Entries.

<p align="center"><img src="docs/images/why-native.png" alt="Why a native till: about 150 MB ready to sell versus about 500 MB for a browser POS; plus 1 MB after 50 sales versus about 1 GB; about 20 ms scan to total versus about 100 ms; kept selling at 256 MB and half a CPU core where the browser POS did not load" width="100%"></p>

<p align="center"><img src="docs/images/b-07-sale.png" alt="DayBox sale screen" width="49%"> <img src="docs/images/b-09-sale-done.png" alt="DayBox sale complete" width="49%"></p>

- ERPNext / Frappe: v16
- Licence: GPL-3.0 (this adapter). The DayBox till app is a separate download (see Releases).

## Install on your ERPNext site

```sh
bench get-app https://github.com/tridz-dev/daybox_adapter
bench --site <your-site> install-app daybox_adapter
bench --site <your-site> migrate
bench restart
```

Frappe Cloud: custom apps need a private bench.

## Try it without an ERPNext site

The Mac app can start a demo shop on your own computer in one click: see [Try it first](docs/GETTING_STARTED.md#try-it-first-a-demo-shop-in-one-click).
The same demo server (ERPNext v16, this adapter and demo data) also runs from the command line: see [docker/README.md](docker/README.md).

## Get the till app

Download the signed and notarised macOS installer (`.dmg` or `.pkg`) from
[Releases](https://github.com/tridz-dev/daybox_adapter/releases). Each release has a `SHA256SUMS` file and its
Ed25519 signature.

## Getting started

**[Getting started with DayBox →](docs/GETTING_STARTED.md)** From an ERPNext site to your first closed shift in about 30 minutes, with screenshots.

## Help

Open an issue: https://github.com/tridz-dev/daybox_adapter/issues
