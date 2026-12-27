#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""DayBox demo data and sign-in details. All data is synthetic: no real people or businesses.

    seed.py preflight STATE        check passwords and PINs given in the environment
    seed.py admin-password STATE   print the Administrator password (from the environment, else random; remembered)
    seed.py seed STATE SITE        from the bench sites folder: company, items, stock, tenders, POS Profile, users, PINs

Sign-in details are set on the first start and kept in STATE; STATE/demo.env is what the host gets. Nothing secret is printed
except by admin-password, whose output create-site.sh captures.
"""
import datetime
import json
import os
import secrets
import shlex
import string
import sys

COMPANY, ABBR = "DayBox Demo", "DBD"
PROFILE = "Demo Counter"
SERIES = "ACC-SINV-DEMO-.YYYY.-"
WALKIN = "Walk-in Customer"
PRICE_LIST = "Standard Selling"
MANAGER = "manager@daybox-demo.test"
CASHIER = "cashier@daybox-demo.test"
SUPERVISOR = "supervisor@daybox-demo.test"
HEALTH = "health@daybox-demo.test"
USERS = {
	MANAGER: ("Demo Manager", ["DayBox Enroller"]),
	CASHIER: ("Demo Cashier", ["DayBox Cashier"]),
	SUPERVISOR: ("Demo Supervisor", ["DayBox Supervisor", "DayBox Cashier"]),
}
PASSWORDS = ("DAYBOX_DEMO_ADMIN_PASSWORD", "DAYBOX_DEMO_MANAGER_PASSWORD")
PINS = ("DAYBOX_DEMO_CASHIER_PIN", "DAYBOX_DEMO_SUPERVISOR_PIN")
# name, group, selling price (INR)
ITEMS = [
	("Masala Tea 250 g", "Beverages", 140), ("Filter Coffee 200 g", "Beverages", 220), ("Mango Juice 1 L", "Beverages", 110),
	("Sparkling Water 750 ml", "Beverages", 40), ("Basmati Rice 1 kg", "Groceries", 165), ("Wheat Flour 5 kg", "Groceries", 285),
	("Toor Dal 1 kg", "Groceries", 180), ("Sugar 1 kg", "Groceries", 52), ("Sunflower Oil 1 L", "Groceries", 145),
	("Salted Chips 90 g", "Snacks", 30), ("Butter Biscuits 200 g", "Snacks", 45), ("Roasted Peanuts 150 g", "Snacks", 60),
	("Dark Chocolate 80 g", "Snacks", 120), ("Bath Soap 125 g", "Personal Care", 48), ("Shampoo 180 ml", "Personal Care", 135),
	("Toothpaste 150 g", "Personal Care", 95), ("Detergent Powder 1 kg", "Household", 130), ("Dishwash Liquid 500 ml", "Household", 99),
	("Floor Cleaner 1 L", "Household", 175), ("Kitchen Roll 2 pack", "Household", 85),
]
OPENING_QTY = 100


def die(msg):
	sys.exit(f"[daybox-demo] {msg}")


def log(msg):
	print(f"[daybox-demo] {msg}", flush=True)


# ---- sign-in details -----------------------------------------------------------------------------


def write_private(path, text):
	fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
	with os.fdopen(fd, "w") as f:
		f.write(text)


def load(state):
	try:
		with open(os.path.join(state, "secrets.json")) as f:
			return json.load(f)
	except FileNotFoundError:
		return {}


def resolve(state, name, make):
	"""The remembered value of ``name``, else the environment's, else ``make()``. Remembered from then on."""
	store = load(state)
	given = os.environ.get(name) or None
	if name in store:
		if given and given != store[name]:
			log(f"WARNING: {name} differs from the value set on the first start and is ignored (docker compose down -v to reset)")
		return store[name]
	store[name] = given or make()
	write_private(os.path.join(state, "secrets.json"), json.dumps(store))
	return store[name]


def random_password():
	return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))


def preflight(state):
	from daybox_adapter.api.identity import _trivial  # pure function: the adapter's repeat, run and common-PIN rule

	store = load(state)
	for name in PASSWORDS:
		v = os.environ.get(name)
		if v and name not in store and (len(v) < 8 or "\n" in v or "\r" in v):
			die(f"{name} must be at least 8 characters on one line")
	pins = {n: os.environ.get(n) for n in PINS if os.environ.get(n) and n not in store}
	for name, v in pins.items():
		if not (v.isascii() and v.isdigit() and 6 <= len(v) <= 8) or _trivial(v):
			die(f"{name} must be 6 to 8 digits, not a repeated, counting or common pattern")
	if len(pins) == 2 and len(set(pins.values())) == 1:
		die("the cashier and supervisor PINs must differ")


# ---- ERPNext records -----------------------------------------------------------------------------


def insert(frappe, d):
	doc = frappe.get_doc(d)
	doc.flags.ignore_permissions = True
	doc.insert()
	return doc


def setup_wizard(frappe):
	if frappe.db.exists("Company", COMPANY):
		return
	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

	today = datetime.date.today()
	year = today.year if today.month >= 4 else today.year - 1  # Indian financial year, April to March
	result = setup_complete({"language": "English", "country": "India", "timezone": "Asia/Kolkata", "currency": "INR",
		"company_name": COMPANY, "company_abbr": ABBR, "chart_of_accounts": "Standard",
		"fy_start_date": f"{year}-04-01", "fy_end_date": f"{year + 1}-03-31", "setup_demo": 0, "enable_telemetry": 0})
	frappe.db.commit()
	if not frappe.db.exists("Company", COMPANY):
		die(f"the ERPNext setup wizard failed: {result}")


def ean13(body):
	check = (10 - sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(body)) % 10) % 10
	return f"{body}{check}"


def catalogue(frappe, warehouse):
	if not frappe.db.exists("Price List", PRICE_LIST):
		insert(frappe, {"doctype": "Price List", "price_list_name": PRICE_LIST, "currency": "INR", "selling": 1, "enabled": 1})
	for group in sorted({g for _, g, _ in ITEMS}):
		if not frappe.db.exists("Item Group", group):
			insert(frappe, {"doctype": "Item Group", "item_group_name": group, "parent_item_group": "All Item Groups"})
	short = []
	for n, (name, group, price) in enumerate(ITEMS, 1):
		code = f"DEMO-{n:03d}"
		if not frappe.db.exists("Item", code):
			insert(frappe, {"doctype": "Item", "item_code": code, "item_name": name, "item_group": group, "stock_uom": "Nos",
				"is_stock_item": 1, "valuation_rate": round(price * 0.7, 2),
				"item_defaults": [{"company": COMPANY, "default_warehouse": warehouse}],
				"barcodes": [{"barcode": ean13(f"890000000{n:03d}")}]})
		if not frappe.db.exists("Item Price", {"item_code": code, "price_list": PRICE_LIST}):
			insert(frappe, {"doctype": "Item Price", "item_code": code, "price_list": PRICE_LIST, "price_list_rate": price})
		if not frappe.db.get_value("Bin", {"item_code": code, "warehouse": warehouse}, "actual_qty"):
			short.append({"item_code": code, "qty": OPENING_QTY, "basic_rate": round(price * 0.7, 2), "t_warehouse": warehouse})
	if short:
		insert(frappe, {"doctype": "Stock Entry", "stock_entry_type": "Material Receipt", "company": COMPANY,
			"remarks": "demo opening stock", "items": short}).submit()
	if not frappe.db.exists("Customer", WALKIN):
		insert(frappe, {"doctype": "Customer", "customer_name": WALKIN, "customer_type": "Individual",
			"customer_group": "Individual", "territory": "All Territories"})


def account(frappe, name, like, account_type):
	"""A ledger account next to ``like``; made if missing."""
	have = frappe.db.get_value("Account", {"company": COMPANY, "account_name": name, "is_group": 0}, "name")
	if have:
		return have
	src = frappe.db.get_value("Account", like, ["parent_account", "root_type", "account_currency"], as_dict=True)
	return insert(frappe, {"doctype": "Account", "account_name": name, "company": COMPANY, "parent_account": src.parent_account,
		"root_type": src.root_type, "is_group": 0, "account_type": account_type, "account_currency": src.account_currency}).name


def tenders(frappe, cash_account, bank_like):
	"""Cash (type Cash), Card (Bank) and UPI (Phone), each on its own account. A Bank-type UPI would ask for a card slip."""
	for mode, kind, acc in (("Cash", "Cash", cash_account),
			("Card", "Bank", account(frappe, "Card Clearing", bank_like, "Bank")),
			("UPI", "Phone", account(frappe, "UPI Clearing", bank_like, "Bank"))):
		m = frappe.get_doc("Mode of Payment", mode) if frappe.db.exists("Mode of Payment", mode) else frappe.new_doc("Mode of Payment")
		m.mode_of_payment, m.type, m.enabled = mode, kind, 1
		if not any(r.company == COMPANY for r in m.accounts):
			m.append("accounts", {"company": COMPANY, "default_account": acc})
		m.flags.ignore_permissions = True
		m.save()


def user(frappe, email, full_name, roles, user_type="System User"):
	u = frappe.get_doc("User", email) if frappe.db.exists("User", email) else frappe.new_doc("User")
	if u.is_new():
		u.update({"email": email, "first_name": full_name, "send_welcome_email": 0, "user_type": user_type})
	u.set("roles", [{"role": r} for r in roles])
	u.enabled = 1
	u.flags.ignore_permissions = True
	u.save()


def pos_profile(frappe, warehouse, cash_account):
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	options = [o for o in (frappe.get_meta("Sales Invoice").get_field("naming_series").options or "").split("\n") if o]
	if SERIES not in options:
		make_property_setter("Sales Invoice", "naming_series", "options", "\n".join([*options, SERIES]), "Text")
		frappe.clear_cache(doctype="Sales Invoice")
	if frappe.db.exists("POS Profile", PROFILE):
		return
	co = frappe.db.get_value("Company", COMPANY, ["write_off_account", "cost_center"], as_dict=True)
	insert(frappe, {"doctype": "POS Profile", "__newname": PROFILE, "company": COMPANY, "warehouse": warehouse,
		"selling_price_list": PRICE_LIST, "currency": "INR", "customer": WALKIN, "update_stock": 1,
		"write_off_account": co.write_off_account, "write_off_cost_center": co.cost_center, "cost_center": co.cost_center,
		"account_for_change_amount": cash_account, "daybox_naming_series": SERIES,
		# no card machine in a demo: do not require the slip's approval code
		"daybox_limits": json.dumps({"card_approval_code": "optional"}),
		"payments": [{"mode_of_payment": m, "default": int(m == "Cash"), "allow_in_returns": 1} for m in ("Cash", "Card", "UPI")],
		"applicable_for_users": [{"user": e} for e in USERS]})


def seed(state, site):
	import frappe

	frappe.init(site=site, sites_path=".")
	frappe.connect()
	frappe.set_user("Administrator")
	marker = os.path.join(state, "seeded")
	if not os.path.exists(marker):
		from daybox_adapter.api import identity
		from frappe.installer import update_site_config
		from frappe.utils.password import update_password

		setup_wizard(frappe)
		warehouse = f"Stores - {ABBR}"
		co = frappe.db.get_value("Company", COMPANY, ["default_cash_account", "default_bank_account"], as_dict=True)
		cash_account = co.default_cash_account or frappe.db.get_value("Account", {"company": COMPANY, "account_type": "Cash", "is_group": 0})
		bank_like = co.default_bank_account or cash_account
		catalogue(frappe, warehouse)
		log("items and stock done")
		frappe.db.set_single_value("POS Settings", "invoice_type", "Sales Invoice")
		frappe.db.set_single_value("Website Settings", "disable_signup", 1)
		tenders(frappe, cash_account, bank_like)
		for email, (full_name, roles) in USERS.items():
			user(frappe, email, full_name, roles)
		pos_profile(frappe, warehouse, cash_account)
		update_password(MANAGER, resolve(state, "DAYBOX_DEMO_MANAGER_PASSWORD", random_password))
		taken = set()
		for name, email in zip(PINS, (CASHIER, SUPERVISOR)):
			def new_pin():
				while True:
					pin = "".join(secrets.choice("0123456789") for _ in range(6))
					if pin not in taken and identity.pin_problem(pin, email) is None:
						return pin

			pin = resolve(state, name, new_pin)
			taken.add(pin)
			identity.set_pin(email, pin, by="Administrator")
		frappe.db.commit()
		update_site_config("daybox_cash_movement_account", account(frappe, "Till Cash Movements", cash_account, ""))
		update_site_config("daybox_require_movement_account", 1)

		# the healthcheck's own user: no roles, so health answers with liveness and versions only
		from frappe.core.doctype.user.user import generate_keys

		user(frappe, HEALTH, "Demo Healthcheck", [], user_type="Website User")
		generate_keys(HEALTH)
		u = frappe.get_doc("User", HEALTH)
		write_private(os.path.join(state, "health.header"), f"Authorization: token {u.api_key}:{u.get_password('api_secret')}\n")
		frappe.db.commit()
		write_private(marker, "")
		log(f"seeded {frappe.db.count('Item')} items, POS Profile {PROFILE!r}")
	frappe.destroy()
	write_env(state, site)


def write_env(state, site):
	"""Rewritten on every start so the URL follows DAYBOX_DEMO_PORT."""
	store = load(state)
	rows = {
		"DAYBOX_DEMO_URL": f"http://localhost:{os.environ.get('DAYBOX_DEMO_PORT') or 8080}",
		"DAYBOX_DEMO_SITE": site,
		"DAYBOX_DEMO_POS_PROFILE": PROFILE,
		"DAYBOX_DEMO_ADMIN_USER": "Administrator",
		"DAYBOX_DEMO_ADMIN_PASSWORD": store["DAYBOX_DEMO_ADMIN_PASSWORD"],
		"DAYBOX_DEMO_MANAGER_USER": MANAGER,
		"DAYBOX_DEMO_MANAGER_PASSWORD": store["DAYBOX_DEMO_MANAGER_PASSWORD"],
		"DAYBOX_DEMO_CASHIER_USER": CASHIER,
		"DAYBOX_DEMO_CASHIER_PIN": store["DAYBOX_DEMO_CASHIER_PIN"],
		"DAYBOX_DEMO_SUPERVISOR_USER": SUPERVISOR,
		"DAYBOX_DEMO_SUPERVISOR_PIN": store["DAYBOX_DEMO_SUPERVISOR_PIN"],
	}
	# quoted where needed, so both `. demo.env` and docker's --env-file read it
	write_private(os.path.join(state, "demo.env"), "".join(f"{k}={shlex.quote(v)}\n" for k, v in rows.items()))


if __name__ == "__main__":
	command, state_dir = sys.argv[1], sys.argv[2]
	if command == "preflight":
		preflight(state_dir)
	elif command == "admin-password":
		print(resolve(state_dir, "DAYBOX_DEMO_ADMIN_PASSWORD", random_password))
	elif command == "seed":
		seed(state_dir, sys.argv[3])
	else:
		die(f"unknown command {command!r}")
