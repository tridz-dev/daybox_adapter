# Fake provider (connector template)

A complete contract v2 connector, `fake_provider`, written against a toy REST API that is simulated in memory
(`provider.py`). Copy this folder, rename the package, replace the URLs and field names in `__init__.py` with your
provider's, and keep `tests/test_conformance.py` wired to the conformance kit. See `docs/CARD_TERMINAL_SDK.md`.

Tests (no site, no network):

```sh
PYTHONPATH=../../..:. python3 -m unittest discover -s tests
```
