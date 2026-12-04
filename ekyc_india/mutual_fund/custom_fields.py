# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from ekyc_india.lending_utils import if_lending_app_installed

MUTUAL_FUND_CUSTOM_FIELDS = {
	"Loan Security": [
		{
			"fieldname": "rta",
			"fieldtype": "Select",
			"label": "RTA",
			"options": "\nCAMS\nKFintech",
			"depends_on": "is_mutual_fund",
			"description": "The registrar that marks the lien on units held in a statement of account",
			"insert_after": "scheme_code",
		},
	],
	"Mutual Fund Holding": [
		{
			"fieldname": "rta",
			"fieldtype": "Data",
			"label": "RTA",
			"fetch_from": "loan_security.rta",
			"read_only": 1,
			"insert_after": "scheme_code",
		},
	],
}


@if_lending_app_installed
def create_mutual_fund_custom_fields():
	# Lending gains mutual funds in a later release, so this runs on every migrate, not once
	if not has_mutual_funds():
		return
	create_custom_fields(MUTUAL_FUND_CUSTOM_FIELDS, ignore_validate=True)


@if_lending_app_installed
def remove_mutual_fund_custom_fields():
	for doctype, fields in MUTUAL_FUND_CUSTOM_FIELDS.items():
		for field in fields:
			name = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": field["fieldname"]})
			if name:
				frappe.delete_doc("Custom Field", name, ignore_permissions=True, force=True)


def has_mutual_funds():
	return bool(frappe.db.exists("DocType", "Mutual Fund Holding"))
