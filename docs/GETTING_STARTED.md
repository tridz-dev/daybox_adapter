# Getting started with DayBox

This guide is for a store owner or ERPNext administrator with an ERPNext v16 site. It takes you from an empty till to your first closed shift.

DayBox 0.9.0-beta.1 is a beta. Try it on a test or training site first.

The screenshots show sample data. Your names, prices, currency and version numbers will differ.

## 1. What DayBox is

- A point of sale till app for macOS.
- It talks to your ERPNext site through the `daybox_adapter` app, which you install on the site.
- Sales are normal ERPNext Sales Invoices. Shifts are normal POS Opening and Closing Entries.
- It works online only. If the till cannot reach ERPNext, it cannot take payments or close a shift.

Things to know before you start:

- One currency. The screens are in English.
- There is no card terminal integration. You key the amount on your card machine and type the approval code into the till.
- You cannot return a sale without the original bill.

## 2. Install the adapter on your ERPNext site

You need:

- Frappe v16 and ERPNext v16, on MariaDB.
- Command line access to the bench.
- On Frappe Cloud, a private bench. Custom apps cannot be added to shared benches.

Back up your site first. Then, from the bench folder:

1. Get the app:

   ```
   bench get-app https://github.com/tridz-dev/daybox_adapter
   ```

2. Install it on your site and migrate:

   ```
   bench --site <site> install-app daybox_adapter
   bench --site <site> migrate
   ```

3. Turn on the scheduler and turn off developer mode. With developer mode on, typed PINs can end up in the Error Log.

   ```
   bench --site <site> enable-scheduler
   bench --site <site> set-config developer_mode 0
   ```

   Also check that `developer_mode` is not set in `common_site_config.json`.

4. Restart:

   ```
   bench restart
   ```

5. Check the adapter. Sign in to your site as an administrator, then open:

   ```
   https://<your-site>/api/method/daybox_adapter.api.session.health
   ```

   Look for `"ok": true`, `"api_level": 7` and `"adapter_version": "0.9.0-beta.1"`. As an administrator you also see `config_warnings`. Fix anything listed there.

   If `ok` is false, run `bench --site <site> migrate` again and restart.

Your site must use HTTPS with a trusted certificate.

## 3. Prepare ERPNext

### 3.1 POS Settings

Set **Invoice Type** to **Sales Invoice**. DayBox does not work with POS Invoice mode.

### 3.2 Modes of Payment

| Mode of Payment | Type |
|---|---|
| Cash | Cash |
| Card | Bank |
| UPI (only if you take it) | Phone |

Do not set UPI to type Bank. It would be treated as a card.

Give each mode a default account for your company. Use separate accounts for cash, card and UPI.

### 3.3 POS Profile

Make one POS Profile for each till.

1. Set the company, warehouse, price list, walk-in customer, tax template, write-off account and cost center.
2. Add the payment methods. Make Cash the default.
3. Turn on **Update Stock**.
4. Give the profile its own Sales Invoice series. First add the series to the Sales Invoice naming series (in **Document Naming Settings**). Then enter it in the profile's **DayBox Naming Series** field. A shift will not open without it.
5. Under **Applicable for Users**, add every cashier and supervisor. If nobody is listed, nobody can sell.

Every item you sell needs a price in the profile's price list and stock in its warehouse.

### 3.4 Users and roles

Make one ERPNext user for each person. Do not share users.

| Person | Role |
|---|---|
| Cashier | DayBox Cashier |
| Supervisor | DayBox Supervisor |
| Whoever sets up tills | DayBox Enroller (or System Manager) |

- A user with the System Manager role cannot sign in as a cashier or supervisor.
- The person who sets up tills needs a password. Two-factor sign-in does not work on the till's setup screen.
- You need at least one supervisor besides the cashier. By default every cash in or out, and every refund above 500.00, needs a second person to approve it.

### 3.5 PINs

Cashiers and supervisors sign in with their ERPNext username and a PIN. A PIN is 6 to 8 digits. Repeated digits, counting runs such as 123456, and other common patterns are refused.

There is no desk screen for PINs yet. Set each one from the bench console:

```
bench --site <site> console
```

```
from getpass import getpass
from daybox_adapter.api.identity import set_pin
set_pin("cashier@example.com", getpass("PIN: "), by="Administrator")
frappe.db.commit()
```

Give each person their PIN privately. To reset a PIN, run the same commands again.

### 3.6 Optional settings

- **Cash in and out accounting:** to post a journal for cash movements, set an account: `bench --site <site> set-config daybox_cash_movement_account "<Account name>"`, then `bench restart`. Without it, no journal is posted.
- **Discount and approval limits:** set them per store in the POS Profile's **DayBox Limits** field (JSON). By default a cashier can discount up to 10 percent.

## 4. Install the till on macOS

You need macOS 11 or later (Apple silicon or Intel).

1. Open the [Releases page](https://github.com/tridz-dev/daybox_adapter/releases).
2. Download `DayBox-0.9.0-beta.1-universal.dmg` (or the `.pkg`).
3. Open the dmg and drag **DayBox** to **Applications**. With the `.pkg`, run it and follow the steps.

The app is signed with an Apple Developer ID and notarized by Apple.

Before you open it, create the settings folder. Run this in Terminal while signed in as the Mac user who will run the till. It asks for an administrator password.

```
sudo install -d -m 700 -o "$USER" -g staff "/Library/Application Support/DayBox"
```

Then tell the till that you type card and UPI details by hand:

```
echo "DAYBOX_PAYMENT_MODE=manual" >> "/Library/Application Support/DayBox/daybox.env"
chmod 600 "/Library/Application Support/DayBox/daybox.env"
```

## 5. First run

### 5.1 Set up the till

Open DayBox. A new till opens the setup wizard.

1. Enter your site address, for example `https://erp.myshop.com`. Leave **Site** empty unless you were told otherwise.

   ![Setup step 1: server address](images/01-setup-server.png)

2. Sign in with a user who has the DayBox Enroller or System Manager role. The password is not saved.

   ![Setup step 2: manager sign-in](images/02-setup-manager-sign-in.png)

3. Choose the POS Profile for this counter. Give the till a unique terminal id, such as `T1`. Leave **Till PIN** empty. Press **Enter** to save and test.

   ![Setup step 3: choose the counter](images/03-setup-counter.png)

4. Wait for the connection test. Every line should say PASS.

   ![Setup step 4: connection test](images/04-setup-connection-test.png)

5. The last step tests hardware. You can skip devices you do not have.

The till now has its own key, stored in the macOS keychain. In ERPNext you will see a **DayBox Terminal** record for it.

### 5.2 Sign in

Type your username and press **Enter**. Type your PIN and press **Enter**.

![Cashier sign-in](images/05-cashier-sign-in.png)

### 5.3 Open a shift

Count the cash float in the drawer. Type the amount and press **Enter**. If your store uses an opening checklist, tick it.

![Open shift](images/06-open-shift.png)

### 5.4 Make your first sale

1. Scan an item, or press **F2** and search for it.
2. Press **F10** to pay.

   ![Sale screen](images/07-sale.png)

3. Choose the payment type:
   - **Cash** (**Ctrl+1**): type the amount received and press **Enter**. Give the change shown.
   - **Card** (**Ctrl+2**): press **Enter**, then key the same amount on the card machine. After it says approved, type the approval code from the slip and press **Enter**. Never type the card number.
   - **UPI** (**Ctrl+3**): type the amount and press **Enter**. After the customer's app shows success, type the transaction ID and press **Enter**.

   ![Payment screen](images/08-payment.png)

4. Check the result, then press **Enter** for the next bill. **Ctrl+P** reprints the receipt.

   ![Sale complete](images/09-sale-done.png)

If the till says "Checking with ERPNext", or a receipt does not print, **do not ring the sale again**. Press **F9** to check, or **Ctrl+P** to reprint.

The red TRAINING banner in some screenshots appears only when a till is marked as training.

### 5.5 Close the shift

1. Finish or recall any held bills (**F6** shows them).
2. Press **Ctrl+M**, then **C**.
3. Count the drawer and type the total. The expected amount is not shown until you have counted.
4. If you took card or UPI payments, type the card machine's batch total and the UPI statement total when asked.
5. Press **Enter** and follow the steps. If the amounts do not match, a supervisor picks a reason and enters their PIN.

![Close shift](images/10-close-shift.png)

### 5.6 Useful keys

| Key | What it does |
|---|---|
| Ctrl+K | Find any command |
| Ctrl+M | Menu (then **?** for the key list) |
| Ctrl+L | Lock the till |
| F4 | Add a customer |
| Ctrl+H | Hold the bill |
| F6 | Recall held bills |
| F7 / F8 | Line discount / bill discount |
| Ctrl+B | Find a bill (then **Ctrl+U** to return it) |
| Esc | Back or cancel |

The till locks itself after 3 minutes without use. Your PIN unlocks it and your bill is still there.

## 6. Using DayBox next to ERPNext's own POS

You can use both on one site.

- **POS Settings** must stay on **Sales Invoice**. This applies to the whole site, including any other POS app.
- Use different POS Profiles if both run at the same time. A profile can have only one open shift.
- A person can have only one open shift on the whole site, in either app. Close one before opening the other.
- To move a counter to DayBox, close its ERPNext POS shift first. To move back, close the DayBox shift first.

## 7. Troubleshooting

### Test the connection

Run this in Terminal:

```
/Applications/DayBox.app/Contents/MacOS/daybox-app config test
```

It checks the address, secure connection, adapter version, till key and POS Profile. The POS Profile check is skipped until a cashier has signed in.

To see the settings the till is using:

```
/Applications/DayBox.app/Contents/MacOS/daybox-app config show --origin
```

### Common problems

| What you see | What to do |
|---|---|
| Setup says the sign-in failed | Check the password. Two-factor accounts are not supported. After 5 failed tries, wait 15 minutes. |
| "This account cannot enrol tills" | Give the user the DayBox Enroller role. |
| Setup cannot save the settings | Create the settings folder as in section 4. |
| The server name does not resolve, or the connection fails | Check the address and the internet connection. |
| Certificate error | Use HTTPS with a certificate the Mac trusts. |
| The key is refused | Run setup again to issue a new key. |
| POS Profile permission problem | Add the user under **Applicable for Users** on the POS Profile. |
| Adapter too old or too new | Update the adapter or the till so the versions match. |
| Sales are refused with an invoice mode error | Set POS Settings to **Sales Invoice**. |
| The shift will not open: already open | Close the open shift for that profile or person, in DayBox or in ERPNext. |
| The shift will not open: naming series | Set **DayBox Naming Series** on the POS Profile. |
| Sign-in is refused | Check the username and PIN, the DayBox role, and that the user does not have System Manager. Reset the PIN if needed. |
| "Cannot reach ERPNext" | Wait and retry. You cannot take payments until the connection is back. |
| You changed a `daybox_` setting and nothing happened | Run `bench restart`. |

### Get help

Open an issue at [github.com/tridz-dev/daybox_adapter/issues](https://github.com/tridz-dev/daybox_adapter/issues).

Include the DayBox version, your ERPNext version and the message you see. Issues are public: never post PINs, passwords, API keys, customer data or your site address.
