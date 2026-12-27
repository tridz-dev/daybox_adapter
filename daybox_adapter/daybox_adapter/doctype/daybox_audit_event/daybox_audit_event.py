# SPDX-License-Identifier: GPL-3.0-only
import frappe
from frappe.model.document import Document


class DayBoxAuditEvent(Document):
	"""Append-only: an event is written once. The ORM refuses every later save, rename and delete."""

	def before_save(self):
		if not self.flags.in_insert and not self.is_new():
			frappe.throw("DayBox Audit Event is append-only", frappe.PermissionError)

	def on_trash(self):
		frappe.throw("DayBox Audit Event is append-only", frappe.PermissionError)

	def before_rename(self, old, new, merge=False):
		frappe.throw("DayBox Audit Event is append-only", frappe.PermissionError)
