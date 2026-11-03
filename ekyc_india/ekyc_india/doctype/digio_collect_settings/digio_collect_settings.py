# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class DigioCollectSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		corporate_account_number: DF.Data | None
		enabled: DF.Check
		management_category: DF.Data | None
		mandate_link_expiry_days: DF.Int
		max_requests_per_second: DF.Int
		nach_corporate_config_id: DF.Data | None
		notify_customer: DF.Check
		upi_corporate_config_id: DF.Data | None
	# end: auto-generated types

	def validate(self):
		if cint(self.max_requests_per_second) < 1 or cint(self.max_requests_per_second) > 10:
			frappe.throw(_("Max Requests Per Second must be between 1 and 10. Digio allows up to 10."))

		if self.corporate_account_number and not self.corporate_account_number.isdigit():
			frappe.throw(_("Corporate Account Number must be digits only."))

		if self.enabled and "lending" not in frappe.get_installed_apps():
			frappe.throw(_("Digio Collect works with Frappe Lending. Install it first."))


@frappe.whitelist()
def resume_calls():
	frappe.only_for("System Manager")

	from ekyc_india.digio_collect.client import resume_calls

	resume_calls()
