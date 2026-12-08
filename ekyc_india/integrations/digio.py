# Copyright (c) 2026, hello@frappe.io and contributors
# For license information, please see license.txt

"""Digio, for the borrower portal's DigiLocker KYC and Aadhaar eSign.

Both happen on Digio's own page: the portal asks for a request, sends the borrower there,
and reads the outcome when they come back.
"""

import base64
import re
from datetime import datetime
from io import BytesIO
from typing import ClassVar
from urllib.parse import quote

import frappe
import requests
from frappe.utils import get_url
from frappe.utils.pdf import get_pdf
from lending.loan_integrations.base import BaseAdapter, IntegrationError
from lending.loan_integrations.verification import ESignAdapter, KycAdapter
from pypdf import PdfWriter

from ekyc_india.digio_api import (
	ESIGN_UPLOAD_PATH,
	KFS_PRINT_FORMAT,
	KYC_REQUEST_PATH,
	esign_expiry_days,
	esign_request_body,
	kfs_blocks_esign,
	kfs_enforced,
	kyc_request_body,
)
from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import (
	acknowledge_kfs_on_signed,
	save_request_log,
)

SETTINGS = "Digio Settings"

# Digio's hosted page, where the borrower signs in to DigiLocker or enters the Aadhaar OTP.
GATEWAY = {"production": "https://app.digio.in", "sandbox": "https://ext.digio.in"}

KYC_STATUS = {"approved": "Verified", "rejected": "Rejected", "expired": "Rejected", "failed": "Rejected"}
# The Digio Request Log statuses the webhook would set, for a portal that finishes without it
KYC_LOG_STATUS = {
	"approved": "KYC Approved",
	"rejected": "KYC Rejected",
	"failed": "KYC Rejected",
	"expired": "KYC Expired",
}
LOG_IN_PROGRESS = ("Pending", "KYC Requested", "KYC Completed", "KYC Review Ready", "eSign Pending")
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
		# Not the access token: it opens the borrower's Digio page until the request expires.
		save_request_log({key: value for key, value in response.items() if key != "access_token"}, **log)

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

		# An email can carry a + or #, which would end or bend the link; the @ every email has stays
		return (
			f"{GATEWAY[self.environment()]}/#/gateway/login/{response['id']}/{transaction_id}/{quote(identifier, safe='@')}"
			f"?token_id={token}&redirect_url={quote(get_url(return_url), safe='')}"
		)


class DigioKycAdapter(DigioAdapter, KycAdapter):
	key = "Digio KYC"
	# A lender on DigiLocker lends in India, so the portal names India's IDs as well as the KYC
	labels: ClassVar[dict] = {
		"kyc_provider": "DigiLocker",
		"kyc_documents": "your Aadhaar and PAN",
		"tax_id": "PAN",
		"tax_id_placeholder": "ABCDE1234F",
		"tax_id_source": "the Income Tax records",
		"branch_code": "IFSC",
		"branch_code_placeholder": "HDFC0001234",
	}

	def start(self, context):
		identifier = signer_identifier(context)

		return self.begin(
			KYC_REQUEST_PATH,
			kyc_request_body(
				identifier=identifier,
				name=context.get("name"),
				reference=context.get("reference"),
				expire_in_days=self.expiry_days(),
				notify=False,
				generate_access_token=True,
			),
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
		digio_status = (response.get("status") or "").lower()
		status = KYC_STATUS.get(digio_status, "Pending")
		if digio_status in KYC_LOG_STATUS:
			record_outcome(context.get("request_id"), KYC_LOG_STATUS[digio_status])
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
			"tax_id": (pan.get("id_number") or "").strip().upper(),
		}


class DigioESignAdapter(DigioAdapter, ESignAdapter):
	key = "Digio eSign"

	def start(self, context):
		signer = context.get("signer") or {}
		identifier = signer_identifier(signer)
		application = context.get("reference")
		if kfs_blocks_esign(application):
			raise IntegrationError("Your Key Facts Statement is not ready yet. Please contact us")

		content = frappe.get_doc("File", {"file_url": context.get("file_url")}).get_content()
		kfs_version = None
		if kfs_enforced():
			# The doc.signed webhook marks the KFS acknowledged only for the version the borrower signed
			content, kfs_version = with_kfs(content, application)

		return self.begin(
			ESIGN_UPLOAD_PATH,
			esign_request_body(
				signers=[{"identifier": identifier, "name": signer.get("name")}],
				reason="Key Facts Statement and sanction letter" if kfs_version else "Loan sanction letter",
				file_name=f"{application}.pdf",
				file_data=base64.b64encode(content).decode(),
				expire_in_days=esign_expiry_days(application, self.expiry_days()),
				notify=False,
				send_sign_link=False,
				generate_access_token=True,
			),
			identifier,
			context.get("return_url"),
			{
				"linked_doctype": "Loan Application",
				"linked_docname": application,
				"request_type": "eSign",
				"kfs_version": kfs_version,
			},
		)

	def fetch(self, context):
		response = self.call("GET", f"/v2/client/document/{context.get('request_id')}")
		agreement = (response.get("agreement_status") or "").lower()
		parties = [(party.get("status") or "").lower() for party in response.get("signing_parties") or []]

		if agreement == "completed" or (parties and all(status == "signed" for status in parties)):
			# The portal finishes without Digio's doc.signed webhook, which may never be set up
			log = record_outcome(context.get("request_id"), "Signed")
			if log:
				acknowledge_kfs_on_signed(log)
			return {"status": "Signed", "reference": response.get("id")}
		if agreement in ESIGN_FAILED or any(status in ESIGN_FAILED for status in parties):
			rejected = any("rejected" in status for status in (agreement, *parties))
			record_outcome(context.get("request_id"), "Sign Rejected" if rejected else "Sign Failed")
			return {"status": "Rejected"}

		return {"status": "Pending"}

	def download(self, context):
		try:
			response = self.request(
				"GET",
				"/v2/client/document/download",
				headers={"Accept": "application/pdf"},
				raw=True,
				params={"document_id": context.get("request_id")},
			)
		except (requests.RequestException, IntegrationError):
			# The letter is signed whatever happens here, so the unsigned copy stays and staff fetch it.
			frappe.log_error(f"Digio signed copy of {context.get('request_id')} not downloaded")
			return None

		if not response.content.startswith(b"%PDF"):
			frappe.log_error(f"Digio sent no PDF for the signed copy of {context.get('request_id')}")
			return None

		return response.content


def record_outcome(request_id: str | None, status: str):
	if not request_id:
		return None

	log = frappe.db.get_value(
		"Digio Request Log",
		{"digio_id": request_id},
		["name", "status", "linked_doctype", "linked_docname", "kfs_version"],
		as_dict=True,
	)
	# A status the webhook already set is the more detailed one, so it stays
	if log and log.status in LOG_IN_PROGRESS:
		frappe.db.set_value("Digio Request Log", log.name, "status", status)

	return log


def with_kfs(letter: bytes, application: str) -> tuple[bytes, str | None]:
	doc = frappe.get_doc("Loan Application", application)
	template = frappe.db.get_value("Print Format", KFS_PRINT_FORMAT, "html")
	# Rendered directly because the borrower has no print permission on their application.
	# The template is this app's own standard KFS format, not user input.
	kfs = get_pdf(frappe.render_template(template, {"doc": doc}))  # nosemgrep

	# KFS first: RBI wants it read before the borrower executes the loan terms
	writer = PdfWriter()
	writer.append(BytesIO(kfs))
	writer.append(BytesIO(letter))
	merged = BytesIO()
	writer.write(merged)

	return merged.getvalue(), doc.kfs_version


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
