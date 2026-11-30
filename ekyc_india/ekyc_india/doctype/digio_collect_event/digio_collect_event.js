// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Digio Collect Event", {
	refresh(frm) {
		if (["Failed", "Ignored"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Process Again"), () =>
				frm.call({ doc: frm.doc, method: "process_again" }).then(() => frm.reload_doc())
			);
		}
	},
});
