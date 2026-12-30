# N-Genius pay-by-QR (Network International, UAE)

DayBox card terminal connector `ngenius_link`. Install it only on the benches that use it:

```sh
cd ~/frappe-bench
./env/bin/pip install "git+https://github.com/tridz-dev/daybox_adapter@<release tag>#subdirectory=connectors/ngenius_link"
bench restart
bench --site <site> set-config -p daybox_card_terminal '{"connector": "ngenius_link", ...}'
```

The site configuration keys are in the module's docstring. Tests (no site needed):
`PYTHONPATH=../..:. python3 -m unittest discover -s tests`.
