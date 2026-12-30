# DayBox extensions

DayBox is a general-purpose till. Anything tied to one provider ships as a small **extension** you install only on the
sites that use it, so the core stays light. Each one is a Python package in [`connectors/`](../connectors) and installs
straight from this repository:

```sh
cd ~/frappe-bench
./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<release tag>#subdirectory=connectors/<folder>"
bench restart
```

Then set the provider's keys in the site config ([how](CARD_TERMINALS.md#turn-on-a-connector)).

🧪 marks a **beta** extension: it passes the conformance suite with the provider's recorded answers, but it has not yet
run live against a real merchant account. Try it on a test site first and tell us how it went.

## Card machines and pay-by-QR

| Provider | Region | How the customer pays | Folder | Status |
|---|---|---|---|---|
| Pine Labs (Plutus Smart) | India | Card, UPI, EMI on the Pine Labs machine | `pinelabs` | 🧪 Beta, tested end to end on a site |
| Razorpay POS (Ezetap) | India | Card or UPI on the Razorpay device | `razorpay_pos` | 🧪 Beta |
| N-Genius pay-by-QR | UAE | Scans a QR: card, Apple Pay, Google Pay | `ngenius_link` | 🧪 Beta, tested end to end on a site |
| N-Genius / DPO Pay terminals | East and Southern Africa | Card or mobile money on the terminal | `ngenius_push` | 🧪 Beta |
| Safaricom M-Pesa Express | Kenya | Approves a prompt on their phone | `mpesa` | 🧪 Beta |
| Tap Payments | GCC, Egypt, Jordan | Scans a QR: card, mada, Apple Pay, KNET, Benefit | `tap` | 🧪 Beta, tested end to end on a site |
| Paymob | Egypt, KSA, UAE, Oman | Scans a QR: card or wallet | `paymob` | 🧪 Beta |
| Xendit QRIS | Indonesia | Scans a QRIS code with any bank or wallet app | `xendit_qris` | 🧪 Beta |
| Stripe Terminal | UK, EU and 40+ countries | Card on a Stripe smart reader | `stripe_terminal` | 🧪 Beta, tested end to end on a site |
| Adyen | EU, UK, UAE, KSA and more | Card on an Adyen terminal | `adyen_terminal` | 🧪 Beta |
| Viva.com | EU, UK | Card on a Viva terminal or tap-on-phone | `viva` | 🧪 Beta |
| SumUp | UK, EU | Card on a SumUp Solo reader | `sumup` | 🧪 Beta |
| Your machine | Anywhere | Any terminal with only a DLL or JAR SDK, through a small bridge on the shop PC | [`daybox_pay_example`](../examples/terminals/daybox_pay_example) | Template |

Without an extension, Card still works everywhere: the cashier keys the amount on any card machine and types the
approval code.

## Add your own

An extension is one class with `start` and `status` (plus `cancel` and `refund` when the provider has them). A generator
writes the package, its README and tests in one command, and the conformance suite checks the rules that keep money
safe. See [Write a connector](CARD_TERMINALS.md#write-a-connector).

Want a provider added? [Open an issue](https://github.com/tridz-dev/daybox_adapter/issues) with the provider's name and
country.
