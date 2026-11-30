# Digio DigiCollect (NACH and UPI Autopay) for Frappe Lending.
# Lending owns the mandate and debit records and their rules. This package only talks to Digio
# and holds what is particular to India: NPCI return codes, IFSC and UPI ID checks.

NACH = "NACH"
UPI = "UPI Autopay"
MANDATE_TYPES = (NACH, UPI)
ADAPTER_KEY = "digio_collect"
