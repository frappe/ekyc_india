# Copyright (c) 2025, hello@frappe.io and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today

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

		self.assertEqual(
			self.make_request.call_args.kwargs["url"], f"{BASE_URL}/v2/client/document/uploadpdf"
		)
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

	def test_a_signature_acknowledges_only_a_kfs_still_valid(self):
		log = frappe._dict(linked_doctype="Loan Application", linked_docname="LA-0001", kfs_version="a1b2c3")
		cases = (
			(add_days(today(), 1), "a1b2c3", True),
			(today(), "a1b2c3", True),
			# Signed after the KFS expired: the version still matches, the validity does not
			(add_days(today(), -1), "a1b2c3", False),
			(add_days(today(), 1), "d4e5f6", False),
		)

		for valid_till, current_version, acknowledged in cases:
			application = frappe._dict(kfs_version=current_version, kfs_valid_till=valid_till)
			with (
				patch(f"{MODULE}.frappe.get_installed_apps", return_value=["frappe", "lending"]),
				patch.object(frappe.db, "get_value", return_value=application),
				patch.object(frappe.db, "set_value") as set_value,
			):
				digio_settings.acknowledge_kfs_on_signed(log)

			self.assertEqual(set_value.called, acknowledged, valid_till)

	def test_the_signing_window_ends_with_the_kfs(self):
		from ekyc_india import digio_api

		with patch("ekyc_india.digio_api.kfs_enforced", return_value=True):
			for valid_till, expire_in_days, expected in (
				(add_days(today(), 2), 5, 2),
				(add_days(today(), 2), 1, 1),
				(add_days(today(), 2), None, 2),
				# Digio needs a day; the acknowledgement check refuses a signature after expiry
				(today(), 5, 1),
			):
				with patch.object(frappe.db, "get_value", return_value=valid_till):
					self.assertEqual(digio_api.esign_expiry_days("LA-0001", expire_in_days), expected)

			self.assertEqual(digio_api.esign_expiry_days(None, 5), 5)

		with patch("ekyc_india.digio_api.kfs_enforced", return_value=False):
			self.assertEqual(digio_api.esign_expiry_days("LA-0001", 5), 5)

	def test_esign_signs_the_kfs_only_when_the_check_passes(self):
		application = frappe._dict(doctype="Loan Application", name="LA-0001")

		with patch(f"{MODULE}.kfs_enforced", return_value=True):
			with patch(f"{MODULE}.kfs_blocks_esign", return_value=False):
				self.assertEqual(digio_settings.get_esign_print_format(application), "Key Facts Statement")
			with patch(f"{MODULE}.kfs_blocks_esign", return_value=True):
				self.assertIsNone(digio_settings.get_esign_print_format(application))

		with patch(f"{MODULE}.kfs_enforced", return_value=False):
			self.assertIsNone(digio_settings.get_esign_print_format(application))


class IntegrationTestDigioRequestLog(IntegrationTestCase):
	def test_a_webhook_before_the_request_commits_leaves_one_linked_log(self):
		digio_id = frappe.generate_hash(length=12)
		digio_settings.update_request_log(digio_id, "KYC Requested", {"event": "kyc.request.created"})

		digio_settings.save_request_log(
			{"id": digio_id}, linked_doctype="User", linked_docname="Administrator", request_type="eKYC"
		)

		logs = frappe.get_all(
			"Digio Request Log",
			filters={"digio_id": digio_id},
			fields=["linked_doctype", "linked_docname", "status"],
		)
		self.assertEqual(
			logs, [{"linked_doctype": "User", "linked_docname": "Administrator", "status": "KYC Requested"}]
		)
