// SPDX-License-Identifier: GPL-3.0-only
// "Set DayBox PIN" on the User form, shown to a System Manager for users with a DayBox role. The server checks again
// (daybox_adapter/api/pinadmin.py).
frappe.ui.form.on("User", {
	refresh(frm) {
		if (frm.is_new() || !frappe.user.has_role("System Manager")) return;
		const roles = (frm.doc.roles || []).map((r) => r.role);
		if (!roles.includes("DayBox Cashier") && !roles.includes("DayBox Supervisor")) return;
		frm.add_custom_button(__("Set DayBox PIN"), () => daybox_adapter_pin_dialog(frm));
	},
});

function daybox_adapter_pin_dialog(frm) {
	const user = frm.doc.name;
	const who = frappe.utils.escape_html(frm.doc.full_name || user);
	frappe.call({ method: "daybox_adapter.api.pinadmin.pin_status", args: { user } }).then(({ message: s }) => {
		if (s.reason) {
			frappe.msgprint({ title: __("DayBox PIN"), message: s.reason, indicator: "orange" });
			return;
		}
		const intro = s.has_pin
			? __("{0} already has a PIN. Saving replaces it and signs them out of any till.", [who])
			: __("{0} has no PIN yet.", [who]);
		const d = new frappe.ui.Dialog({
			title: s.has_pin ? __("Reset DayBox PIN") : __("Set DayBox PIN"),
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "intro",
					options: `<p>${intro}</p><p class="text-muted">${__("Give it to them privately. They choose their own PIN at the next sign-in.")}</p>`,
				},
				{
					fieldtype: "Password",
					fieldname: "pin",
					label: __("New PIN"),
					reqd: 1,
					description: __("{0} to {1} digits. No repeated or counting patterns.", [s.min_length, s.max_length]),
				},
				{ fieldtype: "Password", fieldname: "confirm_pin", label: __("Confirm PIN"), reqd: 1 },
			],
			primary_action_label: __("Save PIN"),
			primary_action({ pin, confirm_pin }) {
				if (pin !== confirm_pin) {
					frappe.msgprint({ title: __("DayBox PIN"), message: __("The two PINs are not the same."), indicator: "orange" });
					return;
				}
				d.disable_primary_action();
				frappe
					.call({ method: "daybox_adapter.api.pinadmin.set_user_pin", args: { user, pin }, freeze: true })
					.then(() => {
						d.hide();
						frappe.show_alert({ message: __("PIN saved for {0}", [who]), indicator: "green" });
					})
					.always(() => d.enable_primary_action());
			},
		});
		for (const name of ["pin", "confirm_pin"]) {
			const field = d.fields_dict[name];
			// Frappe's password field posts what is typed to the server to rate its strength: never with a PIN
			field.disable_password_checks();
			field.$input.attr({ inputmode: "numeric", maxlength: s.max_length, autocomplete: "new-password" });
		}
		d.$wrapper.on("hidden.bs.modal", () => d.$wrapper.find("input").val(""));
		d.show();
	});
}
