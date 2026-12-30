# Razorpay POS (Ezetap devices), India

DayBox card terminal connector `razorpay_pos`. Install it only on the benches that use it:

```sh
cd ~/frappe-bench
./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<release tag>#subdirectory=connectors/razorpay_pos"
bench restart
bench --site <site> set-config -p daybox_card_terminal '{"connector": "razorpay_pos", ...}'
```

The site configuration keys are in the module's docstring. Tests (no site needed):
`PYTHONPATH=../..:. python3 -m unittest discover -s tests`.
