# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe

from ekyc_india.kfs_custom_fields import KFS_CUSTOM_FIELDS


def execute():
	field = next(
		f
		for f in KFS_CUSTOM_FIELDS["Loan Origination Settings"]
		if f["fieldname"] == "enforce_kfs_before_esign"
	)
	name = frappe.db.get_value(
		"Custom Field", {"dt": "Loan Origination Settings", "fieldname": "enforce_kfs_before_esign"}
	)
	if name:
		frappe.db.set_value("Custom Field", name, "description", field["description"])
