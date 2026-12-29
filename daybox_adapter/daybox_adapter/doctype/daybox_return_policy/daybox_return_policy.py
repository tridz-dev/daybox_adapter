# SPDX-License-Identifier: GPL-3.0-only
import frappe
from frappe.model.document import Document
from frappe.utils import cint


class DayBoxReturnPolicy(Document):
	def validate(self):
		if self.scope == "Selected stores" and not any(r.pos_profile or r.branch for r in self.get("stores") or []):
			frappe.throw("Selected stores needs at least one store or branch", title="Return policy")
		if cint(self.window_days) < 0:
			frappe.throw("Days cannot be negative", title="Return policy")
		if self.phone_min_digits not in (None, "") and cint(self.phone_min_digits) < 6:
			frappe.throw("A phone look-up needs at least 6 digits", title="Return policy")
		seen = set()
		for r in self.get("rules") or []:
			if r.applies_to in seen:
				frappe.throw(f"Only one rule for {r.applies_to}", title="Return policy")
			seen.add(r.applies_to)
