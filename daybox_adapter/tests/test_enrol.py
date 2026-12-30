# SPDX-License-Identifier: GPL-3.0-only
"""Till-key enrolment (``daybox_adapter.api.enrol``, SETUP_CONFIG_UX_PLAN section 14), in-process on the supertester site.

    PYTHONPATH=<src> env/bin/python -m unittest daybox_adapter.tests.test_enrol

The suite creates its own manager, supervisor and till users (and terminals ``TQ<hex>``), and removes everything it made in
``tearDownClass``: users, terminals, enrolment rows, the audit rows of its users and terminals, PINs, sessions, profile rows.
"""

import hashlib
import json
import unittest
from datetime import timedelta
from types import SimpleNamespace

import frappe
from frappe.utils import add_to_date, now_datetime

from daybox_adapter.api import enrol as E
from daybox_adapter.api import identity
from daybox_adapter.api.errors import ERRORS
from daybox_adapter.tests import support as S
from daybox_adapter.tests.support import C1, PROFILE, PROFILE2, conf_override, uid

IP = "10.77.0.1"
PWD = "Zq7!mK2-enrol-test"
MGR = "daybox.enrol.mgr@dbxr.test"
NONE = "daybox.enrol.none@dbxr.test"  # a cashier with a PIN and no enroller role
SYSM = "daybox.enrol.sysmgr@dbxr.test"
SUPV = "daybox.enrol.sup@dbxr.test"
ROLEM = "daybox.enrol.role@dbxr.test"  # an enroller whose role is removed in a test
USERS = {MGR: ["DayBox Enroller"], NONE: ["DayBox Cashier"], SYSM: ["System Manager"], SUPV: ["DayBox Supervisor"], ROLEM: ["DayBox Enroller"]}
PINS = {NONE: "482913", SUPV: "739105"}
OLD_TILL_PIN = "615204"  # what a till built before the field was removed still sends
ENR, TERM, AUD = "DayBox Enrolment", "DayBox Terminal", "DayBox Audit Event"


def key_auth(api_key, secret):
	"""Frappe's own API key check (frappe.auth.validate_api_key_secret): the user it would log in, or None."""
	from frappe.auth import validate_api_key_secret

	frappe.local.login_manager = SimpleNamespace(user="Guest")
	frappe.set_user("Guest")
	try:
		validate_api_key_secret(api_key, secret)
		return frappe.session.user
	except frappe.AuthenticationError:
		return None
	finally:
		frappe.set_user("Guest")


class TestEnrol(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		S.init_site()
		S.ensure_fixtures()
		cls.tids, cls.rids, cls.secrets, cls.bodies = [], set(), set(), []
		cls._clean_users()
		for u, roles in USERS.items():
			d = frappe.get_doc({"doctype": "User", "email": u, "first_name": u.split("@")[0], "send_welcome_email": 0, "enabled": 1,
				"user_type": "System User", "new_password": PWD, "roles": [{"role": r} for r in roles]})
			d.flags.ignore_permissions = True
			d.flags.ignore_password_policy = True
			d.insert(ignore_permissions=True)
		for p in (PROFILE, PROFILE2):  # the profile lists carry the manager (to assign) and the supervisor (to approve)
			for u in (MGR, SUPV, ROLEM) if p == PROFILE else (SUPV,):
				frappe.get_doc({"doctype": "POS Profile User", "parent": p, "parenttype": "POS Profile", "parentfield": "applicable_for_users",
					"user": u}).insert(ignore_permissions=True)
			frappe.clear_document_cache("POS Profile", p)
		with conf_override(daybox_pin_iterations=2000):
			for u, pin in PINS.items():
				identity.set_pin(u, pin, by="Administrator")
		frappe.db.commit()
		cls.listed = {p: bool(frappe.db.count("POS Profile User", {"parent": p})) for p in (PROFILE, PROFILE2)}

	@classmethod
	def _till_users(cls):
		return [E._till_email(t) for t in cls.tids]

	@classmethod
	def _clean_users(cls):
		frappe.db.rollback()
		users = [*USERS, *(cls._till_users() if hasattr(cls, "tids") else []),
			*frappe.get_all("User", filters={"name": ["like", "till-tq%"]}, pluck="name")]  # also what an aborted run left
		frappe.db.sql("delete from `tabPOS Profile User` where user in %s", (users,))
		frappe.db.delete("DayBox Cashier PIN", {"user": ["in", users]})
		frappe.db.delete("DayBox Session", {"user": ["in", users]})
		if frappe.db.table_exists("Authentication Log"):
			frappe.db.delete("Authentication Log", {"user": ["in", users]})
		frappe.db.delete("Version", {"ref_doctype": "User", "docname": ["in", users]})
		for u in users:
			if frappe.db.exists("User", u):
				frappe.delete_doc("User", u, force=True, ignore_permissions=True)
			frappe.db.sql("delete from `__Auth` where doctype='User' and name=%s", (u,))
		for p in (PROFILE, PROFILE2):
			frappe.clear_document_cache("POS Profile", p)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.local.login_manager = None  # frappe's User.on_trash logs the user out through it
		cls.tids = [*cls.tids, *frappe.get_all(TERM, filters={"terminal_id": ["like", "TQ%"]}, pluck="terminal_id")]
		users = [*USERS, *cls._till_users()]
		frappe.db.delete("DayBox Parked Bill", {"terminal_id": ["in", cls.tids]})
		frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where daybox_terminal_id in %s and status='Open'", (cls.tids or [""],))
		frappe.db.delete(TERM, {"terminal_id": ["in", cls.tids]})
		frappe.db.sql(f"delete from `tab{ENR}` where ip like '10.77.%%' or manager in %s or terminal_id in %s or request_id like 'fake-%%'", (users, cls.tids or [""]))
		if cls.rids:
			frappe.db.sql(f"delete from `tab{ENR}` where request_id in %s", (list(cls.rids),))
		frappe.db.sql(f"delete from `tab{AUD}` where user in %s or approver in %s or terminal_id in %s or details like '%%10.77.%%'",
			(users, users, cls.tids or [""]))
		frappe.db.commit()
		cls._clean_users()
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Guest")
		frappe.local.request_ip = IP
		frappe.local.request = None
		frappe.db.rollback()

	def tearDown(self):
		frappe.local.request = None
		frappe.local.request_ip = IP
		frappe.db.rollback()
		frappe.db.delete(ENR, {"kind": "fail", "ip": ["like", "10.77.%"]})
		frappe.db.delete(ENR, {"kind": "mint", "manager": MGR})  # the suite mints more than the hourly limit allows
		frappe.db.commit()

	# ---- helpers ---------------------------------------------------------------------------------
	def newtid(self):
		t = "TQ" + uid()[:6]
		self.tids.append(t)
		return t

	def start(self, usr=MGR, pwd=PWD, ip=IP):
		frappe.set_user("Guest")
		frappe.local.request_ip = ip
		return E.start(usr=usr, pwd=pwd)

	def token(self, usr=MGR):
		return self.start(usr)["enrol_token"]

	def mint(self, tok, tid=None, profile=PROFILE, label=None, rid=None):
		tid, rid = tid or self.newtid(), rid or uid()
		frappe.set_user("Guest")
		r = E.mint_till_key(enrol_token=tok, terminal_id=tid, pos_profile=profile, request_id=rid, label=label)
		self.secrets.add(r["api_secret"])
		self.rids.add(rid)
		return r

	def refused(self, code, fn, as_user="Guest", **kw):
		frappe.set_user(as_user)
		with self.assertRaises(ERRORS[code]) as cm:
			fn(**kw)
		self.bodies.append(json.dumps(frappe.local.response.get("daybox_error"), default=str) + str(cm.exception))
		frappe.db.rollback()
		frappe.set_user("Guest")
		return cm.exception

	def reason(self, fn, **kw):
		return self.refused("ValidationFailed", fn, **kw).details.get("reason")

	def events(self, event, **f):
		frappe.db.rollback()
		return frappe.get_all(AUD, filters={"event": event, **f}, fields=["user", "terminal_id", "details", "approver", "request_id"], order_by="creation")

	def as_till(self, minted):
		frappe.set_user(minted["user"])

	# ---- start -----------------------------------------------------------------------------------
	def test_start_ok_returns_a_hashed_token_and_leaves_no_session(self):
		before = frappe.db.count("Sessions", {"user": MGR})
		r = self.start()
		self.assertEqual((r["expires_in_s"], r["manager"]["user"], r["site"]), (600, MGR, frappe.local.site))
		self.assertGreater(len(r["enrol_token"]), 40)
		self.assertEqual(frappe.session.user, "Guest")
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sessions", {"user": MGR}), before)  # no session row, so no sid cookie
		row = frappe.db.get_value(ENR, {"kind": "token", "token_hash": hashlib.sha256(r["enrol_token"].encode()).hexdigest()},
			["manager", "ip", "expires_at"], as_dict=True)
		self.assertEqual((row.manager, row.ip), (MGR, IP))
		self.assertAlmostEqual((row.expires_at - now_datetime()).total_seconds(), 600, delta=30)
		self.assertEqual(frappe.db.count(ENR, {"token_hash": r["enrol_token"]}), 0)  # only the digest is stored
		self.assertTrue(self.events("enrol.started", user=MGR))

	def test_start_bad_login_is_one_body_for_every_cause(self):
		bodies = set()
		for usr, pwd in ((MGR, "wrong-password-1"), ("nobody@dbxr.test", PWD), ("", ""), (MGR, "")):
			e = self.refused("AuthFailed", E.start, usr=usr, pwd=pwd)
			bodies.add((str(e), json.dumps(e.details)))
		self.assertEqual(len(bodies), 1)
		self.assertTrue(self.events("enrol.refused", user="Guest"))

	def test_start_refuses_a_login_without_the_enroller_role(self):
		self.refused("EnrolRefused", E.start, usr=NONE, pwd=PWD)
		self.assertTrue(self.events("enrol.refused", user=NONE))
		self.assertTrue(self.start(SYSM)["enrol_token"])  # System Manager enrols without the role

	def test_start_rate_limit_after_five_failures_per_ip(self):
		ip = "10.77.0.9"
		frappe.local.request_ip = ip
		for _ in range(5):
			self.refused("AuthFailed", E.start, usr="nobody@dbxr.test", pwd="x")
		e = self.refused("EnrolRateLimited", E.start, usr=MGR, pwd=PWD)  # even a right password is refused now
		self.assertGreater(e.details["retry_after_s"], 0)
		self.assertLessEqual(e.details["retry_after_s"], 901)
		self.assertTrue([x for x in self.events("enrol.refused", user="Guest") if "rate_limited" in (x.details or "")])
		frappe.local.request_ip = "10.77.0.10"  # another address is not limited
		self.assertTrue(self.start(ip="10.77.0.10")["enrol_token"])

	def test_start_refused_over_plain_http_from_a_remote_address_and_form_content(self):
		def req(scheme="http", ct="application/json", fwd=None):
			return SimpleNamespace(headers={"X-Forwarded-Proto": fwd} if fwd else {}, scheme=scheme, content_type=ct, method="POST")

		frappe.local.request, frappe.local.request_ip = req(), "203.0.113.5"
		self.assertEqual(self.reason(E.start, usr=MGR, pwd=PWD), "plain_http_refused")
		frappe.local.request = req(scheme="http", fwd="https")  # behind a TLS proxy
		frappe.local.request_ip = "10.77.0.20"
		self.assertTrue(E.start(usr=MGR, pwd=PWD)["enrol_token"])
		frappe.local.request, frappe.local.request_ip = req(), "127.0.0.1"  # localhost over http
		self.assertTrue(E.start(usr=MGR, pwd=PWD)["enrol_token"])
		frappe.local.request = req(ct="application/x-www-form-urlencoded")
		self.assertEqual(self.reason(E.start, usr=MGR, pwd=PWD), "content_type")
		frappe.db.delete(ENR, {"ip": "127.0.0.1", "manager": MGR})
		frappe.db.commit()

	# ---- token life ------------------------------------------------------------------------------
	def test_token_bad_expired_other_ip_logged_out(self):
		tok = self.token()
		self.assertEqual(self.refused("AuthRequired", E.list_tills, enrol_token="nope").details["reason"], "enrol_token")
		frappe.local.request_ip = "10.77.0.55"
		self.assertEqual(self.refused("AuthRequired", E.list_tills, enrol_token=tok).details["reason"], "enrol_token")  # bound to the IP
		frappe.local.request_ip = IP
		self.assertEqual(E.list_tills(enrol_token=tok)["tills"] is not None, True)
		frappe.db.sql(f"update `tab{ENR}` set expires_at=%s where token_hash=%s", (add_to_date(now_datetime(), seconds=-1), hashlib.sha256(tok.encode()).hexdigest()))
		frappe.db.commit()
		self.refused("AuthRequired", E.list_tills, enrol_token=tok)  # expired
		tok2 = self.token()
		self.assertTrue(E.logout(enrol_token=tok2)["revoked"])
		self.refused("AuthRequired", E.list_tills, enrol_token=tok2)

	def test_token_of_a_user_who_lost_the_enroller_role_is_refused(self):
		tok = self.start(ROLEM)["enrol_token"]
		self.assertIn("profiles", E.list_pos_profiles(enrol_token=tok))
		frappe.db.delete("Has Role", {"parent": ROLEM, "role": "DayBox Enroller"})
		frappe.clear_cache(user=ROLEM)
		frappe.db.commit()
		for fn, kw in ((E.list_pos_profiles, {}), (E.suggest_terminal_id, {}), (E.list_tills, {}), (E.revoke_till_key, {"terminal_id": "T1"}),
			(E.mint_till_key, {"terminal_id": "T1", "pos_profile": PROFILE, "request_id": uid()})):
			self.refused("EnrolRefused", fn, enrol_token=tok, **kw)

	# ---- reads -----------------------------------------------------------------------------------
	def test_list_profiles_and_suggest_terminal_id(self):
		tok = self.token()
		names = {p["name"] for p in E.list_pos_profiles(enrol_token=tok)["profiles"]}
		self.assertIn(PROFILE, names)  # the manager is on its list
		if self.listed[PROFILE2]:
			self.assertNotIn(PROFILE2, names)  # a profile that lists others but not the manager
		p = [x for x in E.list_pos_profiles(enrol_token=tok)["profiles"] if x["name"] == PROFILE][0]
		self.assertEqual(set(p), {"name", "company", "currency", "warehouse", "disabled"})
		self.assertFalse(p["disabled"])
		sysnames = {x["name"] for x in E.list_pos_profiles(enrol_token=self.token(SYSM))["profiles"]}
		self.assertTrue({PROFILE, PROFILE2} <= sysnames)  # a System Manager may assign any enabled profile
		s = E.suggest_terminal_id(enrol_token=tok)
		self.assertRegex(s["suggested"], r"^T\d+$")
		self.assertNotIn(s["suggested"].lower(), [t.lower() for t in s["taken"]])
		for t in ("T1", "T2"):  # fake active rows: the first free number follows them
			if not frappe.db.exists(TERM, {"terminal_id": t, "status": "Active"}):
				frappe.get_doc({"doctype": TERM, "terminal_id": t, "status": "Active", "label": "fake"}).insert(ignore_permissions=True)
				self.tids.append(t)
		frappe.db.commit()
		s2 = E.suggest_terminal_id(enrol_token=tok)
		self.assertTrue({"T1", "T2"} <= set(s2["taken"]))
		self.assertNotIn(s2["suggested"], ("T1", "T2"))

	# ---- mint ------------------------------------------------------------------------------------
	def test_mint_creates_one_cashier_only_user_assigned_to_the_profile(self):
		tok = self.token()
		self.assertTrue(self.listed[PROFILE], "the test profile must list users")
		n_users = frappe.db.count("User")
		r = self.mint(tok, label="Counter 1")
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("User"), n_users + 1)
		self.assertEqual(set(r) - {"meta"}, {"api_key", "api_secret", "user", "terminal_id", "pos_profile", "adapter_version", "minted_at", "key_id"})
		self.assertEqual(r["user"], E._till_email(r["terminal_id"]))
		self.assertEqual(r["key_id"], r["api_key"][:8])
		u = frappe.get_doc("User", r["user"])
		self.assertEqual((u.enabled, u.user_type, u.send_welcome_email), (1, "Website User", 0))  # no desk-access role: Frappe makes it a Website User, which API keys still serve
		self.assertEqual(frappe.get_all("Has Role", filters={"parent": r["user"]}, pluck="role"), ["DayBox Cashier"])
		self.assertIn(r["user"], frappe.get_all("POS Profile User", filters={"parent": PROFILE}, pluck="user"))
		t = frappe.get_doc(TERM, {"terminal_id": r["terminal_id"]})
		self.assertEqual((t.status, t.pos_profile, t.till_user, t.label, t.created_by, t.key_id), ("Active", PROFILE, r["user"], "Counter 1", MGR, r["key_id"]))
		self.assertEqual(key_auth(r["api_key"], r["api_secret"]), r["user"])  # Frappe accepts the pair
		self.assertFalse(frappe.db.exists(identity.PIN_DT, r["user"]))  # the till's own user has no PIN: people sign in with theirs
		ev = self.events("enrol.minted", terminal_id=r["terminal_id"])
		self.assertEqual(len(ev), 1)
		self.assertEqual(ev[0].user, MGR)
		self.assertIn(r["key_id"], ev[0].details)
		self.assertNotIn(r["api_secret"], ev[0].details)
		self.assertEqual(self.refused("ProfileAccessDenied", E.mint_till_key, enrol_token=tok, terminal_id=self.newtid(), pos_profile="No Such Profile",
			request_id=uid()).details["pos_profile"], "No Such Profile")
		if self.listed[PROFILE2]:
			self.refused("ProfileAccessDenied", E.mint_till_key, enrol_token=tok, terminal_id=self.newtid(), pos_profile=PROFILE2, request_id=uid())
		self.assertEqual(self.reason(E.mint_till_key, enrol_token=tok, terminal_id="bad id!", pos_profile=PROFILE, request_id=uid()), "terminal_id")

	def test_a_till_pin_from_an_older_till_is_dropped(self):
		tok = self.token()
		tid, rid = self.newtid(), uid()
		frappe.set_user("Guest")
		# frappe.call as the HTTP handler does it: keys the signature does not name are dropped before the method runs
		r = frappe.call(E.mint_till_key, enrol_token=tok, terminal_id=tid, pos_profile=PROFILE, request_id=rid, till_pin=OLD_TILL_PIN)
		self.secrets.add(r["api_secret"])
		self.rids.add(rid)
		frappe.db.rollback()
		self.assertEqual(r["user"], E._till_email(tid))
		self.assertFalse(frappe.db.exists(identity.PIN_DT, r["user"]))
		self.assertNotIn("pin_set", self.events("enrol.minted", terminal_id=tid)[0].details)

	def test_duplicate_active_terminal_id_is_refused_without_the_user_name(self):
		tok = self.token()
		a = self.mint(tok, label="First till")
		e = self.refused("TerminalIdTaken", E.mint_till_key, enrol_token=tok, terminal_id=a["terminal_id"], pos_profile=PROFILE, request_id=uid(), label="x")
		self.assertEqual(set(e.details), {"terminal_id", "taken_by_label", "key_id", "created_at"})
		self.assertEqual((e.details["taken_by_label"], e.details["key_id"]), ("First till", a["key_id"]))
		self.assertNotIn(a["user"], json.dumps(e.details))
		self.assertEqual(type(e).http_status_code, 409)
		self.refused("TerminalIdTaken", E.mint_till_key, enrol_token=tok, terminal_id=a["terminal_id"].lower(), pos_profile=PROFILE, request_id=uid())
		self.assertEqual(frappe.db.count(TERM, {"terminal_id": a["terminal_id"]}), 1)

	def test_mint_replay_after_delivery_and_with_a_changed_body(self):
		tok = self.token()
		tid, rid = self.newtid(), uid()
		self.mint(tok, tid=tid, rid=rid, label="L")
		self.assertEqual(self.reason(E.mint_till_key, enrol_token=tok, terminal_id=tid, pos_profile=PROFILE, request_id=rid, label="L"), "secret_already_delivered")
		self.refused("IdempotencyKeyReused", E.mint_till_key, enrol_token=tok, terminal_id=tid, pos_profile=PROFILE, request_id=rid, label="other")
		self.refused("IdempotencyKeyReused", E.mint_till_key, enrol_token=tok, terminal_id=self.newtid(), pos_profile=PROFILE, request_id=rid, label="L")
		self.assertEqual(frappe.db.count(TERM, {"terminal_id": tid}), 1)
		self.assertEqual(frappe.db.count("User", {"name": E._till_email(tid)}), 1)

	def test_mint_rate_limit_ten_per_manager_per_hour(self):
		tok = self.token()
		for i in range(10):
			E._new(kind="mint", manager=MGR, ip=IP, request_id=f"fake-{uid()}", request_hash="x")
		frappe.db.commit()
		try:
			e = self.refused("EnrolRateLimited", E.mint_till_key, enrol_token=tok, terminal_id=self.newtid(), pos_profile=PROFILE, request_id=uid())
			self.assertGreater(e.details["retry_after_s"], 0)
			self.assertEqual(type(e).http_status_code, 429)
		finally:
			frappe.db.delete(ENR, {"request_id": ["like", "fake-%"]})
			frappe.db.commit()

	# ---- rotate ----------------------------------------------------------------------------------
	def test_rotate_by_the_till_and_by_a_manager_the_old_secret_stops_at_once(self):
		with open(E.__file__.replace("api/enrol.py", "hooks.py")) as fh:  # Frappe v16 cannot run an auth hook after a key mismatch
			self.assertNotIn("auth_hooks", fh.read())
		tok = self.token()
		m = self.mint(tok)
		self.as_till(m)
		r = E.rotate_till_key(terminal_id=m["terminal_id"], request_id=(rid := uid()))
		self.secrets.add(r["api_secret"])
		self.rids.add(rid)
		self.assertEqual((r["api_key"], r["key_id"], r["previous_valid_for_s"]), (m["api_key"], m["key_id"], 0))
		self.assertNotEqual(r["api_secret"], m["api_secret"])
		self.assertEqual(key_auth(r["api_key"], r["api_secret"]), m["user"])
		self.assertIsNone(key_auth(m["api_key"], m["api_secret"]))  # Frappe rejects the old secret before any hook could run
		ev = self.events("enrol.rotated", terminal_id=m["terminal_id"])
		self.assertEqual((len(ev), ev[0].user), (1, m["user"]))
		self.assertNotIn(r["api_secret"], ev[0].details)
		self.assertEqual(self.reason(E.rotate_till_key, as_user=m["user"], terminal_id=m["terminal_id"], request_id=rid), "secret_already_delivered")
		# a manager rotates a till that lost its answer
		r2 = E.rotate_till_key(terminal_id=m["terminal_id"], request_id=(rid2 := uid()), enrol_token=tok)
		frappe.set_user("Guest")
		self.secrets.add(r2["api_secret"])
		self.rids.add(rid2)
		self.assertIsNone(key_auth(r["api_key"], r["api_secret"]))
		self.assertEqual(key_auth(r2["api_key"], r2["api_secret"]), m["user"])
		self.assertEqual(self.events("enrol.rotated", terminal_id=m["terminal_id"])[-1].user, MGR)
		other = self.mint(tok)  # a till cannot rotate another till; no caller at all; unknown terminal
		self.refused("PermissionDenied", E.rotate_till_key, as_user=other["user"], terminal_id=m["terminal_id"], request_id=uid())
		self.refused("AuthRequired", E.rotate_till_key, terminal_id=m["terminal_id"], request_id=uid())
		self.refused("EnrolNotFound", E.rotate_till_key, terminal_id="TQnone", request_id=uid(), enrol_token=tok)

	def test_rotate_rate_limit_three_per_terminal_per_hour(self):
		tok = self.token()
		m = self.mint(tok)
		for _ in range(3):
			r = E.rotate_till_key(terminal_id=m["terminal_id"], request_id=(rid := uid()), enrol_token=tok)
			self.secrets.add(r["api_secret"])
			self.rids.add(rid)
		e = self.refused("EnrolRateLimited", E.rotate_till_key, terminal_id=m["terminal_id"], request_id=uid(), enrol_token=tok)
		self.assertGreater(e.details["retry_after_s"], 0)
		m2 = self.mint(tok)  # another terminal is not limited
		self.assertTrue(E.rotate_till_key(terminal_id=m2["terminal_id"], request_id=(rid := uid()), enrol_token=tok)["api_secret"])
		self.rids.add(rid)

	# ---- revoke ----------------------------------------------------------------------------------
	def test_revoke_disables_clears_keys_revokes_sessions_and_the_id_can_be_minted_again(self):
		tok = self.token()
		m = self.mint(tok)
		frappe.set_user("Administrator")
		sess = identity.issue_session(m["user"], m["terminal_id"], PROFILE)
		frappe.db.commit()
		frappe.set_user("Guest")
		r = E.revoke_till_key(enrol_token=tok, terminal_id=m["terminal_id"])
		self.assertEqual((r["revoked"], r["sessions_revoked"]), (True, 1))
		frappe.db.rollback()
		u = frappe.db.get_value("User", m["user"], ["enabled", "api_key"], as_dict=True)
		self.assertEqual((u.enabled, u.api_key), (0, None))
		self.assertFalse(frappe.db.sql("select 1 from `__Auth` where doctype='User' and name=%s and fieldname='api_secret'", (m["user"],)))
		self.assertEqual(frappe.db.get_value(TERM, {"terminal_id": m["terminal_id"]}, "status"), "Revoked")
		self.assertIsNotNone(frappe.db.get_value("DayBox Session", sess["session_id"], "revoked_at"))
		self.assertNotIn(m["user"], frappe.get_all("POS Profile User", filters={"parent": PROFILE}, pluck="user"))
		self.assertIsNone(key_auth(m["api_key"], m["api_secret"]))
		self.assertEqual(self.events("enrol.revoked", terminal_id=m["terminal_id"])[0].user, MGR)
		self.refused("EnrolNotFound", E.revoke_till_key, enrol_token=tok, terminal_id=m["terminal_id"])  # already revoked
		again = self.mint(tok, tid=m["terminal_id"])  # the same id, a new row, the user is reused
		self.assertEqual(again["user"], m["user"])
		self.assertNotEqual(again["api_key"], m["api_key"])
		self.assertEqual(sorted(frappe.get_all(TERM, filters={"terminal_id": m["terminal_id"]}, pluck="status")), ["Active", "Revoked"])
		self.assertEqual(frappe.get_all("Has Role", filters={"parent": again["user"]}, pluck="role"), ["DayBox Cashier"])
		self.assertEqual(key_auth(again["api_key"], again["api_secret"]), again["user"])
		self.assertEqual([t["status"] for t in E.list_tills(enrol_token=tok)["tills"] if t["terminal_id"] == m["terminal_id"]].count("Revoked"), 1)

	def test_a_till_revokes_only_itself_with_its_own_key(self):
		tok = self.token()
		a, b = self.mint(tok), self.mint(tok)
		self.refused("PermissionDenied", E.revoke_till_key, as_user=a["user"], terminal_id=b["terminal_id"])  # another till
		self.refused("AuthRequired", E.revoke_till_key, terminal_id=a["terminal_id"])  # no key, no token
		self.refused("PermissionDenied", E.revoke_till_key, as_user=C1, terminal_id=a["terminal_id"])  # not a till
		self.assertEqual(frappe.db.get_value(TERM, {"terminal_id": b["terminal_id"]}, "status"), "Active")
		frappe.set_user(a["user"])
		r = E.revoke_till_key(terminal_id=a["terminal_id"])
		frappe.set_user("Guest")
		self.assertTrue(r["revoked"])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(TERM, {"terminal_id": a["terminal_id"]}, "status"), "Revoked")
		self.assertEqual(frappe.db.get_value("User", a["user"], ["enabled", "api_key"]), (0, None))
		self.assertIsNone(key_auth(a["api_key"], a["api_secret"]))
		self.assertEqual(key_auth(b["api_key"], b["api_secret"]), b["user"])
		ev = self.events("enrol.revoked", terminal_id=a["terminal_id"])[0]
		self.assertEqual((ev.user, json.loads(ev.details)["by"]), (a["user"], "self"))

	def test_list_tills(self):
		tok = self.token()
		m = self.mint(tok, label="Front")
		row = [t for t in E.list_tills(enrol_token=tok)["tills"] if t["terminal_id"] == m["terminal_id"]][0]
		self.assertEqual(set(row), {"terminal_id", "label", "pos_profile", "status", "key_id", "created_at", "last_seen_at"})
		self.assertEqual((row["label"], row["status"], row["key_id"], row["last_seen_at"]), ("Front", "Active", m["key_id"], None))

	# ---- till-key calls --------------------------------------------------------------------------
	def test_check_profile_environment_and_last_seen(self):
		m = self.mint(self.token())
		self.as_till(m)
		r = E.check(pos_profile=PROFILE)
		self.assertEqual((r["ok"], r["user"], r["terminal_id"], r["pos_profile_allowed"], r["environment"]), (True, m["user"], m["terminal_id"], True, "production"))
		self.assertEqual((r["open_shift"], r["parked_bills"], r["adapter_version"]), (None, 0, m["adapter_version"]))
		if self.listed[PROFILE2]:
			self.assertFalse(E.check(pos_profile=PROFILE2)["pos_profile_allowed"])  # the till is not on that profile's list
		self.assertFalse(E.check(pos_profile="No Such Profile")["pos_profile_allowed"])
		with conf_override(daybox_environment="staging"):
			self.assertEqual(E.check()["environment"], "staging")
		with conf_override(daybox_environment="bogus"):
			self.assertEqual(E.check()["environment"], "production")
		frappe.db.rollback()
		self.assertIsNotNone(frappe.db.get_value(TERM, {"terminal_id": m["terminal_id"]}, "last_seen_at"))
		self.refused("AuthRequired", E.check)  # no key
		self.refused("PermissionDenied", E.check, as_user=MGR)  # a user without the cashier role

	def test_check_and_admin_unlock_report_the_open_shift_and_parked_bills(self):
		from daybox_adapter.api.park import park, park_discard

		m = self.mint(self.token())
		frappe.set_user("Administrator")
		oe = S.open_shift(C1, terminal=m["terminal_id"], profile=PROFILE2)  # the till's terminal id on a shift of another cashier
		try:
			frappe.set_user("Guest")
			self.as_till(m)
			r = E.check()
			self.assertEqual((r["open_shift"], r["parked_bills"]), (oe, 0))
			frappe.set_user(C1)
			p = park(request_id=uid(), terminal_id=m["terminal_id"], opening_entry=oe, cart={"lines": [{"item_code": "DBX-0009", "qty": 1}]}, label="t")
			self.as_till(m)
			self.assertEqual(E.check()["parked_bills"], 1)
			frappe.set_user(C1)
			park_discard(request_id=uid(), terminal_id=m["terminal_id"], opening_entry=oe, park_id=p["park_id"])
			self.as_till(m)
			self.assertEqual(E.check()["parked_bills"], 0)
			frappe.db.rollback()
			self.refused("AuthFailed", E.admin_unlock, as_user=m["user"], terminal_id=m["terminal_id"], supervisor_user=SUPV, supervisor_pin="000000")
			self.as_till(m)
			r = E.admin_unlock(terminal_id=m["terminal_id"], supervisor_user=SUPV, supervisor_pin=PINS[SUPV])
			self.assertEqual((r["open_shift"], r["ttl_s"]), (oe, 300))
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()
			frappe.db.sql("update `tabPOS Opening Entry` set status='Closed', daybox_state='Closed' where name=%s", (oe,))
			frappe.db.delete("DayBox Parked Bill", {"terminal_id": m["terminal_id"]})
			frappe.db.commit()

	def test_admin_unlock_supervisor_pin_checked_online(self):
		m = self.mint(self.token())
		tid = m["terminal_id"]
		self.as_till(m)
		r = E.admin_unlock(terminal_id=tid, supervisor_user=SUPV, supervisor_pin=PINS[SUPV])
		self.assertEqual((r["ok"], r["supervisor"], r["ttl_s"], r["open_shift"]), (True, SUPV, 300, None))
		self.assertTrue(r["full_name"])
		self.assertEqual([e.approver for e in self.events("admin.unlocked", terminal_id=tid)], [SUPV])
		self.refused("AuthFailed", E.admin_unlock, as_user=m["user"], terminal_id=tid, supervisor_user=SUPV, supervisor_pin="000111")  # wrong PIN
		self.assertEqual(len(self.events("admin.unlock_refused", terminal_id=tid)), 1)
		self.assertTrue(self.events("auth.pin_failed", user=SUPV, terminal_id=tid))  # the shared lockout tally counts it
		self.refused("AuthFailed", E.admin_unlock, as_user=m["user"], terminal_id=tid, supervisor_user=NONE, supervisor_pin=PINS[NONE])  # right PIN, not a supervisor
		self.refused("AuthFailed", E.admin_unlock, as_user=m["user"], terminal_id=tid, supervisor_user="nobody@dbxr.test", supervisor_pin="123456")
		self.assertEqual(len(self.events("admin.unlock_refused", terminal_id=tid)), 3)
		self.refused("PermissionDenied", E.admin_unlock, as_user=m["user"], terminal_id="TQother", supervisor_user=SUPV, supervisor_pin=PINS[SUPV])  # another till's id
		self.refused("TerminalNotRegistered", E.admin_unlock, as_user=C1, terminal_id=tid, supervisor_user=SUPV, supervisor_pin=PINS[SUPV])  # not a till key
		self.refused("AuthRequired", E.admin_unlock, terminal_id=tid, supervisor_user=SUPV, supervisor_pin=PINS[SUPV])
		self.assertTrue(PINS[SUPV] not in json.dumps([e.details for e in self.events("admin.unlock_refused", terminal_id=tid)]))

	def test_config_audit_stores_entries_and_refuses_unmasked_secrets(self):
		m = self.mint(self.token())
		tid = m["terminal_id"]
		self.as_till(m)
		good = [{"action": "set", "key": "URL", "old": "http://a", "new": "http://b", "actor": SUPV, "at": "2026-12-23T10:00:00Z"},
			{"action": "set", "key": "API_SECRET", "old": "***", "new": "***", "actor": SUPV, "at": "2026-12-23T10:01:00Z"}]
		self.assertEqual(E.config_audit(terminal_id=tid, entries=good)["stored"], 2)
		self.assertEqual(E.config_audit(terminal_id=tid, entries=json.dumps(good[:1]))["stored"], 1)  # JSON text works too
		ev = self.events("config.changed", terminal_id=tid)
		self.assertEqual(len(ev), 3)
		self.assertEqual(json.loads(ev[0].details)["new"], "http://b")
		self.assertEqual({e.user for e in ev}, {m["user"]})
		leak = "hunter2-real-secret-value"
		for key in ("API_SECRET", "auth_token", "DB_PASSWORD", "api_key"):
			e = self.refused("ValidationFailed", E.config_audit, as_user=m["user"], terminal_id=tid, entries=[{"action": "set", "key": key, "old": "***", "new": leak}])
			self.assertEqual(e.details["reason"], "unmasked_secret")
			self.assertNotIn(leak, json.dumps(e.details) + str(e))
		self.assertEqual(len(self.events("config.changed", terminal_id=tid)), 3)  # nothing of the refused calls was stored
		# a TOKEN_REF names where the secret lives (store:till): it is logged as is
		self.as_till(m)
		ref = [{"action": "setup", "key": "DAYBOX_BACKEND_PRODUCTION_TOKEN_REF", "old": None, "new": "store:till", "actor": SUPV, "at": "2026-12-23T10:02:00Z"}]
		self.assertEqual(E.config_audit(terminal_id=tid, entries=ref)["stored"], 1)
		self.assertEqual(self.reason(E.config_audit, as_user=m["user"], terminal_id=tid, entries="not json"), "json")
		for bad in ([], [1], [{"action": "set"}], [{"action": "a", "key": "k", "new": "x" * 501}], [{"action": "a", "key": "k"}] * 51):
			self.assertEqual(self.reason(E.config_audit, as_user=m["user"], terminal_id=tid, entries=bad), "entries")
		self.refused("PermissionDenied", E.config_audit, as_user=m["user"], terminal_id="TQother", entries=good)
		self.refused("TerminalNotRegistered", E.config_audit, as_user=C1, terminal_id=tid, entries=good)

	# ---- the secret never leaks (runs last) --------------------------------------------------------
	def test_zz_no_secret_in_any_audit_row_or_failure_body(self):
		self.assertTrue(self.secrets)
		frappe.db.rollback()
		rows = frappe.db.sql(f"select concat_ws(' ', event, user, terminal_id, pos_profile, request_id, approver, details) from `tab{AUD}` "
			"where terminal_id in %s or user in %s or request_id in %s", (self.tids, [*USERS, *self._till_users()], list(self.rids) or [""]))
		self.assertGreater(len(rows), 5)
		blob = "\n".join(r[0] or "" for r in rows) + "\n".join(self.bodies)
		for s in self.secrets:
			self.assertNotIn(s, blob)
		for pin in (OLD_TILL_PIN, *PINS.values(), PWD):
			self.assertNotIn(pin, blob)
		self.assertGreater(len(self.bodies), 20)


if __name__ == "__main__":
	unittest.main()
