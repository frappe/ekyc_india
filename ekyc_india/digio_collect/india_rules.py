# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
import re
from pathlib import Path

import frappe
from frappe import _

from ekyc_india.digio_collect import ADAPTER_KEY, MANDATE_TYPES, NACH, UPI
from ekyc_india.lending_utils import if_lending_app_installed

IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
ACCOUNT_NUMBER = re.compile(r"^\d{9,18}$")
UPI_ID = re.compile(r"^[A-Za-z0-9.\-_]{2,256}@[A-Za-z][A-Za-z0-9]{1,63}$")

NACH_CODES = Path(__file__).parent / "nach_return_codes.json"


def validate_loan_mandate(doc, method=None):
	"""Indian bank rules for a Loan Mandate. Lending itself stays country neutral."""
	if doc.flags.from_provider:
		return

	uses_digio = frappe.db.get_single_value("Lending Settings", "collection_provider") == ADAPTER_KEY

	if doc.mandate_type not in MANDATE_TYPES:
		if uses_digio:
			frappe.throw(_("Mandate Type must be NACH or UPI Autopay."))
		return

	if not IFSC.match(doc.bank_code or ""):
		frappe.throw(_("Bank Branch Code {0} is not a valid IFSC.").format(doc.bank_code))

	if not ACCOUNT_NUMBER.match(doc.account_number or ""):
		frappe.throw(_("Account Number must be 9 to 18 digits."))

	if doc.mandate_type == NACH and not doc.bank_name:
		frappe.throw(_("Bank Name is needed for a NACH mandate."))

	if doc.mandate_type == UPI:
		doc.vpa = (doc.vpa or "").strip()
		if not UPI_ID.match(doc.vpa):
			frappe.throw(_("Payment Address must be a valid UPI ID, for example name@bank."))


@if_lending_app_installed
def setup_for_lending():
	make_mandate_type_a_choice()
	seed_nach_bounce_reasons()


def make_mandate_type_a_choice():
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	make_property_setter(
		"Loan Mandate", "mandate_type", "fieldtype", "Select", "Data", validate_fields_for_doctype=False
	)
	make_property_setter(
		"Loan Mandate",
		"mandate_type",
		"options",
		"\n".join(MANDATE_TYPES),
		"Text",
		validate_fields_for_doctype=False,
	)
	make_property_setter(
		"Loan Mandate", "mandate_type", "default", NACH, "Text", validate_fields_for_doctype=False
	)


def seed_nach_bounce_reasons():
	"""NPCI NACH return codes, from Digio's error code page. Rows already there are left alone."""
	for row in json.loads(NACH_CODES.read_text()):
		name = f"{NACH}-{row['code']}"

		if frappe.db.exists("Bounce Reason", name):
			continue

		frappe.get_doc(
			{
				"doctype": "Bounce Reason",
				"rail": NACH,
				"reason_code": row["code"],
				"reason_name": row["name"],
				"reason_type": row["type"] if row["type"] in ("Return", "Reject") else "Other",
				"can_represent": 1 if row["represent"] else 0,
				"monthly_limit": row["limit"],
			}
		).insert(ignore_permissions=True)
