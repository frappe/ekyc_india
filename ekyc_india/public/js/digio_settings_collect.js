// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

// Collect tab of Digio Settings. Kept apart from digio_settings.js, which serves eSign and eKYC.
frappe.ui.form.on("Digio Settings", {
	refresh(frm) {
		if (!frm.doc.collect_enabled) return;

		frm.add_custom_button(__("Resume Collect Calls"), () => {
			frappe.confirm(
				__(
					"Digio blocks accounts after repeated failures. Resume only after reading the Error Log. Continue?"
				),
				() =>
					frappe
						.call("ekyc_india.digio_collect.settings.resume_calls")
						.then(() =>
							frappe.show_alert({ message: __("Calls resumed"), indicator: "green" })
						)
			);
		});
	},
});
