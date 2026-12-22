# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
import unittest
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from ekyc_india.digio_collect import ADAPTER_KEY, client, webhook
from ekyc_india.digio_collect.india_rules import setup_for_lending
from ekyc_india.digio_collect.tests import samples
from ekyc_india.ekyc_india.doctype.digio_settings import digio_settings

HAS_COLLECTION = False
if "lending" in frappe.get_installed_apps():
	# This app installs without lending, and an older lending has no mandates to test against.
	try:
		from lending.tests.collection_utils import create_disbursed_loan, make_mandate
		from lending.tests.utils import LendingTestSuite as IntegrationTestCase

		HAS_COLLECTION = True
	except ImportError:
		pass

NEEDS_LENDING = "Digio Collect needs a lending with mandate collection"


def receive(payload):
	"""What handle_webhook does after the checksum check, then the background job, run inline."""
	with patch.object(frappe, "enqueue") as enqueue:
		digio_settings.dispatch_webhook_event(payload)

	for call in enqueue.call_args_list:
		webhook.process_collect_event(call.kwargs["event_log"])

	return frappe.db.get_value(
		"Digio Collect Event",
		{"webhook_id": payload["id"]},
		["status", "reference_name", "note"],
		as_dict=True,
	)


@unittest.skipUnless(HAS_COLLECTION, NEEDS_LENDING)
class TestDigioCollectWebhook(IntegrationTestCase):
	@classmethod
	def make_class_data(cls):
		setup_for_lending()
		cls.loan, _disbursement = create_disbursed_loan()

	def setUp(self):
		for patcher in (
			patch.object(frappe.db, "commit"),
			patch.object(frappe, "set_user"),
			patch.object(frappe, "log_error"),
		):
			patcher.start()
			self.addCleanup(patcher.stop)

		frappe.db.set_single_value("Digio Settings", "collect_enabled", 1)
		frappe.db.set_single_value("Lending Settings", "collection_provider", ADAPTER_KEY)

		self.mandate = make_mandate(self.loan.name, mandate_type="NACH")
		self.mandate.db_set(
			{"provider": ADAPTER_KEY, "provider_mandate_id": "ENA-T1", "status": "Pending Registration"}
		)

	def active_presentation(self, txn="NPT-T1"):
		self.mandate.reload()
		self.mandate.apply_provider_update({"status": "Active", "umrn": "UMRN1"})
		presentation = frappe.get_doc(
			{
				"doctype": "Mandate Presentation",
				"loan_mandate": self.mandate.name,
				"amount": 10000,
				"due_date": add_days(nowdate(), 2),
			}
		).insert(ignore_permissions=True)
		presentation.apply_provider_update({"status": "Sent", "provider_txn_id": txn})
		return presentation

	def test_registration_event_activates_the_mandate(self):
		result = receive(
			samples.webhook("apimndt.destaccept", "api_mandate", samples.api_mandate("ENA-T1"), "WHN-A")
		)

		self.assertEqual(result.status, "Processed")
		self.assertEqual(result.reference_name, self.mandate.name)
		self.assertEqual(
			frappe.db.get_value("Loan Mandate", self.mandate.name, ["status", "umrn"]), ("Active", "UMRN1")
		)

	def test_same_webhook_twice_is_handled_once(self):
		payload = samples.webhook("apimndt.destaccept", "api_mandate", samples.api_mandate("ENA-T1"), "WHN-B")
		receive(payload)

		with patch.object(frappe, "enqueue") as enqueue:
			digio_settings.dispatch_webhook_event(payload)

		enqueue.assert_not_called()
		self.assertEqual(frappe.db.count("Digio Collect Event", {"webhook_id": "WHN-B"}), 1)

	def test_debit_success_posts_the_repayment(self):
		presentation = self.active_presentation()
		result = receive(
			samples.webhook(
				"nach.debit.success",
				"nach_debit",
				samples.nach_debit("NPT-T1", "payment_success", utr="UTR-T1"),
				"WHN-C",
			)
		)

		presentation.reload()
		self.assertEqual(result.status, "Processed")
		self.assertEqual(presentation.status, "Collected")
		self.assertEqual(
			frappe.db.get_value("Loan Repayment", presentation.loan_repayment, "reference_number"), "UTR-T1"
		)

	def test_debit_failure_keeps_the_npci_reason(self):
		presentation = self.active_presentation()
		receive(
			samples.webhook(
				"nach.debit.failed",
				"nach_debit",
				samples.nach_debit(
					"NPT-T1",
					"payment_failed",
					failure_reason="04",
					failure_description="Balance Insufficient",
				),
				"WHN-D",
			)
		)

		presentation.reload()
		self.assertEqual(presentation.status, "Failed")
		self.assertEqual(presentation.bounce_reason, "NACH-04")

	def test_pre_debit_notice_is_kept_on_the_open_debit(self):
		presentation = self.active_presentation()
		receive(
			samples.webhook(
				"upi.nach.debit.txn.notified",
				"nach_debit",
				samples.nach_debit("NPT-T1", "notified"),
				"WHN-N1",
			)
		)
		receive(
			samples.webhook(
				"upi.nach.debit.pdn.failed",
				"nach_debit",
				samples.nach_debit("NPT-T1", "payment_failed", failure_description="Notice failed"),
				"WHN-N2",
			)
		)

		presentation.reload()
		self.assertEqual(presentation.status, "Sent")
		self.assertEqual(str(presentation.customer_notified_on), "2021-02-03 11:34:10")
		self.assertEqual(presentation.notice_error, "Notice failed")

	def test_debit_we_did_not_ask_for_is_ignored(self):
		# for example the Rs 1 debit Digio makes when a UPI mandate is registered
		result = receive(
			samples.webhook(
				"upi.nach.debit.success",
				"nach_debit",
				samples.nach_debit("NPT-OTHER", "payment_success"),
				"WHN-E",
			)
		)

		self.assertEqual(result.status, "Ignored")
		self.assertFalse(frappe.db.exists("Loan Repayment", {"reference_number": "NPT-OTHER"}))

	def test_debit_found_by_our_reference_when_the_txn_id_is_new(self):
		presentation = self.active_presentation(txn=None)
		receive(
			samples.webhook(
				"nach.debit.txn.created",
				"nach_debit",
				samples.nach_debit("NPT-NEW", "new", crn=presentation.crn),
				"WHN-F",
			)
		)

		self.assertEqual(
			frappe.db.get_value("Mandate Presentation", presentation.name, "provider_txn_id"), "NPT-NEW"
		)

	def test_bad_event_never_breaks_the_webhook(self):
		with patch.object(webhook, "entity_id", side_effect=RuntimeError("boom")):
			digio_settings.dispatch_webhook_event(
				{"id": "WHN-G", "event": "nach.debit.success", "payload": {}}
			)

		with (
			patch.object(webhook, "entity_id", side_effect=RuntimeError("boom")),
			patch.object(frappe, "log_error", side_effect=RuntimeError("log down")),
		):
			digio_settings.dispatch_webhook_event(
				{"id": "WHN-G2", "event": "nach.debit.success", "payload": {}}
			)

	def test_esign_and_ekyc_events_still_take_their_old_path(self):
		with (
			patch.object(digio_settings, "log_webhook_status") as old_path,
			patch.object(webhook, "receive_collect_event") as collect,
		):
			digio_settings.dispatch_webhook_event({"event": "doc.signed", "payload": {}})
			digio_settings.dispatch_webhook_event({"event": "kyc.request.approved", "payload": {}})

		self.assertEqual(old_path.call_count, 2)
		collect.assert_not_called()

	def test_events_are_ignored_while_collect_is_off(self):
		frappe.db.set_single_value("Digio Settings", "collect_enabled", 0)
		result = receive(
			samples.webhook("apimndt.destaccept", "api_mandate", samples.api_mandate("ENA-T1"), "WHN-H")
		)

		self.assertEqual(result.status, "Ignored")
		self.assertEqual(
			frappe.db.get_value("Loan Mandate", self.mandate.name, "status"), "Pending Registration"
		)

	def test_a_locked_doc_is_read_after_the_lock(self):
		# Two events for one mandate run in two workers. Under REPEATABLE READ the second one
		# only sees what the first saved if its old snapshot is ended before it waits for the lock.
		steps = []

		with (
			patch.object(frappe.db, "commit", side_effect=lambda: steps.append("commit")),
			patch.object(frappe.db, "get_value", side_effect=lambda *a, **k: steps.append("lock")),
			patch.object(frappe, "get_doc", side_effect=lambda *a: steps.append("read")),
		):
			webhook.get_locked_doc("Loan Mandate", "LMD-TEST")

		self.assertEqual(steps, ["commit", "lock", "read"])

	def test_paid_out_settlement_links_its_debit_by_itself(self):
		presentation = self.active_presentation()
		presentation.db_set("status", "Collected")
		utr = samples.SETTLEMENT_READ["bank_txn_ref"]

		created = receive(
			samples.webhook(
				"consolidated.settlement.created",
				"consolidated_settlement",
				samples.settlement("C-T1", "READY", 1000000),
				"WHN-S1",
			)
		)
		self.assertEqual(
			frappe.db.get_value("Collection Settlement", created.reference_name, "status"), "Created"
		)

		with patch.object(
			client, "request", return_value={**samples.SETTLEMENT_READ, "id": "C-T1"}
		) as request:
			paid = receive(
				samples.webhook(
					"consolidated.settlement.completed",
					"consolidated_settlement",
					samples.settlement("C-T1", "TXN_SUCCESS", 1000000, utr=utr),
					"WHN-S2",
				)
			)

		settlement = frappe.get_doc("Collection Settlement", paid.reference_name)
		self.assertEqual(paid.status, "Processed")
		self.assertEqual(settlement.name, created.reference_name)
		self.assertEqual(
			request.call_args.args[:2], ("GET", "/v3/client/nach_debit/requester_settlement/C-T1")
		)
		self.assertEqual(
			(settlement.status, settlement.match_status, settlement.bank_utr, settlement.fees),
			("Settled", "Matched", utr, 10),
		)
		self.assertEqual(
			frappe.db.get_value("Mandate Presentation", presentation.name, "collection_settlement"),
			settlement.name,
		)


@unittest.skipUnless(HAS_COLLECTION, NEEDS_LENDING)
class TestDigioCollectAdapter(IntegrationTestCase):
	@classmethod
	def make_class_data(cls):
		setup_for_lending()
		cls.loan, _disbursement = create_disbursed_loan()

	def setUp(self):
		# an Error Log is written outside the test transaction, so it would stay after the test
		patcher = patch.object(frappe, "log_error")
		patcher.start()
		self.addCleanup(patcher.stop)
		client.resume_calls()
		for fieldname, value in (
			("collect_enabled", 1),
			("nach_corporate_config_id", "TSE000000000000001TESTNACHCONFIG"),
			("corporate_account_number", "1111111111"),
			("management_category", "L001"),
			("max_requests_per_second", 5),
		):
			frappe.db.set_single_value("Digio Settings", fieldname, value)
		frappe.clear_document_cache("Digio Settings", "Digio Settings")
		frappe.db.set_single_value("Lending Settings", "collection_provider", ADAPTER_KEY)

	def test_send_mandate_through_digio(self):
		mandate = make_mandate(self.loan.name, mandate_type="NACH")

		with patch.object(client, "request", return_value=samples.NACH_CREATE_MANDATE) as request:
			mandate.send_to_provider()

		method, path, body = request.call_args.args
		self.assertEqual((method, path), ("POST", "/v3/client/mandate/create_form"))
		self.assertEqual(body["mandate_data"]["customer_ref_number"], mandate.crn)
		self.assertEqual(mandate.status, "Pending Authorisation")
		self.assertEqual(mandate.provider_mandate_id, "ENA000000000000001TESTNACHMANDAT")

	def test_send_debit_through_digio(self):
		mandate = make_mandate(self.loan.name, mandate_type="NACH")
		mandate.apply_provider_update(
			{"status": "Active", "umrn": "UMRN0000000000000001", "provider_mandate_id": "ENA1"}
		)
		presentation = frappe.get_doc(
			{
				"doctype": "Mandate Presentation",
				"loan_mandate": mandate.name,
				"amount": 7,
				"due_date": add_days(nowdate(), 2),
			}
		).insert()

		with patch.object(client, "request", return_value=samples.NACH_CREATE_DEBIT) as request:
			presentation.send_to_provider()

		_method, path, body = request.call_args.args
		self.assertEqual(path, "/v3/client/nach_debit/scheduled/register")
		self.assertEqual(body["unique_key"], presentation.crn)
		self.assertEqual(body["settlement_date"], add_days(nowdate(), 2))
		self.assertEqual(presentation.status, "Sent")
		self.assertEqual(presentation.provider_txn_id, "NPT000000000000001TESTNACHTXN01")

	def test_read_debit_result(self):
		mandate = make_mandate(self.loan.name, mandate_type="NACH")
		mandate.apply_provider_update({"status": "Active", "umrn": "UMRN1"})
		presentation = frappe.get_doc(
			{
				"doctype": "Mandate Presentation",
				"loan_mandate": mandate.name,
				"amount": 7,
				"due_date": add_days(nowdate(), 2),
			}
		).insert()
		presentation.apply_provider_update(
			{"status": "Sent", "provider_txn_id": "NPT000000000000001TESTNACHTXN01"}
		)

		with patch.object(client, "request", return_value=samples.NACH_GET_DEBIT_FAILED) as request:
			presentation.refresh_from_provider()

		self.assertEqual(
			request.call_args.args[1], "/v3/client/nach_debit/transaction/NPT000000000000001TESTNACHTXN01"
		)
		self.assertEqual(presentation.status, "Failed")
		self.assertEqual(presentation.bounce_reason, "NACH-04")

	def test_cancel_before_registration_makes_no_call(self):
		mandate = make_mandate(self.loan.name, mandate_type="NACH")
		mandate.db_set(
			{"provider": ADAPTER_KEY, "provider_mandate_id": "ENA1", "status": "Pending Authorisation"}
		)

		with patch.object(client, "request") as request:
			mandate.cancel_with_provider()

		request.assert_not_called()
		self.assertEqual(mandate.status, "Cancelled")

	def test_settlement_read_asks_upi_only_when_nach_does_not_know_it(self):
		from ekyc_india.digio_collect.adapter import DigioCollectAdapter

		not_found = client.DigioCollectError(
			"Digio answered 400", status_code=400, body='{"code": "ENTITY_NOT_FOUND"}'
		)
		with patch.object(client, "request", side_effect=[not_found, samples.SETTLEMENT_READ]) as request:
			read = DigioCollectAdapter().get_settlement("C1")

		self.assertEqual(
			[call.args[1] for call in request.call_args_list],
			[
				"/v3/client/nach_debit/requester_settlement/C1",
				"/v3/client/upi_payment/requester_settlement/C1",
			],
		)
		self.assertEqual(read["debits"], [{"provider_txn_id": "NPT-T1", "amount": 10000.0}])

		# any other failure is not hidden behind a second call
		with (
			patch.object(
				client, "request", side_effect=client.DigioCollectError("Digio answered 500")
			) as request,
			self.assertRaises(client.DigioCollectError),
		):
			DigioCollectAdapter().get_settlement("C1")

		self.assertEqual(request.call_count, 1)


@unittest.skipUnless(HAS_COLLECTION, NEEDS_LENDING)
class TestIndiaMandateRules(IntegrationTestCase):
	@classmethod
	def make_class_data(cls):
		setup_for_lending()
		cls.loan, _disbursement = create_disbursed_loan()

	def test_ifsc_account_and_upi_id_are_checked(self):
		for overrides in (
			{"bank_code": "HDFC123"},
			{"account_number": "12AB"},
			{"mandate_type": "NACH", "bank_name": None},
			{"mandate_type": "UPI Autopay", "vpa": "not-an-upi-id"},
		):
			with self.assertRaises(frappe.ValidationError, msg=json.dumps(overrides)):
				make_mandate(self.loan.name, **overrides)

		upi = make_mandate(self.loan.name, mandate_type="UPI Autopay", vpa="testuser@okhdfcbank")
		self.assertEqual(upi.vpa, "testuser@okhdfcbank")

	def test_setup_does_nothing_on_a_lending_without_mandates(self):
		from ekyc_india.digio_collect import india_rules

		real_exists = frappe.db.exists

		def exists(doctype, *args, **kwargs):
			if doctype == "DocType":
				return None
			return real_exists(doctype, *args, **kwargs)

		with (
			patch.object(frappe.db, "exists", side_effect=exists),
			patch.object(india_rules, "make_mandate_type_a_choice") as make_choice,
			patch.object(india_rules, "seed_bounce_reasons") as seed,
		):
			india_rules.setup_for_lending_after_migrate()

		make_choice.assert_not_called()
		seed.assert_not_called()

	def test_mandate_type_is_a_choice_and_npci_codes_are_seeded(self):
		self.assertEqual(frappe.get_meta("Loan Mandate").get_field("mandate_type").fieldtype, "Select")
		self.assertTrue(frappe.db.get_value("Bounce Reason", "NACH-04", "can_represent"))
		self.assertFalse(frappe.db.get_value("Bounce Reason", "NACH-01", "can_represent"))

		self.assertTrue(frappe.db.get_value("Bounce Reason", "UPI Autopay-Z9", "can_represent"))
		self.assertFalse(frappe.db.get_value("Bounce Reason", "UPI Autopay-B3", "can_represent"))
