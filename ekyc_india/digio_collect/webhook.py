# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Digio DigiCollect webhook events.

They arrive through the same handle_webhook as eSign and eKYC. Digio holds back every later
event of the account while one gets an error, so receive_collect_event never raises: it saves
the event, drops a repeat and leaves the real work to a background job.
"""

import json

import frappe
from frappe.utils import now_datetime

from ekyc_india.digio_collect import ADAPTER_KEY, mapping, settings

MANDATE_PREFIXES = ("mndt.", "apimndt.", "upi.mndt.")
DEBIT_PREFIXES = ("nach.debit.", "upi.nach.debit.", "upi.debit.")
SETTLEMENT_PREFIX = "consolidated.settlement."


def receive_collect_event(payload: dict):
	try:
		webhook_id = payload.get("id")

		if webhook_id and frappe.db.exists("Digio Collect Event", {"webhook_id": webhook_id}):
			return

		log = frappe.get_doc(
			{
				"doctype": "Digio Collect Event",
				"webhook_id": webhook_id,
				"event": (payload.get("event") or "").lower().strip(),
				"entity_id": entity_id(payload),
				"status": "Received",
				"received_at": now_datetime(),
				"payload": json.dumps(payload, indent=1),
			}
		)
		log.insert(ignore_permissions=True)

		frappe.enqueue(
			"ekyc_india.digio_collect.webhook.process_collect_event",
			queue="short",
			event_log=log.name,
			enqueue_after_commit=True,
		)
	except frappe.DuplicateEntryError:
		# The same event delivered twice at once. The first copy is enough.
		pass
	except Exception:
		try:
			frappe.log_error(title="Digio Collect Webhook Error", message=frappe.get_traceback())
		except Exception:
			# Even the error log failed. Still answer 200: the daily job reads debit results.
			pass


def entity_id(payload: dict) -> str | None:
	entity = (
		mapping.mandate_entity(payload) or mapping.debit_entity(payload) or mapping.settlement_entity(payload)
	)
	return entity.get("transaction_id") or entity.get("id")


def process_collect_event(event_log: str):
	# The job runs as the user who queued it, Guest for a webhook, and the work below books
	# repayments and charges. It is only queued after handle_webhook has checked Digio's
	# checksum (or by a System Manager), and it is not whitelisted.
	frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
	log = frappe.get_doc("Digio Collect Event", event_log)

	if log.status != "Received":
		return

	try:
		result = handle(log.event, json.loads(log.payload))
	except Exception:
		frappe.db.rollback()
		finish(log, "Failed", note=frappe.get_traceback()[-1000:])
		frappe.log_error(title=f"Digio Collect event {log.event} failed", message=frappe.get_traceback())
		return

	finish(log, **result)


def finish(log, status, note=None, reference=None):
	values = {"status": status, "note": note, "processed_at": now_datetime()}
	if reference:
		values.update({"reference_doctype": reference.doctype, "reference_name": reference.name})

	log.db_set(values, update_modified=False)
	frappe.db.commit()  # nosemgrep


def handle(event: str, payload: dict) -> dict:
	if "lending" not in frappe.get_installed_apps():
		return {"status": "Ignored", "note": "Frappe Lending is not installed."}

	if not settings.is_enabled():
		return {"status": "Ignored", "note": "Digio Collect is not enabled."}

	if event.startswith(MANDATE_PREFIXES):
		return handle_mandate_event(event, payload)

	if event.startswith(DEBIT_PREFIXES):
		return handle_debit_event(event, payload)

	if event.startswith(SETTLEMENT_PREFIX):
		return handle_settlement_event(event, payload)

	return {"status": "Ignored", "note": "Not an event we act on."}


def handle_mandate_event(event: str, payload: dict) -> dict:
	entity = mapping.mandate_entity(payload)
	others = entity.get("others") or {}
	crn = entity.get("customer_ref_number") or others.get("customer_ref_number")

	name = (
		frappe.db.get_value("Loan Mandate", {"provider_mandate_id": entity.get("id")})
		if entity.get("id")
		else None
	)
	if not name and crn:
		name = frappe.db.get_value("Loan Mandate", {"crn": crn})

	if not name:
		return {"status": "Ignored", "note": "No Loan Mandate has this Digio mandate id."}

	update = mapping.mandate_update_from_event(event, entity)
	mandate = get_locked_doc("Loan Mandate", name)

	if not update:
		return {"status": "Ignored", "note": "Nothing to change.", "reference": mandate}

	mandate.apply_provider_update(update)
	return {"status": "Processed", "reference": mandate}


def handle_debit_event(event: str, payload: dict) -> dict:
	if event.endswith(".reported"):
		# A customer reported the debit as fraud and the bank holds the amount. A person must
		# look, so nothing is changed here.
		frappe.log_error(title="Digio debit reported by the customer", message=json.dumps(payload, indent=1))
		return {"status": "Ignored", "note": "Reported by the customer. Needs a person."}

	entity = mapping.debit_entity(payload)
	crn = (entity.get("others") or {}).get("client_ref_id")

	name = None
	if entity.get("transaction_id"):
		name = frappe.db.get_value("Mandate Presentation", {"provider_txn_id": entity["transaction_id"]})
	if not name and crn:
		name = frappe.db.get_value("Mandate Presentation", {"crn": crn})

	if not name:
		# For example the Rs 1 debit Digio makes itself when a UPI mandate is registered.
		return {"status": "Ignored", "note": "No Mandate Presentation was sent with this debit."}

	presentation = get_locked_doc("Mandate Presentation", name)
	presentation.apply_provider_update(
		mapping.debit_update_from_event(entity, event, payload.get("created_at"))
	)
	return {"status": "Processed", "reference": presentation}


def handle_settlement_event(event: str, payload: dict) -> dict:
	try:
		from lending.loan_management.doctype.collection_settlement.collection_settlement import (
			record_settlement,
		)
	except ImportError:
		return {"status": "Ignored", "note": "This Frappe Lending does not keep settlements."}

	update = mapping.settlement_update_from_event(
		event, mapping.settlement_entity(payload), payload.get("created_at")
	)
	if not update.get("provider_settlement_id"):
		return {"status": "Ignored", "note": "The event has no settlement id."}

	# Once paid out, this also reads from Digio which debits the settlement holds.
	settlement = record_settlement(ADAPTER_KEY, update)
	return {"status": "Processed", "reference": settlement}


def get_locked_doc(doctype: str, name: str):
	"""Digio sends events for one mandate or debit moments apart, and each runs in its own worker,
	so the second one must wait for the first and then see what it saved. The commit ends this
	transaction's snapshot, which would otherwise keep showing the old row after the lock."""
	frappe.db.commit()  # nosemgrep
	frappe.db.get_value(doctype, name, "modified", for_update=True)
	return frappe.get_doc(doctype, name)
