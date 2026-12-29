# Card machines and pay-by-QR

DayBox takes card payments in two ways:

- **Manual (default, works everywhere).** The cashier runs the sale on any stand-alone card machine and types the approval
  code into DayBox. Nothing to install or configure.
- **Connected.** DayBox sends the amount to the card machine (or shows a pay-by-QR code on the customer display) and records
  the answer itself. This needs a *connector* for your provider.

DayBox never sees card numbers. It sends "charge this amount" and keeps only the approval code, the reference, the terminal id and
the last four digits the provider already masked. That keeps your till out of PCI DSS card-data scope.

## Which connector for which shop

| Country | Provider | Connector | How the customer pays | Installed |
|---|---|---|---|---|
| India | Pine Labs (Plutus Smart terminals) | `pinelabs_cloud` | Card, UPI, EMI on the Pine Labs machine | Built in, off until configured |
| UAE | Network International (N-Genius) | `ngenius_link` | Scans a QR on the customer display and pays by card, Apple Pay or Google Pay | Built in, off until configured |
| Both | Any machine whose SDK is a Windows DLL or a Java JAR (Pine Labs wired, Magnati ECR, others) | `local_bridge` (example add-on) | On the card machine | On demand, as its own app |
| Both | Demo shop and tests | `fake` | Simulated | Built in |

Why N-Genius uses a QR rather than the N-Genius terminal: Network International does not publish an API for sending an amount
to its physical POS terminals. Its developer docs cover N-Genius Online (payment links, orders, refunds) and treat the terminal
as a stand-alone device, with integration specs available only through the account team. When your account manager gives you
the terminal (ECR) spec, it becomes one more connector next to `ngenius_link`. Until then, a shop can use the N-Genius terminal
in manual mode and pay-by-QR side by side.

## Turn on a connector

Connectors are set per site, or per POS Profile when stores use different providers. Run on the ERPNext server:

**Pine Labs (India).** Pine Labs gives you the merchant id, security token and store POS code when they enable cloud
integration; register each till's id with them as its IMEI.

```sh
bench --site shop.example set-config -p daybox_card_terminal '{
  "connector": "pinelabs_cloud",
  "base_url": "https://www.plutuscloudserviceuat.in:8201",
  "merchant_id": "1234", "security_token": "<from Pine Labs>",
  "store_pos_code": "MP123015", "imei": "<till id registered with Pine Labs>",
  "allowed_payment_mode": "1", "auto_cancel_minutes": 5
}'
```

`allowed_payment_mode`: `0` all modes enabled on the machine, `1` card, `10` UPI, `20` bank EMI, `6` brand EMI, or several
joined with `|` (for example `1|10`). The URL above is Pine Labs' test (UAT) server; use the live URL from your onboarding pack.
The pack also lists the endpoint paths. If they differ from the defaults, set `upload_path`, `status_path` and `cancel_path`.

**N-Genius (UAE).** In the N-Genius portal, create a service account API key and note the outlet reference.

```sh
bench --site shop.example set-config -p daybox_card_terminal '{
  "connector": "ngenius_link",
  "base_url": "https://api-gateway.sandbox.ngenius-payments.com",
  "api_key": "<service account key>", "outlet_ref": "<outlet reference>"
}'
```

The sandbox URL is public; the live gateway URL comes with your live account.

**Different providers per store:**

```json
{"profiles": {
  "Dubai Mall": {"connector": "ngenius_link", "base_url": "...", "api_key": "...", "outlet_ref": "..."},
  "Kochi Lulu": {"connector": "pinelabs_cloud", "base_url": "...", "merchant_id": "...", "security_token": "...", "store_pos_code": "..."}
}}
```

A profile not listed stays manual.

## Add a provider on demand

Only the connectors a shop uses get installed. A provider that is not built in comes as a small Frappe app that depends on
`daybox_adapter` and adds one line to its `hooks.py`:

```python
daybox_terminal_connectors = ["daybox_pay_geidea.connector.GeideaEcr"]
```

```sh
bench get-app <git url of the add-on>
bench --site shop.example install-app daybox_pay_geidea
```

No DayBox release and no till update are needed: the till talks to the adapter, and the adapter talks to the provider.

Vendor SDKs that only run on a Windows PC (a DLL) or need Java (a socket JAR) never go into the adapter. The add-on talks to a
small **bridge** on the shop PC that has the card machine, and only that bridge links the vendor binary. See
`examples/terminals/daybox_pay_example` for a complete add-on, the bridge protocol and a fake bridge you can run to try it.

## What happens during a payment

```
Cashier picks Card, Enter      adapter (ERPNext)                        provider
  till ── card_terminal_start ─►  attempt saved and committed first
                                  connector.start ───────────────────────► Pine Labs: bill uploaded to the terminal
                                                                           N-Genius: order made, pay link returned
  till shows "Pay on the card machine" (or the QR, also on the customer display)
  till ── payment_attempt_status (every 3 s) ─► connector.status ────────► approved / declined / cancelled / pending
  approved: the till adds a Card tender; the sale claims the attempt; the bill keeps the approval code
  Esc:      the till asks the provider to cancel and keeps checking; a card tapped anyway is still found
```

The till uses a connected machine only when the server says one is set up (`daybox_card_terminal`) **and** the till is
not in manual payment mode (`DAYBOX_PAYMENT_MODE=integrated` in `daybox.env`, the same switch as the UPI QR). Otherwise Card
asks for the approval code from the slip, as before. Needs adapter and till API level 9.

Rules every connector keeps:

- **No double charges.** Every attempt has one id, sent to the provider as its transaction number, and a retry never creates
  a second charge.
- **When the answer is lost, the result is "unknown", never "declined".** The cashier does not try the card again. A
  supervisor checks the terminal slip or the provider portal and resolves it, in the till (Ctrl+M R) or with
  `daybox-app payments resolve`. The shift cannot close while an attempt is unknown.
- **A paid amount that differs from the bill goes to review**, never straight onto the bill.
- **Cancel is only a request.** DayBox reads the status again after a cancel, because the card may have been tapped in the
  same second.

## For developers

- Contract and helpers: `daybox_adapter/terminals/base.py` (`Connector`, `Charge`, `Result`, states).
- Built-ins: `pinelabs_cloud.py`, `ngenius_link.py`, `fake.py`. Registry and config: `daybox_adapter/terminals/__init__.py`.
- Tests with recorded vendor answers, no bench needed:
  `cd daybox-adapter && python3 -m unittest daybox_adapter.terminals.test_connectors`.
- A new connector subclasses `Connector`. It sets `name`, `required` and `secret_keys`, and implements `start`, `status` and
  `cancel`. It returns `unknown` for any transport error after a send, and keeps only the evidence keys allowed in `base.py`.

## Status of this feature

Done, in both halves:

- Adapter (API level 9): `card_terminal_start`, `card_terminal_cancel`, `payment_attempt_status` asking the connector,
  `bootstrap.settings.card_terminal`, the sale claiming the attempt and keeping the approval code. Tests:
  `test_card_terminal` (on a site) and `terminals/test_connectors.py` (no site needed).
- Till: Card sends the amount once (replays keep the same key), waits on the UPI QR beat and deadline, shows the
  provider's words or the pay-by-QR on the till and the customer display, cancels at the machine on Esc and keeps
  checking, and takes an approval as a Card tender. Tests: `daybox-ui/tests/card_terminal.rs`.
- Providers: Pine Labs cloud (India), N-Genius pay-by-QR (UAE), the demo machine, and on-demand add-ons.

- Refunds: a return of a connected card sale sends the refund back through the provider after the return is saved, with
  no slip reference to type. Pine Labs: a linked refund (`TxnType` 3 naming the sale), which the cashier completes on the
  terminal; the server checks it every minute. N-Genius: the paid order is refunded at once. The till says whether the
  money went back, is waiting on the machine, or did not go through (then the return stays saved and the card is refunded
  by hand or a supervisor resolves it).

Next:

1. Pine Labs post-back URL (guide section 8) as a faster alternative to polling.
2. Shift close: the Pine Labs batch total as the card count.
3. Certification: Pine Labs UAT sign-off, and an N-Genius sandbox run with live keys.
