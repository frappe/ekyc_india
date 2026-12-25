# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# See license.txt

import datetime
import unittest

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import add_days, add_months, getdate

from ekyc_india.kfs import acknowledge_kfs, add_working_days, build_kfs, set_kfs_validity

LENDING_INSTALLED = "lending" in frappe.get_installed_apps()
HOME_LOAN = "KFS Home Loan"
LINE_OF_CREDIT = "KFS Credit Line"
REVOLVING_LINE = "KFS Revolving Line"


def enforce_kfs(value):
	frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", value)


class UnitTestKFSCalculations(UnitTestCase):
	def test_add_working_days_skips_weekend(self):
		friday = datetime.date(2026, 6, 19)
		self.assertEqual(add_working_days(friday, 3), datetime.date(2026, 6, 24))

	def test_add_one_working_day(self):
		friday = datetime.date(2026, 6, 19)
		self.assertEqual(add_working_days(friday, 1), datetime.date(2026, 6, 22))


@unittest.skipUnless(LENDING_INSTALLED, "Lending app is not installed")
class IntegrationTestKFSOnLoanApplication(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		from erpnext.setup.doctype.employee.test_employee import make_employee
		from lending.tests.test_utils import (
			create_loan_accounts,
			create_loan_product,
			set_loan_settings_in_company,
		)

		set_loan_settings_in_company()
		create_loan_accounts()
		create_loan_product(
			"KFS Home Loan",
			"KFS Home Loan",
			500000,
			9.2,
			0,
			1,
			0,
			repayment_schedule_type="Monthly as per repayment start date",
		)
		create_loan_product(LINE_OF_CREDIT, LINE_OF_CREDIT, 500000, 10.5, 0, 0, 0)
		create_loan_product(
			REVOLVING_LINE, REVOLVING_LINE, 500000, 10.5, 0, 1, 0, repayment_schedule_type="Line of Credit"
		)
		cls.kfs_was_enforced = frappe.db.get_single_value(
			"Loan Origination Settings", "enforce_kfs_before_esign"
		)
		enforce_kfs(1)
		cls.applicant = make_employee("kfs_kate@loan.com", "_Test Company")

	@classmethod
	def tearDownClass(cls):
		# The lending helpers above commit, so the setting would outlive the class. Put the site's
		# own value back: with it on, lending's tests cannot submit a loan without a KFS.
		enforce_kfs(cls.kfs_was_enforced)
		frappe.db.commit()  # nosemgrep
		super().tearDownClass()

	def make_application(self, loan_product=HOME_LOAN):
		values = {
			"applicant_type": "Employee",
			"applicant": self.applicant,
			"loan_product": loan_product,
			"rate_of_interest": 9.2,
			"loan_amount": 250000,
			"company": "_Test Company",
			"applicant_email_address": "lending@example.com",
			"applicant_phone_number": "+91-9102837465",
		}
		# Lending asks every term product for periods, a Line of Credit included
		if loan_product != LINE_OF_CREDIT:
			values.update({"repayment_method": "Repay Over Number of Periods", "repayment_periods": 18})

		loan_application = frappe.new_doc("Loan Application")
		loan_application.update(values)
		loan_application.insert()
		return loan_application

	def make_loan(self, application):
		from lending.loan_management.doctype.loan_application.loan_application import create_loan

		application.reload()
		application.status = "Approved"
		application.submit()
		loan = create_loan(application.name)
		loan.posting_date = getdate()
		return loan

	def test_kfs_generation(self):
		doc = self.make_application()
		build_kfs(doc)

		self.assertTrue(doc.unique_proposal_number)
		self.assertTrue(doc.kfs_valid_till)
		self.assertEqual(len(doc.kfs_schedule), doc.repayment_periods)

	def test_kfs_schedule_closes_principal(self):
		doc = self.make_application()
		build_kfs(doc)

		self.assertEqual(doc.kfs_schedule[0].outstanding_principal, doc.loan_amount)

		total_principal = sum(row.principal_amount for row in doc.kfs_schedule)
		self.assertAlmostEqual(total_principal, doc.loan_amount, delta=1)

		last_row = doc.kfs_schedule[-1]
		closing_balance = last_row.outstanding_principal - last_row.principal_amount
		self.assertAlmostEqual(closing_balance, 0, delta=1)

	def test_kfs_shows_the_instalments_of_a_quarterly_loan(self):
		# 18 months on the application are 6 quarterly instalments on the loan
		doc = self.quarterly_application()

		self.assertEqual(len(doc.kfs_schedule), 6)
		self.assertEqual(getdate(doc.kfs_schedule[1].payment_date), getdate(add_months(getdate(), 3)))
		self.assertEqual(doc.kfs_schedule[1].instalment_amount, doc.repayment_amount)

		template = frappe.db.get_value("Print Format", "Key Facts Statement", "html")
		self.assertIn("6 quarterly instalments of", frappe.render_template(template, {"doc": doc}))

	def test_kfs_validity_is_one_working_day_for_short_tenor(self):
		doc = self.make_application()
		doc.repayment_periods = 1
		schedule = [frappe._dict(payment_date=add_days(getdate(), 5))]
		set_kfs_validity(doc, schedule)
		self.assertEqual(doc.kfs_valid_till, add_working_days(getdate(), 1))

	def test_kfs_validity_is_three_working_days_for_longer_tenor(self):
		doc = self.make_application()
		build_kfs(doc)
		self.assertEqual(doc.kfs_valid_till, add_working_days(getdate(), 3))

	def test_line_of_credit_gets_a_kfs_without_a_schedule_when_enforced(self):
		doc = self.make_application(LINE_OF_CREDIT)

		self.assertFalse(doc.is_term_loan)
		self.assertEqual(doc.kfs_valid_till, add_working_days(getdate(), 3))
		self.assertTrue(doc.kfs_version)
		self.assertEqual(doc.kfs_schedule, [])

	def test_a_line_of_credit_term_product_gets_a_kfs_without_a_schedule(self):
		doc = self.make_application(REVOLVING_LINE)

		self.assertTrue(doc.is_term_loan)
		self.assertTrue(doc.kfs_version)
		self.assertEqual(doc.kfs_schedule, [])

	def test_line_of_credit_gets_no_kfs_when_not_enforced(self):
		enforce_kfs(0)
		try:
			doc = self.make_application(LINE_OF_CREDIT)
		finally:
			enforce_kfs(1)

		self.assertFalse(doc.kfs_valid_till)

	def test_loan_submit_waits_for_the_kfs_acknowledgement(self):
		doc = self.make_application()
		loan = self.make_loan(doc)

		with self.assertRaisesRegex(frappe.ValidationError, "has not acknowledged the Key Facts Statement"):
			loan.submit()

		acknowledge_kfs(doc.name)
		loan.submit()
		self.assertEqual(loan.docstatus, 1)

	def test_loan_submit_refuses_terms_the_borrower_did_not_acknowledge(self):
		for field, value, change in (
			("loan_amount", 400000, "Loan Amount"),
			("rate_of_interest", 12, "Rate of Interest 9.2% → 12.0%"),
		):
			doc = self.make_application()
			acknowledge_kfs(doc.name)
			loan = self.make_loan(doc)
			loan.set(field, value)

			with self.assertRaisesRegex(frappe.ValidationError, change):
				loan.submit()

	def test_a_quarterly_loan_matches_the_months_on_its_application(self):
		# 18 months on the application are 6 quarterly instalments on the loan
		loan = self.make_loan(self.quarterly_application())
		self.assertEqual(loan.repayment_periods, 6)

		loan.submit()
		self.assertEqual(loan.docstatus, 1)

		loan = self.make_loan(self.quarterly_application())
		loan.repayment_periods = 8
		with self.assertRaisesRegex(frappe.ValidationError, "Repayment Periods 6 → 8"):
			loan.submit()

	def quarterly_application(self):
		doc = self.make_application()
		doc.repayment_frequency = "Quarterly"
		doc.save()
		acknowledge_kfs(doc.name)
		return doc

	def test_an_imported_loan_is_not_held_for_the_kfs(self):
		doc = self.make_application()
		loan = self.make_loan(doc)
		loan.is_imported = 1
		loan.repayment_start_date = getdate()
		loan.migration_date = getdate()

		loan.submit()
		self.assertEqual(loan.docstatus, 1)

	def test_loan_submit_needs_no_kfs_when_not_enforced(self):
		doc = self.make_application()
		loan = self.make_loan(doc)

		enforce_kfs(0)
		try:
			loan.submit()
		finally:
			enforce_kfs(1)

		self.assertEqual(loan.docstatus, 1)

	def test_kfs_auto_generated_on_save(self):
		doc = self.make_application()
		self.assertTrue(doc.kfs_valid_till)
		self.assertEqual(len(doc.kfs_schedule), doc.repayment_periods)

	def test_esign_blocked_until_kfs_generated(self):
		from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import (
			check_kfs_before_esign,
		)

		doc = self.make_application()
		doc.db_set("kfs_valid_till", None)
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 1)

		self.assertRaises(frappe.ValidationError, check_kfs_before_esign, doc)

		doc.save()
		check_kfs_before_esign(doc)

		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 0)
		doc.db_set("kfs_valid_till", None)
		check_kfs_before_esign(doc)
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 1)

	def test_esign_blocked_when_kfs_expired(self):
		from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import (
			check_kfs_before_esign,
			get_esign_print_format,
		)

		doc = self.make_application()
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 1)

		doc.db_set("kfs_valid_till", add_days(getdate(), -1))
		self.assertRaises(frappe.ValidationError, check_kfs_before_esign, doc)
		self.assertIsNone(get_esign_print_format(doc))

	def test_esign_print_format_is_kfs_when_enforced(self):
		from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import get_esign_print_format

		doc = self.make_application()
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 1)

		self.assertEqual(get_esign_print_format(doc), "Key Facts Statement")

		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 0)
		self.assertIsNone(get_esign_print_format(doc))
		frappe.db.set_single_value("Loan Origination Settings", "enforce_kfs_before_esign", 1)

	def test_signed_webhook_acknowledges_kfs(self):
		from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import (
			acknowledge_kfs_on_signed,
		)

		doc = self.make_application()
		self.assertFalse(doc.borrower_acknowledged)

		log = frappe._dict(
			linked_doctype="Loan Application", linked_docname=doc.name, kfs_version=doc.kfs_version
		)
		acknowledge_kfs_on_signed(log)

		self.assertEqual(frappe.db.get_value("Loan Application", doc.name, "borrower_acknowledged"), 1)

	def test_signed_webhook_ignores_stale_kfs_version(self):
		from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import (
			acknowledge_kfs_on_signed,
		)

		doc = self.make_application()
		stale_version = doc.kfs_version

		# Changing terms same-day must still change kfs_version.
		doc.loan_amount = 300000
		doc.save()
		self.assertNotEqual(doc.kfs_version, stale_version)

		log = frappe._dict(
			linked_doctype="Loan Application", linked_docname=doc.name, kfs_version=stale_version
		)
		acknowledge_kfs_on_signed(log)

		self.assertEqual(frappe.db.get_value("Loan Application", doc.name, "borrower_acknowledged"), 0)

	def test_signed_webhook_ignores_expired_kfs(self):
		from ekyc_india.ekyc_india.doctype.digio_settings.digio_settings import (
			acknowledge_kfs_on_signed,
		)

		doc = self.make_application()
		# Digio's request outlived the KFS: same version, but past kfs_valid_till
		doc.db_set("kfs_valid_till", add_days(getdate(), -1))

		log = frappe._dict(
			linked_doctype="Loan Application", linked_docname=doc.name, kfs_version=doc.kfs_version
		)
		acknowledge_kfs_on_signed(log)

		self.assertEqual(frappe.db.get_value("Loan Application", doc.name, "borrower_acknowledged"), 0)

	def test_migrate_resyncs_a_stale_kfs_field(self):
		from ekyc_india.kfs_custom_fields import create_kfs_custom_fields

		self.assertIn(
			"ekyc_india.kfs_custom_fields.create_kfs_custom_fields", frappe.get_hooks("after_migrate")
		)

		name = frappe.db.get_value(
			"Custom Field", {"dt": "Loan Origination Settings", "fieldname": "enforce_kfs_before_esign"}
		)
		# What a site installed before lines of credit got a KFS still shows
		frappe.db.set_value("Custom Field", name, "description", "Block the eSignature request only.")

		create_kfs_custom_fields()

		self.assertIn("cannot be submitted", frappe.db.get_value("Custom Field", name, "description"))

	def test_borrower_acknowledged_is_read_only(self):
		field = frappe.get_meta("Loan Application").get_field("borrower_acknowledged")
		self.assertEqual(field.read_only, 1)

	def test_acknowledge_kfs_requires_kfs_generated(self):
		doc = self.make_application()
		doc.db_set("kfs_valid_till", None)
		self.assertRaises(frappe.ValidationError, acknowledge_kfs, doc.name)

	def test_acknowledge_kfs_rejects_expired_kfs(self):
		doc = self.make_application()
		doc.db_set("kfs_valid_till", add_days(getdate(), -1))
		self.assertRaises(frappe.ValidationError, acknowledge_kfs, doc.name)

	def test_acknowledge_kfs_sets_flag(self):
		doc = self.make_application()
		self.assertFalse(doc.borrower_acknowledged)

		acknowledge_kfs(doc.name)

		self.assertEqual(frappe.db.get_value("Loan Application", doc.name, "borrower_acknowledged"), 1)

	def test_regenerating_kfs_with_changed_terms_resets_acknowledgement(self):
		doc = self.make_application()
		acknowledge_kfs(doc.name)
		self.assertEqual(frappe.db.get_value("Loan Application", doc.name, "borrower_acknowledged"), 1)

		doc.reload()
		doc.loan_amount = 300000
		build_kfs(doc)

		self.assertEqual(doc.borrower_acknowledged, 0)

	def test_resaving_kfs_with_unchanged_terms_keeps_acknowledgement(self):
		doc = self.make_application()
		acknowledge_kfs(doc.name)
		self.assertEqual(frappe.db.get_value("Loan Application", doc.name, "borrower_acknowledged"), 1)

		doc.reload()
		version_before = doc.kfs_version
		build_kfs(doc)

		self.assertEqual(doc.kfs_version, version_before)
		self.assertEqual(doc.borrower_acknowledged, 1)
