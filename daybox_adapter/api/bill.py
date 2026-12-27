# SPDX-License-Identifier: GPL-3.0-only
"""DBX-29 bill_preview, DBX-30 send_bill, DBX-33 bill_options, DBX-34 bill_send_status (R2).

The bill is rendered by ERPNext's own print engine (``get_html_and_style``) so a site's print format,
letterhead and language apply. Sending is a queue or a provider call, never inline PDF work: email goes to
the Email Queue (PDF rendered by the sender), SMS through SMS Settings, and SMS or WhatsApp through a
provider hook (``daybox_bill_providers`` in site config, dotted path to
``fn(channel, to, invoice, text) -> {"status", "provider_ref", "error"}``).
"""

import frappe
from frappe.utils import cint, flt

from daybox_adapter.api import cartbuild, common, identity
from daybox_adapter.api.errors import DayBoxError, fail

SI = "Sales Invoice"
DT = "DayBox Bill Send"
EQ_STATUS = {"Not Sent": "queued", "Sending": "queued", "Partially Sent": "queued", "Sent": "sent", "Error": "failed", "Expired": "failed"}


def _invoice_for_read(invoice):
	if not isinstance(invoice, str) or not frappe.db.exists(SI, invoice):
		fail("ItemNotFound", "Invoice not found", invoice=invoice)
	doc = frappe.get_doc(SI, invoice)
	if not doc.is_created_using_pos:
		fail("ProfileAccessDenied", "Not a POS invoice", invoice=invoice)
	common.profile_for_user(doc.pos_profile)
	if doc.owner != frappe.session.user and not common.is_supervisor():
		fail("ProfileAccessDenied", "Invoice belongs to another cashier", invoice=invoice)
	return doc


def _render(document, print_format, letterhead, language):
	from frappe.www.printview import get_html_and_style

	lang = frappe.local.lang
	try:
		if language:
			frappe.local.lang = language
		with common.elevated():
			if isinstance(document, str):
				return get_html_and_style(doc=SI, name=document, print_format=print_format, letterhead=letterhead)
			return get_html_and_style(doc=document.as_dict(convert_dates_to_str=True), print_format=print_format, letterhead=letterhead)
	finally:
		frappe.local.lang = lang


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def bill_preview(invoice: str | None = None, cart=None, print_format: str | None = None, letterhead: str | None = None,
	language: str | None = None, pos_profile: str | None = None):
	"""HTML and CSS of the bill. ``invoice``: a committed sale. ``cart``: an unsaved cart rendered as a
	draft (same server build as ``price_preview``); ``draft`` tells which."""
	is_sup = common.require_cashier()
	if bool(invoice) == bool(cart):
		fail("ValidationFailed", "send either invoice or cart", reason="invoice_or_cart")
	if invoice:
		doc = _invoice_for_read(invoice)
		profile = frappe.get_cached_doc("POS Profile", doc.pos_profile)
		target, draft = invoice, False
	else:
		cart = common.parse(cart)
		profile_name = pos_profile or cart.get("pos_profile") or frappe.db.get_value(
			"POS Opening Entry", {"user": frappe.session.user, "status": "Open", "docstatus": 1}, "pos_profile")
		profile = common.profile_for_user(profile_name)
		try:
			target = cartbuild.build_invoice(cart, profile, {"customer": cart.get("customer")}, is_sup and identity.role_approval_compat(), for_preview=True)
		except DayBoxError:
			raise
		except frappe.ValidationError as e:
			from daybox_adapter.api.sale import map_native

			map_native(e)
		frappe.db.rollback()
		target.name = "DRAFT"
		target.docstatus = 0
		draft = True
	pf = print_format or profile.print_format or None
	if pf and not frappe.db.exists("Print Format", {"name": pf, "doc_type": SI, "disabled": 0}):
		# review N11: the render runs elevated, so only an enabled Sales Invoice format may be asked for
		fail("ValidationFailed", f"Print Format {pf} not found or not for Sales Invoice", reason="print_format")
	if language and not frappe.db.exists("Language", {"name": language, "enabled": 1}):
		fail("ValidationFailed", f"Language {language} not found", reason="language")
	letterhead = letterhead or (target.get("letter_head") if not isinstance(target, str) else frappe.db.get_value(SI, target, "letter_head")) or profile.get("letter_head") or None
	if letterhead and not frappe.db.exists("Letter Head", {"name": letterhead, "disabled": 0}):
		# review D12: Letter Head HTML is rendered as a template while elevated; only an existing, enabled one may be named
		fail("ValidationFailed", f"Letter Head {letterhead} not found or disabled", reason="letterhead")
	res = _render(target, pf, letterhead, language)
	if not res.get("html"):
		fail("ValidationFailed", "The print format produced no HTML", reason="print_format", print_format=pf)
	return {"meta": common.meta(), "invoice": invoice, "draft": draft, "print_format": pf or "Standard",
		"html": res["html"], "style": res.get("style") or ""}


# ---- channels ---------------------------------------------------------------------------------


def _email_available():
	return bool(frappe.db.exists("Email Account", {"enable_outgoing": 1, "default_outgoing": 1}) or frappe.conf.get("mail_server"))


def _sms_native():
	return bool(frappe.db.get_single_value("SMS Settings", "sms_gateway_url"))


def _sms_hook():
	"""An app that replaced ERPNext's SMS sender (the ``send_sms`` hook); ``send_sms`` then calls it."""
	return bool(frappe.get_hooks("send_sms"))


def _provider(channel):
	"""Dotted path of the channel's provider: site config ``daybox_bill_providers`` first, then the
	``daybox_bill_providers`` hook of an installed app (``{"whatsapp": "app.module.fn"}``)."""
	conf = (frappe.conf.get("daybox_bill_providers") or {}).get(channel)
	if conf:
		return conf
	hooked = frappe.get_hooks("daybox_bill_providers")
	if isinstance(hooked, dict) and hooked.get(channel):
		v = hooked[channel]
		return v[-1] if isinstance(v, list) else v
	if channel == "whatsapp":  # the tenant's own WhatsApp account (frappe_whatsapp / Huf bridge doctypes), when it has one
		from daybox_adapter.api import providers

		if providers.whatsapp_available():
			return "daybox_adapter.api.providers.whatsapp_send"
	return None


NOT_CONFIGURED = ("no_outgoing_account", "sms_not_configured", "no_provider")


def _code(error):
	return "ChannelNotConfigured" if error in NOT_CONFIGURED else None


def _pdf_available(wkhtmltopdf):
	"""The attachment is rendered by the engine in Print Settings: wkhtmltopdf on the path, or the headless Chromium frappe
	downloads into the bench (``bench setup-chromium`` or first use) for ``chrome``."""
	import os

	if frappe.conf.get("daybox_pdf_available") or wkhtmltopdf:
		return True
	gen = frappe.db.get_single_value("Print Settings", "pdf_generator")
	return gen == "chrome" and os.path.isdir(frappe.utils.get_bench_path() + "/chromium")


def _auto_send():
	rows = frappe.get_all("Notification", filters={"document_type": SI, "enabled": 1},
		fields=["name", "channel", "event", "condition", "subject"])
	return [{"notification": r.name, "channel": (r.channel or "Email").lower(), "event": r.event, "condition": r.condition or None}
		for r in rows if (r.event or "") in ("New", "Submit", "Save", "Value Change")]


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def bill_options(invoice: str | None = None):
	"""Which send channels work for this site and bill, and what is already sent automatically."""
	common.require_cashier()
	doc = _invoice_for_read(invoice) if invoice else None
	import shutil

	channels = {
		"email": {"available": _email_available(), "queued": True, "reason": None if _email_available() else "no_outgoing_account"},
		"sms": {"available": _sms_native() or _sms_hook() or bool(_provider("sms")), "queued": False,
			"reason": None if (_sms_native() or _sms_hook() or _provider("sms")) else "sms_not_configured"},
		"whatsapp": {"available": bool(_provider("whatsapp")), "queued": False,
			"reason": None if _provider("whatsapp") else "no_provider"},
	}
	auto = _auto_send()
	for ch, cfg in channels.items():  # a Notification already sends this channel: do not offer a second, manual send
		hit = [a for a in auto if a["channel"] == ch]
		cfg["auto_configured"] = bool(hit)
		cfg["manual_send_offered"] = bool(cfg["available"]) and not any(not a["condition"] for a in hit)
		cfg["auto_notifications"] = [a["notification"] for a in hit]
	out = {"meta": common.meta(), "channels": channels, "auto_send": auto, "auto_send_active": bool(auto),
		"pdf_available": _pdf_available(shutil.which("wkhtmltopdf")),
		"pdf_generator": frappe.db.get_single_value("Print Settings", "pdf_generator") or "wkhtmltopdf",
		"print_formats": frappe.get_all("Print Format", filters={"doc_type": SI, "disabled": 0}, pluck="name")}
	if doc:
		out["invoice"] = doc.name
		out["customer"] = {"name": doc.customer, "email_id": frappe.db.get_value("Customer", doc.customer, "email_id"),
			"mobile_no": frappe.db.get_value("Customer", doc.customer, "mobile_no")}
	return out


def _validate_to(channel, to):
	if not isinstance(to, str) or not to.strip():
		fail("ValidationFailed", "to is required", reason="to")
	to = to.strip()
	if channel == "email":
		if not frappe.utils.validate_email_address(to):
			fail("ValidationFailed", "to is not a valid email address", reason="to")
		return to
	digits = common.only_digits(to)
	if not (6 <= len(digits) <= 15):
		fail("ValidationFailed", "to must be a phone number of 6 to 15 digits", reason="to")
	return ("+" if to.startswith("+") else "") + digits


def _send_email(doc, to, print_format):
	if not _email_available():
		return {"status": "failed", "error": "no_outgoing_account"}
	pf = print_format or frappe.get_cached_value("POS Profile", doc.pos_profile, "print_format")
	attach = {"print_format_attachment": 1, "doctype": SI, "name": doc.name, "lang": frappe.local.lang}
	if pf:
		attach["print_format"] = pf
	with common.elevated():
		frappe.sendmail(recipients=[to], subject=f"Your bill {doc.name}", message=f"Thank you for shopping with us. Your bill {doc.name} is attached.",
			reference_doctype=SI, reference_name=doc.name, attachments=[attach], delayed=True, now=False)
	eq = frappe.db.sql("select eq.name from `tabEmail Queue` eq join `tabEmail Queue Recipient` r on r.parent = eq.name "
		"where eq.reference_doctype=%s and eq.reference_name=%s and r.recipient=%s order by eq.creation desc limit 1", (SI, doc.name, to))
	return {"status": "queued", "provider_ref": eq[0][0] if eq else None}


def _send_text(channel, doc, to):
	text = f"Thank you. Bill {doc.name}: {doc.currency} {flt(doc.rounded_total or doc.grand_total):.{common.precision(doc.currency)}f}"
	fn = _provider(channel)
	if fn:
		try:
			res = frappe.get_attr(fn)(channel=channel, to=to, invoice=doc.name, text=text) or {}
		except Exception as e:  # noqa: BLE001
			return {"status": "failed", "error": f"provider_error: {str(e)[:200]}"}
		return {"status": res.get("status") if res.get("status") in ("queued", "sent", "failed") else "failed",
			"provider_ref": res.get("provider_ref"), "error": res.get("error")}
	from frappe.core.doctype.sms_settings.sms_settings import send_sms

	if channel == "sms" and _sms_native():
		before = frappe.db.count("SMS Log")
		try:
			with common.elevated():
				send_sms([to], text, success_msg=False)
		except Exception as e:  # noqa: BLE001
			return {"status": "failed", "error": f"sms_error: {common.plain(e)}"}
		# send_sms returns None whether or not it sent; the SMS Log row it writes on a 2xx is the evidence
		log = frappe.db.get_value("SMS Log", {}, "name", order_by="creation desc") if frappe.db.count("SMS Log") > before else None
		if not log:
			return {"status": "failed", "error": "sms_not_sent"}
		return {"status": "sent", "provider_ref": log}
	if channel == "sms" and _sms_hook():  # an app replaced ERPNext's sender; it gives no result, so this is "handed over"
		try:
			with common.elevated():
				send_sms([to], text, success_msg=False)
		except Exception as e:  # noqa: BLE001
			return {"status": "failed", "error": f"sms_error: {common.plain(e)}"}
		return {"status": "sent", "provider_ref": None}
	return {"status": "failed", "error": "sms_not_configured" if channel == "sms" else "no_provider"}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def send_bill(request_id: str, invoice: str, channel: str, to: str | None = None, print_format: str | None = None,
	terminal_id: str | None = None, payload_hash: str | None = None):
	"""Send the bill, idempotent by request_id. A provider failure is a recorded ``failed`` result (HTTP
	200), not an exception: the sale is unaffected and the cashier can retry with a new request_id."""
	common.require_cashier()
	request_id = common.check_request_id(request_id)
	if channel not in ("email", "sms", "whatsapp"):
		fail("ValidationFailed", "channel must be email, sms or whatsapp", reason="channel")
	common.check_wire_hash(payload_hash)
	doc = _invoice_for_read(invoice)
	if not to:  # the customer's own address for this channel
		field = "email_id" if channel == "email" else "mobile_no"
		to = frappe.db.get_value("Customer", doc.customer, field) or (doc.get("contact_email") if channel == "email" else doc.get("contact_mobile"))
		if not to:
			fail("ValidationFailed", f"The customer has no {field} and no destination was sent", reason="to")
	to = _validate_to(channel, to)
	if print_format and not frappe.db.exists("Print Format", print_format):
		fail("ValidationFailed", f"Print Format {print_format} not found", reason="print_format")
	with common.request_lock(request_id):
		existing = frappe.db.get_value(DT, {"request_id": request_id}, "name")
		if existing:
			r = frappe.get_doc(DT, existing)
			if (r.invoice, r.channel, r.recipient) != (invoice, channel, to):
				fail("IdempotencyKeyReused", "request_id was used for a different send", request_id=request_id)
			return _send_result(r, True)
		res = _send_email(doc, to, print_format) if channel == "email" else _send_text(channel, doc, to)
		r = frappe.new_doc(DT)
		r.update({"send_id": f"BS-{request_id}", "request_id": request_id, "invoice": invoice, "channel": channel, "recipient": to,
			"source": "manual", "status": res["status"], "provider_ref": res.get("provider_ref"), "error": res.get("error"),
			"print_format": print_format})
		r.flags.ignore_permissions = True
		r.insert()
		frappe.db.commit()
		return _send_result(r, False)


def sync_status(name, status, error=None):
	"""Write the Email Queue's outcome back to the stored ``DayBox Bill Send`` row (ADAPTER_REQUESTS 10): the row said
	``queued`` for ever after the queue sent the mail. No commit: the caller's transaction owns it (a hook runs inside
	the Email Queue save, a read commits its own)."""
	changes = {}
	if status and frappe.db.get_value(DT, name, "status") != status:
		changes["status"] = status
	if error and frappe.db.get_value(DT, name, "error") != error:
		changes["error"] = error
	if changes:
		frappe.db.set_value(DT, name, changes)
	return bool(changes)


def on_email_queue_update(doc, method=None):
	"""Hook (``doc_events`` Email Queue ``on_update``): a send row that points at this queue entry follows it."""
	if not doc.name or not frappe.db.table_exists(DT):
		return
	for name in frappe.get_all(DT, filters={"provider_ref": doc.name, "channel": "email"}, pluck="name"):
		sync_status(name, EQ_STATUS.get(doc.status, "queued"), _last_line(doc.get("error")))


def _send_result(r, replayed):
	status, error = r.status, r.error
	if replayed and r.channel == "email" and r.provider_ref and frappe.db.exists("Email Queue", r.provider_ref):
		q = frappe.db.get_value("Email Queue", r.provider_ref, ["status", "error"], as_dict=True)  # the replay is also the status poll
		status, error = EQ_STATUS.get(q.status, r.status), _last_line(q.error) or error
		if status != r.status:
			sync_status(r.name, status, error)
			frappe.db.commit()
	return {"meta": common.meta(), "request_id": r.request_id, "invoice": r.invoice, "channel": r.channel, "to": r.recipient,
		"status": status, "replayed": replayed, "provider_ref": r.provider_ref, "error": error, "code": _code(r.error), "updated_at": common.iso(r.modified)}


def _last_line(text):
	lines = [x.strip() for x in (text or "").strip().splitlines() if x.strip()]
	return lines[-1][:300] if lines else None


def _queue_facts(name):
	"""Retry count and whether ERPNext will still retry (Not Sent / Partially Sent after an SMTP failure is
	re-queued by the sender until ``email_retry_limit``; ``Error`` is final until someone retries it in ERPNext)."""
	if not name:
		return {}
	row = frappe.db.get_value("Email Queue", name, ["status", "retry", "error"], as_dict=True)
	if not row:
		return {}
	return {"retry": row.retry, "error": row.error or None, "will_retry": row.status in ("Not Sent", "Partially Sent") and bool(row.error)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@common.api
def bill_send_status(invoice: str):
	"""Manual sends (DayBox Bill Send) and every Email Queue row that references the bill, including the
	ones an enabled Notification queued on submit (``source=auto``)."""
	common.require_cashier()
	doc = _invoice_for_read(invoice)
	common.end_snapshot()
	sends, known, synced = [], set(), False
	for r in frappe.get_all(DT, filters={"invoice": doc.name}, fields=["*"], order_by="creation"):
		known.add(r.provider_ref)
		current = r.status
		if r.channel == "email" and r.provider_ref and frappe.db.exists("Email Queue", r.provider_ref):
			current = EQ_STATUS.get(frappe.db.get_value("Email Queue", r.provider_ref, "status"), r.status)
			if current != r.status:  # update on read: the stored row follows the queue (ADAPTER_REQUESTS 10)
				sync_status(r.name, current, _last_line(frappe.db.get_value("Email Queue", r.provider_ref, "error")))
				synced = True
		eq = _queue_facts(r.provider_ref) if r.channel == "email" else {}
		err = _last_line(eq.get("error")) or r.error  # never the server traceback: it carries file paths
		sends.append({"source": "manual", "channel": r.channel, "to": r.recipient, "status": current, "request_id": r.request_id,
			"provider_ref": r.provider_ref, "error": err, "error_summary": err, "code": _code(r.error),
			"retry": eq.get("retry"), "will_retry": eq.get("will_retry"), "at": common.iso(r.creation)})
	for q in frappe.get_all("Email Queue", filters={"reference_doctype": SI, "reference_name": doc.name},
		fields=["name", "status", "creation", "error"], order_by="creation"):
		if q.name in known:
			continue
		recips = frappe.get_all("Email Queue Recipient", filters={"parent": q.name}, pluck="recipient")
		eq = _queue_facts(q.name)
		sends.append({"source": "auto", "channel": "email", "to": ", ".join(recips), "status": EQ_STATUS.get(q.status, "queued"),
			"request_id": None, "provider_ref": q.name, "error": _last_line(q.error), "error_summary": _last_line(q.error), "code": None,
			"retry": eq.get("retry"), "will_retry": eq.get("will_retry"), "at": common.iso(q.creation)})
	if synced:
		frappe.db.commit()
	return {"meta": common.meta(), "invoice": doc.name, "sends": sends, "auto_send_active": bool(_auto_send())}
