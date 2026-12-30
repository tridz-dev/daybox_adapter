# M-Pesa Express STK push (Safaricom, Kenya)

DayBox card terminal connector `mpesa_express`. Install it only on the benches that use it:

```sh
cd ~/frappe-bench
./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<release tag>#subdirectory=connectors/mpesa"
bench restart
bench --site <site> set-config -p daybox_card_terminal '{"connector": "mpesa_express", ...}'
```

The site configuration keys are in the module's docstring. Tests (no site needed):
`PYTHONPATH=../..:. python3 -m unittest discover -s tests`.
