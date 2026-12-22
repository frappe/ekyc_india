# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Calls to Digio DigiCollect. NACH and UPI Autopay use different endpoints and bodies.

Digio blocks an account after repeated failed calls, so every call here:
- waits its turn under a per second limit shared by all workers,
- is never retried automatically,
- stops all calls for a while after a few failures in a row, until a person looks.
"""

import time
from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, get_request_session, getdate, now_datetime

from ekyc_india.digio_collect import NACH, UPI
from ekyc_india.digio_collect.settings import SETTINGS, get_settings
from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import (
	get_api_credentials_and_url,
	get_auth_headers,
)

MAX_FAILURES_IN_A_ROW = 3
PAUSE_AFTER_FAILURES_SECONDS = 60 * 60
FAILURE_COUNT_KEY = "digio_collect_failures_in_a_row"
PAUSED_KEY = "digio_collect_paused"

# Digio wants a UPI debit date more than 26 hours ahead. Asking for midday on the debit date
# leaves room when the request is made late at night.
UPI_DEBIT_TIME = "12:00:00"
UPI_MIN_HOURS_AHEAD = 26

FREQUENCY = {
	NACH: {"Adhoc": "Adhoc", "Monthly": "Monthly"},
	UPI: {"Adhoc": "ADHO", "Monthly": "MNTH"},
}


class DigioCollectError(Exception):
	def __init__(self, message, status_code=None, body=None):
		super().__init__(message)
		self.status_code = status_code
		self.body = body


# Mandates


def create_mandate(context: dict) -> dict:
	return request("POST", "/v3/client/mandate/create_form", build_mandate_body(context, get_settings()))


def build_mandate_body(context: dict, settings) -> dict:
	mandate_type = context["mandate_type"]
	config_id = (
		settings.nach_corporate_config_id if mandate_type == NACH else settings.upi_corporate_config_id
	)

	if not config_id:
		frappe.throw(
			_("Set the {0} Corporate Config Id in the Collect tab of Digio Settings.").format(mandate_type)
		)

	data = {
		"customer_ref_number": context["crn"],
		"scheme_ref_number": context["crn"],
		"is_recurring": True,
		"frequency": FREQUENCY[mandate_type][context["frequency"]],
		"first_collection_date": context["first_collection_date"],
		"final_collection_date": context["final_collection_date"],
		"maximum_amount": flt(context["maximum_amount"]),
		"customer_name": context["account_holder_name"],
		"customer_email": context["customer_email"],
		"customer_account_number": context["account_number"],
	}

	if context["frequency"] == "Monthly":
		data["collection_amount"] = flt(context["collection_amount"])

	if mandate_type == NACH:
		data.update(
			{
				"management_category": settings.management_category or "L001",
				"customer_account_type": (context.get("account_type") or "savings").upper(),
				"destination_bank_id": context["bank_code"],
				"destination_bank_name": context["bank_name"],
			}
		)
	else:
		data["customer_vpa"] = context["vpa"]

	return {
		"corporate_config_id": config_id,
		"mandate_type": "CREATE",
		"auth_mode": "API" if mandate_type == NACH else "upi",
		"customer_identifier": context["customer_email"],
		"notify_customer": bool(settings.collect_notify_customer),
		"include_authentication_url": True,
		"expire_in_days": cint(settings.mandate_link_expiry_days) or 2,
		"mandate_data": data,
	}


def get_mandate(mandate_type: str, provider_mandate_id: str) -> dict:
	path = "/v3/client/mandate/upi/{0}" if mandate_type == UPI else "/v3/client/mandate/{0}"
	return request("GET", path.format(provider_mandate_id))


def cancel_mandate(context: dict) -> dict:
	path = (
		"/v3/client/mandate/upi/registration_cancel"
		if context["mandate_type"] == UPI
		else "/v3/client/mandate/registration_cancel"
	)
	body = {
		"digio_mandate_id": context["provider_mandate_id"],
		"umrn": context["umrn"],
		# C002: cancellation on corporate request
		"reason": "C002",
		"dest_ifsc": context["bank_code"],
	}
	return request("POST", path, body)


# Debits


def create_debit(context: dict) -> dict:
	settings = get_settings()

	if not settings.corporate_account_number:
		frappe.throw(_("Set the Corporate Account Number in the Collect tab of Digio Settings."))

	body = {
		"umrn": context["umrn"],
		"amount": flt(context["amount"]),
		"corporate_account_number": settings.corporate_account_number,
		"frequency": "onetime",
		"payment_count": 1,
		"unique_key": context["crn"],
		"narration": context.get("narration") or "Loan repayment",
		"settlement_date": debit_settlement_date(context["mandate_type"], context["due_date"]),
	}

	path = (
		"/v3/client/upi_payment/scheduled/register"
		if context["mandate_type"] == UPI
		else "/v3/client/nach_debit/scheduled/register"
	)
	return request("POST", path, body)


def debit_settlement_date(mandate_type: str, due_date, now: datetime | None = None) -> str:
	due_date = getdate(due_date)

	if mandate_type != UPI:
		return due_date.isoformat()

	settle_at = get_datetime(f"{due_date.isoformat()} {UPI_DEBIT_TIME}")
	if settle_at - (now or now_datetime()) <= timedelta(hours=UPI_MIN_HOURS_AHEAD):
		# Checked here so a call Digio would refuse is never made.
		frappe.throw(
			_(
				"A UPI debit must be asked for more than {0} hours before it is taken. Pick a later Debit Date."
			).format(UPI_MIN_HOURS_AHEAD)
		)

	return settle_at.strftime("%Y-%m-%d %H:%M:%S")


def get_debit(mandate_type: str, provider_txn_id: str) -> dict:
	path = (
		"/v3/client/upi_payment/transaction/{0}"
		if mandate_type == UPI
		else "/v3/client/nach_debit/transaction/{0}"
	)
	return request("GET", path.format(provider_txn_id))


def get_settlement(mandate_type: str, settlement_id: str) -> dict | list:
	path = (
		"/v3/client/upi_payment/requester_settlement/{0}"
		if mandate_type == UPI
		else "/v3/client/nach_debit/requester_settlement/{0}"
	)
	return request("GET", path.format(settlement_id))


def cancel_debit(mandate_type: str, provider_txn_id: str) -> dict:
	if mandate_type == UPI:
		return request(
			"POST",
			"/v3/client/upi_payment/transaction/action",
			{"transactionId": provider_txn_id, "action": "cancel"},
		)

	return request(
		"POST",
		"/v3/client/nach_debit/transaction/action",
		{"transaction_id": provider_txn_id, "action": "cancel"},
	)


# Transport


def request(method: str, path: str, body: dict | None = None) -> dict:
	if frappe.cache.get_value(PAUSED_KEY):
		raise DigioCollectError(
			_(
				"Calls to Digio are paused after {0} failures in a row. Check the Error Log, then use Resume Collect Calls in Digio Settings."
			).format(MAX_FAILURES_IN_A_ROW)
		)

	wait_for_turn()

	client_id, secret, base_url = get_api_credentials_and_url()
	if not (client_id and secret and base_url):
		frappe.throw(_("API keys and URL are not set in Digio Settings."))

	session = get_request_session(max_retries=0)

	try:
		response = session.request(
			method,
			f"{base_url.rstrip('/')}{path}",
			headers=get_auth_headers(client_id, secret),
			json=body,
			timeout=30,
		)
	except Exception as e:
		count_failure()
		raise DigioCollectError(_("Could not reach Digio: {0}").format(str(e))) from e

	if response.status_code >= 400:
		count_failure()
		raise DigioCollectError(
			_("Digio answered {0}: {1}").format(response.status_code, response.text[:500]),
			status_code=response.status_code,
			body=response.text[:2000],
		)

	frappe.cache.delete_value(FAILURE_COUNT_KEY)
	return response.json() if response.content else {}


def count_failure():
	count = cint(frappe.cache.get_value(FAILURE_COUNT_KEY)) + 1
	frappe.cache.set_value(FAILURE_COUNT_KEY, count, expires_in_sec=PAUSE_AFTER_FAILURES_SECONDS)

	if count >= MAX_FAILURES_IN_A_ROW:
		frappe.cache.set_value(PAUSED_KEY, 1, expires_in_sec=PAUSE_AFTER_FAILURES_SECONDS)
		frappe.log_error(
			title="Digio Collect calls paused",
			message=f"{count} failed calls in a row. No more calls for an hour, or until resumed by hand.",
		)


def resume_calls():
	frappe.cache.delete_value(PAUSED_KEY)
	frappe.cache.delete_value(FAILURE_COUNT_KEY)


def wait_for_turn():
	"""Keep all workers together under the per second limit set in Digio Settings."""
	limit = cint(frappe.db.get_single_value(SETTINGS, "max_requests_per_second")) or 5

	for _attempt in range(50):
		second = int(time.time())
		key = frappe.cache.make_key(f"digio_collect_rate:{second}")
		used = frappe.cache.incr(key)
		frappe.cache.expire(key, 2)

		if used <= limit:
			return

		time.sleep(max(0.05, second + 1 - time.time()))

	raise DigioCollectError(_("Too many Digio calls are waiting. Try again in a moment."))
