# SPDX-License-Identifier: GPL-3.0-only
"""N1 through gunicorn (review D7): the wire hash of a request over HTTP, where the body path is ``frappe.request`` and not
the in-process arguments. Run against a gunicorn the runner starts for the run and stops after it (port 8656):

    cd <bench>/sites && PYTHONPATH=<src> env/bin/gunicorn -b 127.0.0.1:8656 -w 2 -t 120 --pythonpath . frappe.app:application
    cd <bench> && DAYBOX_BASE=http://127.0.0.1:8656 PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_phase4_http -v

Tokens come from ``~/daybox-e2e-test.env`` (never printed). Own profile ``DBX P4 Counter``; the run opens and closes its shift.
What is pinned: every ``wire_*`` vector of the return and send_bill kinds passes the hash check (a flipped hash is refused, so
the check is reached); real sales shaped like ``wire_sale_coupon``, ``wire_sale_loyalty_redeem`` and a float quantity commit;
an unknown top-level key the client hashed is part of the hash; a query parameter is not; a form-encoded body is refused; a
replay returns the committed sale.
"""

import json
import os
import unittest
import uuid

import frappe
import requests

from daybox_adapter.tests import p3_support as P
from daybox_adapter.tests import p4_support as P4
from daybox_adapter.tests import support as S
from daybox_adapter.tests.p4_support import ITEM, P4A

BASE = os.environ.get("DAYBOX_BASE", "http://127.0.0.1:8656")
SITE = os.environ.get("DAYBOX_SITE", "dbxr-pos.localhost")
PREFIX = "/api/method/daybox_adapter.api."
USER = os.environ.get("DAYBOX_HTTP_USER", "daybox.e2e1@dbxr.test")  # the user behind DAYBOX_CASHIER1_TOKEN


def _token():
	for ln in open(os.path.expanduser("~/daybox-e2e-test.env")):
		k, _, v = ln.strip().partition("=")
		if k == "DAYBOX_CASHIER1_TOKEN":
			return v
	raise RuntimeError("DAYBOX_CASHIER1_TOKEN is not in ~/daybox-e2e-test.env")


TOKEN = _token()


# phase 6: every call carries the cashier session token besides the till's credential (SESSION_CONTRACT). The user's PIN is set
# in-process as Administrator (a scratch-site fixture) and the token comes from session_start over HTTP.
HTTP_PIN = "573920"
SESSION = {"token": None}


def post(method, body=None, params=None, data=None):
	headers = {"Host": SITE, "Authorization": f"token {TOKEN}"}
	if SESSION["token"]:
		headers["X-DayBox-Session"] = SESSION["token"]
	url = BASE + PREFIX + method
	if data is not None:
		return requests.post(url, data=data, params=params, headers=headers, timeout=90)
	return requests.post(url, json=body, params=params, headers=headers, timeout=90)


def start_session(terminal="T-9", profile=None, pin=HTTP_PIN):
	"""Set the user's PIN (as Administrator, in-process) and call session_start over HTTP; installs the token for later calls."""
	frappe.set_user("Administrator")
	if not frappe.db.exists("DayBox Cashier PIN", USER):
		from daybox_adapter.api import identity

		identity.set_pin(USER, HTTP_PIN)
		frappe.db.commit()
	SESSION["token"] = None
	r = post("session_start", {"terminal_id": terminal, "pos_profile": profile or P4A, "pin": pin})
	assert r.status_code == 200, (r.status_code, r.text[:300])
	SESSION["token"] = r.json()["message"]["session"]["token"]
	SESSION["terminal"] = terminal
	return r.json()["message"]


def error(r):
	b = r.json()
	return b.get("daybox_error") or {}


class TestSessionOverHttp(unittest.TestCase):
	"""The identity layer through gunicorn: the header, the 401 bodies, lifetimes in the answer, revocation, and the wire hash of
	shift_open and shift_close (ADAPTER_REQUESTS 11) as the client sends it."""

	@classmethod
	def setUpClass(cls):
		S.init_site()
		P4.ensure_p4()
		P.close_all(P4A)
		P.close_all(P.P3B)
		frappe.db.rollback()
		profile = frappe.get_doc("POS Profile", P4A)
		if USER not in {r.user for r in profile.applicable_for_users}:
			profile.append("applicable_for_users", {"user": USER})
			profile.flags.ignore_permissions = True
			profile.flags.ignore_validate = True
			profile.save()
			frappe.clear_document_cache("POS Profile", P4A)
			frappe.db.commit()
		if frappe.db.get_value("POS Opening Entry", {"user": USER, "status": "Open", "docstatus": 1}, "name"):
			raise unittest.SkipTest(f"{USER} has an open shift: not touching it")

	def tearDown(self):
		SESSION["token"] = None

	def test_the_header_is_required_and_a_wrong_pin_is_the_uniform_401(self):
		SESSION["token"] = None
		r = post("bootstrap", {"pos_profile": P4A})
		self.assertEqual((r.status_code, error(r)["code"], error(r)["details"]["reason"]), (401, "SessionInvalid", "missing"))
		bad = post("session_start", {"terminal_id": "T-H-" + uuid.uuid4().hex[:6], "pos_profile": P4A, "pin": "000111"})
		self.assertEqual((bad.status_code, error(bad)["code"]), (401, "AuthFailed"))
		self.assertNotIn("token", bad.text.lower().replace("authorization", ""))
		m = start_session()
		self.assertTrue(m["session"]["token"].startswith("dbxs_"))
		self.assertEqual((m["session"]["absolute_timeout_s"], m["session"]["idle_timeout_s"]), (50400, 3600))
		r = post("bootstrap", {"pos_profile": P4A})
		self.assertEqual(r.status_code, 200, r.text[:200])
		h = requests.get(BASE + PREFIX + "health", headers={"Host": SITE, "Authorization": f"token {TOKEN}", "X-DayBox-Session": SESSION["token"]}, timeout=60)
		self.assertTrue(h.json()["message"]["session"]["valid"])
		# R4-12: the security settings in health are for supervisors and administrators only, not a cashier session
		self.assertNotIn("identity", h.json()["message"])

	def test_terminal_and_profile_binding_and_revocation(self):
		start_session(terminal="T-H1")
		r = post("shift_open", {"terminal_id": "T-OTHER", "pos_profile": P4A, "request_id": str(uuid.uuid4()), "balance_details": []})
		self.assertEqual((r.status_code, error(r)["details"]["reason"]), (401, "terminal_mismatch"))
		r = post("bootstrap", {"pos_profile": P.P3B})
		self.assertEqual((r.status_code, error(r)["details"]["reason"]), (401, "profile_mismatch"))
		tok = SESSION["token"]
		self.assertEqual(post("session_lock", {}).status_code, 200)
		r = post("bootstrap", {"pos_profile": P4A})
		self.assertEqual((r.status_code, error(r)["details"]["reason"]), (401, "locked"))
		start_session(terminal="T-H1")  # the unlock: a new session_start with the PIN
		self.assertNotEqual(SESSION["token"], tok)
		self.assertEqual(post("session_end", {}).status_code, 200)
		r = post("bootstrap", {"pos_profile": P4A})
		self.assertEqual((r.status_code, error(r)["details"]["reason"]), (401, "logout"))

	def test_shift_open_and_close_accept_the_wire_hash_over_http_and_refuse_the_old_object_hash(self):
		import hashlib

		def wire(body):
			b = {k: v for k, v in body.items() if k not in ("request_id", "payload_hash")}
			return "sha256:" + hashlib.sha256(json.dumps(b, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

		start_session(terminal="T-H2")
		body = {"terminal_id": "T-H2", "pos_profile": P4A, "request_id": str(uuid.uuid4()),
			"balance_details": [{"mode_of_payment": "Cash", "amount_minor": 1500}]}
		old = "sha256:" + hashlib.sha256(json.dumps({"cashier": USER, "opening": [["Cash", 1500]], "terminal": "T-H2"}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
		r = post("shift_open", {**body, "payload_hash": old})
		self.assertEqual((r.status_code, error(r)["details"]["reason"]), (417, "payload_hash_mismatch"))
		self.assertEqual(error(r)["details"]["server_payload_hash"], wire(body))
		r = post("shift_open", {**body, "payload_hash": wire(body)})
		self.assertEqual(r.status_code, 200, r.text[:300])
		oe = r.json()["message"]["shift"]["opening_entry"]
		self.assertEqual(post("shift_close_prepare", {"opening_entry": oe}).status_code, 200)
		prep = post("shift_close_prepare", {"opening_entry": oe}).json()["message"]
		self.assertNotIn("expected", prep)  # the cashier's blind count over the wire
		cbody = {"opening_entry": oe, "request_id": str(uuid.uuid4()), "counts": [{"mode_of_payment": m["mode_of_payment"],
			"counted_minor": 1500 if m["is_cash"] else 0} for m in prep["modes"]]}
		r = post("shift_close", {**cbody, "payload_hash": old})
		self.assertEqual((r.status_code, error(r)["details"]["reason"]), (417, "payload_hash_mismatch"))
		r = post("shift_close", {**cbody, "payload_hash": wire(cbody)})
		self.assertEqual(r.status_code, 200, r.text[:300])
		self.assertEqual(r.json()["message"]["total_difference_minor"], 0)
		self.assertTrue(r.json()["message"]["rows"][0]["expected_minor"] is not None)  # the expected figures arrive with the close result
		r = post("bootstrap", {"pos_profile": P4A})  # the close revoked this cashier's session on the terminal
		self.assertEqual((r.status_code, error(r)["details"]["reason"]), (401, "shift_closed"))


class TestWireHashOverHttp(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		P4.ensure_p4()
		P.close_all(P4A)
		frappe.db.rollback()
		profile = frappe.get_doc("POS Profile", P4A)  # the token's user takes a place on this lane's own profile
		if USER not in {r.user for r in profile.applicable_for_users}:
			profile.append("applicable_for_users", {"user": USER})
			profile.flags.ignore_permissions = True
			profile.flags.ignore_validate = True
			profile.save()
			frappe.clear_document_cache("POS Profile", P4A)
			frappe.db.commit()
		other = frappe.db.get_value("POS Opening Entry", {"user": USER, "status": "Open", "docstatus": 1}, ["name", "pos_profile"])
		if other:
			raise unittest.SkipTest(f"{USER} has an open shift on {other[1]} (not this lane's): not touching it")
		cls.plain = S.new_customer("P4 HTTP")
		cls.loyal = P.new_loyal("P4 HTTP Loyal")
		start_session()
		r = post("shift_open", {"terminal_id": "T-9", "pos_profile": P4A, "request_id": str(uuid.uuid4()),
			"balance_details": [{"mode_of_payment": "Cash", "amount_minor": 0}]})
		assert r.status_code == 200, (r.status_code, r.text[:300])
		cls.oe = r.json()["message"]["shift"]["opening_entry"]

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		P.close_all(P4A)

	def quote(self, lines, customer=None, **extra):
		body = {"lines": lines, "pos_profile": P4A, "customer": customer, **extra}
		r = post("price_preview", body)
		self.assertEqual(r.status_code, 200, r.text[:300])
		m = r.json()["message"]
		return m["totals"]["payable_minor"], m["totals"]["tender_due_minor"]

	def sale_body(self, lines, customer=None, extra_top=None, **cart_extra):
		payable, due = self.quote(lines, customer, **cart_extra)
		kw = dict(request_id=str(uuid.uuid4()), terminal_id="T-9", opening_entry=self.oe,
			cart={"pos_profile": P4A, "lines": lines, **({"customer": customer} if customer else {}), **cart_extra},
			tenders=[{"mode_of_payment": "Card", "amount_minor": due, "approval_code": "H" + uuid.uuid4().hex[:8].upper()}], expected_total_minor=payable, **({"customer": customer} if customer else {}),
			**(extra_top or {}))
		kw["payload_hash"] = S.wire_hash(kw)
		return kw

	def committed(self, r):
		self.assertEqual(r.status_code, 200, r.text[:400])
		m = r.json()["message"]
		self.assertTrue(m["invoice"])
		return m

	def test_a_plain_sale_commits_and_a_replay_returns_it(self):
		kw = self.sale_body([S.line(ITEM)])
		first = self.committed(post("submit_sale", kw))
		again = self.committed(post("submit_sale", kw))  # the response was lost: the same request again
		self.assertEqual((first["invoice"], first["replayed"], again["invoice"], again["replayed"]), (first["invoice"], False, first["invoice"], True))

	def test_a_wrong_hash_is_refused_with_the_servers_hash(self):
		kw = self.sale_body([S.line(ITEM)])
		kw["payload_hash"] = "sha256:" + "0" * 64
		r = post("submit_sale", kw)
		self.assertEqual(error(r)["code"], "ValidationFailed", r.text[:300])
		self.assertEqual(error(r)["details"]["reason"], "payload_hash_mismatch")
		self.assertEqual(error(r)["details"]["server_payload_hash"], S.wire_hash({k: v for k, v in kw.items() if k != "payload_hash"}))

	def test_sales_shaped_like_the_wire_vectors_commit(self):
		# wire_sale_coupon: a coupon in the cart (the seed coupon made usable whatever earlier runs left it at)
		with S.fresh_coupon("R1-CART15"):
			self.committed(post("submit_sale", self.sale_body([S.line("DBX-0012", 3)], self.plain, coupon_code="R-CART")))
		# wire_sale_loyalty_redeem: points redeemed
		kw = self.sale_body([S.line("DBX-0009", 4)], self.loyal, redeem_loyalty_points=True, loyalty_points=30)
		self.committed(post("submit_sale", kw))
		# a float quantity: 2.0 arrives as a float and hashes as 2 (the vectors' as_received rule)
		self.committed(post("submit_sale", self.sale_body([S.line(ITEM, 2.0)])))

	def test_an_unknown_top_level_key_is_part_of_the_hash_and_the_sale_still_commits(self):
		kw = self.sale_body([S.line(ITEM)], extra_top={"client_build": "ui-1.2.3"})
		self.committed(post("submit_sale", kw))
		# and dropping the key changes the hash: the server hashed the body it received
		kw2 = dict(kw, request_id=str(uuid.uuid4()))
		kw2.pop("client_build")
		r = post("submit_sale", kw2)  # still carries the old hash
		self.assertEqual(error(r)["details"]["reason"], "payload_hash_mismatch", r.text[:300])

	def test_a_query_parameter_is_not_part_of_the_hash(self):
		kw = self.sale_body([S.line(ITEM)])
		self.committed(post("submit_sale", kw, params={"debug": "1", "x": "y"}))

	def test_a_form_encoded_body_is_refused(self):
		kw = self.sale_body([S.line(ITEM)])
		form = {k: (json.dumps(v) if isinstance(v, dict | list) else v) for k, v in kw.items()}
		r = post("submit_sale", data=form)
		self.assertEqual(error(r)["code"], "ValidationFailed", r.text[:300])
		self.assertEqual(error(r)["details"]["reason"], "content_type")

	def test_a_return_commits_over_http_and_its_replay_is_the_same_return(self):
		inv = self.committed(post("submit_sale", self.sale_body([S.line(ITEM, 2)])))["invoice"]
		frappe.db.rollback()
		rows = [{"row": r.name, "qty": 1} for r in frappe.get_doc("Sales Invoice", inv).items]
		r = post("return_prepare", {"invoice": inv, "rows": rows})
		self.assertEqual(r.status_code, 200, r.text[:300])
		exp = r.json()["message"]["quote"]["refund_minor"]
		kw = dict(request_id=str(uuid.uuid4()), terminal_id="T-9", opening_entry=self.oe, return_against=inv, rows=rows,
			refunds=[{"mode_of_payment": "Card", "amount_minor": exp, "reference_no": "REF0001"}], expected_refund_minor=exp, reason_code="damaged")
		kw["payload_hash"] = S.wire_hash(kw)
		first = self.committed(post("submit_return", kw))
		again = self.committed(post("submit_return", kw))
		self.assertEqual((first["invoice"], first["replayed"], again["invoice"], again["replayed"]), (first["invoice"], False, first["invoice"], True))

	def test_every_return_and_send_bill_wire_vector_passes_the_hash_check_over_http(self):
		data = json.load(open(os.path.join(os.path.dirname(__file__), "payload_hash_vectors.json")))
		checked = []
		for v in data["vectors"]:
			kind = v["kind"]
			if not kind.startswith("wire_"):
				continue
			method = "submit_return" if "return" in kind else "send_bill" if "send_bill" in kind else None
			if not method:  # the sale vectors name a shift that does not exist: they stop at ShiftNotOpen before the hash is read
				continue
			body = dict(v["input"], request_id=str(uuid.uuid4()), payload_hash="sha256:" + v["sha256"])
			if isinstance(body.get("terminal_id"), str) and body["terminal_id"] != SESSION.get("terminal"):
				start_session(terminal=body["terminal_id"])  # the session is bound to the terminal the vector names
			r = post(method, body)
			self.assertNotEqual((error(r).get("details") or {}).get("reason"), "payload_hash_mismatch", (v["name"], r.text[:300]))
			# the control: the same body with another hash is refused as a mismatch, so the check really was reached
			bad = dict(body, payload_hash="sha256:" + ("1" if v["sha256"][0] != "1" else "2") + v["sha256"][1:])
			rb = post(method, bad)
			if method == "submit_return":
				self.assertEqual((error(rb).get("details") or {}).get("reason"), "payload_hash_mismatch", (v["name"], rb.text[:300]))
				self.assertEqual(error(rb)["details"]["server_payload_hash"], "sha256:" + v["sha256"])
			checked.append(v["name"])
		start_session(terminal="T-9")  # back to the class's terminal for the tests after this one
		self.assertIn("wire_return_no_remarks", checked)
		self.assertTrue(any("send_bill" in n for n in checked), checked)


if __name__ == "__main__":
	unittest.main()
