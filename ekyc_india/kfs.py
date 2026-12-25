# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import hashlib

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate

from ekyc_india.lending_utils import if_lending_app_installed


@if_lending_app_installed
def loan_application_before_save(doc, method=None):
	if not (doc.get("loan_amount") and doc.get("rate_of_interest")):
		return

	if is_credit_line(doc):
		if kfs_enforced():
			build_kfs(doc)
	elif doc.get("repayment_periods"):
		build_kfs(doc)


def kfs_enforced() -> bool:
	return "lending" in frappe.get_installed_apps() and bool(
		frappe.db.get_single_value("Loan Origination Settings", "enforce_kfs_before_esign")
	)


def is_credit_line(doc) -> bool:
	# Lending has two: a demand loan (not a term loan), and a term product drawn down as a Line of Credit
	if not doc.get("is_term_loan"):
		return True

	return (
		frappe.db.get_value("Loan Product", doc.get("loan_product"), "repayment_schedule_type")
		== "Line of Credit"
	)


def build_kfs(doc):
	if not (doc.get("loan_amount") and doc.get("rate_of_interest")):
		frappe.throw(_("Loan Amount and Rate of Interest are required to generate the KFS."))

	credit_line = is_credit_line(doc)
	if not credit_line and not doc.get("repayment_periods"):
		frappe.throw(_("Repayment Periods are required to generate the KFS of a term loan."))

	if not doc.get("unique_proposal_number"):
		doc.unique_proposal_number = doc.name or frappe.generate_hash(length=10).upper()

	if not doc.get("loan_type"):
		doc.loan_type = frappe.db.get_value("Loan Product", doc.loan_product, "product_name")

	# A line of credit has no fixed instalments, so its KFS has no repayment schedule
	schedule = []
	if not credit_line:
		doc.get_repayment_details()
		schedule = get_proposed_repayment_schedule(doc)

	set_kfs_validity(doc, schedule)
	build_kfs_schedule(doc, schedule)

	new_version = compute_kfs_version(doc)
	if new_version != doc.get("kfs_version"):
		doc.kfs_version = new_version
		doc.borrower_acknowledged = 0


def compute_kfs_version(doc):
	# Hash the rendered KFS print format so the version reflects everything
	# the borrower actually sees, not a hand-picked subset of fields. Fields
	# that are an outcome of a version rather than part of its content are
	# pinned so they don't affect the hash.
	snapshot = frappe.copy_doc(doc, ignore_no_copy=True)
	snapshot.name = "KFS-VERSION-SNAPSHOT"
	snapshot.borrower_acknowledged = 0
	snapshot.kfs_valid_till = "1970-01-01"

	print_format = frappe.get_doc("Print Format", "Key Facts Statement")
	# print_format.html is this app's own hardcoded "Key Facts Statement" format, not user input.
	html = frappe.render_template(print_format.html, {"doc": snapshot})  # nosemgrep: frappe-ssti
	return hashlib.sha256(html.encode()).hexdigest()[:10]


def set_kfs_validity(doc, schedule):
	# RBI: validity is 3 working days, except loans with tenor under 7 days get 1 working day.
	# A line of credit has no schedule and no fixed tenor, so it gets the 3 days.
	tenor_days = (getdate(schedule[-1].payment_date) - getdate()).days if schedule else None
	working_days = 1 if tenor_days is not None and tenor_days < 7 else 3
	doc.kfs_valid_till = add_working_days(getdate(), working_days)


def build_kfs_schedule(doc, schedule):
	doc.set("kfs_schedule", [])

	for instalment_no, row in enumerate(schedule, start=1):
		doc.append(
			"kfs_schedule",
			{
				"instalment_no": instalment_no,
				"payment_date": row.payment_date,
				"outstanding_principal": flt(row.balance_loan_amount) + flt(row.principal_amount),
				"principal_amount": row.principal_amount,
				"interest_amount": row.interest_amount,
				"instalment_amount": row.total_payment,
			},
		)


def get_proposed_repayment_schedule(doc):
	repayment_schedule = frappe.new_doc("Loan Repayment Schedule")
	repayment_schedule.loan_product = doc.loan_product
	repayment_schedule.repayment_frequency = doc.get("repayment_frequency") or "Monthly"
	repayment_schedule.repayment_method = "Repay Over Number of Periods"
	repayment_schedule.repayment_periods = loan_instalments(doc)
	repayment_schedule.rate_of_interest = doc.rate_of_interest
	repayment_schedule.posting_date = getdate()
	repayment_schedule.repayment_start_date = getdate()
	repayment_schedule.loan_amount = doc.loan_amount
	repayment_schedule.current_principal_amount = doc.loan_amount
	repayment_schedule.moratorium_tenure = 0
	repayment_schedule.moratorium_type = ""
	repayment_schedule.repayment_schedule_type = frappe.db.get_value(
		"Loan Product", doc.loan_product, "repayment_schedule_type"
	)
	repayment_schedule.validate()

	return repayment_schedule.get("repayment_schedule")


def add_working_days(start_date, working_days):
	current = getdate(start_date)
	added = 0
	while added < working_days:
		current = add_days(current, 1)
		if current.weekday() < 5:
			added += 1
	return current


def is_kfs_valid(doc):
	kfs_valid_till = doc.get("kfs_valid_till")
	return bool(kfs_valid_till) and getdate(kfs_valid_till) >= getdate()


@frappe.whitelist()
@if_lending_app_installed
def acknowledge_kfs(loan_application: str):
	if not isinstance(loan_application, str):
		frappe.throw(_("Loan Application must be a string."), frappe.ValidationError)

	doc = frappe.get_doc("Loan Application", loan_application)
	doc.check_permission("write")

	if not is_kfs_valid(doc):
		frappe.throw(
			_(
				"Generate a valid Key Facts Statement (KFS) before recording acknowledgement. "
				"The current KFS has expired."
			)
		)

	doc.db_set("borrower_acknowledged", 1)
	return doc.name


@if_lending_app_installed
def loan_before_submit(doc, method=None):
	# RBI wants the KFS acknowledged before the loan contract is executed, which is the loan's submit.
	# The KFS lives on the application, so a loan booked without one (an import, say) is not held.
	if not (doc.get("loan_application") and not doc.get("is_imported") and kfs_enforced()):
		return

	application = frappe.db.get_value(
		"Loan Application",
		doc.loan_application,
		[
			"borrower_acknowledged",
			"loan_amount",
			"rate_of_interest",
			"is_term_loan",
			"repayment_method",
			"repayment_periods",
			"repayment_frequency",
		],
		as_dict=True,
	)
	if not application.borrower_acknowledged:
		frappe.throw(
			_(
				"The borrower has not acknowledged the Key Facts Statement of Loan Application {0}. "
				"Record the acknowledgement, or have the borrower e-sign the KFS, before you submit the loan. "
				"If the KFS has expired, cancel and amend the Loan Application to generate a new one."
			).format(frappe.bold(doc.loan_application)),
			title=_("KFS Not Acknowledged"),
		)

	changes = terms_changed_since_kfs(doc, application)
	if changes:
		frappe.throw(
			_(
				"The loan does not match the Key Facts Statement the borrower acknowledged on Loan "
				"Application {0}: {1}. Amend the Loan Application so the borrower acknowledges a new KFS, "
				"or correct the loan."
			).format(frappe.bold(doc.loan_application), "; ".join(changes)),
			title=_("Loan Differs From KFS"),
		)


def terms_changed_since_kfs(loan, application) -> list[str]:
	changes = []
	if flt(loan.loan_amount) > flt(application.loan_amount):
		changes.append(
			_("Loan Amount {0} → {1}").format(
				frappe.format(application.loan_amount, "Currency"),
				frappe.format(loan.loan_amount, "Currency"),
			)
		)
	if flt(loan.rate_of_interest) != flt(application.rate_of_interest):
		changes.append(
			_("Rate of Interest {0}% → {1}%").format(
				flt(application.rate_of_interest), flt(loan.rate_of_interest)
			)
		)
	instalments = loan_instalments(application)
	if loan.get("repayment_periods") and instalments and cint(loan.repayment_periods) != instalments:
		changes.append(_("Repayment Periods {0} → {1}").format(instalments, loan.repayment_periods))

	return changes


def loan_instalments(application) -> int:
	from lending.loan_management.doctype.loan_application.loan_application import get_instalment_count

	# The application counts months and the loan counts instalments: create_loan converts them
	if application.is_term_loan and application.repayment_method == "Repay Over Number of Periods":
		return get_instalment_count(application.repayment_periods, application.repayment_frequency)

	return cint(application.repayment_periods)
