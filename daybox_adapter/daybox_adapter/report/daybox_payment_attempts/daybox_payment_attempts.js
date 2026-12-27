frappe.query_reports["DayBox Payment Attempts"] = {
	filters: [
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date", default: frappe.datetime.add_days(frappe.datetime.get_today(), -7) },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date", default: frappe.datetime.get_today() },
		{ fieldname: "pos_profile", label: __("POS Profile"), fieldtype: "Link", options: "POS Profile" },
		{ fieldname: "mode_of_payment", label: __("Mode of Payment"), fieldtype: "Link", options: "Mode of Payment" },
		{ fieldname: "state", label: __("State"), fieldtype: "Select", options: "\ncreated\nsent_to_device\napproved\ndeclined\ncancelled\nunknown\nvoided\nrefunded\napplied" },
		{ fieldname: "invoice", label: __("Sales Invoice"), fieldtype: "Link", options: "Sales Invoice" },
	],
};
