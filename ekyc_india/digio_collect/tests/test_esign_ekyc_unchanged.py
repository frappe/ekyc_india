# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""The eSign and eKYC webhook flow must behave exactly as it did before Digio Collect.

Drives the real handle_webhook with signed bodies, the way Digio calls it.
"""

import hashlib
import hmac
import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ekyc_india.digio_collect import webhook
from ekyc_india.ekyc_india.doctype.digio_settings import digio_settings

SECRET = "test-webhook-secret"


class FakeRequest:
	def __init__(self, payload: dict, secret: str = SECRET):
		self.data = json.dumps(payload).encode()
		self.headers = {"X-Digio-Checksum": hmac.new(secret.encode(), self.data, hashlib.sha256).hexdigest()}


class TestEsignAndEkycWebhookUnchanged(IntegrationTestCase):
	def setUp(self):
		patcher = patch.object(digio_settings, "get_decrypted_password", return_value=SECRET)
		patcher.start()
		self.addCleanup(patcher.stop)

		old_request = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", old_request)
		frappe.local.response = frappe._dict()

	def call(self, payload, secret=SECRET):
		frappe.local.request = FakeRequest(payload, secret)

		with (
			patch.object(webhook, "receive_collect_event", wraps=webhook.receive_collect_event) as collect,
			patch.object(frappe, "enqueue"),
		):
			result = digio_settings.handle_webhook()

		return result, collect

	def make_log(self, digio_id, request_type):
		return frappe.get_doc(
			{
				"doctype": "Digio Request Log",
				"digio_id": digio_id,
				"request_type": request_type,
				"status": "Pending",
			}
		).insert(ignore_permissions=True)

	def test_esign_signed(self):
		log = self.make_log("DID-REGRESSION-1", "eSign")

		result, collect = self.call(
			{"id": "WHN-R1", "event": "doc.signed", "payload": {"document": {"id": log.digio_id}}}
		)

		self.assertEqual(result, {"status": "ok"})
		log.reload()
		self.assertEqual(log.status, "Signed")
		self.assertTrue(log.webhook_received_at)
		collect.assert_not_called()

	def test_esign_failed_and_rejected(self):
		for event, status in (
			("doc.sign.rejected", "Sign Rejected"),
			("esign.v3.sign.failed", "eSign Failed"),
		):
			log = self.make_log(f"DID-{event}", "eSign")
			result, collect = self.call({"event": event, "payload": {"document": {"id": log.digio_id}}})

			self.assertEqual(result, {"status": "ok"})
			self.assertEqual(frappe.db.get_value("Digio Request Log", log.name, "status"), status)
			collect.assert_not_called()

	def test_ekyc_approved(self):
		log = self.make_log("KID-REGRESSION-1", "eKYC")

		result, collect = self.call(
			{"event": "kyc.request.approved", "payload": {"kyc_request": {"id": log.digio_id}}}
		)

		self.assertEqual(result, {"status": "ok"})
		self.assertEqual(frappe.db.get_value("Digio Request Log", log.name, "status"), "KYC Approved")
		collect.assert_not_called()

	def test_wrong_checksum_is_still_refused(self):
		log = self.make_log("DID-REGRESSION-2", "eSign")

		result, collect = self.call(
			{"event": "doc.signed", "payload": {"document": {"id": log.digio_id}}}, secret="someone-else"
		)

		self.assertEqual(result, {"status": "unauthorized"})
		self.assertEqual(frappe.local.response.get("http_status_code"), 401)
		self.assertEqual(frappe.db.get_value("Digio Request Log", log.name, "status"), "Pending")
		collect.assert_not_called()

	def test_unknown_event_is_still_logged_as_unhandled(self):
		with patch.object(frappe, "log_error") as log_error:
			result, collect = self.call({"event": "something.new", "payload": {}})

		self.assertEqual(result, {"status": "ok"})
		self.assertEqual(log_error.call_args.kwargs["title"], "Digio Unhandled Event")
		collect.assert_not_called()

	def test_collect_event_goes_to_its_own_log_only(self):
		requests_before = frappe.db.count("Digio Request Log")

		with patch.object(frappe, "log_error") as log_error:
			result, collect = self.call(
				{
					"id": "WHN-R2",
					"event": "apimndt.destaccept",
					"payload": {"api_mandate": {"id": "ENA-REGRESSION"}},
				}
			)

		self.assertEqual(result, {"status": "ok"})
		collect.assert_called_once()
		log_error.assert_not_called()
		self.assertTrue(frappe.db.exists("Digio Collect Event", {"webhook_id": "WHN-R2"}))
		self.assertEqual(frappe.db.count("Digio Request Log"), requests_before)
