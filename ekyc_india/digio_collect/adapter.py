# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe

try:
	from lending.loan_integrations.collection import CollectionAdapter
except ImportError:
	# A Frappe Lending without mandate collection still loads every adapter listed in hooks.
	# Its plain base keeps that loading, and so its other adapters, working.
	from lending.loan_integrations.base import BaseAdapter as CollectionAdapter

from ekyc_india.digio_collect import ADAPTER_KEY, NACH, UPI, client, mapping
from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import get_api_credentials_and_url


class DigioCollectAdapter(CollectionAdapter):
	"""Frappe Lending's collection provider backed by Digio DigiCollect. Loaded only by lending."""

	key = ADAPTER_KEY
	settings_doctype = "Digio Settings"

	def target_url(self) -> str | None:
		try:
			return get_api_credentials_and_url()[2]
		except frappe.ValidationError:
			return None

	def create_mandate(self, context: dict) -> dict:
		response = client.create_mandate(context)
		return {
			"external_id": response.get("id"),
			"update": mapping.mandate_update_from_response(response, context["mandate_type"]),
		}

	def cancel_mandate(self, context: dict) -> dict:
		# Before the bank registers it there is nothing to cancel at the bank. The approval link
		# simply runs out.
		if context.get("umrn"):
			client.cancel_mandate(context)

		return {"external_id": context.get("provider_mandate_id"), "update": {"status": "Cancelled"}}

	def get_mandate(self, provider_mandate_id: str) -> dict:
		mandate_type = frappe.db.get_value(
			"Loan Mandate", {"provider_mandate_id": provider_mandate_id}, "mandate_type"
		)
		response = client.get_mandate(mandate_type, provider_mandate_id)
		return {"update": mapping.mandate_update_from_response(response, mandate_type), "response": response}

	def create_debit(self, context: dict) -> dict:
		response = client.create_debit(context)
		update = mapping.debit_update_from_create(response)
		return {
			"external_id": update.get("provider_txn_id") or update.get("provider_plan_id"),
			"update": update,
		}

	def cancel_debit(self, context: dict) -> dict:
		client.cancel_debit(context["mandate_type"], context["provider_txn_id"])
		return {"external_id": context["provider_txn_id"], "update": {"status": "Cancelled"}}

	def get_debit(self, provider_txn_id: str) -> dict:
		mandate_type = frappe.db.get_value(
			"Mandate Presentation", {"provider_txn_id": provider_txn_id}, "mandate_type"
		)
		response = client.get_debit(mandate_type, provider_txn_id)
		return {"update": mapping.debit_update_from_get(response), "response": response}

	def get_settlement(self, provider_settlement_id: str) -> dict:
		# The settlement events do not say whether the money came from NACH or UPI debits, and each
		# has its own endpoint, so UPI is asked only when NACH does not know the settlement.
		try:
			response = client.get_settlement(NACH, provider_settlement_id)
		except client.DigioCollectError as e:
			if "ENTITY_NOT_FOUND" not in (e.body or ""):
				raise

			response = client.get_settlement(UPI, provider_settlement_id)

		return {**mapping.settlement_from_response(response), "response": response}
