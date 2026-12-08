# Copyright (c) 2026, hello@frappe.io and contributors
# See license.txt

import base64
import importlib.util
import unittest
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import frappe
import requests
from frappe.tests import IntegrationTestCase

# The adapters subclass the portal's verification adapters; this app installs without lending.
HAS_VERIFICATION = "lending" in frappe.get_installed_apps() and bool(
	importlib.util.find_spec("lending.loan_integrations.verification")
)

if HAS_VERIFICATION:
	from lending.loan_integrations.base import IntegrationError, RateLimited

	from ekyc_india.integrations.digio import DigioAdapter, DigioESignAdapter, DigioKycAdapter

SANDBOX_URL = "https://ext.digio.in:444"
RETURN_URL = "/borrower-portal/secured-loan?step=kyc"

# Shaped from Digio's documentation, not yet checked against a sandbox reply.
KYC_CREATED = {
	"id": "KID2610271234567890ABCDEFGHIJKLM",
	"status": "requested",
	"customer_identifier": "9845012345",
	"access_token": {
		"id": "GWT2610271234567890ABCDEFGHIJKLM",
		"entity_id": "KID2610271234567890ABCDEFGHIJKLM",
	},
}

KYC_APPROVED = {
	"id": "KID2610271234567890ABCDEFGHIJKLM",
	"status": "approved",
	"actions": [
		{
			"type": "digilocker",
			"status": "approved",
			"details": {
				"aadhaar": {
					"name": "Ananya Rao",
					"dob": "14/03/1991",
					"current_address": "12 MG Road, Bengaluru, Karnataka 560001",
				},
				"pan": {"name": "ANANYA RAO", "id_number": "BXRPR4821K"},
			},
		}
	],
}

DOCUMENT_CREATED = {
	"id": "DID2610271234567890ABCDEFGHIJKLM",
	"agreement_status": "requested",
	"access_token": {"id": "GWT2610279876543210ABCDEFGHIJKLM"},
}


def a_pdf(width: int = 72) -> bytes:
	from io import BytesIO

	from pypdf import PdfWriter

	writer = PdfWriter()
	writer.add_blank_page(width=width, height=72)
	buffer = BytesIO()
	writer.write(buffer)

	return buffer.getvalue()


def make_request_log(digio_id, request_type, linked_doctype="Loan Application", status="Pending", **values):
	log = frappe.get_doc(
		{
			"doctype": "Digio Request Log",
			"digio_id": digio_id,
			"linked_doctype": linked_doctype,
			"linked_docname": "LA-0001" if linked_doctype == "Loan Application" else "C-1",
			"request_type": request_type,
			"status": status,
			**values,
		}
	)
	log.flags.ignore_links = True
	return log.insert(ignore_permissions=True)


def log_status(digio_id):
	return frappe.db.get_value("Digio Request Log", {"digio_id": digio_id}, "status")


def http_error(status, body):
	response = requests.Response()
	response.status_code = status
	response._content = frappe.as_json(body).encode()

	return requests.HTTPError(response=response)


@unittest.skipUnless(HAS_VERIFICATION, "needs lending's portal verification adapters")
class TestDigio(IntegrationTestCase):
	def setUp(self):
		settings = frappe.get_single("Digio Settings")
		settings.update(
			{
				"enable_production": 0,
				"enable_sandbox": 1,
				"sandbox_url": SANDBOX_URL,
				"sandbox_api_client_id": "a-client",
				"sandbox_api_secret": "a-secret",
			}
		)
		settings.save(ignore_permissions=True)
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 0)

		saved_log = patch("ekyc_india.integrations.digio.save_request_log")
		self.save_request_log = saved_log.start()
		self.addCleanup(saved_log.stop)

	def test_kyc_sends_the_borrower_to_digios_page_and_back(self):
		with patch.object(DigioAdapter, "request", return_value=KYC_CREATED) as request:
			started = DigioKycAdapter().start(
				{
					"name": "Ananya Rao",
					"mobile": "+919845012345",
					"reference": "C-1",
					"return_url": RETURN_URL,
				}
			)

		body = request.call_args.kwargs["json"]
		self.assertEqual(body["customer_identifier"], "9845012345")
		self.assertTrue(body["generate_access_token"])
		self.assertEqual(started["request_id"], KYC_CREATED["id"])
		self.assertTrue(started["redirect_url"].startswith("https://ext.digio.in/#/gateway/login/KID"))
		self.assertIn("token_id=GWT", started["redirect_url"])
		self.assertTrue(unquote(started["redirect_url"]).endswith(frappe.utils.get_url(RETURN_URL)))
		self.assertEqual(
			self.save_request_log.call_args.kwargs,
			{"linked_doctype": "Customer", "linked_docname": "C-1", "request_type": "eKYC"},
		)
		# The token opens the borrower's Digio page, so the log keeps everything but it
		self.assertNotIn("access_token", self.save_request_log.call_args.args[0])
		self.assertEqual(self.save_request_log.call_args.args[0]["id"], KYC_CREATED["id"])

	def test_an_email_with_a_plus_keeps_the_link_whole(self):
		with patch.object(DigioAdapter, "request", return_value=KYC_CREATED):
			started = DigioKycAdapter().start(
				{"name": "Ananya Rao", "email": "ananya+loans@example.com", "return_url": RETURN_URL}
			)

		path, query = started["redirect_url"].split("?", 1)
		self.assertTrue(path.endswith("/ananya%2Bloans@example.com"))
		self.assertTrue(query.startswith("token_id=GWT"))

	def test_a_foreign_mobile_falls_back_to_email(self):
		for mobile in ("+65 91234567", "12345"):
			with patch.object(DigioAdapter, "request", return_value=KYC_CREATED) as request:
				DigioKycAdapter().start(
					{
						"name": "Ananya Rao",
						"mobile": mobile,
						"email": "ananya@example.com",
						"return_url": RETURN_URL,
					}
				)

			self.assertEqual(request.call_args.kwargs["json"]["customer_identifier"], "ananya@example.com")

	def test_an_indian_mobile_with_a_trunk_zero_is_kept(self):
		with patch.object(DigioAdapter, "request", return_value=KYC_CREATED) as request:
			DigioKycAdapter().start(
				{"name": "Ananya Rao", "mobile": "+91 09845012345", "return_url": RETURN_URL}
			)

		self.assertEqual(request.call_args.kwargs["json"]["customer_identifier"], "9845012345")

	def test_an_email_stands_in_for_a_missing_mobile(self):
		with patch.object(DigioAdapter, "request", return_value=KYC_CREATED) as request:
			DigioKycAdapter().start(
				{"name": "Ananya Rao", "email": "ananya@example.com", "return_url": RETURN_URL}
			)

		self.assertEqual(request.call_args.kwargs["json"]["customer_identifier"], "ananya@example.com")

	def test_an_approved_kyc_carries_the_aadhaar_details(self):
		with patch.object(DigioAdapter, "request", return_value=KYC_APPROVED):
			fetched = DigioKycAdapter().fetch({"request_id": KYC_APPROVED["id"]})

		self.assertEqual(fetched["status"], "Verified")
		self.assertEqual(fetched["name"], "Ananya Rao")
		self.assertEqual(fetched["date_of_birth"], "1991-03-14")
		self.assertIn("Bengaluru", fetched["address"])
		# Under the tax ID, which the portal compares with the PAN the borrower verified
		self.assertEqual(fetched["tax_id"], "BXRPR4821K")

	def test_the_portal_names_india_ids_with_digio_kyc(self):
		from lending.loan_integrations import verification
		from lending.loan_integrations.adapters import register

		register(DigioKycAdapter)
		frappe.db.set_single_value("Loan Origination Settings", "kyc_adapter", DigioKycAdapter.key)

		labels = verification.portal_labels()
		self.assertEqual(
			(labels["tax_id"], labels["kyc_provider"], labels["branch_code"]), ("PAN", "DigiLocker", "IFSC")
		)

	def test_an_approved_kyc_without_details_is_not_verified(self):
		with patch.object(DigioAdapter, "request", return_value={"id": "KID1", "status": "approved"}):
			with self.assertRaisesRegex(IntegrationError, "no DigiLocker details"):
				DigioKycAdapter().fetch({"request_id": "KID1"})

	def test_a_kyc_awaiting_review_is_still_pending(self):
		with patch.object(
			DigioAdapter, "request", return_value={**KYC_APPROVED, "status": "approval_pending"}
		):
			self.assertEqual(DigioKycAdapter().fetch({"request_id": "KID1"})["status"], "Pending")

	def test_an_expired_kyc_is_rejected(self):
		with patch.object(DigioAdapter, "request", return_value={"id": "KID1", "status": "expired"}):
			self.assertEqual(DigioKycAdapter().fetch({"request_id": "KID1"})["status"], "Rejected")

	def test_digios_refusal_reaches_the_borrower_as_its_message(self):
		error = http_error(400, {"code": "INVALID_IDENTIFIER", "message": "Identifier is invalid"})

		with patch.object(DigioAdapter, "request", side_effect=error):
			with self.assertRaisesRegex(IntegrationError, "Identifier is invalid"):
				DigioKycAdapter().start(
					{"name": "Ananya Rao", "mobile": "9845012345", "return_url": RETURN_URL}
				)

	def test_our_own_credential_errors_stay_off_the_portal(self):
		for error in (
			http_error(401, {"message": "Invalid client credentials"}),
			http_error(400, [{"x": 1}]),
		):
			with patch.object(DigioAdapter, "request", side_effect=error):
				with self.assertRaises(IntegrationError) as raised:
					DigioKycAdapter().start(
						{"name": "Ananya Rao", "mobile": "9845012345", "return_url": RETURN_URL}
					)

			self.assertNotIn("credentials", str(raised.exception))

	def test_esign_waits_for_the_kfs_when_the_lender_requires_it(self):
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 1)

		with patch.object(DigioAdapter, "request") as request:
			with self.assertRaisesRegex(IntegrationError, "Key Facts Statement"):
				DigioESignAdapter().start(
					{
						"file_url": "/private/files/letter.pdf",
						"reference": "LA-0001",
						"signer": {"name": "Ananya Rao", "mobile": "+919845012345"},
						"return_url": "/borrower-portal/secured-loan?step=esign",
					}
				)

		request.assert_not_called()

	def test_esign_uploads_the_letter_for_an_aadhaar_signature(self):
		letter = a_pdf()
		file = frappe.get_doc(
			{"doctype": "File", "file_name": "letter.pdf", "content": letter, "is_private": 1}
		).insert(ignore_permissions=True)

		with patch.object(DigioAdapter, "request", return_value=DOCUMENT_CREATED) as request:
			started = DigioESignAdapter().start(
				{
					"file_url": file.file_url,
					"reference": "LA-0001",
					"signer": {"name": "Ananya Rao", "mobile": "+919845012345"},
					"return_url": "/borrower-portal/secured-loan?step=esign",
				}
			)

		body = request.call_args.kwargs["json"]
		self.assertEqual(body["signers"][0]["sign_type"], "aadhaar")
		self.assertEqual(body["signers"][0]["identifier"], "9845012345")
		self.assertEqual(body["signers"][0]["reason"], "Loan sanction letter")
		self.assertFalse(body["send_sign_link"])
		self.assertEqual(base64.b64decode(body["file_data"]), letter)
		self.assertEqual(started["request_id"], DOCUMENT_CREATED["id"])
		self.assertIn("/gateway/login/DID", started["redirect_url"])
		self.assertEqual(self.save_request_log.call_args.kwargs["linked_docname"], "LA-0001")

	def test_esign_signs_the_kfs_with_the_letter_when_the_lender_requires_it(self):
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 1)
		file = frappe.get_doc(
			{"doctype": "File", "file_name": "letter.pdf", "content": a_pdf(), "is_private": 1}
		).insert(ignore_permissions=True)

		with (
			patch("ekyc_india.integrations.digio.kfs_blocks_esign", return_value=False),
			patch("ekyc_india.integrations.digio.with_kfs", return_value=(b"%PDF letter+kfs", "a1b2c3")),
			patch("ekyc_india.integrations.digio.esign_expiry_days", return_value=2) as expiry,
			patch.object(DigioAdapter, "request", return_value=DOCUMENT_CREATED) as request,
		):
			DigioESignAdapter().start(
				{
					"file_url": file.file_url,
					"reference": "LA-0001",
					"signer": {"name": "Ananya Rao", "mobile": "+919845012345"},
					"return_url": "/borrower-portal/secured-loan?step=esign",
				}
			)

		body = request.call_args.kwargs["json"]
		self.assertEqual(base64.b64decode(body["file_data"]), b"%PDF letter+kfs")
		self.assertEqual(body["signers"][0]["reason"], "Key Facts Statement and sanction letter")
		# The signing window ends with the KFS's validity
		self.assertEqual(expiry.call_args.args[0], "LA-0001")
		self.assertEqual(body["expire_in_days"], 2)
		# The doc.signed webhook acknowledges the KFS only when the log carries its version
		self.assertEqual(self.save_request_log.call_args.kwargs["kfs_version"], "a1b2c3")

	def test_the_kfs_pages_come_before_the_letter(self):
		from pypdf import PdfReader

		from ekyc_india.integrations.digio import with_kfs

		kfs_width, letter_width = 100, 72
		with (
			patch(
				"ekyc_india.integrations.digio.frappe.get_doc",
				return_value=frappe._dict(kfs_version="a1b2c3"),
			),
			patch("ekyc_india.integrations.digio.frappe.render_template", return_value="<p>KFS</p>"),
			patch("ekyc_india.integrations.digio.get_pdf", return_value=a_pdf(kfs_width)),
		):
			merged, version = with_kfs(a_pdf(letter_width), "LA-0001")

		widths = [int(page.mediabox.width) for page in PdfReader(BytesIO(merged)).pages]
		self.assertEqual(widths, [kfs_width, letter_width])
		self.assertEqual(version, "a1b2c3")

	def test_a_signed_document_is_recorded_without_the_webhook(self):
		make_request_log("DID-KFS", "eSign", kfs_version="a1b2c3")
		signed = {"id": "DID-KFS", "agreement_status": "completed"}
		waiting = {**signed, "agreement_status": "requested"}

		with (
			patch("ekyc_india.integrations.digio.acknowledge_kfs_on_signed") as acknowledge,
			patch.object(DigioAdapter, "request", side_effect=[waiting, signed]),
		):
			DigioESignAdapter().fetch({"request_id": "DID-KFS"})
			acknowledge.assert_not_called()
			self.assertEqual(log_status("DID-KFS"), "Pending")

			DigioESignAdapter().fetch({"request_id": "DID-KFS"})

		log = acknowledge.call_args.args[0]
		self.assertEqual((log.linked_docname, log.kfs_version), ("LA-0001", "a1b2c3"))
		# Staff read the log, so a signed request must not stay Pending
		self.assertEqual(log_status("DID-KFS"), "Signed")

	def test_a_rejected_document_is_recorded_without_the_webhook(self):
		make_request_log("DID-NO", "eSign")
		rejected = {
			"id": "DID-NO",
			"agreement_status": "requested",
			"signing_parties": [{"status": "rejected"}],
		}

		with patch.object(DigioAdapter, "request", return_value=rejected):
			self.assertEqual(DigioESignAdapter().fetch({"request_id": "DID-NO"})["status"], "Rejected")

		self.assertEqual(log_status("DID-NO"), "Sign Rejected")

	def test_a_status_from_the_webhook_is_kept(self):
		make_request_log("DID-HOOK", "eSign", status="Sign Failed")

		with patch.object(
			DigioAdapter, "request", return_value={"id": "DID-HOOK", "agreement_status": "expired"}
		):
			DigioESignAdapter().fetch({"request_id": "DID-HOOK"})

		self.assertEqual(log_status("DID-HOOK"), "Sign Failed")

	def test_an_approved_kyc_is_recorded_without_the_webhook(self):
		# The webhook can stop at a status that is not final, before the approval arrives
		for status in ("Pending", "KYC Completed", "KYC Review Ready"):
			log = make_request_log(KYC_APPROVED["id"], "eKYC", linked_doctype="Customer", status=status)

			with patch.object(DigioAdapter, "request", return_value=KYC_APPROVED):
				DigioKycAdapter().fetch({"request_id": KYC_APPROVED["id"]})

			self.assertEqual(log_status(KYC_APPROVED["id"]), "KYC Approved", status)
			log.delete(ignore_permissions=True)

	def test_a_document_is_signed_once_every_party_has(self):
		signed = {"id": "DID1", "agreement_status": "requested", "signing_parties": [{"status": "signed"}]}
		waiting = {**signed, "signing_parties": [{"status": "requested"}]}
		expired = {**signed, "agreement_status": "expired", "signing_parties": [{"status": "expired"}]}

		for response, status in ((signed, "Signed"), (waiting, "Pending"), (expired, "Rejected")):
			with patch.object(DigioAdapter, "request", return_value=response):
				self.assertEqual(DigioESignAdapter().fetch({"request_id": "DID1"})["status"], status)

	def test_a_failed_download_keeps_the_unsigned_letter(self):
		for error in (requests.ConnectionError(), RateLimited("Digio is rate limiting us.")):
			with patch.object(DigioAdapter, "request", side_effect=error):
				self.assertIsNone(DigioESignAdapter().download({"request_id": "DID1"}))

	def test_the_signed_copy_is_downloaded(self):
		session = MagicMock()
		session.request.return_value.status_code = 200
		session.request.return_value.content = b"%PDF-1.4 signed"

		with patch("lending.loan_integrations.base.get_request_session", return_value=session):
			self.assertEqual(DigioESignAdapter().download({"request_id": "DID1"}), b"%PDF-1.4 signed")

		self.assertEqual(session.request.call_args.kwargs["params"], {"document_id": "DID1"})
		self.assertEqual(session.request.call_args.kwargs["headers"]["Accept"], "application/pdf")

	def test_a_download_that_is_not_a_pdf_keeps_the_unsigned_letter(self):
		not_a_pdf = MagicMock(content=b'{"message": "Document not yet completed"}')

		with patch.object(DigioAdapter, "request", return_value=not_a_pdf):
			self.assertIsNone(DigioESignAdapter().download({"request_id": "DID1"}))
