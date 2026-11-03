# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Collect settings live on the Collect tab of Digio Settings, next to the API keys they use."""

import frappe
from frappe import _
from frappe.utils import cint

SETTINGS = "Digio Settings"


def is_enabled() -> bool:
	return bool(frappe.db.get_single_value(SETTINGS, "collect_enabled"))


def get_settings():
	settings = frappe.get_cached_doc(SETTINGS)

	if not settings.get("collect_enabled"):
		frappe.throw(_("Digio Collect is not enabled. Turn it on in the Collect tab of Digio Settings."))

	return settings


def validate_digio_settings(doc, method=None):
	"""Checks only the Collect tab, and only when Collect is on. eSign and eKYC saves are not affected."""
	if not doc.get("collect_enabled"):
		return

	if "lending" not in frappe.get_installed_apps():
		frappe.throw(_("Digio Collect works with Frappe Lending. Install it first."))

	# Digio Settings saved before the Collect tab existed keep these empty, so fill the defaults.
	for fieldname, default in (("max_requests_per_second", 5), ("mandate_link_expiry_days", 2)):
		if not cint(doc.get(fieldname)):
			doc.set(fieldname, default)

	if not doc.get("management_category"):
		doc.management_category = "L001"

	if not 1 <= cint(doc.get("max_requests_per_second")) <= 10:
		frappe.throw(_("Max Collect Requests Per Second must be between 1 and 10. Digio allows up to 10."))

	account = doc.get("corporate_account_number")
	if account and not account.isdigit():
		frappe.throw(_("Corporate Account Number must be digits only."))


@frappe.whitelist()
def resume_calls():
	frappe.only_for("System Manager")

	from ekyc_india.digio_collect.client import resume_calls

	resume_calls()
