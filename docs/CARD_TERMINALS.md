# Card machines and pay-by-QR

DayBox takes card payments in two ways:

- **Manual (default, works everywhere).** The cashier runs the sale on any stand-alone card machine and types the approval
  code into DayBox. Nothing to install or configure.
- **Connected.** DayBox sends the amount to the card machine (or shows a pay-by-QR code on the customer display) and records
  the answer itself. This needs a *connector* for your provider.

DayBox never sees card numbers. It sends "charge this amount" and keeps only the approval code, the reference, the terminal id and
the last four digits the provider already masked. That keeps your till out of PCI DSS card-data scope.

## Which connector for which shop

Every provider is a small package you install only where it is used (see "Install a provider on demand"). The adapter
itself ships only the demo machine.

| Region | Provider | Connector (`connector` name) | How the customer pays | Package folder |
|---|---|---|---|---|
| India | Pine Labs (Plutus Smart) | `pinelabs_cloud` | Card, UPI, EMI on the Pine Labs machine | `connectors/pinelabs` |
| India | Razorpay POS (Ezetap) | `razorpay_pos` | Card or UPI on the Razorpay device | `connectors/razorpay_pos` |
| UAE | N-Genius (Network International) | `ngenius_link` | Scans a QR, pays by card, Apple Pay or Google Pay | `connectors/ngenius_link` |
| Kenya, Tanzania, East and Southern Africa (UAE to confirm) | N-Genius / DPO Pay terminals | `ngenius_push` | Card or mobile money (M-Pesa, Airtel) on the terminal | `connectors/ngenius_push` |
| Kenya | Safaricom M-Pesa Express | `mpesa_express` | Approves a prompt on their phone (needs the customer's number on the bill) | `connectors/mpesa` |
| Saudi Arabia, UAE, Kuwait, Bahrain, Qatar, Oman, Egypt, Jordan | Tap Payments | `tap_checkout` | Scans a QR: card, mada, Apple Pay, KNET, Benefit, QPay | `connectors/tap` |
| Egypt (also KSA, UAE, Oman) | Paymob | `paymob_checkout` | Scans a QR: card or wallet | `connectors/paymob` |
| Indonesia | Xendit QRIS | `xendit_qris` | Scans a QRIS code with any banking or wallet app | `connectors/xendit_qris` |
| UK and EU (and 40+ countries) | Stripe Terminal | `stripe_terminal` | Card on a Stripe smart reader | `connectors/stripe_terminal` |
| EU, UK, UAE, Saudi Arabia and more | Adyen | `adyen_terminal` | Card on an Adyen terminal | `connectors/adyen_terminal` |
| EU, UK | Viva.com | `viva_terminal` | Card on a Viva terminal or Viva's tap-on-phone app | `connectors/viva` |
| UK, EU | SumUp | `sumup_reader` | Card on a SumUp Solo reader | `connectors/sumup` |
| Anywhere | Any machine with only a DLL or JAR SDK (Geidea ECR, Magnati, Pine Labs wired) | your add-on | On the card machine, through a small bridge on the shop PC | `examples/terminals/daybox_pay_example` |
| Demo shop, tests | Simulated | `fake` | Simulated | built in |

Not built yet, and why:

- **Geidea** (Saudi Arabia, UAE, Egypt): its terminal (ECR) protocol and Web ECR service are issued with the merchant account,
  not published. Use the bridge add-on with Geidea's Windows service once you have the spec.
- **N-Genius terminals in the UAE**: Network publishes no terminal API for UAE merchants. `ngenius_push` speaks Network's
  terminal push API, live for DPO Pay in Africa; ask the account manager whether a UAE terminal can be enabled for it.
  Until then use `ngenius_link` (pay by QR) or the manual approval code.
- **Nearpay** (Saudi Arabia): a phone-as-terminal SDK for Android; there is no server API that pushes an amount to a terminal.
- **Qatar and Oman banks** (QNB, Commercial Bank, Bank Muscat terminals): no public terminal API. Tap covers QPay and cards by
  QR; Paymob covers Oman.

## Turn on a connector

Connectors are set per site, or per POS Profile when stores use different providers. Run on the ERPNext server:

Install the provider's package first (next section). Examples for two; every package's README has its own keys.

**Pine Labs (India).** Pine Labs gives you the merchant id, security token, and store and client ids (or the store POS
code) when they enable cloud integration. The Plutus hosts answer only from India: a server elsewhere sets `base_url` to a
proxy in India.

```sh
bench --site shop.example set-config -p daybox_card_terminal '{
  "connector": "pinelabs_cloud", "test_mode": true,
  "merchant_id": "1234", "security_token": "<from Pine Labs>",
  "store_id": "<store id>", "client_id": "<client id>",
  "allowed_payment_mode": "1", "auto_cancel_minutes": 10
}'
```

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

## Install a provider on demand

Install only the connector the shop uses, into the bench's Python, straight from this repository:

```sh
cd ~/frappe-bench
./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<release tag>#subdirectory=connectors/stripe_terminal"
bench restart
bench --site shop.example set-config -p daybox_card_terminal '{"connector": "stripe_terminal", "secret_key": "sk_...", "reader": "tmr_..."}'
```

The package announces itself (Python entry point `daybox.terminal_connectors`), so nothing else is configured. A connector
that is named in the site config but not installed shows as "not installed" in the till's setup and Card stays manual.
Each package's README lists its site config keys.

Two other ways to add one: a Frappe app that declares `daybox_terminal_connectors = ["my_app.connector.MyConnector"]` in its
`hooks.py` (see `examples/terminals/daybox_pay_example`, which also shows the bridge for DLL or JAR SDKs), or the site key
`daybox_terminal_connector_paths` for development.

## Write a connector

Every provider follows one standard, so they behave the same at the till and are reviewed the same way:

1. `python3 connectors/new_connector.py <folder> <module> <Class> <name> "<summary>"` writes the package: the entry point,
   a connector skeleton on the shared helpers, a README and a test file wired to the conformance suite.
2. Fill in `start` and `status` (and `cancel`, `refund`, `refund_status` when the provider has them) using the shared helpers in
   `daybox_adapter/terminals/base.py`: `call` (a 5xx is a transport error), `basic_token` with `TokenCache` (sign-in),
   `numeric_currency`, `decimal_amount`, `masked`, `stable_id`.
3. Record the provider's answers in the tests and fill in the conformance fixtures (`SIGN_IN`, `STATUS_PREFIX`, `APPROVED`).
4. `bash connectors/run_tests.sh` runs every package alone, as it is installed.

The conformance suite (`daybox_adapter/terminals/conformance.py`) checks the rules that keep money safe: missing config is
refused, secrets never appear, a lost start or status is never "declined", an approval keeps only the last four card digits,
a cancel never decides the payment, and a lost refund is never "declined".

Building a connector for another provider: `CARD_TERMINAL_SDK.md` (contract versions, the money rules, the conformance kit and a
copy-and-edit template).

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

- Contract and helpers: `daybox_adapter/terminals/base.py` (`Connector`, `Charge`, `Result`, states, helpers).
- Registry (entry points, hooks, site paths) and config: `daybox_adapter/terminals/__init__.py`. Demo machine: `fake.py`.
- Connector packages: `connectors/<name>`; conformance suite: `daybox_adapter/terminals/conformance.py`.
- Tests with recorded vendor answers, no bench needed: `bash connectors/run_tests.sh` (every package) and
  `python3 -m unittest daybox_adapter.terminals.test_connectors` (registry and demo machine).

## Status of this feature

Done, in both halves:

- Adapter (API level 9): `card_terminal_start`, `card_terminal_cancel`, `payment_attempt_status` asking the connector,
  `bootstrap.settings.card_terminal`, the sale claiming the attempt and keeping the approval code. Tests:
  `test_card_terminal` (on a site) and `terminals/test_connectors.py` (no site needed).
- Till: Card sends the amount once (replays keep the same key), waits on the UPI QR beat and deadline, shows the
  provider's words or the pay-by-QR on the till and the customer display, cancels at the machine on Esc and keeps
  checking, and takes an approval as a Card tender. Tests: `daybox-ui/tests/card_terminal.rs`.
- Providers: twelve on-demand packages (table at the top), each passing the conformance suite, plus the demo machine.
  End to end on a site through the adapter: Pine Labs, N-Genius pay-by-QR, Stripe Terminal and Tap; the rest by their
  package tests with recorded answers.

- Refunds: a return of a connected card sale sends the refund back through the provider after the return is saved, with
  no slip reference to type. Pine Labs: a linked refund (`TxnType` 3 naming the sale), which the cashier completes on the
  terminal; the server checks it every minute. N-Genius: the paid order is refunded at once. The till says whether the
  money went back, is waiting on the machine, or did not go through (then the return stays saved and the card is refunded
  by hand or a supervisor resolves it).

Next:

1. Pine Labs post-back URL (guide section 8): the adapter side is built (`card_terminal_webhook`, signed, confirmed with a status
   read) and the connector shape is UNVERIFIED until a UAT run (see `CARD_TERMINAL_SDK.md`).
2. Shift close: the Pine Labs batch total as the card count: `card_terminal_batch_total` and the connector call are built
   (UNVERIFIED call shape); the till does not ask for it yet.
3. A first live run per provider with its test keys (Stripe's simulated reader and Xendit's payment simulation need no
   hardware), then the provider's certification where it has one (Pine Labs UAT sign-off).
