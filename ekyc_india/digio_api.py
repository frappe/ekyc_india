# Copyright (c) 2026, hello@frappe.io and contributors
# For license information, please see license.txt

# Digio's request shapes and the KFS rule, shared by the Digio Settings workflow methods and
# the portal adapters. Keep it free of lending imports: the workflow path runs without lending.

import frappe
from frappe.utils import cint, date_diff, today

from ekyc_india.kfs import is_kfs_valid

KYC_REQUEST_PATH = "/client/kyc/v2/request/with_template"
ESIGN_UPLOAD_PATH = "/v2/client/document/uploadpdf"
KYC_TEMPLATE = "DIGILOCKER_AADHAAR_PAN"
KFS_PRINT_FORMAT = "Key Facts Statement"


def kyc_request_body(
	identifier: str,
	name: str | None,
	reference: str | None,
	expire_in_days: int | None,
	notify: bool,
	generate_access_token: bool,
) -> dict:
	return {
		"customer_identifier": identifier,
		"customer_name": name,
		"template_name": KYC_TEMPLATE,
		"notify_customer": bool(notify),
		"generate_access_token": bool(generate_access_token),
		"generate_deeplink_info": False,
		"expire_in_days": expire_in_days,
		"reference_id": reference,
	}


def esign_request_body(
	signers: list[dict],
	reason: str,
	file_name: str,
	file_data: str,
	expire_in_days: int | None,
	notify: bool,
	send_sign_link: bool,
	generate_access_token: bool,
) -> dict:
	return {
		"signers": [
			{
				"identifier": signer["identifier"],
				"name": signer.get("name"),
				"sign_type": "aadhaar",
				"reason": reason,
			}
			for signer in signers
		],
		"expire_in_days": expire_in_days,
		"notify_signers": bool(notify),
		"send_sign_link": bool(send_sign_link),
		"generate_access_token": bool(generate_access_token),
		"file_name": file_name,
		"file_data": file_data,
	}


def kfs_enforced() -> bool:
	return "lending" in frappe.get_installed_apps() and bool(
		frappe.db.get_single_value("Loan Origination Settings", "enforce_kfs_before_esign")
	)


def esign_expiry_days(application: str | None, expire_in_days: int | None) -> int | None:
	if not (application and kfs_enforced()):
		return expire_in_days

	valid_till = frappe.db.get_value("Loan Application", application, "kfs_valid_till")
	if not valid_till:
		return expire_in_days

	# Digio takes at least one day; a signature after kfs_valid_till does not acknowledge the KFS
	days_left = max(date_diff(valid_till, today()), 1)
	return min(cint(expire_in_days), days_left) if expire_in_days else days_left


def kfs_blocks_esign(application: str | None) -> bool:
	if not kfs_enforced():
		return False

	valid_till = (
		frappe.db.get_value("Loan Application", application, "kfs_valid_till") if application else None
	)
	return not is_kfs_valid({"kfs_valid_till": valid_till})
