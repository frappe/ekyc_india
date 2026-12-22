# Answers the Digio sandbox really gave on 2026-10-27 (ids and personal data replaced with dummy values), and
# webhook bodies shaped like Digio's published samples.

NACH_CREATE_MANDATE = {
	"id": "ENA000000000000001TESTNACHMANDAT",
	"mandate_id": "ENA000000000000001TESTNACHMANDAT",
	"state": "partial",
	"type": "CREATE",
	"bank_details": {"shared_with_bank": "test_bank@digio.in", "bank_name": "YES BANK", "state": "partial"},
	"created_at": "2026-10-27 12:15:05",
	"mode": "api",
	"authentication_url": "https://ext.digio.in/#s/DGO000000000000001TS",
}

NACH_GET_MANDATE_REGISTERED = {
	"id": "ENA000000000000001TESTNACHMANDAT",
	"mandate_id": "ENA000000000000001TESTNACHMANDAT",
	"state": "auth_success",
	"type": "CREATE",
	"umrn": "UMRN0000000000000001",
	"bank_details": {"bank_name": "YES BANK", "state": "register_success"},
}

UPI_GET_MANDATE = {
	"id": "ENA000000000000002TESTUPIMANDATE",
	"customer_vpa": "testuser@okhdfcbank",
	"frequency": "ADHO",
	"maximum_amount": 5000.00,
	"mandate_type": "CREATE",
	"auth_type": "upi",
	"status": "register_success",
	"umrn": "UMPS000000000000001TESTUPI01@ybl",
}

NACH_CREATE_DEBIT = {
	"id": "NSP000000000000001TESTPLAN00001",
	"umrn": "UMRN0000000000000001",
	# "completed" right after creation. It does not mean paid.
	"status": "completed",
	"upcoming_transaction": {
		"id": "NPT000000000000001TESTNACHTXN01",
		"umrn": "UMRN0000000000000001",
		"state": "scheduled",
		"details": {"status": "new", "amount": 7.0, "amount_in_paise": 700, "type": "nach_debit"},
	},
}

UPI_GET_DEBIT_PROCESSING = {
	"id": "NPT000000000000002TESTUPITXN0001",
	"umrn": "UMPS000000000000001TESTUPI01@ybl",
	"state": "processing",
	"details": {"status": "new", "amount": 7.0, "type": "upi_debit", "txn_ref": "TESTUPITXN01"},
	"settlement_date": "2026-10-29 00:00:00",
}

NACH_GET_DEBIT_FAILED = {
	"id": "NPT000000000000001TESTNACHTXN01",
	"state": "failed",
	"details": {
		"status": "PAYMENT_FAILED",
		"amount": 7.0,
		"failure_code": "04",
		"failure_reason": "Balance Insufficient",
		"type": "NACH_DEBIT",
	},
}


def webhook(event, entity_key, entity, webhook_id="WHN1"):
	return {
		"entities": [entity_key],
		"payload": {entity_key: entity},
		"created_at": 1612332250000,
		"id": webhook_id,
		"event": event,
	}


def api_mandate(mandate_id, status="register_success", umrn="UMRN1", code="000", reason=None):
	return {
		"id": mandate_id,
		"current_status": status,
		"txn_reject_code": code,
		"txn_reject_reason": reason,
		"umrn": umrn,
		"others": {"scheme_ref_number": None, "customer_ref_number": None},
	}


def nach_debit(txn_id, status, crn=None, failure_reason=None, failure_description=None, utr=None):
	return {
		"id": "NSP1",
		"settlement_date": 1723487400000,
		"amount_in_paise": 1000000,
		"umrn": "UMRN1",
		"scheduled_payment_id": "NSP1",
		"failure_reason": failure_reason,
		"failure_description": failure_description,
		"status": status,
		"transaction_id": txn_id,
		"others": {"client_ref_id": crn, "utr_number": utr},
		"transaction_type": "nach_debit",
	}


def settlement(settlement_id, status, total_paise, utr=None):
	"""Shaped like Digio's published consolidated.settlement.* samples. Amounts are in paise."""
	return {
		"id": settlement_id,
		"beneficiary_account_no": "XXXXXXXX1111",
		"beneficiary_name": "Test Lender",
		"beneficiary_ifsc": "YESB0000001",
		"total_amount": total_paise,
		"final_amount": total_paise,
		"status": status,
		"bank_txn_ref": utr,
		"others": None,
	}


# A requester_settlement read, shaped like Digio's published sample.
SETTLEMENT_READ = {
	"id": "C000000000000001TEST",
	"settlement_bank_ifsc": "YESB0000001",
	"tax1": 180,
	"tax2": 0,
	"tax3": 0,
	"fee1": 1000,
	"fee2": 0,
	"total_amount": 1000000,
	"final_amount": 998820,
	"status": "settle_success",
	"account_number": "xxxxxxxx1111",
	"bank_txn_ref": "UTR000000000000001",
	"txn_time": "2026-12-21 10:00:09",
	"debit_txn_ids": ["NPT-T1"],
	"debit_txn_details": [{"txn_id": "NPT-T1", "amount_in_paise": 1000000}],
}
