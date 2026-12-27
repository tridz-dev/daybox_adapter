<p align="center">
  <img src="images/cover.gif" alt="DayBox: a sale from scan to change in seconds" width="100%">
</p>

<h1 align="center">Getting started with DayBox</h1>

<p align="center">
  <b>From an ERPNext site to your first closed shift, in about 30 minutes.</b><br>
  <sub>⏱ ~30 min &nbsp;·&nbsp; 🧑‍💼 ERPNext admin &nbsp;·&nbsp; 💻 macOS 11 or later &nbsp;·&nbsp; 🧾 ERPNext v16</sub>
</p>

<p align="center">
  <a href="https://github.com/tridz-dev/daybox_adapter/releases/latest"><b>⬇ Download DayBox for Mac</b></a>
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

## Why a native till?

Browser-based POS screens carry a whole web browser with them. DayBox is a small native app, so it stays light on
older counter PCs and through a long day of sales.

| | DayBox | ERPNext POS in Chromium |
|---|---:|---:|
| Memory, ready to sell | **~150 MB** | ~500 MB |
| Memory after 50 sales | **~150 MB** (+1 MB) | ~1 GB |
| Item scanned to new total | **~20 ms** | ~100 ms |
| App capped at 256 MB and half a CPU core | **kept selling** | POS screen did not load |
| Download (Linux) | **19 MB**, no browser needed | 209 MB for Chromium |

<sub>Measured December 2026 on one Linux server with software rendering, ERPNext 16.64, 301 items, the same POS
Profile for both; memory is the total across all processes. The 256 MB test caps the app only, not the whole
computer. Numbers on your hardware will differ. Method and raw data: available on request.</sub>

## The four steps

| | Step | What you do | Time |
|:-:|---|---|:-:|
| **1** | [Prepare ERPNext](#part-1--prepare-erpnext) | Install the adapter app, add payment modes, a POS Profile and your cashiers | ~15 min |
| **2** | [Install the till](#part-2--install-the-till) | Download the Mac app and drag it to Applications | ~3 min |
| **3** | [Connect the till](#part-3--connect-the-till) | A four-screen setup links the till to your site | ~5 min |
| **4** | [Sell and close](#part-4--your-first-sale) | Open a shift, ring a sale, close the day | ~5 min |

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

In **POS Settings**, set **Invoice Type** to **Sales Invoice**. Then check the type of each **Mode of Payment**.
DayBox uses the type to know how to treat it:

| Mode of Payment | Type | |
|---|---|---|
| Cash | **Cash** | |
| Card | **Bank** | |
| UPI | **Phone** | only if you take UPI. Never *Bank*, or it is treated as a card |

Give each one a default account for your company, a separate account for each.

### 1.3 A POS Profile for each till

- [ ] Company, warehouse, price list, walk-in customer, tax template, write-off account and cost center
- [ ] Payment methods added, **Cash** as default
- [ ] **Update Stock** on
- [ ] Its own Sales Invoice series in **DayBox Naming Series** (add it to the Sales Invoice series in *Document Naming Settings* first; a shift will not open without it)
- [ ] Every cashier and supervisor under **Applicable for Users** (if nobody is listed, nobody can sell)

Every item you sell needs a price in that price list and stock in that warehouse.

### 1.4 People and roles

One ERPNext user per person, never shared.

| Person | Role |
|---|---|
| 🧑 Cashier | **DayBox Cashier** |
| 🧑‍💼 Supervisor | **DayBox Supervisor** |
| 🔧 Whoever sets up tills | **DayBox Enroller** (or System Manager) |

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

> [!IMPORTANT]
> **One-time step before the first start.** In Terminal, as the Mac user who will run the till:
>
> ```bash
> sudo install -d -m 700 -o "$USER" -g staff "/Library/Application Support/DayBox"
> echo "DAYBOX_PAYMENT_MODE=manual" >> "/Library/Application Support/DayBox/daybox.env"
> chmod 600 "/Library/Application Support/DayBox/daybox.env"
> ```
>
> This creates the settings folder and tells the till you key card and UPI amounts on your own terminal.

---

## Part 3 · Connect the till

Open DayBox. A new till starts a short setup. It takes four screens:

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="images/01-setup-server.png" alt="Setup step 1: server address"><br>
      <b>① Your site address</b><br>
      <sub>For example <code>https://erp.myshop.com</code>. Leave <i>Site</i> empty.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="images/02-setup-manager-sign-in.png" alt="Setup step 2: manager sign-in"><br>
      <b>② A manager signs in once</b><br>
      <sub>A DayBox Enroller or System Manager. The password is not kept.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="images/03-setup-counter.png" alt="Setup step 3: choose the counter"><br>
      <b>③ Pick the counter</b><br>
      <sub>Choose the POS Profile and a unique till id such as <code>T1</code>. Leave <i>Till PIN</i> empty.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="images/04-setup-connection-test.png" alt="Setup step 4: connection test"><br>
      <b>④ Connection test</b><br>
      <sub>Every line should say PASS. Then test any printer or drawer, or skip.</sub>
    </td>
  </tr>
</table>

The till now has its own key in the macOS Keychain, and ERPNext shows a **DayBox Terminal** record for it.

---

## Part 4 · Your first sale

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="images/05-cashier-sign-in.png" alt="Cashier sign-in"><br>
      <b>Sign in</b><br>
      <sub>Username <kbd>Enter</kbd>, PIN <kbd>Enter</kbd>.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="images/06-open-shift.png" alt="Open shift"><br>
      <b>Open the shift</b><br>
      <sub>Count the float in the drawer, type it, <kbd>Enter</kbd>.</sub>
    </td>
  </tr>
</table>

**Ring it up.** Scan an item, or press <kbd>F2</kbd> to search. Press <kbd>F10</kbd> to pay.

<img src="images/07-sale.png" alt="Sale screen" width="100%">

**Take the payment.**

| Pay by | Keys | What to do |
|---|---|---|
| 💵 Cash | <kbd>Ctrl</kbd>+<kbd>1</kbd> | Type the amount received, <kbd>Enter</kbd>, give the change shown |
| 💳 Card | <kbd>Ctrl</kbd>+<kbd>2</kbd> | <kbd>Enter</kbd>, key the same amount on the card machine, then type the approval code from the slip. Never the card number |
| 📱 UPI | <kbd>Ctrl</kbd>+<kbd>3</kbd> | Type the amount, <kbd>Enter</kbd>; when the customer's app shows success, type the transaction ID |

<img src="images/08-payment.png" alt="Payment screen" width="100%">

**Done.** The bill is saved in ERPNext. <kbd>Enter</kbd> starts the next one, <kbd>Ctrl</kbd>+<kbd>P</kbd> reprints.

<img src="images/09-sale-done.png" alt="Sale complete" width="100%">

> [!WARNING]
> If the till says *Checking with ERPNext*, or a receipt does not print, **don't ring the sale again**. Press
> <kbd>F9</kbd> to check, or <kbd>Ctrl</kbd>+<kbd>P</kbd> to reprint.

<sub>The red TRAINING banner appears only on tills marked as training.</sub>

### Close the day

1. Finish or recall any held bills (<kbd>F6</kbd>).
2. <kbd>Ctrl</kbd>+<kbd>M</kbd>, then <kbd>C</kbd>.
3. Count the drawer and type the total. The expected amount stays hidden until you have counted.
4. Type the card machine's batch total and the UPI statement total if asked.
5. <kbd>Enter</kbd>. If something does not match, a supervisor picks a reason and confirms with their PIN.

<img src="images/10-close-shift.png" alt="Close shift" width="100%">

🎉 **That's it.** Your first shift is closed and booked in ERPNext.

---

## Keyboard cheat sheet

| Key | Action | Key | Action |
|---|---|---|---|
| <kbd>Ctrl</kbd>+<kbd>K</kbd> | Find any command | <kbd>F4</kbd> | Add a customer |
| <kbd>Ctrl</kbd>+<kbd>M</kbd> | Menu (<kbd>?</kbd> lists keys) | <kbd>Ctrl</kbd>+<kbd>H</kbd> | Hold the bill |
| <kbd>Ctrl</kbd>+<kbd>L</kbd> | Lock the till | <kbd>F6</kbd> | Recall held bills |
| <kbd>F7</kbd> / <kbd>F8</kbd> | Line / bill discount | <kbd>Ctrl</kbd>+<kbd>B</kbd> | Find a bill (<kbd>Ctrl</kbd>+<kbd>U</kbd> to return it) |
| <kbd>F10</kbd> | Pay | <kbd>Esc</kbd> | Back or cancel |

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
- Card terminals are not connected yet: you key the amount on the terminal and type the approval code.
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
| Setup cannot save settings | Do the one-time step in [Part 2](#part-2--install-the-till) |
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
