# SPDX-License-Identifier: GPL-3.0-only
"""A fake bridge for trying the add-on without a card machine: ``python3 bridge_fake.py 8765 secret``.
A real bridge replaces ``_charge`` with the vendor DLL/JAR call; everything else stays."""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT, KEY = int(sys.argv[1] if len(sys.argv) > 1 else 8765), (sys.argv[2] if len(sys.argv) > 2 else "secret")
TXNS = {}


def _charge(ref, amount_minor):
	return {"state": "approved", "approval_code": "123456", "rrn": f"RRN{len(TXNS):06d}", "tid": "BRIDGE01", "last4": "4242"}


class H(BaseHTTPRequestHandler):
	def _send(self, code, body):
		raw = json.dumps(body).encode()
		self.send_response(code)
		self.send_header("Content-Type", "application/json")
		self.send_header("Content-Length", str(len(raw)))
		self.end_headers()
		self.wfile.write(raw)

	def _ok(self):
		if self.headers.get("X-Bridge-Key") != KEY:
			self._send(401, {"state": "unknown", "message": "bad key"})
			return False
		return True

	def do_POST(self):
		if not self._ok():
			return
		body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
		if self.path == "/sale":
			TXNS[body["ref"]] = {"state": "pending", "amount_minor": body["amount_minor"]}
			self._send(200, {"ref": body["ref"], "state": "pending"})
		elif self.path.startswith("/cancel/"):
			t = TXNS.get(self.path.split("/")[-1])
			if t and t["state"] == "pending":
				t["state"] = "cancelled"
			self._send(200, {"ok": True})
		else:
			self._send(404, {})

	def do_GET(self):
		if not self._ok():
			return
		t = TXNS.get(self.path.split("/")[-1])
		if not t:
			self._send(200, {"state": "unknown", "message": "no such ref"})
			return
		if t["state"] == "pending":
			t.update(_charge(self.path, t["amount_minor"]))
		self._send(200, t)


if __name__ == "__main__":
	HTTPServer(("127.0.0.1", PORT), H).serve_forever()
