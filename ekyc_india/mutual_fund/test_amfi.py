# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# See license.txt

import unittest
from datetime import date
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import add_days, flt, getdate, nowdate

from ekyc_india.mutual_fund.nav_file import read_navs
from ekyc_india.mutual_fund.test_nav_file import NAV_FILE

HAS_NAV_JOB = False
if "lending" in frappe.get_installed_apps():
	# A lending without the daily NAV job has nothing for this adapter to answer
	try:
		from lending.collateral.mutual_fund.nav_job import update_navs
		from lending.collateral.mutual_fund.sample import last_weekday
		from lending.collateral.mutual_fund.test_mutual_fund import (
			FLEXI_CAP,
			MF_TYPE,
			fund_line,
			make_pledge,
			setup_test_data,
		)
		from lending.loan_integrations.adapters import register
		from lending.tests.utils import LendingTestSuite as IntegrationTestCase

		from ekyc_india.mutual_fund.amfi import AmfiNavAdapter, keep_site_schemes

		HAS_NAV_JOB = True
	except ImportError:
		pass


class UnitTestReadNavs(UnitTestCase):
	def test_every_scheme_keeps_its_own_date(self):
		navs = {row["scheme_code"]: (row["nav"], row["nav_date"]) for row in read_navs(NAV_FILE)}

		self.assertEqual(navs["122639"], (90.8844, date(2026, 10, 16)))
		self.assertEqual(navs["151835"], (1034.6939, date(2026, 10, 18)))
		self.assertEqual(navs["133264"], (13.0522, date(2018, 7, 2)))

	def test_a_scheme_without_a_nav_is_left_out(self):
		self.assertNotIn("100001", {row["scheme_code"] for row in read_navs(NAV_FILE)})


@unittest.skipUnless(HAS_NAV_JOB, "Lending is not installed or has no daily NAV job")
class IntegrationTestAmfiNavAdapter(IntegrationTestCase):
	def setUp(self):
		setup_test_data()
		frappe.db.set_value(
			"Loan Security", {"scheme_code": "122639", "name": ("!=", FLEXI_CAP)}, "scheme_code", None
		)
		frappe.db.set_value("Loan Security", FLEXI_CAP, "scheme_code", "122639")
		register(AmfiNavAdapter)
		frappe.db.set_single_value("Lending Settings", "mutual_fund_nav_adapter", AmfiNavAdapter.key)
		make_pledge([fund_line(FLEXI_CAP)])
		# A price entered by hand on the NAV date blocks the update, so the old prices start earlier
		frappe.db.set_value(
			"Loan Security Price", {"loan_security": FLEXI_CAP}, "valid_from", add_days(nowdate(), -3)
		)

	def test_amfi_prices_from_the_published_file(self):
		nav_date = last_weekday(getdate())
		published = "\r\n".join(
			[
				NAV_FILE.splitlines()[0],
				"PPFAS Mutual Fund",
				f"122639;INF879O01027;-;Parag Parikh Flexi Cap Fund;Direct Plan;Growth;90.8844;{nav_date:%d-%b-%Y}",
				# Not a scheme of this site, and dated a day later
				f"151835;-;INF0QA701029;Bajaj Finserv Liquid Fund;Direct Plan;Daily - IDCW;1034.6939;{add_days(nav_date, 1):%d-%b-%Y}",
			]
		)
		with patch("ekyc_india.mutual_fund.amfi.get_request_session") as session:
			session.return_value.get.return_value.content = published.encode()
			update_navs()

		update = frappe.get_doc(
			"Loan Security Price Update",
			{"loan_security_type": MF_TYPE, "price_date": nav_date, "docstatus": 1},
		)
		self.assertEqual(
			[(row.loan_security, flt(row.price)) for row in update.items], [(FLEXI_CAP, 90.8844)]
		)
		output = frappe.db.get_value(
			"Integration Request",
			{"integration_request_service": AmfiNavAdapter.key},
			"output",
			order_by="creation desc",
		)
		self.assertNotIn("151835", output)

	def test_schemes_are_matched_as_the_nav_job_matches_them(self):
		frappe.db.set_value("Loan Security", FLEXI_CAP, "scheme_code", " 122639 ")
		self.assertIn("122639", {row["scheme_code"] for row in keep_site_schemes(read_navs(NAV_FILE))})

		frappe.db.set_value("Loan Security", FLEXI_CAP, "disabled", 1)
		self.assertNotIn("122639", {row["scheme_code"] for row in keep_site_schemes(read_navs(NAV_FILE))})
