<p align="center"><img src="docs/images/cover.gif" alt="DayBox: pick one of three sell screens (Classic, Express, Board), then a sale from scan to change in seconds" width="100%"></p>

<h1 align="center">DayBox for ERPNext</h1>

<p align="center">
  <b>One of the fastest, lightest point-of-sale apps for retail. Built for ERPNext.</b><br>
  <sub>Native desktop till &nbsp;·&nbsp; free to download &nbsp;·&nbsp; ERPNext v16 &nbsp;·&nbsp; macOS today</sub>
</p>

<p align="center">
  <a href="https://github.com/tridz-dev/daybox_adapter/releases/latest"><b>Download DayBox for Mac</b></a>
  &nbsp;·&nbsp;
  <a href="docs/GETTING_STARTED.md#try-it-first-a-demo-shop-in-one-click"><b>Try a demo shop</b></a>
  &nbsp;·&nbsp;
  <a href="docs/GETTING_STARTED.md"><b>Getting started</b></a>
</p>

---

DayBox is a native till for the shop counter. Cashiers scan, take cash, card or UPI, and close the day in seconds.
Every sale goes straight into your ERPNext as a normal **Sales Invoice**, and every shift as a normal
**POS Opening and Closing Entry**. Nothing to sync, nothing to reconcile later.

This repository is **DayBox Adapter**, the small Frappe app the till talks to. Install it on your ERPNext site, then
download the till.

## Fast and light, by design

<p align="center"><img src="docs/images/why-native.png" alt="Why a native till: about 150 MB ready to sell versus about 500 MB for a browser POS; plus 1 MB after 50 sales versus about 1 GB; about 20 ms scan to total versus about 100 ms; kept selling at 256 MB and half a CPU core where the browser POS did not load" width="100%"></p>

- **About 20 ms from scan to total.** No browser, no page loads, no lag at a busy counter.
- **About 150 MB of memory, ready to sell.** It keeps selling on old or low-spec counter PCs.
- **Barely grows through the day.** About 1 MB more after 50 sales, so the till at 9 pm feels like the till at 9 am.

## A sell screen for every counter

<p align="center"><img src="docs/images/sell-screens.gif" alt="The till selling on each sell screen in turn: Classic for a keyboard counter, Express for an express checkout lane, Board for a supermarket touch lane" width="100%"></p>

| | Best for |
|---|---|
| **Classic** | Keyboard counters: pharmacy, hardware, small shops. Every action on a key. |
| **Express** | Express checkout lanes. Scan first, the last item stays large, a numpad and touch keys beside the bill. |
| **Board** | Supermarket lanes on a touch screen. Categories, item buttons, numpad and Pay on one screen, for loose items without a barcode. |

Pick per till, or set one for the whole site. Express and Board come with the next beta. [More →](docs/GETTING_STARTED.md#pick-a-sell-screen)

## What it does

- **Sell:** scan or search, quantities and discounts, hold and recall bills, customers and loyalty.
- **Pay:** cash with change, card, UPI and split payments. Any card machine works with a typed approval code.
- **Return:** start from the original bill, refund to the right tender.
- **Close the day:** a blind cash count, card and UPI totals, and a supervisor PIN when something does not match.
- **Control:** a PIN for each cashier, supervisor approval for refunds and cash movements, discount limits per store.
- **Runs on your ERPNext:** your items, prices, taxes, stock and POS Profiles. No second system to keep in step.

<p align="center"><img src="docs/images/b-07-sale.png" alt="DayBox sale screen" width="49%"> <img src="docs/images/b-09-sale-done.png" alt="DayBox sale complete" width="49%"></p>

## Extensions

Connect a card machine or pay-by-QR so DayBox sends the amount and records the answer itself. Install only the one your
shop uses.

🧪 **Beta:** Pine Labs · Razorpay POS · N-Genius · M-Pesa Express · Tap · Paymob · Xendit QRIS · Stripe Terminal · Adyen ·
Viva.com · SumUp, **plus an easy template** for any other machine.

**[All extensions →](docs/EXTENSIONS.md)**

## Get started

**1. Install the adapter on your ERPNext site**

```sh
bench get-app https://github.com/tridz-dev/daybox_adapter
bench --site <your-site> install-app daybox_adapter
bench --site <your-site> migrate
bench restart
```

Frappe Cloud: custom apps need a private bench.

**2. Download the till.** The signed and notarised macOS installer (`.dmg` or `.pkg`) is on
[Releases](https://github.com/tridz-dev/daybox_adapter/releases). Each release has a `SHA256SUMS` file and its
Ed25519 signature.

**3. Follow the guide.** [Getting started with DayBox →](docs/GETTING_STARTED.md) takes you from an ERPNext site to
your first closed shift in about 30 minutes.

**No ERPNext yet?** The Mac app starts a demo shop on your own computer in one click:
[Try it first](docs/GETTING_STARTED.md#try-it-first-a-demo-shop-in-one-click). The same demo server also runs from the
command line: [docker/README.md](docker/README.md).

## Help

Open an issue: https://github.com/tridz-dev/daybox_adapter/issues. Issues are public, so never post PINs, passwords,
API keys, customer data or your site address.

<p align="center"><sub>Made by <a href="https://tridz.com">Tridz Technologies</a> · Adapter licensed GPL-3.0 · The DayBox till is a separate, free download</sub></p>
