frappe.query_reports["DayBox Bill Sends"] = {
	filters: [
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date", default: frappe.datetime.add_days(frappe.datetime.get_today(), -7) },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date", default: frappe.datetime.get_today() },
		{ fieldname: "channel", label: __("Channel"), fieldtype: "Select", options: "\nemail\nsms\nwhatsapp" },
		{ fieldname: "status", label: __("Status"), fieldtype: "Select", options: "\nqueued\nsent\nfailed" },
		{ fieldname: "source", label: __("Source"), fieldtype: "Select", options: "\nmanual\nauto" },
		{ fieldname: "invoice", label: __("Sales Invoice"), fieldtype: "Link", options: "Sales Invoice" },
	],
};
