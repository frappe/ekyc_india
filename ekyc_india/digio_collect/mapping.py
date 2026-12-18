# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Turn Digio answers and webhook events into updates in Frappe Lending's words.

Pure functions, no database, so each rule is easy to test. Field names follow what the sandbox
really returned (2026-10-27) where it differed from Digio's published spec.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from frappe.utils import flt, getdate

from ekyc_india.digio_collect import UPI

INDIA = ZoneInfo("Asia/Kolkata")

# Digio mandate state, or the bank registration state, to Loan Mandate status.
MANDATE_STATES = {
	"partial": "Pending Authorisation",
	"auth_success": "Pending Registration",
	"signed": "Pending Registration",
	"register_success": "Active",
	"active": "Active",
	"auth_failed": "Failed",
	"auth_fail": "Failed",
	"expired": "Expired",
	"register_failed": "Rejected",
	"register_failure": "Rejected",
	"rejected": "Rejected",
	"cancelled": "Cancelled",
	"revoked": "Revoked",
}

MANDATE_EVENTS = {
	"apimndt.authsuccess": "Pending Registration",
	"apimndt.authfail": "Failed",
	"apimndt.destaccept": "Active",
	"apimndt.destreject": "Rejected",
	"mndt.authsuccess": "Pending Registration",
	"mndt.authfail": "Failed",
	"mndt.destbankaccept": "Active",
	"mndt.destbankreject": "Rejected",
	"mndt.npcireject": "Rejected",
	"mndt.spobankreject": "Rejected",
	"mndt.cancelinit": "Cancelled",
	"mndt.bankcancel": "Revoked",
	"upi.mndt.authsuccess": "Pending Registration",
	"upi.mndt.authfail": "Failed",
	"upi.mndt.register.failure": "Rejected",
	"upi.mndt.revoked": "Revoked",
}

# Debit status (lower case; the GET answer is upper case, webhooks are lower case).
COLLECTED = ("payment_success", "success")
FAILED = ("payment_failed", "failed")
NOT_SENT = ("reject_spo_bank", "digio_technical_error")
CANCELLED = ("skipped", "cancelled")

# One try or the pre-debit notice failed, but Digio may still go on and take the money, so these
# must not close the debit. The final result comes in its own event.
NOT_FINAL_DEBIT_EVENTS = ("upi.nach.debit.payment.attempt.failed", "upi.nach.debit.pdn.failed")

# The bank's pre-debit notice to the customer, needed at least 24 hours before a UPI debit.
NOTICE_SENT_EVENT = "upi.nach.debit.txn.notified"
NOTICE_FAILED_EVENT = "upi.nach.debit.pdn.failed"

MANDATE_ENTITIES = ("api_mandate", "mandate", "upi_mandate")

# Digio pays the collected money out to the lender in one bank transfer per settlement. The
# events give no list of the debits in it: that comes from a settlement read.
SETTLEMENT_EVENTS = {
	"consolidated.settlement.created": "Created",
	"consolidated.settlement.initiated": "Initiated",
	"consolidated.settlement.completed": "Settled",
}


def mandate_update_from_response(response: dict, mandate_type: str) -> dict:
	"""From create_form or a mandate GET."""
	update = {"provider_mandate_id": response.get("id") or response.get("mandate_id")}

	if response.get("authentication_url"):
		update["authentication_url"] = response["authentication_url"]

	if response.get("umrn"):
		update["umrn"] = response["umrn"]

	# Digio moves a past first collection date up to today, and a debit before it is refused.
	details = response.get("mandate_details") or {}
	update["first_collection_date"] = date_only(
		response.get("first_collection_date") or details.get("first_collection_date")
	)

	if mandate_type == UPI:
		state = response.get("status") or response.get("state")
	else:
		# The bank's registration result sits in bank_details. The top level state stays at
		# auth_success even after the bank has registered the mandate.
		bank_state = (response.get("bank_details") or {}).get("state")
		state = bank_state if bank_state in ("register_success", "register_failed") else response.get("state")

	if status := MANDATE_STATES.get((state or "").lower()):
		update["status"] = status

	return compact(update)


def mandate_entity(payload: dict) -> dict:
	body = payload.get("payload") or {}
	for key in MANDATE_ENTITIES:
		if body.get(key):
			return body[key]
	return {}


def mandate_update_from_event(event: str, entity: dict) -> dict:
	update = {"umrn": entity.get("umrn")}
	status = MANDATE_EVENTS.get(event)

	# A UPI mandate is registered when its status says so, whichever event carried it.
	if (entity.get("current_status") or "").lower() == "register_success":
		status = "Active"

	if status:
		update["status"] = status

	if status in ("Rejected", "Failed"):
		code = entity.get("txn_reject_code") or entity.get("dest_bank_reject_code")
		update["reject_code"] = None if code == "000" else code
		update["reject_reason"] = (
			entity.get("txn_reject_reason")
			or entity.get("dest_bank_reject_reason")
			or entity.get("npci_reject_reason")
			or entity.get("spo_bank_reject_reason")
		)

	return compact(update)


def debit_status(status: str | None) -> str | None:
	status = (status or "").lower()

	if status in COLLECTED:
		return "Collected"
	if status in FAILED:
		return "Failed"
	if status in NOT_SENT:
		return "Not Sent"
	if status in CANCELLED:
		return "Cancelled"
	return None


def debit_update_from_create(response: dict) -> dict:
	"""From a NACH or UPI scheduled/register answer. The plan status there means nothing yet."""
	transaction = response.get("upcoming_transaction") or {}

	return compact(
		{
			"status": "Sent",
			"provider_plan_id": response.get("id"),
			"provider_txn_id": transaction.get("id"),
		}
	)


def debit_update_from_get(response: dict) -> dict:
	details = response.get("details") or {}
	status = debit_status(details.get("status")) or debit_status(response.get("state"))
	update = {
		"status": status,
		"utr": details.get("utr"),
		"due_date": date_only(response.get("settlement_date")),
	}

	if status == "Failed":
		update["failure_code"] = details.get("failure_code")
		update["failure_reason"] = details.get("failure_reason")

	if status == "Collected":
		update["collected_on"] = parse_time(
			response.get("settlement_date") or details.get("ready_to_process_at")
		)

	return compact(update)


def debit_entity(payload: dict) -> dict:
	return (payload.get("payload") or {}).get("nach_debit") or {}


def debit_update_from_event(entity: dict, event: str | None = None, sent_at=None) -> dict:
	"""sent_at is the event's own created_at: the notice event carries no time of its own."""
	others = entity.get("others") or {}
	status = None if event in NOT_FINAL_DEBIT_EVENTS else debit_status(entity.get("status"))
	update = {
		"status": status,
		"provider_plan_id": entity.get("scheduled_payment_id"),
		"provider_txn_id": entity.get("transaction_id"),
		"utr": others.get("utr_number"),
		# Digio moves a debit dated today to its next run, so this can differ from what we asked.
		"due_date": date_only(entity.get("settlement_date")),
	}

	if status == "Failed":
		# In a debit event failure_reason holds the return code ("04", "B3") and
		# failure_description the words. A long failure_reason is a message, not a code.
		reason = entity.get("failure_reason")
		update["failure_code"] = reason if reason and len(reason) <= 6 else None
		update["failure_reason"] = entity.get("failure_description") or reason

	if status == "Collected":
		update["collected_on"] = parse_time(entity.get("settlement_date"))

	if event == NOTICE_SENT_EVENT:
		update["customer_notified_on"] = parse_time(sent_at)

	if event == NOTICE_FAILED_EVENT:
		update["notice_error"] = (
			entity.get("failure_description") or entity.get("failure_reason") or "Pre-debit notice failed"
		)

	return compact(update)


def settlement_entity(payload: dict) -> dict:
	return (payload.get("payload") or {}).get("consolidated_settlement") or {}


def settlement_update_from_event(event: str, entity: dict, sent_at=None) -> dict:
	"""sent_at is the event's own created_at: the paid out event carries no time of its own."""
	status = SETTLEMENT_EVENTS.get(event)
	update = {
		"provider_settlement_id": entity.get("id"),
		"status": status,
		"gross_amount": rupees(entity.get("total_amount")),
		"net_amount": rupees(entity.get("final_amount")),
		"bank_utr": entity.get("bank_txn_ref"),
		"paid_to_account": entity.get("beneficiary_account_no"),
		"paid_to_ifsc": entity.get("beneficiary_ifsc"),
	}

	if status == "Settled":
		update["settled_on"] = parse_time(sent_at)

	return compact(update)


def settlement_from_response(response) -> dict:
	"""From a requester_settlement read. Digio's spec calls the answer a list but shows one object."""
	if isinstance(response, list):
		response = response[0] if response else {}

	paid_out = (response.get("status") or "").lower() == "settle_success"
	update = {
		"status": "Settled" if paid_out else None,
		"gross_amount": rupees(response.get("total_amount")),
		"fees": rupees(flt(response.get("fee1")) + flt(response.get("fee2"))),
		"taxes": rupees(flt(response.get("tax1")) + flt(response.get("tax2")) + flt(response.get("tax3"))),
		"net_amount": rupees(response.get("final_amount")),
		"bank_utr": response.get("bank_txn_ref"),
		"paid_to_account": response.get("account_number"),
		"paid_to_ifsc": response.get("settlement_bank_ifsc"),
		"settled_on": response.get("txn_time") if paid_out else None,
	}

	debits = [
		{"provider_txn_id": row["txn_id"], "amount": rupees(row.get("amount_in_paise"))}
		for row in response.get("debit_txn_details") or []
		if row.get("txn_id")
	]
	if not debits:
		debits = [{"provider_txn_id": txn_id} for txn_id in response.get("debit_txn_ids") or []]

	return {"update": compact(update), "debits": debits}


def rupees(paise):
	"""Digio gives settlement amounts in paise."""
	return None if paise in (None, "") else flt(paise) / 100


def parse_time(value):
	"""Digio sends epoch milliseconds in webhooks and 'yyyy-mm-dd hh:mm:ss' in API answers."""
	if not value:
		return None

	if isinstance(value, int | float):
		return datetime.fromtimestamp(value / 1000, tz=INDIA).replace(tzinfo=None)

	return value


def date_only(value) -> str | None:
	parsed = parse_time(value)
	return getdate(parsed).isoformat() if parsed else None


def compact(update: dict) -> dict:
	return {k: v for k, v in update.items() if v not in (None, "")}
