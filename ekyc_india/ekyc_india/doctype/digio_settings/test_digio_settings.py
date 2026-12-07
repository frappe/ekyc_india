# Copyright (c) 2025, hello@frappe.io and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ekyc_india.ekyc_india.doctype.digio_settings import digio_settings

MODULE = "ekyc_india.ekyc_india.doctype.digio_settings.digio_settings"
BASE_URL = "https://ext.digio.in:444"

# On IntegrationTestCase, the doctype test records and all
# link-field test record dependencies are recursively loaded
# Use these module variables to add/remove to/from that list
EXTRA_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]
IGNORE_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]


class IntegrationTestDigioSettings(IntegrationTestCase):
	def setUp(self):
		settings = frappe.get_single("Digio Settings")
		settings.update(
			{
				"request_expiry_in_days": 5,
				"notify_customers": 1,
				"generate_access_token": 0,
				"send_sign_link": 1,
			}
		)
		settings.save(ignore_permissions=True)

		for name, value in (
			("get_api_credentials_and_url", ("a-client", "a-secret", BASE_URL)),
			("get_signers", ["ananya@example.com"]),
			("get_customer_name", "Ananya Rao"),
			("get_file_data_in_base64", "UERG"),
		):
			patcher = patch(f"{MODULE}.{name}", return_value=value)
			setattr(self, name, patcher.start())
			self.addCleanup(patcher.stop)

		for name in ("make_request", "save_request_log"):
			patcher = patch(f"{MODULE}.{name}", return_value={"id": "DID1"})
			setattr(self, name, patcher.start())
			self.addCleanup(patcher.stop)

	def test_esign_request_reads_its_flags_from_settings(self):
		digio_settings.make_esignature_request(frappe._dict(doctype="Customer", name="CUST-1"))

		self.assertEqual(self.make_request.call_args.kwargs["url"], f"{BASE_URL}/v2/client/document/uploadpdf")
		self.assertEqual(
			self.make_request.call_args.kwargs["json"],
			{
				"signers": [
					{
						"identifier": "ananya@example.com",
						"name": "Ananya Rao",
						"sign_type": "aadhaar",
						"reason": "Please sign the document",
					}
				],
				"expire_in_days": 5,
				"notify_signers": True,
				"send_sign_link": True,
				"generate_access_token": False,
				"file_name": "CUST-1",
				"file_data": "UERG",
			},
		)
		self.assertEqual(self.save_request_log.call_args.kwargs["request_type"], "eSign")

	def test_ekyc_request_always_notifies_the_customer(self):
		frappe.db.set_single_value("Digio Settings", "notify_customers", 0)

		digio_settings.make_ekyc_request(frappe._dict(doctype="Customer", name="CUST-1"))

		self.assertEqual(
			self.make_request.call_args.kwargs["url"], f"{BASE_URL}/client/kyc/v2/request/with_template"
		)
		body = self.make_request.call_args.kwargs["json"]
		self.assertEqual(len(body.pop("transaction_id")), 12)
		self.assertEqual(
			body,
			{
				"customer_identifier": "ananya@example.com",
				"customer_name": "Ananya Rao",
				"template_name": "DIGILOCKER_AADHAAR_PAN",
				"notify_customer": True,
				"generate_access_token": False,
				"generate_deeplink_info": False,
				"expire_in_days": 5,
				"reference_id": "CUST-1",
			},
		)

	def test_esign_signs_the_kfs_only_when_the_check_passes(self):
		application = frappe._dict(doctype="Loan Application", name="LA-0001")

		with patch(f"{MODULE}.kfs_enforced", return_value=True):
			with patch(f"{MODULE}.kfs_blocks_esign", return_value=False):
				self.assertEqual(digio_settings.get_esign_print_format(application), "Key Facts Statement")
			with patch(f"{MODULE}.kfs_blocks_esign", return_value=True):
				self.assertIsNone(digio_settings.get_esign_print_format(application))

		with patch(f"{MODULE}.kfs_enforced", return_value=False):
			self.assertIsNone(digio_settings.get_esign_print_format(application))
