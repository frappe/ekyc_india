// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Loan Security Price Update", {
	refresh(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.loan_security_type) {
			add_read_nav_file_button(frm);
		}
	},
});

function add_read_nav_file_button(frm) {
	frappe.db
		.get_value("Loan Security Type", frm.doc.loan_security_type, "is_mutual_fund")
		.then(({ message }) => {
			if (message?.is_mutual_fund) {
				frm.add_custom_button(__("Fill Prices from AMFI"), () => read_nav_file(frm));
			}
		});
}

function read_nav_file(frm) {
	// The server attaches the file once the update is saved, so a new update keeps it too
	new frappe.ui.FileUploader({
		restrictions: { allowed_file_types: [".txt"] },
		on_success(file) {
			frappe
				.call({
					method: "ekyc_india.mutual_fund.nav_file.read_nav_file",
					args: { doc: frm.doc, file_name: file.name },
					freeze: true,
					freeze_message: __("Filling prices..."),
				})
				.then(({ message }) => {
					if (frm.is_new()) {
						frappe.set_route("Form", frm.doctype, message.name);
					} else {
						frm.reload_doc();
					}
					if (message.filled) {
						frappe.show_alert({
							message: __("Filled {0} prices from AMFI", [message.filled]),
							indicator: "green",
						});
					}
				});
		},
	});
}
