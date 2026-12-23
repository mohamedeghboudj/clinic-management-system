"""Static SQL statements shared by billing persistence adapters."""

from __future__ import annotations

INVOICE_SELECT = """
SELECT id, clinic_id, patient_id, currency, status, number,
       issued_at, due_on, void_reason, voided_at, version
FROM clinic_app.invoice
WHERE clinic_id = %s AND id = %s
"""

INVOICE_SELECT_FOR_UPDATE = """
SELECT id, clinic_id, patient_id, currency, status, number,
       issued_at, due_on, void_reason, voided_at, version
FROM clinic_app.invoice
WHERE clinic_id = %s AND id = %s
FOR UPDATE
"""

LINE_SELECT = """
SELECT id, description, quantity, unit_price, discount_amount,
       tax_rate, source_service_id, source_consultation_id
FROM clinic_app.invoice_line
WHERE clinic_id = %s AND invoice_id = %s
ORDER BY position
"""
