# SPDX-License-Identifier: GPL-3.0-only
"""Money property vectors: random carts priced by ERPNext's own calculate_taxes_and_totals on an unsaved Sales Invoice
(the build price_preview ends in), written as a golden file the Rust engine replays (daybox-core/tests/money_property.rs).

Nothing is saved: every invoice stays in memory; the tax accounts and Item Tax Templates the "multi" kinds need are
inserted inside the same transaction, and the transaction is rolled back. Run from the bench root:
  PYTHONPATH=<adapter src> env/bin/python -m daybox_adapter.tests.gen_money_vectors <out.json> [count] [seed] [kind]
kind: single (default, the original one-row file), multi (tax tables, item-wise templates), prec0 / prec3 (currency
precision 0 or 3 with tax tables), returns (negative quantities, partial returns, tax tables), templated (Item Tax rows
on the items: net-rate ranges, valid_from dates and tax categories, so ERPNext picks and switches the template the way
the adapter's build does: set_missing_values' pick, then calculate without the bill discount, with it, and once more).
sales_team (contribution and incentive of each sales-team row, partner commission), loyalty (redemption against
temporary Loyalty Programs with tiers and fractional conversion factors: the preview's value and refusal against
validate_loyalty_points, the cash rest, the points earned), rules (random Pricing Rules and Coupon Codes per scenario in
a savepoint, with the bootstrap's rule_scope), uom (UOM conversion rows, UOM prices, whole-number UOMs), credit (credit-note
tenders, cash change and a write-off through sale._apply_tenders), taxadd (the templated kind with "Add Taxes from Item Tax
Template" on: short or empty tax tables, so the templates' accounts are added as rows by cartbuild.append_template_taxes
before ERPNext calculates). Everything they insert is rolled back and checked gone.
"""

import json
import random
import sys

import frappe
from frappe.utils import flt

SITE = "dbxr-pos.localhost"
COMPANY = "DayBox Test Co"
ITEM = "DBX-0009"
PROFILE = "DBX P6 Counter"
SUP = "daybox.supervisor@dbxr.test"
TAX_ACCOUNT = "Output Tax 18% - DBX"
TAX_RATES_K = [0, 5000, 12000, 18000, 28000, 12500, 3333, 125]  # thousandths of a percent


def minor(v):
	return int(round(flt(v) * 100))


def rand_case(rng):
	n = rng.randint(1, 30)
	lines = []
	for _ in range(n):
		qty_milli = rng.choice([1000, 2000, rng.randint(1, 50) * 1000, rng.randint(1, 20000), rng.choice([500, 250, 125, 1500, 333])])
		rate = rng.choice([rng.randint(1, 100000), rng.randint(1, 999) * 100 + rng.choice([0, 50, 99]), rng.randint(1, 5_000_000)])
		k = rng.random()
		if k < 0.6:
			disc = {"kind": "none"}
		elif k < 0.8:
			disc = {"kind": "pct", "bp": rng.choice([500, 1000, 1250, 333, 50, 2500, 3333, 4999])}
		else:
			disc = {"kind": "amt", "minor": rng.randint(0, rate // 2)}
		lines.append({"qty_milli": qty_milli, "rate": rate, "disc": disc})
	k = rng.random()
	if k < 0.5:
		bill = {"kind": "none"}
	elif k < 0.7:
		bill = {"kind": "pct_net", "bp": rng.choice([500, 1000, 250, 1250, 333])}
	elif k < 0.85:
		bill = {"kind": "pct_grand", "bp": rng.choice([500, 1000, 250, 1250])}
	else:
		# an amount bill discount, on the profile basis (Net Total or Grand Total); the adapter refuses one above the bill
		gross = sum(ln["rate"] * ln["qty_milli"] // 1000 for ln in lines) // 2
		bill = {"kind": rng.choice(["amt", "amt_grand"]), "minor": rng.randint(1, max(1, min(50000, gross)))}
	cfg = {"tax_rate_k": rng.choice(TAX_RATES_K), "tax_inclusive": rng.random() < 0.3, "rounded": rng.random() < 0.7}
	return {"lines": lines, "bill": bill, "config": cfg}


def price(case):
	"""The adapter's own build (cartbuild.build_invoice, as price_preview runs it, supervisor powers so the caps allow every
	generated discount), then the case's tax row and rounding switch on that invoice and ERPNext's recalculation."""
	from daybox_adapter.api import cartbuild, common

	profile = common.profile_for_user(PROFILE)
	lines = []
	for i, ln in enumerate(case["lines"]):
		d = ln["disc"]
		w = {"line_id": f"l{i}", "item_code": ITEM, "qty": ln["qty_milli"] / 1000, "uom": "Nos", "rate_minor": ln["rate"]}
		if d["kind"] == "pct":
			w["discount_pct"] = d["bp"] / 100
		elif d["kind"] == "amt" and d["minor"]:
			w["discount_amount_minor"] = d["minor"]
		lines.append(w)
	si = cartbuild.build_invoice({"lines": lines}, profile, {}, True, for_preview=True)
	si.disable_rounded_total = 0 if case["config"]["rounded"] else 1
	si.set("taxes", [])
	c = case["config"]
	if c["tax_rate_k"]:
		si.append("taxes", {"charge_type": "On Net Total", "account_head": TAX_ACCOUNT, "description": "Tax", "rate": c["tax_rate_k"] / 1000,
			"included_in_print_rate": 1 if c["tax_inclusive"] else 0})
	b = case["bill"]
	si.additional_discount_percentage, si.discount_amount = 0, 0
	if b["kind"] == "pct_net":
		si.apply_discount_on, si.additional_discount_percentage = "Net Total", b["bp"] / 100
	elif b["kind"] == "pct_grand":
		si.apply_discount_on, si.additional_discount_percentage = "Grand Total", b["bp"] / 100
	elif b["kind"] == "amt":
		si.apply_discount_on, si.discount_amount = "Net Total", b["minor"] / 100
	elif b["kind"] == "amt_grand":
		si.apply_discount_on, si.discount_amount = "Grand Total", b["minor"] / 100
	si.calculate_taxes_and_totals()
	return {
		"lines": [{"rate": minor(r.rate), "amount": minor(r.amount), "net_amount": minor(r.net_amount)} for r in si.items],
		"total": minor(si.total), "discount_amount": minor(si.discount_amount), "net_total": minor(si.net_total),
		"tax_amount": minor(si.total_taxes_and_charges), "grand_total": minor(si.grand_total),
		"rounded_total": minor(si.rounded_total) if c["rounded"] else minor(si.grand_total),
		"rounding_adjustment": minor(si.rounding_adjustment),
	}


MULTI_ITEMS = ["DBX-0181", "DBX-0182", "DBX-0183", "DBX-0184"]
EXTRA_ACCOUNTS = ["DBXMP Tax A", "DBXMP Tax B", "DBXMP Tax C"]
CREATED = []  # (doctype, name) inserted for the run: rolled back, and their cache entries dropped
RATE_POOL_K = [0, 1000, 2500, 5000, 9000, 12000, 18000, 28000, 12500, 3333, 125, -1000, -2000, -10000]


def setup_multi(rng):
	"""Tax accounts and Item Tax Templates for the tax-table kinds, inserted in the open transaction (rolled back)."""
	frappe.set_user("Administrator")
	abbr = frappe.get_cached_value("Company", COMPANY, "abbr")
	accounts = [TAX_ACCOUNT, "Output Tax 5% - DBX"]
	for a in EXTRA_ACCOUNTS:
		name = f"{a} - {abbr}"
		if not frappe.db.exists("Account", name):
			frappe.get_doc({"doctype": "Account", "account_name": a, "parent_account": f"Duties and Taxes - {abbr}", "company": COMPANY,
				"account_type": "Tax", "is_group": 0}).insert(ignore_permissions=True)
			CREATED.append(("Account", name))
		accounts.append(name)
	for code in MULTI_ITEMS:
		item = frappe.get_doc("Item", code)
		assert not item.taxes, f"{code} has item taxes"
	templates = {}
	for t in range(6):
		rows = {}
		for acc in rng.sample(accounts, rng.randint(1, 3)):
			rows[acc] = "NA" if rng.random() < 0.25 else rng.choice([0, 5000, 12000, 18000, 2500, 28000, 12500])
		title = f"DBXMP ITT {t} {rng.randint(0, 10**9)}"
		doc = frappe.get_doc({"doctype": "Item Tax Template", "title": title, "company": COMPANY, "taxes": [
			{"tax_type": acc, "tax_rate": 0 if r == "NA" else r / 1000, "not_applicable": 1 if r == "NA" else 0} for acc, r in rows.items()]})
		doc.insert(ignore_permissions=True)
		CREATED.append(("Item Tax Template", doc.name))
		templates[doc.name] = rows
	frappe.set_user(SUP)
	return accounts, templates


def rand_taxes(rng, accounts, precision):
	n = rng.randint(1, 4)
	rows = []
	for i in range(n):
		kinds = ["On Net Total"] if i == 0 else ["On Net Total", "On Previous Row Amount", "On Previous Row Total"]
		kinds.append("Actual")
		ct = rng.choice(kinds)
		row = {"charge_type": ct, "account": rng.choice(accounts), "rate_k": rng.choice(RATE_POOL_K), "included": False, "row_id": None,
			"actual_minor": None}
		if ct.startswith("On Previous"):
			row["row_id"] = rng.randint(1, i)
		if ct == "Actual":
			row["rate_k"] = 0
			row["actual_minor"] = rng.choice([rng.randint(1, 5000) * 10 ** max(precision - 2, 0), rng.randint(1, 99), 10 ** precision * rng.randint(1, 200)])
		elif rng.random() < 0.35:
			# included in the print rate, only where ERPNext allows it
			if ct == "On Net Total" or (ct == "On Previous Row Amount" and rows[row["row_id"] - 1]["included"]) or \
				(ct == "On Previous Row Total" and all(r["included"] for r in rows[: row["row_id"]])):
				row["included"] = True
		rows.append(row)
	return rows


RANGE_EDGES = [50, 100, 250, 500, 1000]  # currency units: net-rate range boundaries the templated rates land on
PAST, FUTURE = "2020-01-01", "2099-01-01"


def setup_item_taxes(rng, templates):
	"""Item Tax rows on the templated kind's items (inserted in the open transaction, rolled back): plain rows, net-rate
	ranges split at an edge, a dated row (past or future) and a row of another tax category."""
	names = sorted(templates)
	cats = frappe.get_all("Tax Category", pluck="name", limit=1)
	rules = {}
	for code in MULTI_ITEMS:
		rows = []
		shape = rng.choice(["plain", "split", "split", "split3", "dated", "category", "gap"])
		edge = rng.choice(RANGE_EDGES)
		pick = lambda: rng.choice(names)  # noqa: E731
		if shape == "plain":
			rows.append({"template": pick(), "min": 0, "max": 0})
		elif shape == "split":
			rows += [{"template": pick(), "min": 0, "max": edge}, {"template": pick(), "min": edge + 0.01, "max": 10**7}]
		elif shape == "split3":
			e2 = edge * 2
			rows += [{"template": pick(), "min": 0, "max": edge}, {"template": pick(), "min": edge, "max": e2},
				{"template": pick(), "min": e2, "max": 10**7}]
		elif shape == "dated":
			rows += [{"template": pick(), "min": 0, "max": 0}, {"template": pick(), "min": 0, "max": 0, "valid_from": rng.choice([PAST, FUTURE])},
				{"template": pick(), "min": 0, "max": edge, "valid_from": PAST}]
		elif shape == "category":
			if cats:
				rows.append({"template": pick(), "min": 0, "max": 0, "tax_category": cats[0]})
			rows += [{"template": pick(), "min": 0, "max": edge}, {"template": pick(), "min": edge + 0.01, "max": 10**7}]
		else:  # gap: no template at rate 0, so ERPNext never sets (or switches) one
			rows += [{"template": pick(), "min": edge, "max": 10**7}]
		for i, r in enumerate(rows):
			frappe.get_doc({"doctype": "Item Tax", "parent": code, "parenttype": "Item", "parentfield": "taxes", "idx": i + 1,
				"item_tax_template": r["template"], "minimum_net_rate": r["min"], "maximum_net_rate": r["max"],
				"valid_from": r.get("valid_from"), "tax_category": r.get("tax_category")}).db_insert()
		frappe.clear_document_cache("Item", code)
		rules[code] = [{"template": r["template"], "valid_from": r.get("valid_from"), "min_net_rate": r["min"], "max_net_rate": r["max"],
			"tax_category": r.get("tax_category") or "", "source": ""} for r in rows]
	return rules


def rand_case_multi(rng, accounts, templates, kind, rules=None):
	precision = {"prec0": 0, "prec3": 3}.get(kind, 2)
	scale = 10 ** precision
	is_return = kind == "returns"
	n = rng.randint(1, 12)
	lines = []
	for _ in range(n):
		qty_milli = rng.choice([1000, 2000, rng.randint(1, 20) * 1000, rng.randint(1, 20000), 500, 333])
		# a rate in minor units of the currency (precision 0: whole units, 3: thousandths)
		rate = rng.choice([rng.randint(1, 1000) * scale // 100 or 1, rng.randint(1, 100000) * scale // 100 or 1, rng.randint(1, 99999)])
		if rules is not None and rng.random() < 0.4:
			# on, just above or just below a range edge (a bill discount then moves the net rate across it)
			rate = max(1, rng.choice(RANGE_EDGES) * scale + rng.choice([0, 1, -1, 2 * scale, -2 * scale]))
		k = rng.random()
		if k < 0.6:
			disc = {"kind": "none"}
		elif k < 0.8:
			disc = {"kind": "pct", "bp": rng.choice([500, 1000, 1250, 333, 50, 2500])}
		else:
			disc = {"kind": "amt", "minor": rng.randint(0, rate // 2)}
		lines.append({"item": rng.choice(MULTI_ITEMS), "qty_milli": -qty_milli if is_return else qty_milli, "rate": rate, "disc": disc})
	k = rng.random()
	if k < 0.4:
		bill = {"kind": "none"}
	elif k < 0.6:
		bill = {"kind": "pct_net", "bp": rng.choice([500, 1000, 250, 1250, 333])}
	elif k < 0.8:
		bill = {"kind": "pct_grand", "bp": rng.choice([500, 1000, 250, 1250])}
	elif is_return:
		bill = {"kind": "none"}
	else:
		gross = sum(ln["rate"] * ln["qty_milli"] // 1000 for ln in lines) // 3
		bill = {"kind": rng.choice(["amt", "amt_grand"]), "minor": rng.randint(1, max(1, min(50 * scale, gross)))}
	taxes = rand_taxes(rng, accounts, precision)
	if kind == "taxadd":
		taxes = taxes[: rng.choice([0, 0, 1, 1, 2])]  # a prefix keeps row_id references valid; templates add the rest
	item_tax = {}
	names = sorted(templates)
	for code in MULTI_ITEMS:
		if rules is None and rng.random() < 0.4:
			item_tax[code] = rng.choice(names)
	cfg = {"rounded": rng.random() < 0.7, "taxes": taxes, "item_tax_template": item_tax,
		"item_tax": {code: templates[t] for code, t in item_tax.items()}, "is_return": is_return}
	if rules is not None:
		cfg["item_tax_rules"] = rules
		cfg["templates"] = templates
	if kind == "taxadd":
		cfg["add_taxes_from_item_tax_template"] = True
		cfg["template_accounts"] = {name: list(rows) for name, rows in templates.items()}  # row order (JSON objects lose it)
	return {"kind": kind, "precision": precision, "lines": lines, "bill": bill, "config": cfg}


def price_multi(case, after=None):
	"""The adapter's build for the item rows, then the case's currency precision, prices, tax table and item tax
	templates on the unsaved invoice, and ERPNext's recalculation."""
	import frappe.model.meta as meta
	from daybox_adapter.api import cartbuild, common

	p = case["precision"]
	scale = 10 ** p
	profile = common.profile_for_user(PROFILE)
	wl = [{"line_id": f"l{i}", "item_code": ln["item"], "qty": abs(ln["qty_milli"]) / 1000, "uom": "Nos", "rate_minor": 100}
		for i, ln in enumerate(case["lines"])]
	si = cartbuild.build_invoice({"lines": wl}, profile, {}, True, for_preview=True)
	orig = meta.get_currency_precision
	meta.get_currency_precision = lambda: p
	try:
		si = frappe.copy_doc(si)  # a fresh document: no precision cached at precision 2
		c = case["config"]
		si.is_return = 1 if c["is_return"] else 0
		si.return_against = None
		si.disable_rounded_total = 0 if c["rounded"] else 1
		si.additional_discount_percentage, si.discount_amount = 0, 0
		for row, ln in zip(si.items, case["lines"], strict=True):
			d = ln["disc"]
			row.qty = ln["qty_milli"] / 1000
			row.price_list_rate = ln["rate"] / scale
			row.rate = 0
			row.discount_percentage = d["bp"] / 100 if d["kind"] == "pct" else 0
			row.discount_amount = d["minor"] / scale if d["kind"] == "amt" else 0
			row.margin_type, row.margin_rate_or_amount = None, 0
			row.pricing_rules = None
			row.item_tax_template = c["item_tax_template"].get(ln["item"])
			if "item_tax_rules" in c:
				# set_missing_values' pick: get_item_details has no net rate yet (base_net_rate 0)
				from erpnext.stock.get_item_details import ItemDetailsCtx, get_item_tax_template

				ctx = ItemDetailsCtx({"company": si.company, "tax_category": si.get("tax_category"), "posting_date": si.posting_date,
					"transaction_date": si.posting_date, "base_net_rate": 0})
				row.item_tax_template = get_item_tax_template(ctx, frappe.get_cached_doc("Item", ln["item"]))
		si.set("taxes", [])
		for t in c["taxes"]:
			si.append("taxes", {"charge_type": t["charge_type"], "account_head": t["account"], "description": "Tax",
				"rate": t["rate_k"] / 1000, "row_id": str(t["row_id"]) if t["row_id"] else None,
				"included_in_print_rate": 1 if t["included"] else 0,
				"tax_amount": (t["actual_minor"] / scale) if t["charge_type"] == "Actual" else 0})
		si.ignore_pricing_rule = 1
		if c.get("add_taxes_from_item_tax_template"):
			cartbuild.append_template_taxes(si, force=True)  # the build's step, after set_missing_values' pick
		if "item_tax_rules" in c:
			si.calculate_taxes_and_totals()  # cartbuild: the build's own calculation, before the bill discount
		b = case["bill"]
		if b["kind"] == "pct_net":
			si.apply_discount_on, si.additional_discount_percentage = "Net Total", b["bp"] / 100
		elif b["kind"] == "pct_grand":
			si.apply_discount_on, si.additional_discount_percentage = "Grand Total", b["bp"] / 100
		elif b["kind"] == "amt":
			si.apply_discount_on, si.discount_amount = "Net Total", b["minor"] / scale
		elif b["kind"] == "amt_grand":
			si.apply_discount_on, si.discount_amount = "Grand Total", b["minor"] / scale
		si.calculate_taxes_and_totals()
		if "item_tax_rules" in c:
			si.calculate_taxes_and_totals()  # the insert's validate recalculates once more
		assert si.precision("grand_total") == p, si.precision("grand_total")
		m = lambda v: int(round(flt(v) * scale))  # noqa: E731
		extra = after(si, m) if after else {}
		return extra | {
			"lines": [{"rate": m(r.rate), "amount": m(r.amount), "net_amount": m(r.net_amount)} for r in si.items],
			"taxes": [{"tax_amount": m(t.tax_amount), "tax_amount_after_discount": m(t.tax_amount_after_discount_amount), "total": m(t.total)}
				for t in si.taxes],
			"total": m(si.total), "discount_amount": m(si.discount_amount), "net_total": m(si.net_total),
			"tax_amount": m(si.total_taxes_and_charges), "grand_total": m(si.grand_total),
			"rounded_total": m(si.rounded_total) if c["rounded"] else m(si.grand_total),
			"rounding_adjustment": m(si.rounding_adjustment),
			"item_tax_templates": [r.item_tax_template or None for r in si.items],
			"posting_date": str(si.posting_date),
			"tax_category": si.get("tax_category") or "",
			"tax_accounts": [t.account_head for t in si.taxes],
		}
	finally:
		meta.get_currency_precision = orig


# ---- sales team, loyalty, pricing rules / coupons, UOM conversion, credit-note tenders and write-off ---------------------
# Each kind inserts what it needs (Sales Persons, Loyalty Programs and point entries, Pricing Rules and Coupon Codes, UOM
# conversion rows and Item Prices) in the open transaction; main() rolls it back and asserts every inserted name is gone.

SP_RATES = ["0", "2.5", "5", "7.25", "10", "12.5", "33.333", "0.125", "1", "99.99"]
PARTNER = "DBX Partner Kiosk"


def _insert(doc):
	doc.insert(ignore_permissions=True)
	CREATED.append((doc.doctype, doc.name))
	return doc


def setup_team(rng):
	frappe.set_user("Administrator")
	people = []
	for i in range(8):
		d = _insert(frappe.get_doc({"doctype": "Sales Person", "sales_person_name": f"DBXMT SP {i} {rng.randint(0, 10**9)}",
			"parent_sales_person": "Sales Team", "is_group": 0, "enabled": 1, "commission_rate": rng.choice(SP_RATES)}))
		people.append({"sp": d.name, "rate": d.commission_rate})
	frappe.set_user(SUP)
	return people


def even_bp(n):
	each, rest = divmod(10000, n)
	return [each + (1 if i < rest else 0) for i in range(n)]


def rand_team(rng, people):
	k = rng.randint(1, 5)
	who = rng.sample(people, k)
	if k == 1 or rng.random() < 0.4:
		bps = even_bp(k)
	else:
		cuts = sorted(rng.sample(range(1, 10000), k - 1))
		bps = [b - a for a, b in zip([0, *cuts], [*cuts, 10000], strict=True)]
	# the row's rate is what the till sends; ERPNext always takes the Sales Person's own (master_rate)
	return [{"sp": p["sp"], "bp": bp, "rate": rng.choice([p["rate"], rng.choice(SP_RATES)]), "master_rate": p["rate"]}
		for p, bp in zip(who, bps, strict=True)]


def team_after(case):
	def after(si, m):
		c = case["config"]
		si.set("sales_team", [])
		for t in c["team"]:
			si.append("sales_team", {"sales_person": t["sp"], "allocated_percentage": t["bp"] / 100, "commission_rate": t["rate"]})
		if c["partner_rate"] is None:
			si.sales_partner, si.commission_rate = None, 0
		else:
			si.sales_partner, si.commission_rate = PARTNER, c["partner_rate"]
		si.calculate_commission()
		si.calculate_contribution()
		return {"eligible": m(si.amount_eligible_for_commission), "total_commission": m(si.total_commission),
			"team": [{"allocated_amount": m(r.allocated_amount), "incentives": m(r.incentives)} for r in si.sales_team]}
	return after


LP_CONV = [1, 0.5, 0.25, 0.1, 0.01, 0.333, 2, 1.5, 0.05, 0.37, 0.125, 3]
LP_COLLECT = [1, 10, 100, 0.5, 3.33, 25, 7]


def setup_loyalty(rng):
	"""Loyalty Programs (tiers by spend), one customer each with an opening points balance; all in the transaction."""
	frappe.set_user("Administrator")
	custs = []
	expense = frappe.db.get_value("Loyalty Program", {"company": COMPANY}, "expense_account") or f"Tax Expense - {frappe.get_cached_value('Company', COMPANY, 'abbr')}"
	cc = frappe.db.get_value("Loyalty Program", {"company": COMPANY}, "cost_center")
	group = frappe.db.get_value("Customer", {"loyalty_program": ["is", "set"]}, ["customer_group", "territory"], as_dict=True)
	for i in range(10):
		conv = rng.choice(LP_CONV)
		n = rng.choice([1, 1, 2, 3])
		mins = sorted({0, *rng.sample([200, 500, 1000, 5000, 20000], n - 1)})
		tiers = [{"tier_name": f"T{j}", "min_spent": ms, "collection_factor": rng.choice(LP_COLLECT)} for j, ms in enumerate(mins)]
		lp = _insert(frappe.get_doc({"doctype": "Loyalty Program", "loyalty_program_name": f"DBXML LP {i} {rng.randint(0, 10**9)}",
			"loyalty_program_type": "Multiple Tier Program" if len(tiers) > 1 else "Single Tier Program", "company": COMPANY,
			"conversion_factor": conv, "expense_account": expense, "cost_center": cc, "from_date": "2020-01-01", "collection_rules": tiers}))
		cust = _insert(frappe.get_doc({"doctype": "Customer", "customer_name": f"DBXML Cust {i} {rng.randint(0, 10**9)}",
			"customer_type": "Individual", "customer_group": group.customer_group, "territory": group.territory, "loyalty_program": lp.name}))
		balance = rng.choice([5, 50, 300, 1000, 25000, 123457])
		spent = rng.choice([0, 300, 999.99, 1000, 4999.5, 60000])
		e = frappe.get_doc({"doctype": "Loyalty Point Entry", "loyalty_program": lp.name, "loyalty_program_tier": "T0", "customer": cust.name,
			"company": COMPANY, "loyalty_points": balance, "purchase_amount": spent, "expiry_date": "2099-12-31", "posting_date": "2020-01-02"})
		e.name = f"DBXML-LPE-{rng.randint(0, 10**12)}"
		e.db_insert()
		CREATED.append(("Loyalty Point Entry", e.name))
		custs.append({"customer": cust.name, "program": lp.name, "conversion_factor": conv, "balance": balance, "spent": spent, "tiers": tiers})
	frappe.set_user(SUP)
	return custs


def loyalty_after(case, profile):
	from daybox_adapter.api import cartbuild, common, pricing
	from daybox_adapter.api.errors import DayBoxError
	from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_program_details_with_points
	from frappe.utils import cint

	def after(si, m):
		c = case["config"]
		cust, pts = c["customer"], c["points"]
		out = {}
		si.customer = cust
		payable = m(si.rounded_total if c["rounded"] else si.grand_total)
		try:
			pv = pricing.loyalty_preview.__wrapped__(customer=cust, payable_minor=max(payable, 0), redeem_points=pts, pos_profile=PROFILE)
			out["preview"] = {k: pv[k] for k in ("balance_points", "redeem_value_minor", "max_redeem_points", "earn_points")}
		except DayBoxError as e:
			out["preview"] = {"refused": str(e)[:160]}
		# Session::earn_preview asks with the grand total when rounding moved it (ERPNext earns on the grand total)
		out["preview_earn"] = out["preview"].get("earn_points")
		grand = m(si.grand_total)
		if grand != payable and "refused" not in out["preview"]:
			try:
				out["preview_earn"] = pricing.loyalty_preview.__wrapped__(customer=cust, payable_minor=max(grand, 0), redeem_points=pts,
					pos_profile=PROFILE)["earn_points"]
			except DayBoxError:
				pass
		try:
			cartbuild._redeem(si, {"redeem_loyalty_points": 1, "loyalty_points": pts}, profile, cust, lock=False)
		except DayBoxError as e:
			out["erp_refused"] = str(e)[:160]
			return out
		out["loyalty_amount_raw"] = repr(pts * flt(c["conversion_factor"]))
		out["loyalty_amount"] = m(si.loyalty_amount)
		value = out["preview"].get("redeem_value_minor", out["loyalty_amount"])
		cash = payable - value
		si.set("payments", [])
		if cash > 0:
			si.append("payments", {"mode_of_payment": "Cash", "type": "Cash", "amount": cash / 100})
		si.calculate_taxes_and_totals()
		out["paid"], out["outstanding"] = m(si.paid_amount), m(si.outstanding_amount)
		# the points this sale earns, as make_loyalty_point_entry computes them at submit: the insert's validate has put
		# validate_loyalty_points' unrounded product back into loyalty_amount by then
		current = flt(si.grand_total) - cint(pts * flt(c["conversion_factor"]))
		with common.elevated():
			det = get_loyalty_program_details_with_points(cust, company=si.company, current_transaction_amount=current,
				loyalty_program=si.loyalty_program, expiry_date=si.posting_date, include_expired_entry=True)
		out["earn"] = cint(current / (det.collection_factor or 1.0))
		return out
	return after


# pricing rules: per scenario a fresh rule set (savepoint), the scope the bootstrap reports for it, then carts
RULE_GROUP = "Electronics"


def make_rules(rng):
	"""1-4 random selling Pricing Rules on the MULTI items (in the savepoint), and maybe a coupon on one of them."""
	frappe.set_user("Administrator")
	frappe.db.sql("update `tabPricing Rule` set disable=1 where selling=1")  # the site's own rules (rolled back)
	rules, coupon = [], None
	for i in range(rng.randint(1, 4)):
		apply_on = rng.choice(["Item Code", "Item Code", "Item Group", "Transaction"])
		product = apply_on != "Transaction" and rng.random() < 0.2
		d = {"doctype": "Pricing Rule", "title": f"DBXMR {i} {rng.randint(0, 10**9)}", "apply_on": apply_on, "selling": 1,
			"company": COMPANY, "currency": "INR", "price_or_product_discount": "Product" if product else "Price",
			"priority": rng.choice([None, 1, 2, 5]), "apply_multiple_pricing_rules": rng.random() < 0.3,
			"min_qty": rng.choice([0, 0, 2, 5]), "max_qty": rng.choice([0, 0, 0, 10]), "min_amt": rng.choice([0, 0, 200, 1000]),
			"max_amt": rng.choice([0, 0, 0, 5000])}
		if d["max_qty"] and d["max_qty"] < d["min_qty"]:
			d["max_qty"] = 0
		if apply_on == "Item Code":
			d["items"] = [{"item_code": x} for x in rng.sample(MULTI_ITEMS, rng.randint(1, 2))]
		elif apply_on == "Item Group":
			d["item_groups"] = [{"item_group": RULE_GROUP}]
		if product:
			d.update({"same_item": 1 if rng.random() < 0.6 else 0, "free_qty": rng.choice([1, 2]), "is_recursive": 0})
			if not d["same_item"]:
				d["free_item"] = rng.choice(MULTI_ITEMS)
		else:
			kind = rng.choice(["Discount Percentage", "Discount Percentage", "Discount Amount", "Rate"])
			d["rate_or_discount"] = kind
			if kind == "Discount Percentage":
				d["discount_percentage"] = rng.choice([5, 10, 12.5, 33.33, 50])
			elif kind == "Discount Amount":
				d["discount_amount"] = rng.choice([1, 2.5, 10, 0.33])
			else:
				d["rate"] = rng.choice([99, 100.5, 120, 77.77])
			if apply_on == "Transaction":
				d["apply_discount_on"] = rng.choice(["Grand Total", "Net Total"])
		if rng.random() < 0.2:
			d["coupon_code_based"] = 1
		try:
			doc = frappe.get_doc(d)
			doc.insert(ignore_permissions=True)
		except frappe.ValidationError:
			continue
		rules.append(doc.name)
		if d.get("coupon_code_based") and coupon is None:
			used, maxu = rng.choice([(0, 0), (0, 5), (4, 5), (5, 5)])
			cc = frappe.get_doc({"doctype": "Coupon Code", "coupon_name": f"DBXMC {rng.randint(0, 10**9)}", "coupon_type": "Promotional",
				"pricing_rule": doc.name, "maximum_use": maxu, "valid_from": "2020-01-01"})
			cc.insert(ignore_permissions=True)
			if used:
				frappe.db.set_value("Coupon Code", cc.name, "used", used, update_modified=False)
			coupon = {"name": cc.name, "used": used, "maximum_use": maxu}
	frappe.set_user(SUP)
	return rules, coupon


def rules_case(rng, scope, coupon):
	n = rng.randint(1, 6)
	lines = []
	for _ in range(n):
		qty = rng.choice([1000, 2000, 3000, 5000, 6000, 10000, 12000, 500])
		k = rng.random()
		disc = {"kind": "none"} if k < 0.85 else {"kind": "pct", "bp": rng.choice([500, 1000])}
		lines.append({"item": rng.choice(MULTI_ITEMS), "qty_milli": qty, "disc": disc})
	bill = {"kind": "none"} if rng.random() < 0.8 else {"kind": "pct_grand", "bp": 500}
	use_coupon = bool(coupon) and rng.random() < 0.6
	return {"kind": "rules", "precision": 2, "lines": lines, "bill": bill,
		"config": {"rounded": True, "tax_rate_k": rng.choice([0, 18000, 5000]), "tax_inclusive": rng.random() < 0.3,
			"coupon": coupon if use_coupon else None, "scope": scope}}


def price_rules(case, profile):
	"""The adapter's own build with the pricing rules live (price list rates, rules, free items, coupon), then the case's
	single tax row and ERPNext's recalculation. Lines carry their price-list rate for the engine."""
	from daybox_adapter.api import cartbuild, common
	from daybox_adapter.api.errors import DayBoxError

	c = case["config"]
	wl = []
	for i, ln in enumerate(case["lines"]):
		w = {"line_id": f"l{i}", "item_code": ln["item"], "qty": ln["qty_milli"] / 1000, "uom": "Nos"}
		if ln["disc"]["kind"] == "pct":
			w["discount_pct"] = ln["disc"]["bp"] / 100
		wl.append(w)
	cart = {"lines": wl}
	if c["coupon"]:
		cart["coupon_code"] = c["coupon"]["name"]
	if case["bill"]["kind"] == "pct_grand":
		cart["additional_discount_pct"] = case["bill"]["bp"] / 100
	sp = "dbxm_cart"
	frappe.db.savepoint(sp)  # returns nothing: keep the name (rollback(save_point=None) is a full rollback)
	try:
		if c["coupon"]:  # the till's coupon_check, then ERPNext's own check at insert
			from daybox_adapter.api import pricing
			from erpnext.accounts.doctype.pricing_rule.utils import validate_coupon_code

			pricing.coupon_check.__wrapped__(c["coupon"]["name"], profile.customer, PROFILE)
			validate_coupon_code(c["coupon"]["name"])
		si = cartbuild.build_invoice(cart, profile, {}, True, for_preview=True)
		si.disable_rounded_total = 0
		si.set("taxes", [])
		if c["tax_rate_k"]:
			si.append("taxes", {"charge_type": "On Net Total", "account_head": TAX_ACCOUNT, "description": "Tax", "rate": c["tax_rate_k"] / 1000,
				"included_in_print_rate": 1 if c["tax_inclusive"] else 0})
		si.calculate_taxes_and_totals()
		effects = cartbuild.server_effects(si)
	except (DayBoxError, frappe.ValidationError) as e:
		frappe.db.rollback(save_point=sp)
		return {"refused": frappe.utils.strip_html(str(e))[:200]}
	m = lambda v: int(round(flt(v) * 100))  # noqa: E731
	out = {
		"list_rates": [m(frappe.db.get_value("Item Price", {"item_code": ln["item"], "price_list": profile.selling_price_list, "uom": "Nos"}, "price_list_rate"))
			for ln in case["lines"]],
		"rows": [{"item": r.item_code, "qty_milli": int(round(flt(r.qty) * 1000)), "rate": m(r.rate), "amount": m(r.amount),
			"free": bool(r.get("is_free_item")), "rules": cartbuild._row_rules(r)} for r in si.items],
		"effects": [{"kind": e["kind"], "amount": e["amount_minor"], "ref": e["ref_id"]} for e in effects],
		"total": m(si.total), "discount_amount": m(si.discount_amount), "net_total": m(si.net_total),
		"tax_amount": m(si.total_taxes_and_charges), "grand_total": m(si.grand_total), "rounded_total": m(si.rounded_total),
	}
	frappe.db.rollback(save_point=sp)
	return out


# UOM conversion: extra UOM rows (fractional factors, whole and fractional UOMs) and UOM prices on the MULTI items
UOM_POOL = [("Box", [12, 6, 2.5, 24, 0.5]), ("Pair", [2, 0.5, 1.5]), ("Kg", [0.333333333, 0.001, 2.5, 1.25, 0.125]),
	("Litre", [0.75, 3.333, 1.0]), ("Gram", [0.001, 0.0005, 0.01])]


def setup_uoms(rng):
	frappe.set_user("Administrator")
	conf = {}
	for code in MULTI_ITEMS:
		rows = {}
		for uom, factors in rng.sample(UOM_POOL, rng.randint(2, 4)):
			rows[uom] = rng.choice(factors)
		for i, (uom, f) in enumerate(rows.items()):
			frappe.get_doc({"doctype": "UOM Conversion Detail", "parent": code, "parenttype": "Item", "parentfield": "uoms",
				"idx": 10 + i, "uom": uom, "conversion_factor": f}).db_insert()
		frappe.clear_document_cache("Item", code)
		prices = {}
		for uom in rows:
			if rng.random() < 0.35:  # an explicit price for this UOM; else the stock price times the factor
				p = rng.choice([999, 1234.5, 49.99, 0.07, 250])
				ip = _insert(frappe.get_doc({"doctype": "Item Price", "item_code": code, "price_list": "Standard Selling", "uom": uom,
					"price_list_rate": p, "selling": 1}))
				prices[uom] = int(round(p * 100))
		stock_price = flt(frappe.db.get_value("Item Price", {"item_code": code, "price_list": "Standard Selling", "uom": "Nos"}, "price_list_rate"))
		conf[code] = {"stock_uom": "Nos", "stock_price_minor": int(round(stock_price * 100)), "uoms": rows, "uom_prices": prices}
	whole = set(frappe.get_all("UOM", filters={"must_be_whole_number": 1}, pluck="name"))
	frappe.set_user(SUP)
	return conf, sorted(whole)


def uom_case(rng, conf, whole):
	n = rng.randint(1, 6)
	lines = []
	for _ in range(n):
		code = rng.choice(MULTI_ITEMS)
		uom = rng.choice(["Nos", *conf[code]["uoms"]])
		qty = rng.choice([1000, 2000, 3000, 7000, 12000]) if rng.random() < 0.8 else rng.choice([500, 250, 1500, 333, 1234, 12])
		lines.append({"item": code, "uom": uom, "qty_milli": qty, "disc": {"kind": "none"} if rng.random() < 0.8 else {"kind": "pct", "bp": 1000}})
	return {"kind": "uom", "precision": 2, "lines": lines, "bill": {"kind": "none"},
		"config": {"rounded": rng.random() < 0.7, "tax_rate_k": rng.choice([0, 18000]), "tax_inclusive": False, "items": conf,
			# the stock UOM (Nos) whole or fractional for this cart: ERPNext also refuses a fractional stock quantity
			"stock_whole": rng.random() < 0.3, "whole_uoms": whole}}


def price_uom(case, profile):
	from daybox_adapter.api import cartbuild
	from daybox_adapter.api.errors import DayBoxError
	from erpnext.utilities.transaction_base import validate_uom_is_integer

	c = case["config"]
	frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1 if c["stock_whole"] else 0, update_modified=False)  # rolled back
	c["whole_uoms"] = sorted(set(c["whole_uoms"]) - {"Nos"} | ({"Nos"} if c["stock_whole"] else set()))
	wl = []
	for i, ln in enumerate(case["lines"]):
		w = {"line_id": f"l{i}", "item_code": ln["item"], "qty": ln["qty_milli"] / 1000, "uom": ln["uom"]}
		if ln["disc"]["kind"] == "pct":
			w["discount_pct"] = ln["disc"]["bp"] / 100
		wl.append(w)
	try:
		si = cartbuild.build_invoice({"lines": wl}, profile, {}, True, for_preview=True)
	except (DayBoxError, frappe.ValidationError) as e:
		return {"refused": frappe.utils.strip_html(str(e))[:200]}
	si.ignore_pricing_rule = 1
	si.disable_rounded_total = 0 if c["rounded"] else 1
	si.set("taxes", [])
	if c["tax_rate_k"]:
		si.append("taxes", {"charge_type": "On Net Total", "account_head": TAX_ACCOUNT, "description": "Tax", "rate": c["tax_rate_k"] / 1000})
	for r in si.items:
		r.pricing_rules, r.discount_percentage = None, flt(r.discount_percentage) if r.discount_percentage else 0
	si.calculate_taxes_and_totals()
	m = lambda v: int(round(flt(v) * 100))  # noqa: E731
	out = {"lines": [{"price_list_rate": m(r.price_list_rate), "rate": m(r.rate), "amount": m(r.amount), "net_amount": m(r.net_amount),
		"stock_qty_milli": int(round(flt(r.stock_qty) * 1000)), "conversion_factor": flt(r.conversion_factor)} for r in si.items],
		"total": m(si.total), "net_total": m(si.net_total), "tax_amount": m(si.total_taxes_and_charges), "grand_total": m(si.grand_total),
		"rounded_total": m(si.rounded_total) if c["rounded"] else m(si.grand_total), "rounding_adjustment": m(si.rounding_adjustment),
		"discount_amount": m(si.discount_amount)}
	try:  # the insert's validate: whole-number UOMs on qty and on the stock quantity
		validate_uom_is_integer(si, "uom", "qty")
		validate_uom_is_integer(si, "stock_uom", "stock_qty")
	except frappe.ValidationError as e:
		out["whole_refused"] = frappe.utils.strip_html(str(e))[:200]
	return out


def credit_after(case, profile):
	"""Tenders on the priced invoice as submit_sale applies them: cash (with tendered change), credit notes (their balance
	checks are database lookups, skipped here: the amounts are what is tested) and a write-off of the shortfall."""
	from daybox_adapter.api import credit as credit_mod
	from daybox_adapter.api import sale
	from daybox_adapter.api.errors import DayBoxError

	def after(si, m):
		c = case["config"]
		payable = m(si.rounded_total if c["rounded"] else si.grand_total)
		t = c["tenders"]
		credit = [int(round(max(payable - t["short"], 0) * f)) for f in t["credit_frac"]]
		cash_applied = max(0, payable - sum(credit) - t["short"])
		tenders = [{"credit_note": f"CN-{i}", "amount_minor": a} for i, a in enumerate(credit) if a > 0]
		if cash_applied:
			tenders.append({"mode_of_payment": "Cash", "amount_minor": cash_applied, "tendered_minor": cash_applied + t["change"]})
		out = {"payable": payable, "credit": credit, "cash_applied": cash_applied}
		orig = credit_mod.validate
		credit_mod.validate = lambda *a, **k: None
		try:
			si.set("payments", [])
			r = sale._apply_tenders(si, tenders, profile, write_off_minor=t["write_off"] and t["short"])
			out.update({"paid": m(si.paid_amount), "change": m(si.change_amount), "outstanding": m(si.outstanding_amount),
				"write_off": m(si.write_off_amount), "credit_outstanding": sum(x["amount_minor"] for x in r["credit"]),
				"settle_outstanding": r["outstanding_minor"], "settle_write_off": r["write_off_minor"]})
		except DayBoxError as e:
			out["adapter_refused"] = str(e)[:160]
		finally:
			credit_mod.validate = orig
		return out
	return after


def rand_tenders(rng):
	k = rng.random()
	credit = [] if k < 0.3 else [rng.choice([0.1, 0.5, 0.333, 0.999, 1.0, 0.25]) for _ in range(rng.randint(1, 3))]
	if sum(credit) > 1:
		credit = [x / sum(credit) for x in credit]
	short = rng.choice([0, 0, 0, 1, 5, 49, 50, 99, 100])
	return {"credit_frac": credit, "short": short, "write_off": short > 0, "change": rng.choice([0, 0, 1, 50, 10000])}


NEW_KINDS = ("sales_team", "loyalty", "rules", "uom", "credit")


def run_new_kind(kind, rng, count):
	from daybox_adapter.api import cartbuild, common

	profile = common.profile_for_user(PROFILE)
	# the endpoints called directly below (loyalty_preview, coupon_check) want a live till session: this is no request
	common.require_cashier = lambda *a, **k: True
	cases = []
	if kind == "rules":
		per = 25
		for s in range((count + per - 1) // per):
			sp = "dbxm_scenario"
			frappe.db.savepoint(sp)
			rules, coupon = make_rules(rng)
			scope = cartbuild.rule_scope(profile)
			for _ in range(per):
				case = rules_case(rng, scope, coupon)
				case["id"], case["scenario"], case["rules"] = len(cases), s, rules
				case["erp"] = price_rules(case, profile)
				cases.append(case)
			frappe.db.rollback(save_point=sp)
			assert not any(frappe.db.exists("Pricing Rule", r) for r in rules), "a scenario rule survived its savepoint"
		return cases[:count]
	if kind == "uom":
		conf, whole = setup_uoms(rng)
		for i in range(count):
			case = uom_case(rng, conf, whole)
			case["id"] = i
			case["erp"] = price_uom(case, profile)
			cases.append(case)
		return cases
	accounts, templates = setup_multi(rng)
	people = setup_team(rng) if kind == "sales_team" else None
	custs = setup_loyalty(rng) if kind == "loyalty" else None
	for i in range(count):
		case = rand_case_multi(rng, accounts, templates, "multi")
		case["kind"], case["id"] = kind, i
		c = case["config"]
		if kind == "sales_team":
			c["team"] = rand_team(rng, people)
			c["partner_rate"] = rng.choice([None, None, 0, 3, 2.5, 12.345, 100])
			after = team_after(case)
		elif kind == "loyalty":
			cu = rng.choice(custs)
			c.update({"customer": cu["customer"], "conversion_factor": cu["conversion_factor"], "balance": cu["balance"], "tiers": cu["tiers"],
				"spent": cu["spent"]})
			c["points"] = rng.choice([1, 2, 3, 7, 10, 99, rng.randint(1, cu["balance"]), cu["balance"], cu["balance"] + 1, rng.randint(1, 20000)])
			after = loyalty_after(case, profile)
		else:
			c["tenders"] = rand_tenders(rng)
			after = credit_after(case, profile)
		try:
			case["erp"] = price_multi(case, after)
		except frappe.ValidationError as e:
			case["erp"] = {"refused": frappe.utils.strip_html(str(e))[:200]}
		cases.append(case)
	return cases


def main():
	out = sys.argv[1]
	count = int(sys.argv[2]) if len(sys.argv) > 2 else 2000
	seed = int(sys.argv[3]) if len(sys.argv) > 3 else 20261222
	kind = sys.argv[4] if len(sys.argv) > 4 else "single"
	frappe.init(site=SITE, sites_path="sites")
	frappe.connect()
	frappe.set_user(SUP)
	rng = random.Random(seed)
	cases = []
	try:
		if kind == "single":
			for i in range(count):
				case = rand_case(rng)
				case["id"] = i
				case["erp"] = price(case)
				cases.append(case)
		elif kind in NEW_KINDS:
			cases = run_new_kind(kind, rng, count)
		else:
			accounts, templates = setup_multi(rng)
			rules = setup_item_taxes(rng, templates) if kind in ("templated", "taxadd") else None
			for i in range(count):
				case = rand_case_multi(rng, accounts, templates, kind, rules)
				case["id"] = i
				try:
					case["erp"] = price_multi(case)
				except frappe.ValidationError as e:
					# ERPNext refuses the cart itself (kept, replayed as "ERPNext refuses", not compared)
					case["erp"] = {"refused": frappe.utils.strip_html(str(e))[:200]}
				cases.append(case)
	finally:
		frappe.db.rollback()
		for dt, name in CREATED:
			frappe.clear_document_cache(dt, name)
		for code in MULTI_ITEMS:
			frappe.clear_document_cache("Item", code)
		assert not any(frappe.db.exists(dt, name) for dt, name in CREATED), "rollback left a document"
		assert not frappe.db.sql("select name from `tabUOM Conversion Detail` where parent in %s and uom != 'Nos'", (tuple(MULTI_ITEMS),)), \
			"rollback left a UOM row"
		assert not frappe.db.exists("Pricing Rule", {"title": ["like", "DBXMR %"]}), "rollback left a pricing rule"
		assert not frappe.db.exists("Item Tax", {"parent": ["in", MULTI_ITEMS]}), "rollback left an item tax row"
		frappe.destroy()
	meta = {"rounding": "Banker's Rounding", "precision": 2, "seed": seed, "kind": kind}
	with open(out, "w") as f:
		json.dump({"meta": meta, "cases": cases}, f, separators=(",", ":"))
	print(f"wrote {len(cases)} cases to {out}")


if __name__ == "__main__":
	main()
