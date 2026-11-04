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
UPI_CODES = Path(__file__).parent / "upi_return_codes.json"
UPI_INSUFFICIENT_FUNDS = "Z9"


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
	# A Frappe Lending without mandates has nothing to set up. This runs again on every migrate,
	# so it also catches up when lending is updated after this app.
	if not all(frappe.db.exists("DocType", doctype) for doctype in ("Loan Mandate", "Bounce Reason")):
		return

	make_mandate_type_a_choice()
	seed_bounce_reasons()


def setup_for_lending_after_migrate():
	try:
		setup_for_lending()
	except Exception:
		# Never stop a site migration over this. It is tried again on the next migrate.
		frappe.log_error(title="Digio Collect setup for lending failed", message=frappe.get_traceback())


def make_mandate_type_a_choice():
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	for prop, value, property_type in (
		("fieldtype", "Select", "Data"),
		("options", "\n".join(MANDATE_TYPES), "Text"),
		("default", NACH, "Text"),
	):
		current = frappe.db.get_value(
			"Property Setter",
			{"doc_type": "Loan Mandate", "field_name": "mandate_type", "property": prop},
			"value",
		)
		if current != value:
			make_property_setter(
				"Loan Mandate", "mandate_type", prop, value, property_type, validate_fields_for_doctype=False
			)


def seed_bounce_reasons():
	"""Return codes from Digio's error code pages. Rows already there are left alone."""
	existing = set(frappe.get_all("Bounce Reason", pluck="name"))

	for rail, rows in ((NACH, get_nach_codes()), (UPI, get_upi_codes())):
		for row in rows:
			if f"{rail}-{row['code']}" in existing:
				continue

			frappe.get_doc(
				{
					"doctype": "Bounce Reason",
					"rail": rail,
					"reason_code": row["code"],
					"reason_name": row["name"][:140],
					"reason_type": row["type"] if row["type"] in ("Return", "Reject") else "Other",
					"can_represent": 1 if row["represent"] else 0,
					"monthly_limit": row["limit"],
					"levy_charge": row.get("levy", 1),
					"description": row.get("description"),
				}
			).insert(ignore_permissions=True)


def get_nach_codes() -> list[dict]:
	"""The table lists a few codes twice, once as a return and once as a reject (98). The bank
	sends only the code, so such rows are kept as one, with both names and the stricter rule."""
	codes = {}

	for row in json.loads(NACH_CODES.read_text()):
		seen = codes.get(row["code"])

		if not seen:
			codes[row["code"]] = dict(row)
			continue

		seen["name"] = f"{seen['name']} / {row['name']}"
		seen["type"] = seen["type"] if seen["type"] == row["type"] else "Other"
		seen["represent"] = seen["represent"] and row["represent"]
		seen["limit"] = min(seen["limit"], row["limit"])

	return list(codes.values())


def get_upi_codes() -> list[dict]:
	"""Digio lists no re-presentation rule for UPI, so these are starting values to review.

	A technical failure was not the customer's doing, so it can go again without a charge.
	Insufficient funds goes again like NACH code 04. Other business failures wait for a person.
	"""
	rows = []

	for row in json.loads(UPI_CODES.read_text()):
		technical = row["type"] == "Technical"
		rows.append(
			{
				"code": row["code"],
				"name": row["name"],
				"type": "Other",
				"represent": technical or row["code"] == UPI_INSUFFICIENT_FUNDS,
				"limit": 0,
				"levy": 0 if technical else 1,
				"description": f"{row['type']}: {row['name']}",
			}
		)

	return rows
