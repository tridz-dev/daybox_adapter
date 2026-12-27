# SPDX-License-Identifier: GPL-3.0-only
"""Receipt text channels over the tenant's own ERPNext configuration (no DayBox client, no stub).

SMS goes through ERPNext SMS Settings (``frappe.core...send_sms``, see ``bill._send_text``). WhatsApp goes through the tenant's
WhatsApp account as frappe_whatsapp (and Huf's bridge) model it: an Outgoing ``WhatsApp Message`` row sent from the default outgoing
``WhatsApp Account``. ``bill._provider("whatsapp")`` falls back to ``whatsapp_send`` when those doctypes and an account exist; a
site config or app hook entry in ``daybox_bill_providers`` still wins. Optional site config ``daybox_whatsapp_template`` names a
``WhatsApp Templates`` row for business-initiated messages (outside Meta's 24 hour window a free text is refused by Meta); its
placeholders are filled from the Sales Invoice by frappe_whatsapp itself.
"""

import frappe

DOCTYPES = ("WhatsApp Message", "WhatsApp Account")


def whatsapp_available() -> bool:
	"""The tenant has WhatsApp configured: the message doctype, the account doctype and at least one usable account."""
	try:
		if not all(frappe.db.exists("DocType", dt) for dt in DOCTYPES):
			return False
		return bool(frappe.db.exists("WhatsApp Account", {"is_default_outgoing": 1}) or frappe.db.exists("WhatsApp Account", {"status": "Active"}))
	except Exception:  # noqa: BLE001
		return False


def _insert_message(row):
	"""Insert the Outgoing ``WhatsApp Message`` (frappe_whatsapp sends it from ``before_insert``); the one call a test replaces."""
	account = frappe.db.get_value("WhatsApp Account", {"is_default_outgoing": 1}, "name")
	if account:
		row = {**row, "whatsapp_account": account}
	doc = frappe.get_doc(row)
	doc.insert(ignore_permissions=True)
	return doc


def whatsapp_send(channel, to, invoice, text):
	"""Send ``text`` (or the configured template for ``invoice``) as a WhatsApp Message from the tenant's account. Returns the
	provider contract ``{"status", "provider_ref", "error"}``; frappe_whatsapp sends from ``before_insert`` and raises on a refusal."""
	if not whatsapp_available():
		return {"status": "failed", "error": "no_provider"}
	template = frappe.conf.get("daybox_whatsapp_template")
	row = {"doctype": "WhatsApp Message", "type": "Outgoing", "to": str(to).lstrip("+"), "reference_doctype": "Sales Invoice",
		"reference_name": invoice}
	if template:
		row.update({"use_template": 1, "template": template, "message_type": "Template"})
	else:
		row.update({"message": text, "content_type": "text", "message_type": "Manual"})
	try:
		doc = _insert_message(row)
	except Exception as e:  # noqa: BLE001
		return {"status": "failed", "error": f"whatsapp_error: {str(e)[:200]}"}
	status = (doc.get("status") or "").lower()
	if status in ("failed", "error"):
		return {"status": "failed", "provider_ref": doc.name, "error": "whatsapp_failed"}
	return {"status": "sent" if status in ("success", "sent", "delivered", "read") else "queued", "provider_ref": doc.name}
