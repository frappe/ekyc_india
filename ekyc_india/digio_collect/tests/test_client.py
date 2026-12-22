# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from ekyc_india.digio_collect import NACH, UPI, client

HAS_LENDING = "lending" in frappe.get_installed_apps()


def settings(**overrides):
	values = {
		"collect_enabled": 1,
		"nach_corporate_config_id": "TSE000000000000001TESTNACHCONFIG",
		"upi_corporate_config_id": "TSE000000000000002TESTUPICONFIG0",
		"corporate_account_number": "1111111111",
		"management_category": "L001",
		"mandate_link_expiry_days": 2,
		"collect_notify_customer": 0,
	}
	values.update(overrides)
	return frappe._dict(values)


def mandate_context(**overrides):
	values = {
		"crn": "T0000000001",
		"mandate_type": NACH,
		"frequency": "Adhoc",
		"first_collection_date": "2026-10-30",
		"final_collection_date": "2027-10-27",
		"maximum_amount": 5000,
		"collection_amount": 0,
		"account_holder_name": "Test Customer",
		"customer_email": "test.customer@example.com",
		"account_number": "1234567890",
		"account_type": "savings",
		"bank_code": "HDFC0000001",
		"bank_name": "HDFC BANK LTD",
		"vpa": None,
	}
	values.update(overrides)
	return values


def answer(status_code=200, body=None, text=""):
	response = MagicMock()
	response.status_code = status_code
	response.json.return_value = body or {}
	response.content = b"{}" if body is not None else b""
	response.text = text
	return response


class TestDigioCollectClient(IntegrationTestCase):
	def setUp(self):
		# an Error Log is written outside the test transaction, so it would stay after the test
		patcher = patch.object(frappe, "log_error")
		patcher.start()
		self.addCleanup(patcher.stop)
		client.resume_calls()
		self.addCleanup(client.resume_calls)

	def test_nach_mandate_body_matches_the_call_that_worked_in_sandbox(self):
		body = client.build_mandate_body(mandate_context(), settings())

		self.assertEqual(
			body,
			{
				"corporate_config_id": "TSE000000000000001TESTNACHCONFIG",
				"mandate_type": "CREATE",
				"auth_mode": "API",
				"customer_identifier": "test.customer@example.com",
				"notify_customer": False,
				"include_authentication_url": True,
				"expire_in_days": 2,
				"mandate_data": {
					"customer_ref_number": "T0000000001",
					"scheme_ref_number": "T0000000001",
					"management_category": "L001",
					"is_recurring": True,
					"frequency": "Adhoc",
					"first_collection_date": "2026-10-30",
					"final_collection_date": "2027-10-27",
					"maximum_amount": 5000.0,
					"customer_name": "Test Customer",
					"customer_email": "test.customer@example.com",
					"customer_account_number": "1234567890",
					"customer_account_type": "SAVINGS",
					"destination_bank_id": "HDFC0000001",
					"destination_bank_name": "HDFC BANK LTD",
				},
			},
		)

	def test_upi_mandate_body_matches_the_call_that_worked_in_sandbox(self):
		body = client.build_mandate_body(
			mandate_context(mandate_type=UPI, vpa="testuser@okhdfcbank"), settings()
		)

		self.assertEqual(body["corporate_config_id"], "TSE000000000000002TESTUPICONFIG0")
		self.assertEqual(body["auth_mode"], "upi")
		self.assertEqual(body["mandate_data"]["frequency"], "ADHO")
		self.assertEqual(body["mandate_data"]["customer_vpa"], "testuser@okhdfcbank")
		self.assertNotIn("management_category", body["mandate_data"])
		self.assertNotIn("destination_bank_id", body["mandate_data"])

	def test_missing_config_id_stops_before_any_call(self):
		with self.assertRaises(frappe.ValidationError):
			client.build_mandate_body(mandate_context(), settings(nach_corporate_config_id=None))

	def test_settlement_dates(self):
		self.assertEqual(client.debit_settlement_date(NACH, "2026-11-10"), "2026-11-10")
		self.assertEqual(
			client.debit_settlement_date(UPI, "2026-11-10", now=datetime(2026, 11, 8, 23, 0)),
			"2026-11-10 12:00:00",
		)

		# less than 26 hours ahead: refused here, never sent to Digio
		with self.assertRaises(frappe.ValidationError):
			client.debit_settlement_date(UPI, "2026-11-10", now=datetime(2026, 11, 9, 11, 0))

	@patch.object(
		client, "get_api_credentials_and_url", return_value=("id", "secret", "https://ext.digio.in:444/")
	)
	def test_calls_pause_after_three_failures_in_a_row(self, _credentials):
		session = MagicMock()
		session.request.return_value = answer(400, text="bad request")

		with patch.object(client, "get_request_session", return_value=session):
			for _attempt in range(3):
				with self.assertRaises(client.DigioCollectError):
					client.request("GET", "/v3/client/mandate/ENA1")

			with self.assertRaises(client.DigioCollectError):
				client.request("GET", "/v3/client/mandate/ENA1")

		# the fourth call never left
		self.assertEqual(session.request.call_count, 3)
		self.assertEqual(session.request.call_args.args[1], "https://ext.digio.in:444/v3/client/mandate/ENA1")

	@patch.object(
		client, "get_api_credentials_and_url", return_value=("id", "secret", "https://ext.digio.in:444")
	)
	def test_a_success_clears_the_failure_count(self, _credentials):
		session = MagicMock()
		session.request.side_effect = [
			answer(500),
			answer(500),
			answer(200, {"id": "ENA1"}),
			answer(500),
			answer(500),
		]

		with patch.object(client, "get_request_session", return_value=session):
			for expected in (False, False, True, False, False):
				if expected:
					self.assertEqual(client.request("GET", "/x"), {"id": "ENA1"})
				else:
					with self.assertRaises(client.DigioCollectError):
						client.request("GET", "/x")

		self.assertFalse(frappe.cache.get_value(client.PAUSED_KEY))

	def test_rate_limit_waits_for_the_next_second(self):
		frappe.db.set_single_value("Digio Settings", "max_requests_per_second", 1)

		with (
			patch.object(client.time, "sleep") as sleep,
			patch.object(client.time, "time", side_effect=[100.2, 100.3, 100.4, 101.0]),
		):
			client.wait_for_turn()
			client.wait_for_turn()

		sleep.assert_called_once()


class TestCollectSettingsCheck(IntegrationTestCase):
	def settings(self, **values):
		doc = frappe.get_doc("Digio Settings")
		doc.update(values)
		return doc

	def test_esign_and_ekyc_saves_are_not_checked_while_collect_is_off(self):
		from ekyc_india.digio_collect.settings import validate_digio_settings

		# a value that would be refused with Collect on
		validate_digio_settings(self.settings(collect_enabled=0, max_requests_per_second=0))

	@unittest.skipIf(HAS_LENDING, "lending is installed")
	def test_collect_is_refused_without_lending(self):
		from ekyc_india.digio_collect.settings import validate_digio_settings

		with self.assertRaises(frappe.ValidationError):
			validate_digio_settings(self.settings(collect_enabled=1))

	@unittest.skipUnless(HAS_LENDING, "Digio Collect is refused without lending")
	def test_collect_tab_is_checked_when_on(self):
		from ekyc_india.digio_collect.settings import validate_digio_settings

		with self.assertRaises(frappe.ValidationError):
			validate_digio_settings(self.settings(collect_enabled=1, max_requests_per_second=11))

		with self.assertRaises(frappe.ValidationError):
			validate_digio_settings(
				self.settings(collect_enabled=1, max_requests_per_second=5, corporate_account_number="12-34")
			)

		validate_digio_settings(
			self.settings(collect_enabled=1, max_requests_per_second=5, corporate_account_number="1111111111")
		)

	@unittest.skipUnless(HAS_LENDING, "Digio Collect is refused without lending")
	def test_defaults_are_filled_when_collect_is_turned_on(self):
		from ekyc_india.digio_collect.settings import validate_digio_settings

		doc = self.settings(
			collect_enabled=1, max_requests_per_second=0, mandate_link_expiry_days=0, management_category=None
		)
		validate_digio_settings(doc)

		self.assertEqual((doc.max_requests_per_second, doc.mandate_link_expiry_days), (5, 2))
		self.assertEqual(doc.management_category, "L001")
