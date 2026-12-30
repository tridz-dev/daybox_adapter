# Stripe Terminal, server-driven readers

DayBox card terminal connector `stripe_terminal`. Install it only on the benches that use it:

```sh
cd ~/frappe-bench
./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<release tag>#subdirectory=connectors/stripe_terminal"
bench restart
bench --site <site> set-config -p daybox_card_terminal '{"connector": "stripe_terminal", ...}'
```

The site configuration keys are in the module's docstring. Tests (no site needed):
`PYTHONPATH=../..:. python3 -m unittest discover -s tests`.
