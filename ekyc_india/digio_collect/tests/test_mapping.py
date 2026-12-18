# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from frappe.tests import UnitTestCase

from ekyc_india.digio_collect import NACH, UPI, mapping
from ekyc_india.digio_collect.tests import samples


class TestDigioCollectMapping(UnitTestCase):
	def test_new_nach_mandate_waits_for_the_customer(self):
		update = mapping.mandate_update_from_response(samples.NACH_CREATE_MANDATE, NACH)

		self.assertEqual(update["status"], "Pending Authorisation")
		self.assertEqual(update["provider_mandate_id"], "ENA000000000000001TESTNACHMANDAT")
		self.assertTrue(update["authentication_url"].startswith("https://"))

	def test_nach_mandate_is_active_from_the_bank_state_not_the_top_state(self):
		update = mapping.mandate_update_from_response(samples.NACH_GET_MANDATE_REGISTERED, NACH)

		self.assertEqual(update["status"], "Active")
		self.assertEqual(update["umrn"], "UMRN0000000000000001")

	def test_upi_mandate_reads_its_own_status_field(self):
		update = mapping.mandate_update_from_response(samples.UPI_GET_MANDATE, UPI)

		self.assertEqual(update["status"], "Active")
		self.assertEqual(update["umrn"], "UMPS000000000000001TESTUPI01@ybl")

	def test_mandate_events(self):
		accept = mapping.mandate_update_from_event("apimndt.destaccept", samples.api_mandate("ENA1"))
		self.assertEqual(accept, {"status": "Active", "umrn": "UMRN1"})

		reject = mapping.mandate_update_from_event(
			"apimndt.destreject",
			samples.api_mandate("ENA1", status="register_failed", code="AP21", reason="No such account"),
		)
		self.assertEqual(reject["status"], "Rejected")
		self.assertEqual(reject["reject_code"], "AP21")
		self.assertEqual(reject["reject_reason"], "No such account")

		self.assertEqual(mapping.mandate_update_from_event("mndt.bankcancel", {})["status"], "Revoked")
		self.assertEqual(
			mapping.mandate_update_from_event(
				"upi.mndt.autodebit.success", {"current_status": "register_success"}
			)["status"],
			"Active",
		)
		self.assertNotIn(
			"status", mapping.mandate_update_from_event("upi.mndt.paused", {"current_status": "paused"})
		)

	def test_created_debit_is_only_sent_whatever_the_plan_status_says(self):
		update = mapping.debit_update_from_create(samples.NACH_CREATE_DEBIT)

		self.assertEqual(update["status"], "Sent")
		self.assertEqual(update["provider_plan_id"], "NSP000000000000001TESTPLAN00001")
		self.assertEqual(update["provider_txn_id"], "NPT000000000000001TESTNACHTXN01")

	def test_debit_reads(self):
		self.assertNotIn("status", mapping.debit_update_from_get(samples.UPI_GET_DEBIT_PROCESSING))

		failed = mapping.debit_update_from_get(samples.NACH_GET_DEBIT_FAILED)
		self.assertEqual(failed["status"], "Failed")
		self.assertEqual(failed["failure_code"], "04")
		self.assertEqual(failed["failure_reason"], "Balance Insufficient")

	def test_debit_events(self):
		success = mapping.debit_update_from_event(samples.nach_debit("NPT1", "payment_success", utr="UTR1"))
		self.assertEqual(success["status"], "Collected")
		self.assertEqual(success["utr"], "UTR1")
		self.assertTrue(success["collected_on"])

		failed = mapping.debit_update_from_event(
			samples.nach_debit(
				"NPT1", "payment_failed", failure_reason="B3", failure_description="Not permitted"
			)
		)
		self.assertEqual((failed["failure_code"], failed["failure_reason"]), ("B3", "Not permitted"))

		technical = mapping.debit_update_from_event(
			samples.nach_debit(
				"NPT1", "digio_technical_error", failure_reason="Error: account not maintained for utility"
			)
		)
		self.assertEqual(technical["status"], "Not Sent")

		self.assertNotIn(
			"status", mapping.debit_update_from_event(samples.nach_debit("NPT1", "payment_delayed"))
		)
		self.assertEqual(
			mapping.debit_update_from_event(samples.nach_debit("NPT1", "skipped"))["status"], "Cancelled"
		)


class TestUpiDebitTries(UnitTestCase):
	def test_dates_follow_what_digio_really_set(self):
		# From the live run on 2026-11-04: a debit asked for that day was moved to the 5th.
		entity = samples.nach_debit("NPT1", "new")
		entity["settlement_date"] = 1793817000000
		self.assertEqual(mapping.debit_update_from_event(entity)["due_date"], "2026-11-05")

		self.assertEqual(
			mapping.debit_update_from_get(samples.UPI_GET_DEBIT_PROCESSING)["due_date"], "2026-10-29"
		)

		mandate = {**samples.UPI_GET_MANDATE, "first_collection_date": "2026-11-04 11:38:01"}
		update = mapping.mandate_update_from_response(mandate, UPI)
		self.assertEqual(update["first_collection_date"], "2026-11-04")

	def test_a_digio_time_is_indian_time_on_any_server(self):
		self.assertEqual(mapping.parse_time(1793817000000).isoformat(), "2026-11-05T00:00:00")

	def test_failed_try_does_not_close_a_upi_debit(self):
		entity = samples.nach_debit(
			"NPT1", "payment_failed", failure_reason="U30", failure_description="Try failed"
		)

		for event in mapping.NOT_FINAL_DEBIT_EVENTS:
			update = mapping.debit_update_from_event(entity, event)
			self.assertNotIn("status", update)
			self.assertNotIn("failure_code", update)

		self.assertEqual(mapping.debit_update_from_event(entity, "upi.nach.debit.failed")["status"], "Failed")

	def test_pre_debit_notice(self):
		# Shape of the real upi.nach.debit.txn.notified event of 2026-11-26.
		notified = samples.nach_debit("NPT1", "notified")
		update = mapping.debit_update_from_event(notified, mapping.NOTICE_SENT_EVENT, 1795674420000)
		self.assertEqual(update["customer_notified_on"].isoformat(), "2026-11-26T11:57:00")
		self.assertNotIn("status", update)

		failed = samples.nach_debit(
			"NPT1", "payment_failed", failure_reason="U69", failure_description="Notice failed"
		)
		update = mapping.debit_update_from_event(failed, mapping.NOTICE_FAILED_EVENT)
		self.assertEqual(update["notice_error"], "Notice failed")
		self.assertNotIn("status", update)

		# no other event sets either field
		update = mapping.debit_update_from_event(failed, "upi.nach.debit.failed", 1795674420000)
		self.assertNotIn("customer_notified_on", update)
		self.assertNotIn("notice_error", update)


class TestNachCodes(UnitTestCase):
	def test_codes_listed_twice_become_one_row(self):
		from ekyc_india.digio_collect.india_rules import get_nach_codes

		rows = get_nach_codes()
		codes = {row["code"]: row for row in rows}

		self.assertEqual(len(codes), len(rows))
		self.assertEqual(codes["98"]["name"], "Bank extension case / Bad item corporate user number/name")
		self.assertEqual(codes["98"]["type"], "Other")
		self.assertFalse(codes["98"]["represent"])
		self.assertEqual((codes["04"]["represent"], codes["04"]["limit"]), (True, 2))


class TestSettlementMapping(UnitTestCase):
	def test_settlement_events(self):
		created = mapping.settlement_update_from_event(
			"consolidated.settlement.created", samples.settlement("C1", "READY", 1000000), 1795674420000
		)
		self.assertEqual(
			created,
			{
				"provider_settlement_id": "C1",
				"status": "Created",
				# Digio gives paise
				"gross_amount": 10000.0,
				"net_amount": 10000.0,
				"paid_to_account": "XXXXXXXX1111",
				"paid_to_ifsc": "YESB0000001",
			},
		)

		paid = mapping.settlement_update_from_event(
			"consolidated.settlement.completed",
			samples.settlement("C1", "TXN_SUCCESS", 1000000, utr="UTR1"),
			1795674420000,
		)
		self.assertEqual((paid["status"], paid["bank_utr"]), ("Settled", "UTR1"))
		self.assertEqual(str(paid["settled_on"]), "2026-11-26 11:57:00")

	def test_settlement_read_lists_the_debits(self):
		read = mapping.settlement_from_response(samples.SETTLEMENT_READ)

		self.assertEqual(read["debits"], [{"provider_txn_id": "NPT-T1", "amount": 10000.0}])
		self.assertEqual(
			{key: read["update"][key] for key in ("status", "gross_amount", "fees", "taxes", "net_amount")},
			{"status": "Settled", "gross_amount": 10000.0, "fees": 10.0, "taxes": 1.8, "net_amount": 9988.2},
		)
		self.assertEqual(read["update"]["settled_on"], "2026-12-21 10:00:09")

		# the spec also allows a list, and only ids
		only_ids = mapping.settlement_from_response(
			[{**samples.SETTLEMENT_READ, "status": "scheduled", "debit_txn_details": None}]
		)
		self.assertEqual(only_ids["debits"], [{"provider_txn_id": "NPT-T1"}])
		self.assertNotIn("status", only_ids["update"])
		self.assertNotIn("settled_on", only_ids["update"])
