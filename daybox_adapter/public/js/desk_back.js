// SPDX-License-Identifier: GPL-3.0-only
// "Back to DayBox till" on the DayBox Terminal, POS Profile and DayBox-made invoice forms. It opens a daybox:// link that the
// till registers on macOS (packaging/mac/Info.plist.in); the till accepts only its own few actions and ignores anything else
// (daybox-ui/src/app/desk.rs). On a machine without the till the browser just says it cannot open the link.
(function () {
	// one file for four doctypes: each form load evaluates it again, the handlers are registered once
	if (window.daybox_desk_back_loaded) return;
	window.daybox_desk_back_loaded = true;
	const DAYBOX_ROLES = ["DayBox Supervisor", "DayBox Cashier", "POS Manager"];
	const SAFE_NAME = /^[A-Za-z0-9 ._\/-]{1,140}$/;

	function daybox_back_link(frm) {
		const dt = frm.doctype;
		if (dt === "Sales Invoice" || dt === "POS Invoice") {
			// only a bill DayBox made, and only a name the till will accept
			if (!frm.doc.daybox_terminal_id || !SAFE_NAME.test(frm.doc.name)) return null;
			return "daybox://bill/" + encodeURIComponent(frm.doc.name);
		}
		return "daybox://open";
	}

	function add_back_button(frm) {
		if (frm.is_new() || !DAYBOX_ROLES.some((r) => frappe.user.has_role(r))) return;
		const link = daybox_back_link(frm);
		if (!link) return;
		frm.add_custom_button(__("Back to DayBox till"), () => {
			window.location.href = link;
		});
	}

	for (const dt of ["DayBox Terminal", "POS Profile", "POS Invoice", "Sales Invoice"]) {
		frappe.ui.form.on(dt, { refresh: add_back_button });
	}
})();
