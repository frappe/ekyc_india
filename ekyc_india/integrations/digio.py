# Copyright (c) 2026, hello@frappe.io and contributors
# For license information, please see license.txt

"""Digio, for the borrower portal's DigiLocker KYC and Aadhaar eSign.

Both happen on Digio's own page: the portal asks for a request, sends the borrower there,
and reads the outcome when they come back.
"""

import base64
import re
from datetime import datetime
from urllib.parse import quote

import frappe
import requests
from frappe.utils import get_request_session, get_url
from lending.loan_integrations.base import BaseAdapter, IntegrationError
from lending.loan_integrations.verification import ESignAdapter, KycAdapter

from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import save_request_log
from ekyc_india.kfs import is_kfs_valid

SETTINGS = "Digio Settings"
KYC_TEMPLATE = "DIGILOCKER_AADHAAR_PAN"

# Digio's hosted page, where the borrower signs in to DigiLocker or enters the Aadhaar OTP.
GATEWAY = {"production": "https://app.digio.in", "sandbox": "https://ext.digio.in"}

KYC_STATUS = {"approved": "Verified", "rejected": "Rejected", "expired": "Rejected", "failed": "Rejected"}
ESIGN_FAILED = ("expired", "failed", "rejected", "sign_rejected", "sign_failed")


class DigioAdapter(BaseAdapter):
	settings_doctype = SETTINGS

	def call(self, method: str, path: str, **kwargs):
		try:
			return self.request(method, path, **kwargs)
		except requests.HTTPError as e:
			raise IntegrationError(digio_message(e.response)) from e
		except requests.RequestException as e:
			raise IntegrationError("Digio could not be reached. Please try again") from e

	def begin(self, path: str, body: dict, identifier: str, return_url: str, log: dict) -> dict:
		transaction_id = frappe.generate_hash(length=12)
		response = self.call("POST", path, json={**body, "transaction_id": transaction_id})
		# Digio's webhooks find the request by this log; without one they file an unlinked log.
		save_request_log(response, **log)

		return {
			"request_id": response.get("id"),
			"redirect_url": self.redirect_url(response, transaction_id, identifier, return_url),
		}

	def expiry_days(self) -> int:
		return self.settings.get("request_expiry_in_days") or 1

	def redirect_url(self, response: dict, transaction_id: str, identifier: str, return_url: str) -> str:
		token = (response.get("access_token") or {}).get("id")
		if not token:
			raise IntegrationError("Digio did not issue an access token for this request")

		return (
			f"{GATEWAY[self.environment()]}/#/gateway/login/{response['id']}/{transaction_id}/{identifier}"
			f"?token_id={token}&redirect_url={quote(get_url(return_url), safe='')}"
		)


class DigioKycAdapter(DigioAdapter, KycAdapter):
	key = "Digio KYC"

	def start(self, context):
		identifier = signer_identifier(context)

		return self.begin(
			"/client/kyc/v2/request/with_template",
			{
				"customer_identifier": identifier,
				"customer_name": context.get("name"),
				"template_name": KYC_TEMPLATE,
				"notify_customer": False,
				"generate_access_token": True,
				"expire_in_days": self.expiry_days(),
				"reference_id": context.get("reference"),
			},
			identifier,
			context.get("return_url"),
			{
				"linked_doctype": "Customer",
				"linked_docname": context.get("reference"),
				"request_type": "eKYC",
			},
		)

	def fetch(self, context):
		response = self.call("POST", f"/client/kyc/v2/{context.get('request_id')}/response")
		status = KYC_STATUS.get((response.get("status") or "").lower(), "Pending")
		if status != "Verified":
			return {"status": status}

		aadhaar, pan = digilocker_documents(response)
		if not (aadhaar.get("name") or pan.get("name")):
			raise IntegrationError("Digio approved the KYC but sent no DigiLocker details. Please contact us")

		return {
			"status": status,
			"reference": response.get("id"),
			"name": aadhaar.get("name") or pan.get("name"),
			"date_of_birth": digio_date(aadhaar.get("dob") or pan.get("dob")),
			"address": address_text(aadhaar.get("current_address") or aadhaar.get("permanent_address")),
			"pan": (pan.get("id_number") or "").strip().upper(),
		}


class DigioESignAdapter(DigioAdapter, ESignAdapter):
	key = "Digio eSign"

	def start(self, context):
		signer = context.get("signer") or {}
		identifier = signer_identifier(signer)
		assert_kfs_ready(context.get("reference"))
		file = frappe.get_doc("File", {"file_url": context.get("file_url")})

		return self.begin(
			"/v2/client/document/uploadpdf",
			{
				"signers": [
					{
						"identifier": identifier,
						"name": signer.get("name"),
						"sign_type": "aadhaar",
						"reason": "Loan sanction letter",
					}
				],
				"expire_in_days": self.expiry_days(),
				"notify_signers": False,
				"send_sign_link": False,
				"generate_access_token": True,
				"file_name": f"{context.get('reference')}.pdf",
				"file_data": base64.b64encode(file.get_content()).decode(),
			},
			identifier,
			context.get("return_url"),
			{
				"linked_doctype": "Loan Application",
				"linked_docname": context.get("reference"),
				"request_type": "eSign",
			},
		)

	def fetch(self, context):
		response = self.call("GET", f"/v2/client/document/{context.get('request_id')}")
		agreement = (response.get("agreement_status") or "").lower()
		parties = [(party.get("status") or "").lower() for party in response.get("signing_parties") or []]

		if agreement == "completed" or (parties and all(status == "signed" for status in parties)):
			return {"status": "Signed", "reference": response.get("id")}
		if agreement in ESIGN_FAILED or any(status in ESIGN_FAILED for status in parties):
			return {"status": "Rejected"}

		return {"status": "Pending"}

	def download(self, context):
		session = get_request_session(max_retries=0)
		try:
			response = session.get(
				f"{self.get_base_url()}/v2/client/document/download",
				params={"document_id": context.get("request_id")},
				headers={**self.auth_headers(), "Accept": "application/pdf"},
				timeout=self.settings.get("timeout") or 30,
			)
			response.raise_for_status()
		except requests.RequestException:
			# The letter is signed whatever happens here, so the unsigned copy stays and staff fetch it.
			frappe.log_error(f"Digio signed copy of {context.get('request_id')} not downloaded")
			return None

		if not response.content.startswith(b"%PDF"):
			frappe.log_error(f"Digio sent no PDF for the signed copy of {context.get('request_id')}")
			return None

		return response.content


def assert_kfs_ready(application: str | None):
	if not frappe.db.get_single_value("Loan Origination Settings", "enforce_kfs_before_esign"):
		return

	valid_till = (
		frappe.db.get_value("Loan Application", application, "kfs_valid_till") if application else None
	)
	if not is_kfs_valid({"kfs_valid_till": valid_till}):
		raise IntegrationError("Your Key Facts Statement is not ready yet. Please contact us")


def signer_identifier(context: dict) -> str:
	mobile = indian_mobile(context.get("mobile"))
	if len(mobile) == 10:
		return mobile
	if context.get("email"):
		return context["email"]

	raise IntegrationError("We need your mobile number or email to start this")


def indian_mobile(value: str | None) -> str:
	value = (value or "").strip()
	digits = re.sub(r"\D", "", value)

	if value.startswith("+"):
		digits = digits[2:] if digits.startswith("91") else ""
	elif len(digits) == 12 and digits.startswith("91"):
		digits = digits[2:]

	digits = digits.removeprefix("0") if len(digits) == 11 else digits

	return digits if re.fullmatch(r"[6-9]\d{9}", digits) else ""


def digio_message(response) -> str:
	# Credentials and outages are ours to fix; only Digio's word on the borrower's input reaches them.
	if response.status_code in (401, 403) or response.status_code >= 500:
		return "Digio could not take this request right now. Please try again later"

	try:
		body = response.json()
	except ValueError:
		body = None

	message = body.get("message") if isinstance(body, dict) else None

	return message or f"Digio refused the request ({response.status_code})"


def digilocker_documents(response: dict) -> tuple[dict, dict]:
	for action in response.get("actions") or []:
		details = action.get("details") or {}
		if details.get("aadhaar") or details.get("pan"):
			return details.get("aadhaar") or {}, details.get("pan") or {}

	return {}, {}


def digio_date(value: str | None) -> str | None:
	for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
		try:
			return datetime.strptime(value or "", pattern).date().isoformat()
		except ValueError:
			continue

	return None


def address_text(value) -> str:
	if isinstance(value, dict):
		return ", ".join(str(part) for part in value.values() if part)

	return value or ""
