# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import get_request_session
from lending.collateral.mutual_fund.registry import NavAdapter

from ekyc_india.mutual_fund.nav_file import read_navs

NAV_FILE_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"


class AmfiNavAdapter(NavAdapter):
	"""AMFI's public NAV file. It needs no credentials."""

	key = "AMFI"

	def target_url(self):
		return NAV_FILE_URL

	def fetch_navs(self, context):
		response = get_request_session(max_retries=3).get(NAV_FILE_URL, timeout=60)
		response.raise_for_status()
		# Sent as text/plain with no charset, so requests would guess Latin-1
		content = response.content.decode("utf-8", errors="replace")
		return {"navs": keep_site_schemes(read_navs(content))}


def keep_site_schemes(navs):
	# The full file has some 18,000 schemes and every answer is logged, so only the site's own are kept
	# Matched as lending's NAV job matches them: enabled securities, codes stripped
	codes = {
		code.strip()
		for code in frappe.get_all(
			"Loan Security",
			filters={"is_mutual_fund": 1, "disabled": 0, "scheme_code": ("is", "set")},
			pluck="scheme_code",
		)
	}
	return [{**row, "nav_date": str(row["nav_date"])} for row in navs if row["scheme_code"] in codes]
