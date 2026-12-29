#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Run every connector package's tests (each package alone, as it is installed alone). Exit 1 when any fails.
cd "$(dirname "$0")" || exit 2
fail=0
for d in */; do
  d=${d%/}; [ -d "$d/tests" ] || continue
  out=$(cd "$d" && PYTHONPATH=../..:. python3 -m unittest discover -s tests 2>&1 | tail -3)
  if echo "$out" | grep -q "^OK"; then echo "PASS  $d  $(echo "$out" | grep -o 'Ran [0-9]* tests')"; else echo "FAIL  $d"; echo "$out"; fail=1; fi
done
exit $fail
