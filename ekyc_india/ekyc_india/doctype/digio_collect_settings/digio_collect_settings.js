// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Digio Collect Settings", {
	refresh(frm) {
		frm.add_custom_button(__("Resume Calls"), () => {
			frappe.confirm(
				__(
					"Digio blocks accounts after repeated failures. Resume only after reading the Error Log. Continue?"
				),
				() =>
					frappe
						.call(
							"ekyc_india.ekyc_india.doctype.digio_collect_settings.digio_collect_settings.resume_calls"
						)
						.then(() =>
							frappe.show_alert({ message: __("Calls resumed"), indicator: "green" })
						)
			);
		});
	},
});
