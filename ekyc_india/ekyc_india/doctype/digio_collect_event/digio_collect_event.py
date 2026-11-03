# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class DigioCollectEvent(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		entity_id: DF.Data | None
		event: DF.Data | None
		note: DF.SmallText | None
		payload: DF.Code | None
		processed_at: DF.Datetime | None
		received_at: DF.Datetime | None
		reference_doctype: DF.Link | None
		reference_name: DF.DynamicLink | None
		status: DF.Literal["Received", "Processed", "Ignored", "Failed"]
		webhook_id: DF.Data | None
	# end: auto-generated types

	@frappe.whitelist()
	def process_again(self):
		frappe.only_for("System Manager")

		self.db_set({"status": "Received", "note": None})
		frappe.enqueue(
			"ekyc_india.digio_collect.webhook.process_collect_event",
			queue="short",
			event_log=self.name,
			enqueue_after_commit=True,
		)
