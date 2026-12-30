<p align="center">
  <img src="images/cover.gif" alt="DayBox: pick one of three sell screens (Classic, Express, Board), then a sale from scan to change in seconds" width="100%">
</p>

<h1 align="center">Getting started with DayBox</h1>

<p align="center">
  <b>From an ERPNext site to your first closed shift, in about 30 minutes.</b><br>
  <sub>About 30 min &nbsp;·&nbsp; ERPNext admin &nbsp;·&nbsp; macOS 11 or later &nbsp;·&nbsp; ERPNext v16</sub>
</p>

<p align="center">
  <a href="https://github.com/tridz-dev/daybox_adapter/releases/latest"><b>Download DayBox for Mac</b></a>
  &nbsp;·&nbsp;
  <a href="#try-it-first-a-demo-shop-in-one-click"><b>Try a demo shop</b></a>
  &nbsp;·&nbsp;
  <a href="#part-1--prepare-erpnext">Start the guide</a>
  &nbsp;·&nbsp;
  <a href="#troubleshooting">Troubleshooting</a>
</p>

---

DayBox is a native till app for the shop counter. Cashiers scan, take cash, card or UPI, and close the day, all from
the keyboard. Every sale goes straight into your ERPNext as a normal **Sales Invoice**, and every shift as a normal
**POS Opening and Closing Entry**. Nothing to sync, nothing to reconcile later.

> [!NOTE]
> DayBox 0.9.0 is a **beta**. Try it on a test or training site before your real counter.

<p align="center"><img src="images/why-native.png" alt="Why a native till: about 150 MB ready to sell versus about 500 MB for a browser POS; plus 1 MB after 50 sales versus about 1 GB; about 20 ms scan to total versus about 100 ms; kept selling at 256 MB and half a CPU core where the browser POS did not load" width="100%"></p>

## Try it first: a demo shop in one click

<p align="center"><img src="images/g-demo.png" alt="A demo shop in one click, running only on your Mac. 1, install Docker Desktop and open it (OrbStack, Colima and Podman Desktop work too; DayBox never installs them). 2, open DayBox and press Ctrl+D on the first setup screen. 3, sign in with the PINs on the Ready screen and sell. The first start downloads about 1.7 GB, needs about 8 GB of free disk and takes 5 to 30 minutes; later starts take about a minute." width="100%"></p>

No ERPNext yet? [Install DayBox](#part-2--install-the-till) and [Docker Desktop](https://www.docker.com/products/docker-desktop/), then press <kbd>Ctrl</kbd>+<kbd>D</kbd> on the first setup screen.
DayBox starts ERPNext v16 with demo data on your Mac and connects the till. The Ready screen shows the PINs, with **Copy**.
Later, **Menu → Demo shop** stops or starts it, switches to your own ERPNext (the demo is kept) or removes the demo data.
ERPNext admins can run the same server from a clone of this repository: `cd docker && mkdir -p credentials && docker compose up -d --wait` ([details](../docker/README.md)).

## The four steps

<p align="center"><img src="images/g-steps.png" alt="The four steps, about 30 minutes in all. 1, Prepare ERPNext (about 15 min): install the adapter app, add payment modes, a POS Profile and your cashiers. 2, Install the till (about 3 min): download the Mac app and drag it to Applications. 3, Connect the till (about 5 min): a four-screen setup links the till to your site. 4, Sell and close (about 5 min): open a shift, ring a sale, close the day." width="100%"></p>
<p align="center"><a href="#part-1--prepare-erpnext">1 · Prepare ERPNext</a> &nbsp;·&nbsp; <a href="#part-2--install-the-till">2 · Install the till</a> &nbsp;·&nbsp; <a href="#part-3--connect-the-till">3 · Connect the till</a> &nbsp;·&nbsp; <a href="#part-4--your-first-sale">4 · Sell and close</a></p>

**You will need:** an ERPNext v16 site on HTTPS, command-line access to its bench (on Frappe Cloud: a private bench),
a Mac with macOS 11 or later, and an ERPNext user with the System Manager role.

---

## Part 1 · Prepare ERPNext

### 1.1 Install the adapter

The adapter is a small Frappe app. It is what the till talks to. Back up your site, then from the bench folder:

```bash
bench get-app https://github.com/tridz-dev/daybox_adapter
bench --site <your-site> install-app daybox_adapter
bench --site <your-site> migrate
bench --site <your-site> enable-scheduler
bench --site <your-site> set-config developer_mode 0
bench restart
```

> [!TIP]
> **Check it worked.** Signed in as an administrator, open
> `https://<your-site>/api/method/daybox_adapter.api.session.health`.
> You should see `"ok": true` and `"api_level": 7`. Fix anything listed under `config_warnings`.

> [!IMPORTANT]
> Keep **developer mode off** (also in `common_site_config.json`). With it on, typed PINs can end up in the Error Log.

### 1.2 Payment modes

In **POS Settings**, set **Invoice Type** to **Sales Invoice**. Then check the **Type** of each **Mode of Payment**;
DayBox uses the type to know how to treat it.

<p align="center"><img src="images/g-payment-modes.png" alt="Payment modes: Cash has type Cash and is the default payment method on the POS Profile. Card has type Bank. UPI has type Phone, only if you take UPI; never Bank, or it is treated as a card. Give each mode a default account for your company, a separate account for each." width="100%"></p>

In short: Cash → **Cash**, Card → **Bank**, UPI → **Phone** (only if you take UPI; never *Bank*, or it is treated as a card).
Give each one a default account for your company, a separate account for each.

### 1.3 A POS Profile for each till

- [ ] Company, warehouse, price list, walk-in customer, tax template, write-off account and cost center
- [ ] Payment methods added, **Cash** as default
- [ ] **Update Stock** on
- [ ] Its own Sales Invoice series in **DayBox Naming Series** (add it to the Sales Invoice series in *Document Naming Settings* first; a shift will not open without it)
- [ ] Every cashier and supervisor under **Applicable for Users** (if nobody is listed, nobody can sell)

Every item you sell needs a price in that price list and stock in that warehouse.

### 1.4 People and roles

<p align="center"><img src="images/g-roles.png" alt="People and roles, one ERPNext user per person, never shared. Cashier: role DayBox Cashier. Supervisor: role DayBox Supervisor; approves cash in and out and refunds above 500.00 by default. Whoever sets up tills: role DayBox Enroller, or System Manager." width="100%"></p>

One ERPNext user per person, never shared. Cashier → **DayBox Cashier**, Supervisor → **DayBox Supervisor**, whoever sets up tills → **DayBox Enroller** (or System Manager).

Add at least one supervisor besides the cashier: cash in and out, and refunds above 500.00, need a second person's
approval by default. A System Manager cannot sign in at the till as a cashier.

### 1.5 PINs

Cashiers sign in with their username and a **6 to 8 digit PIN**. Easy PINs (`111111`, `123456` and the like) are
refused.

Set each one in ERPNext, signed in as a System Manager:

1. Open the person's **User** record. Its DayBox role must be saved first.
2. Press **Set DayBox PIN**, type the PIN twice and press **Save PIN**.
3. Hand the PIN over privately. At the first sign-in the till asks them to choose their own.

> [!TIP]
> To reset a PIN, do the same again; it also signs the person out of any till. The **DayBox PIN Status** report shows who
> still needs one.

<details>
<summary><b>Optional: cash movement accounting and discount limits</b></summary>

- **Cash in and out journals:** `bench --site <your-site> set-config daybox_cash_movement_account "<Account>"`, then `bench restart`. Without it, no journal is posted.
- **Discount and approval limits:** per store, in the POS Profile's **DayBox Limits** field (JSON). By default a cashier can discount up to 10%.
</details>

---

## Part 2 · Install the till

1. Download **`DayBox-0.9.0-beta.1-universal.dmg`** from the
   [Releases page](https://github.com/tridz-dev/daybox_adapter/releases/latest).
2. Open it and drag **DayBox** onto **Applications**. (Prefer an installer? Use the `.pkg`.)

The app is signed with Apple Developer ID and notarised by Apple, so it opens without warnings on Apple silicon and
Intel Macs.

There is nothing to set up in Terminal. The till keeps its settings in your own folder
(`~/Library/Application Support/DayBox`) and its key in the macOS Keychain. Setup also sets the till to key card and UPI
payments by hand (card terminals are not connected yet).

> [!NOTE]
> **IT-managed Macs.** Settings that an administrator puts in `/Library/Application Support/DayBox` (`daybox.env`, and
> `managed.env` to lock settings) still apply and win over the user's own folder; `daybox-app config show --origin`
> names each file in use. Details: `docs/INSTALL.md`.

---

## Part 3 · Connect the till

Open DayBox. A new till starts a short setup of four screens:

<p align="center"><img src="images/b-setup.png" alt="Till setup in four screens. 1, your site address, for example https://erp.myshop.com, with Site left empty. 2, a DayBox Enroller or System Manager signs in once; the password is not kept. 3, pick the POS Profile and a unique till id such as T1. 4, the connection test: every line should say PASS." width="100%"></p>

1. **Your site address**, for example `https://erp.myshop.com`. Leave *Site* empty.
2. **A manager signs in once:** a DayBox Enroller or System Manager. The password is not kept.
3. **Pick the counter:** the POS Profile and a unique till id such as `T1`.
   On a training or staging site, also tick the box that says so; the till then shows a banner while you sell.
4. **Connection test:** every line should say PASS. Then test any printer or drawer, or skip.

The till now has its own key in the macOS Keychain, and ERPNext shows a **DayBox Terminal** record for it.

---

## Part 4 · Your first sale

<p align="center"><img src="images/b-start.png" alt="Cashier sign-in with username and PIN, then the open shift screen asking for the opening cash float" width="100%"></p>

**Sign in:** username <kbd>Enter</kbd>, PIN <kbd>Enter</kbd>. **Open the shift:** count the float in the drawer, type it, <kbd>Enter</kbd>.

**Ring it up.** Scan an item, or press <kbd>F2</kbd> to search. Press <kbd>F10</kbd> to pay.

<p align="center"><img src="images/b-07-sale.png" alt="Sale screen: the scanned item in the bill, the total, and Pay with F10" width="100%"></p>


<p align="center"><img src="images/g-payment.png" alt="Take the payment. Cash, Ctrl+1: type the amount received, press Enter, give the change shown. Card, Ctrl+2: press Enter, key the same amount on the card machine, then type the approval code from the slip; never the card number. UPI, Ctrl+3: type the amount, press Enter; when the customer's app shows success, type the transaction ID." width="100%"></p>

<kbd>Ctrl</kbd>+<kbd>1</kbd> cash: type the amount received, give the change shown. <kbd>Ctrl</kbd>+<kbd>2</kbd> card: key the amount on the card machine, then type the approval code, never the card number. <kbd>Ctrl</kbd>+<kbd>3</kbd> UPI: type the transaction ID once the customer's app shows success.

<p align="center"><img src="images/b-08-payment.png" alt="Payment screen with Cash, Card and UPI and the amount received" width="100%"></p>

**Done.** The bill is saved in ERPNext. <kbd>Enter</kbd> starts the next one, <kbd>Ctrl</kbd>+<kbd>P</kbd> reprints.

<p align="center"><img src="images/b-09-sale-done.png" alt="Sale complete: the change due, the bill saved in ERPNext, with Next bill and Reprint" width="100%"></p>

> [!WARNING]
> If the till says *Checking with ERPNext*, or a receipt does not print, **don't ring the sale again**. Press
> <kbd>F9</kbd> to check, or <kbd>Ctrl</kbd>+<kbd>P</kbd> to reprint.

### Close the day

1. Finish or recall any held bills (<kbd>F6</kbd>).
2. <kbd>Ctrl</kbd>+<kbd>M</kbd>, then <kbd>C</kbd>.
3. Count the drawer and type the total. The expected amount stays hidden until you have counted.
4. Type the card machine's batch total and the UPI statement total if asked.
5. <kbd>Enter</kbd>. If something does not match, a supervisor picks a reason and confirms with their PIN.

<p align="center"><img src="images/b-10-close-shift.png" alt="Close shift, step 1 of 3: count the cash in the drawer; the expected amount is not shown until you have counted" width="100%"></p>

**That's it.** Your first shift is closed and booked in ERPNext.

---

## Pick a sell screen

> [!NOTE]
> New in the next beta. Builds up to 0.9.0 have Classic only.

<p align="center"><img src="images/sell-screens.gif" alt="The till selling on each sell screen in turn. Classic, for a keyboard counter: scan or F2 to search, F10 and cash, change shown. Express, for an express checkout lane: scan first, the last item stays large, the numpad sets the quantity, pay in one tap. Board, for a supermarket touch lane: tap a category, type 5 times then tap the item, loose items without a barcode, the same payment screen." width="100%"></p>

<p align="center"><img src="images/g-sell-screens.png" alt="One till, three sell screens; same bill, same payments, same ERPNext invoice. Classic, the default: search, bill and a big total, every action on a key; best for keyboard counters, pharmacies and small shops; any window size. Express: scan first, the last item stays large, a numpad and eight touch keys beside the bill; best for express checkout lanes and barcoded baskets, touch or keyboard; needs a window about 650 px tall. Board: categories, item buttons, operations, numpad and Pay all on one screen; best for supermarket lanes, bakery and loose items, touch screens; needs 1280 by 720 or larger. A window too small for Express or Board shows Classic." width="100%"></p>

Everything you learned above works the same on all three: <kbd>F2</kbd> search, <kbd>F10</kbd> pay, the same payment
screen and the same Sales Invoice in ERPNext. Only the sell screen changes.

**Which one?**

- **Express checkout lanes** (a few barcoded items, a queue to keep moving): **Express**. The scanner does the work, the
  last item scanned stays large so the customer can check it, and quantity, discount, hold and void are one tap away.
- **Full supermarket lanes on a touch screen**, with bakery, fruit or other items without a barcode: **Board**. Tap a
  category, then the item. Type a quantity on the numpad first (`5` then **×**) to add several.
- **A keyboard counter** (pharmacy, hardware, a small shop): stay on **Classic**.

<p align="center"><img src="images/b-sell-express.png" alt="Express sell screen: scan box, the last item scanned shown large, the bill, the total, eight touch keys, a numpad and Pay" width="100%"></p>

<p align="center"><img src="images/b-sell-board.png" alt="Board sell screen: scan box and bill on the left, category buttons and a page of item buttons in the middle, operation keys, numpad, Add customer and Pay at the bottom" width="100%"></p>

**Set it per till** in **Menu → Settings → Sell screen**. It is saved on that till only.

**Set it for the whole site** from the bench, then `bench restart`:

```bash
bench --site <your-site> set-config daybox_sell_layout_default express   # classic, express or board
bench --site <your-site> set-config daybox_sell_layout_locked 1          # optional: tills cannot change it
```

A locked site setting wins over each till's own choice, and the till's Settings row then says *Set by POS Profile*.
Board takes its category buttons from the item groups on the POS Profile, and follows the profile's settings to hide
images and items out of stock. Weighed items cannot take a typed quantity; scan or key their weight instead.

---

## Keyboard cheat sheet

<p align="center"><img src="images/g-keys.png" alt="Keyboard cheat sheet. Selling: F10 pay, F7 or F8 line or bill discount, F4 add a customer, Esc back or cancel. Bills: Ctrl+H hold the bill, F6 recall held bills, Ctrl+B find a bill, then Ctrl+U to return it. Till: Ctrl+K find any command, Ctrl+M menu (? lists keys), Ctrl+L lock the till." width="100%"></p>

The till locks itself after 3 idle minutes. The cashier's PIN unlocks it, and the bill is still there.

## Using DayBox next to ERPNext's own POS

They can share one site.

- **POS Settings** stays on **Sales Invoice** for the whole site.
- Use **different POS Profiles** if both run at the same time; a profile has one open shift at a time.
- A **person** has one open shift across the site, in either app.
- To move a counter to DayBox, close its ERPNext POS shift first. To move back, close the DayBox shift first.

## Good to know

- One currency per till. Screens are in English.
- Online only: if the till cannot reach ERPNext, it cannot take payments or close a shift.
- Card machines work two ways. By default you key the amount on the card machine and type the approval code. With a connected machine (Pine Labs in India, N-Genius pay-by-QR in the UAE, or an add-on for another provider) DayBox sends the amount itself and records the answer: see [Card machines and pay-by-QR](CARD_TERMINALS.md).
- Returns start from the original bill.

---

## Troubleshooting

**Test the connection** from Terminal:

```bash
/Applications/DayBox.app/Contents/MacOS/daybox-app config test
/Applications/DayBox.app/Contents/MacOS/daybox-app config show --origin   # which settings are in use
```

<details>
<summary><b>Common problems and fixes</b></summary>

| You see | Fix |
|---|---|
| Setup sign-in fails | Check the password. Two-factor accounts are not supported. After 5 tries, wait 15 minutes |
| "This account cannot enrol tills" | Give the user the **DayBox Enroller** role |
| Setup cannot save settings | Run `daybox-app config show --origin` and check that you may write the folder it names under `backend.local_file` |
| Name does not resolve / cannot connect | Check the address and the internet connection |
| Certificate error | Use HTTPS with a certificate the Mac trusts |
| Key refused | Run setup again to issue a new key |
| POS Profile permission problem | Add the user under **Applicable for Users** |
| Adapter too old or too new | Update the adapter or the till so they match |
| Invoice mode error on sale | Set POS Settings to **Sales Invoice** |
| Shift will not open: already open | Close the open shift for that profile or person |
| Shift will not open: naming series | Set **DayBox Naming Series** on the POS Profile |
| Sign-in refused | Check username, PIN and role; the user must not have System Manager. Reset the PIN if needed |
| "Cannot reach ERPNext" | Wait and retry; payments resume when the connection is back |
| A `daybox_` setting changed nothing | `bench restart` |
</details>

## Get help

Open an issue at **[github.com/tridz-dev/daybox_adapter/issues](https://github.com/tridz-dev/daybox_adapter/issues)**
with your DayBox and ERPNext versions and the message you see.

> [!CAUTION]
> Issues are public. Never post PINs, passwords, API keys, customer data or your site address.

<p align="center"><sub>Made by <a href="https://tridz.com">Tridz Technologies</a> · Adapter licensed GPL-3.0</sub></p>
