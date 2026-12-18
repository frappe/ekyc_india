# Copyright (c) 2025, hello@frappe.io and contributors
# For license information, please see license.txt

import base64
import hashlib
import hmac
import json

import frappe
from frappe import _
from frappe.integrations.utils import make_request
from frappe.model.document import Document
from frappe.utils import get_email_address, now_datetime
from frappe.utils.password import get_decrypted_password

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
from ekyc_india.kfs import is_kfs_valid


class DigioSettings(Document):
	pass


# Outbound — eSign


def make_esignature_request(doc):
	check_kfs_before_esign(doc)

	general_settings = get_general_settings()
	body = esign_request_body(
		signers=[{"identifier": signer, "name": get_customer_name(signer)} for signer in get_signers(doc)],
		reason="Please sign the document",
		file_name=doc.name,
		file_data=get_file_data_in_base64(doc.doctype, doc.name, print_format=get_esign_print_format(doc)),
		expire_in_days=esign_expiry_days(
			doc.name if doc.doctype == "Loan Application" else None, general_settings.get("expire_in_days")
		),
		notify=general_settings.get("notify_customer"),
		send_sign_link=general_settings.get("send_sign_link"),
		generate_access_token=general_settings.get("generate_access_token"),
	)

	api_client_id, api_client_secret, base_url = get_api_credentials_and_url()
	response = make_request(
		method="POST",
		url=f"{base_url}{ESIGN_UPLOAD_PATH}",
		headers=get_auth_headers(api_client_id, api_client_secret),
		json=body,
	)

	save_request_log(
		response,
		linked_doctype=doc.doctype,
		linked_docname=doc.name,
		request_type="eSign",
		kfs_version=doc.get("kfs_version"),
	)


def get_esign_print_format(doc):
	# Same source as check_kfs_before_esign, so a passed check always signs the KFS
	if doc.doctype == "Loan Application" and kfs_enforced() and not kfs_blocks_esign(doc.name):
		return KFS_PRINT_FORMAT
	return None


def check_kfs_before_esign(doc):
	if doc.doctype == "Loan Application" and kfs_blocks_esign(doc.name):
		frappe.throw(_("Please generate the Key Facts Statement (KFS) before requesting eSignature."))


# Outbound — eKYC


def make_ekyc_request(doc):
	general_settings = get_general_settings()
	api_client_id, api_client_secret, base_url = get_api_credentials_and_url()

	for signer in get_signers(doc):
		body = kyc_request_body(
			identifier=signer,
			name=get_customer_name(signer),
			reference=doc.name,
			expire_in_days=general_settings.get("expire_in_days"),
			notify=True,
			generate_access_token=general_settings.get("generate_access_token"),
		)
		body["transaction_id"] = frappe.generate_hash(length=12)

		response = make_request(
			method="POST",
			url=f"{base_url}{KYC_REQUEST_PATH}",
			headers=get_auth_headers(api_client_id, api_client_secret),
			json=body,
		)

		save_request_log(response, linked_doctype=doc.doctype, linked_docname=doc.name, request_type="eKYC")


# Webhook endpoint


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True)
def handle_webhook():
	try:
		verify_webhook_credentials()
		payload = parse_webhook_payload()
		dispatch_webhook_event(payload)
		return {"status": "ok"}
	except frappe.AuthenticationError:
		frappe.local.response["http_status_code"] = 401
		return {"status": "unauthorized"}
	except Exception:
		frappe.log_error(title="Digio Webhook Error", message=frappe.get_traceback())
		frappe.local.response["http_status_code"] = 500
		return {"status": "error"}


def parse_webhook_payload():
	raw = frappe.request.data
	if not raw:
		frappe.throw(_("Empty webhook body"))
	try:
		return json.loads(raw)
	except json.JSONDecodeError:
		frappe.throw(_("Invalid JSON payload"))


def verify_webhook_credentials():
	expected_secret = get_decrypted_password(
		"Digio Settings", "Digio Settings", fieldname="webhook_secret", raise_exception=False
	)
	if not expected_secret:
		# Fail-secure: refuse all webhooks until a secret is configured.
		frappe.throw(_("Digio webhook secret is not configured"), frappe.AuthenticationError)

	provided_checksum = frappe.request.headers.get("X-Digio-Checksum", "")
	computed_checksum = hmac.new(expected_secret.encode(), frappe.request.data, hashlib.sha256).hexdigest()

	if not provided_checksum or not hmac.compare_digest(provided_checksum, computed_checksum):
		frappe.throw(_("Digio webhook authentication failed"), frappe.AuthenticationError)


# Webhook dispatcher


def dispatch_webhook_event(payload):
	event = (payload.get("event") or "").lower().strip()

	status_labels = {
		"kyc.request.approved": "KYC Approved",
		"kyc.request.rejected": "KYC Rejected",
		"kyc.request.expired": "KYC Expired",
		"kyc.request.terminated": "KYC Terminated",
		"kyc.request.created": "KYC Requested",
		"kyc.request.completed": "KYC Completed",
		"kyc.request.review.ready": "KYC Review Ready",
		"doc.signed": "Signed",
		"doc.sign.rejected": "Sign Rejected",
		"doc.sign.failed": "Sign Failed",
		"esign.v3.sign.failed": "eSign Failed",
		"esign.v3.sign.pending": "eSign Pending",
	}

	if event in status_labels:
		log_webhook_status(payload, event, status_labels[event])
	elif event.startswith(
		(
			"mndt.",
			"apimndt.",
			"nach.debit.",
			"upi.mndt.",
			"upi.nach.debit.",
			"upi.debit.",
			"consolidated.settlement.",
		)
	):
		# Digio Collect (NACH, UPI Autopay) for Frappe Lending. Imported here so the eSign and
		# eKYC events above never load it.
		from ekyc_india.digio_collect.webhook import receive_collect_event

		receive_collect_event(payload)
	else:
		frappe.log_error(title="Digio Unhandled Event", message=json.dumps(payload, indent=2))


# Webhook handler — updates Digio Request Log, and for a signed eSign
# request, records KFS acknowledgement on the linked Loan Application.


def log_webhook_status(payload, event, status):
	if event.startswith("kyc."):
		kyc_request = get_kyc_request_data(payload)
		digio_id = kyc_request.get("id") or payload.get("id")
	else:
		document = get_document_data(payload)
		digio_id = document.get("id") or payload.get("id")

	log = update_request_log(digio_id=digio_id, status=status, raw_payload=payload)

	if event == "doc.signed":
		acknowledge_kfs_on_signed(log)


def acknowledge_kfs_on_signed(log):
	if not (
		log.linked_doctype == "Loan Application"
		and log.linked_docname
		and "lending" in frappe.get_installed_apps()
	):
		return

	if not log.get("kfs_version"):
		return

	current = frappe.db.get_value(
		"Loan Application", log.linked_docname, ["kfs_version", "kfs_valid_till"], as_dict=True
	)
	# A signature after kfs_valid_till is not an acknowledgement, as acknowledge_kfs refuses it too
	if current and current.kfs_version == log.kfs_version and is_kfs_valid(current):
		frappe.db.set_value("Loan Application", log.linked_docname, "borrower_acknowledged", 1)


# Payload extractors


def get_kyc_request_data(payload):
	data = payload.get("payload", {})
	return data.get("kyc_request") or data.get("KYC_REQUEST") or {}


def get_document_data(payload):
	data = payload.get("payload", {})
	return data.get("document") or data.get("DOCUMENT") or {}


# Request log helpers


def save_request_log(response, linked_doctype=None, linked_docname=None, request_type=None, kfs_version=None):
	digio_id = response.get("id")
	# A webhook can land before this request commits and file the log first, with no link
	existing = digio_id and frappe.db.get_value("Digio Request Log", {"digio_id": digio_id}, "name")

	if existing:
		doc = frappe.get_doc("Digio Request Log", existing)
	else:
		doc = frappe.new_doc("Digio Request Log")
		doc.digio_id = digio_id
		doc.status = "Pending"

	doc.response_json = json.dumps(response, indent=1)
	doc.linked_doctype = linked_doctype
	doc.linked_docname = linked_docname
	doc.request_type = request_type
	doc.kfs_version = kfs_version
	doc.save(ignore_permissions=True)


def update_request_log(digio_id, status, raw_payload):
	existing = frappe.db.get_value("Digio Request Log", {"digio_id": digio_id}, "name")

	if existing:
		log = frappe.get_doc("Digio Request Log", existing)
	else:
		log = frappe.new_doc("Digio Request Log")
		log.digio_id = digio_id

	log.status = status
	log.webhook_received_at = now_datetime()
	log.webhook_payload = json.dumps(raw_payload, indent=2)
	log.save(ignore_permissions=True)

	return log


# Shared utilities


def get_general_settings():
	doc = frappe.get_doc("Digio Settings", "Digio Settings")
	return {
		"expire_in_days": doc.request_expiry_in_days,
		"notify_customer": doc.notify_customers,
		"generate_access_token": doc.generate_access_token,
		"send_sign_link": doc.send_sign_link,
	}


def get_api_credentials_and_url():
	digio_settings = frappe.get_doc("Digio Settings", "Digio Settings")

	if digio_settings.enable_production:
		api_client_id = get_decrypted_password(
			"Digio Settings", "Digio Settings", fieldname="api_client_id", raise_exception=False
		)
		api_client_secret = get_decrypted_password(
			"Digio Settings", "Digio Settings", fieldname="api_secret", raise_exception=False
		)
		url = frappe.get_single_value("Digio Settings", "production_url")
	else:
		if not digio_settings.enable_sandbox:
			frappe.throw(_("Please enable Sandbox or Production mode in Digio Settings"))
		api_client_id = get_decrypted_password(
			"Digio Settings", "Digio Settings", fieldname="sandbox_api_client_id", raise_exception=False
		)
		api_client_secret = get_decrypted_password(
			"Digio Settings", "Digio Settings", fieldname="sandbox_api_secret", raise_exception=False
		)
		url = frappe.get_single_value("Digio Settings", "sandbox_url")

	return api_client_id, api_client_secret, url


def get_file_data_in_base64(doctype, docname, print_format=None):
	return base64.b64encode(
		frappe.get_print(
			doctype, docname, print_format=print_format, as_pdf=True, pdf_generator="wkhtmltopdf"
		)
	).decode()


def get_signers(doc):
	from frappe.email.doctype.notification.notification import _parse_receiver_by_document_field

	signers = []
	receiver_fields = frappe.db.get_all(
		"e-Signature Document",
		filters={"document_type": doc.doctype},
		fields=["request_recipient_by_document_field"],
	)

	for receiver in receiver_fields:
		data_field, child_field = _parse_receiver_by_document_field(
			receiver.request_recipient_by_document_field
		)

		if child_field:
			for d in doc.get(child_field):
				signers.append(d.get(data_field))
		elif data_field == "owner":
			signers.append(get_owner_email(doc))
		else:
			email_ids = doc.get(data_field).replace(",", "\n")
			signers += email_ids.split("\n")

	return signers


def get_owner_email(doc):
	if email := get_email_address(doc.owner):
		return email

	frappe.throw(
		_("The owner of {0} {1} no longer exists or has no email to send the signing request to.").format(
			_(doc.doctype), doc.name
		)
	)


def get_customer_name(email_id):
	return frappe.db.get_value("Customer", {"email_id": email_id}, "customer_name") or ""


def get_auth_headers(api_client_id, api_client_secret):
	return {
		"Content-Type": "application/json",
		"Accept": "application/json",
		"Authorization": "Basic "
		+ base64.b64encode(f"{api_client_id}:{api_client_secret}".encode()).decode(),
	}
