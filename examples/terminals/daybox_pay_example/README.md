# daybox_pay_example: an on-demand card-terminal add-on

This is a complete, minimal example of how a card machine that is not built into DayBox gets added to one shop without a
new DayBox release. It is a normal Frappe app that depends on `daybox_adapter` and registers one connector.

```sh
cd ~/frappe-bench
bench get-app /path/to/daybox_adapter/examples/terminals/daybox_pay_example
bench --site shop.example install-app daybox_pay_example
bench --site shop.example set-config -p daybox_card_terminal \
  '{"connector": "local_bridge", "bridge_url": "http://192.168.1.20:8765", "bridge_key": "<generate one>"}'
```

To try it with no card machine, run the fake bridge on any machine the server can reach: `python3 bridge_fake.py 8765 <key>`.

To build a real one, copy this folder, rename it (`daybox_pay_<vendor>`), and either:

- talk to the vendor's cloud API directly from `connector.py` (like the built-in `pinelabs_cloud`), or
- keep `connector.py` as it is and write the bridge around the vendor's DLL or JAR, so the vendor binary lives only on the
  shop PC that has the card machine.

Run the contract tests in `daybox_adapter/terminals/test_connectors.py` against your connector with a recorded transport
before using it in a shop.
