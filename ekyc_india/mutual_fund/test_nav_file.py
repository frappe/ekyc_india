# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# See license.txt

import unittest

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import add_days, getdate, nowdate

from ekyc_india.mutual_fund.nav_file import parse_nav_file, read_nav_file

HAS_MUTUAL_FUNDS = False
if "lending" in frappe.get_installed_apps():
	# A lending without mutual funds has no fixtures to import, whatever its database still holds
	try:
		from lending.collateral.mutual_fund.test_mutual_fund import (
			CLOSED,
			FLEXI_CAP,
			LOCKED_IN,
			MF_TYPE,
			fund_line,
			make_pledge,
			setup_test_data,
		)
		from lending.tests.utils import LendingTestSuite as IntegrationTestCase

		HAS_MUTUAL_FUNDS = True
	except ImportError:
		pass

NAV_DATE = "2026-10-16"

# Lines from AMFI's NAVAll.txt of 18 October 2026, with its CRLF line ends
NAV_FILE = "\r\n".join(
	[
		"Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date",
		" ",
		"Open Ended Schemes(Equity Scheme - Flexi Cap Fund)",
		" ",
		"PPFAS Mutual Fund",
		" ",
		"122639;INF879O01027;-;Parag Parikh Flexi Cap Fund;Direct Plan;Growth;90.8844;16-Oct-2026",
		"153964;-;INF879O01308;Parag Parikh Flexi Cap Fund;Direct Plan;Monthly IDCW Payout;90.8844;16-Oct-2026",
		"119544;INF209K01UN8;-;Aditya Birla Sun Life ELSS Tax Saver Fund;Direct Plan;GROWTH;66.15;16-Oct-2026",
		"133264;INF204KA1YU4;-;Nippon India Gilt Fund;Regular Plan;Bonus Option;13.0522;02-Jul-2018",
		"151835;-;INF0QA701029;Bajaj Finserv Liquid Fund;Direct Plan;Daily - IDCW;1034.6939;18-Oct-2026",
		"100001;-;-;Wound Up Fund;Direct Plan;Growth;N.A.;16-Oct-2026",
	]
)


class UnitTestNavFile(UnitTestCase):
	def test_parse_keeps_only_navs_of_the_price_date(self):
		navs = parse_nav_file(NAV_FILE, getdate(NAV_DATE))
		self.assertEqual(navs, {"122639": 90.8844, "153964": 90.8844, "119544": 66.15})

	def test_parse_reads_bytes(self):
		navs = parse_nav_file(NAV_FILE.encode(), getdate(NAV_DATE))
		self.assertEqual(navs["122639"], 90.8844)


@unittest.skipUnless(HAS_MUTUAL_FUNDS, "Lending is not installed or has no mutual funds")
class IntegrationTestNavFile(IntegrationTestCase):
	def setUp(self):
		setup_test_data()
		# The lending fixtures carry no AMFI codes of their own, so give them the ones in NAV_FILE
		for security, code in ((FLEXI_CAP, "122639"), (LOCKED_IN, "119544"), (CLOSED, "999999")):
			frappe.db.set_value(
				"Loan Security", {"scheme_code": code, "name": ("!=", security)}, "scheme_code", None
			)
			frappe.db.set_value("Loan Security", security, "scheme_code", code)

	def test_read_fills_pledged_and_listed_securities(self):
		make_pledge([fund_line(LOCKED_IN, purchase_date=add_days(nowdate(), -1095))])
		update = make_draft_update(MF_TYPE)
		# Added by hand and not saved: the file has no NAV for it, so it is dropped
		update.append("items", {"loan_security": CLOSED})

		result = read_nav_file(update.as_dict(), make_nav_file(update.name))
		update.reload()

		self.assertEqual(result["filled"], 2)
		self.assertEqual(
			{row.loan_security: row.price for row in update.items}, {FLEXI_CAP: 90.8844, LOCKED_IN: 66.15}
		)

	def test_read_fills_securities_nobody_pledged(self):
		update = make_draft_update(MF_TYPE)

		read_nav_file(update.as_dict(), make_nav_file(update.name))
		update.reload()

		self.assertEqual(
			{row.loan_security: row.price for row in update.items}, {FLEXI_CAP: 90.8844, LOCKED_IN: 66.15}
		)

	def test_read_skips_disabled_securities(self):
		make_pledge([fund_line(LOCKED_IN, purchase_date=add_days(nowdate(), -1095))])
		frappe.db.set_value("Loan Security", LOCKED_IN, "disabled", 1)
		update = make_draft_update(MF_TYPE)

		read_nav_file(update.as_dict(), make_nav_file(update.name))
		update.reload()

		self.assertEqual([row.loan_security for row in update.items], [FLEXI_CAP])

	def test_read_saves_and_attaches_to_a_new_update(self):
		update = frappe.new_doc("Loan Security Price Update")
		update.loan_security_type = MF_TYPE
		update.price_date = NAV_DATE
		update.append("items", {"loan_security": FLEXI_CAP})
		file_name = make_nav_file()

		result = read_nav_file(update.as_dict(), file_name)

		self.assertEqual(len(frappe.get_doc("Loan Security Price Update", result["name"]).items), 2)
		self.assertEqual(frappe.db.get_value("File", file_name, "attached_to_name"), result["name"])

	def test_read_refuses_a_file_with_no_nav_on_the_price_date(self):
		update = make_draft_update(MF_TYPE)
		update.price_date = "2026-10-17"
		update.save()
		with self.assertRaisesRegex(frappe.ValidationError, "no NAV dated"):
			read_nav_file(update.as_dict(), make_nav_file(update.name))

	def test_read_needs_the_price_date(self):
		update = frappe.new_doc("Loan Security Price Update")
		update.loan_security_type = MF_TYPE
		# New updates default to today, so the user has cleared the field
		update.price_date = None
		with self.assertRaisesRegex(frappe.ValidationError, "Set the Price Date"):
			read_nav_file(update.as_dict(), make_nav_file())

	def test_read_needs_permission_before_it_reads_the_type(self):
		update = make_draft_update(MF_TYPE)
		file_name = make_nav_file(update.name)
		new_update = frappe.new_doc("Loan Security Price Update")
		new_update.loan_security_type = "Stock"
		new_update.price_date = NAV_DATE

		frappe.set_user(no_access_user())
		try:
			for doc in (update, new_update):
				# A PermissionError, not the type-specific "not a mutual fund"
				with self.assertRaises(frappe.PermissionError):
					read_nav_file(doc.as_dict(), file_name)
		finally:
			frappe.set_user("Administrator")

	def test_read_is_refused_for_a_type_that_is_not_a_mutual_fund(self):
		update = make_draft_update("Stock")
		with self.assertRaisesRegex(frappe.ValidationError, "not a mutual fund"):
			read_nav_file(update.as_dict(), make_nav_file(update.name))


def make_draft_update(loan_security_type):
	update = frappe.new_doc("Loan Security Price Update")
	update.loan_security_type = loan_security_type
	update.price_date = NAV_DATE
	update.append(
		"items",
		{"loan_security": FLEXI_CAP if loan_security_type == MF_TYPE else "Test Security 1", "price": 1},
	)
	update.save()
	return update


def no_access_user():
	email = "nav-no-access@example.com"
	if not frappe.db.exists("User", email):
		frappe.get_doc({"doctype": "User", "email": email, "first_name": "No Access"}).insert(
			ignore_permissions=True
		)
	return email


def make_nav_file(price_update=None):
	file = frappe.get_doc(
		{"doctype": "File", "file_name": "NAVAll.txt", "content": NAV_FILE, "is_private": 1}
	)
	if price_update:
		file.attached_to_doctype = "Loan Security Price Update"
		file.attached_to_name = price_update
	return file.insert(ignore_permissions=True).name
