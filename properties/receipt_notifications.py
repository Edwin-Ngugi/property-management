from decimal import Decimal
from io import BytesIO

from django.conf import settings
from django.core.mail import EmailMessage
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
import requests


def get_invoice_charge_label(invoice) -> str:
    """Return a human-readable payment category such as 'Rent Payment' or 'Water Bill'."""
    charge_type = getattr(invoice, "charge_type", None)
    if charge_type == "RENT":
        return "Rent Payment"
    if charge_type == "WATER":
        return "Water Bill"
    if charge_type == "SERVICE_CHARGE":
        return "Service Charge"
    if hasattr(invoice, "get_charge_type_display"):
        display = (invoice.get_charge_type_display() or "").strip()
        if display:
            return display
    return "Invoice Payment"


def build_receipt_location_text(receipt=None) -> str:
    """Tell the tenant where to get their receipt without referencing a tenant portal."""
    download_base_url = getattr(settings, "RECEIPT_DOWNLOAD_BASE_URL", "").strip().rstrip("/")
    if receipt and download_base_url:
        return (
            f"Receipt {receipt.receipt_number} has been sent to your email "
            f"and can also be downloaded at {download_base_url}/{receipt.receipt_number}/."
        )
    if receipt:
        return f"Receipt {receipt.receipt_number} has been sent to your email as a PDF."
    return "Your receipt will be sent to your email once the invoice is fully paid."


def build_receipt_pdf_bytes(receipt) -> bytes:
    """Generate a clean A4 PDF receipt for a paid invoice."""
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    _, height = A4

    invoice = receipt.invoice
    charge_label = get_invoice_charge_label(invoice)
    lease = invoice.lease
    unit = lease.unit
    prop = unit.property
    company = prop.company
    tenant = receipt.tenant
    tenant_name = tenant.user.get_full_name() or tenant.user.username

    y = height - 60
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(50, y, f"{company.name} — PAYMENT RECEIPT")

    y -= 24
    pdf.setFont("Helvetica", 10)
    pdf.drawString(50, y, f"Receipt No: {receipt.receipt_number}")
    pdf.drawString(320, y, f"Date: {receipt.issued_at.strftime('%Y-%m-%d %H:%M')}")

    y -= 18
    pdf.drawString(50, y, f"Invoice No: {invoice.invoice_number}")
    pdf.drawString(320, y, f"Payment For: {charge_label}")

    y -= 18
    pdf.drawString(50, y, f"Status: {invoice.status}")

    y -= 30
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(50, y, "Tenant & Property Details")
    pdf.setFont("Helvetica", 10)
    y -= 18
    pdf.drawString(50, y, f"Tenant: {tenant_name} ({tenant.phone})")
    y -= 18
    pdf.drawString(50, y, f"Property / Unit: {prop.name} — {unit.unit_number}")

    y -= 30
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(50, y, "Payment Summary")
    pdf.setFont("Helvetica", 10)
    y -= 18
    pdf.drawString(50, y, f"Payment Type: {charge_label}")
    y -= 18
    pdf.drawString(50, y, f"Payment Method: {receipt.payment_method}")
    y -= 18
    pdf.drawString(50, y, f"Transaction Ref: {receipt.transaction_reference or '-'}")
    y -= 18
    pdf.drawString(50, y, f"Invoice Total: KES {receipt.invoice_total:,.2f}")
    y -= 18
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(50, y, f"Amount Paid: KES {receipt.amount_paid:,.2f}")

    pdf.showPage()
    pdf.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


def send_receipt_email_with_pdf(receipt):
    """Email the downloadable PDF receipt to the tenant if an email address exists."""
    tenant_email = (getattr(receipt.tenant.user, "email", "") or "").strip()
    if not tenant_email:
        return False

    invoice = receipt.invoice
    charge_label = get_invoice_charge_label(invoice)
    company_name = invoice.lease.unit.property.company.name
    pdf_bytes = build_receipt_pdf_bytes(receipt)

    email = EmailMessage(
        subject=(
            f"{charge_label} Receipt {receipt.receipt_number} — "
            f"{invoice.invoice_number}"
        ),
        body=(
            f"Hello {receipt.tenant.user.get_full_name() or receipt.tenant.user.username},\n\n"
            f"We have received your {charge_label.lower()} of KES {receipt.amount_paid:,.2f} "
            f"for invoice {invoice.invoice_number} (Ref: {receipt.transaction_reference}). "
            f"Your invoice is now {invoice.status}.\n\n"
            f"Please find your downloadable PDF receipt ({receipt.receipt_number}) attached.\n\n"
            f"Regards,\n{company_name}"
        ),
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
        to=[tenant_email],
    )
    email.attach(
        filename=f"{receipt.receipt_number}.pdf",
        content=pdf_bytes,
        mimetype="application/pdf",
    )
    email.send(fail_silently=False)
    return True


def send_payment_received_sms(payment, invoice, receipt=None):
    """Send a single SMS confirming payment receipt, charge type, and where to get the receipt."""
    phone = (payment.phone_number or getattr(payment.tenant, "phone", "") or "").strip()
    sms_url = getattr(settings, "SMS_GATEWAY_URL", "")
    sms_api_key = getattr(settings, "SMS_GATEWAY_API_KEY", "")
    sms_sender_id = getattr(settings, "SMS_SENDER_ID", "")

    if not phone or not sms_url:
        return False

    charge_label = get_invoice_charge_label(invoice)
    ref = payment.transaction_reference or f"PAY-{payment.id}"
    receipt_location = build_receipt_location_text(receipt=receipt)

    message = (
        f"Payment received: {charge_label} of KES {Decimal(payment.amount):,.2f} "
        f"for invoice {invoice.invoice_number} (Ref: {ref}). "
        f"Status: {invoice.status}. {receipt_location}"
    )

    headers = {"Content-Type": "application/json"}
    if sms_api_key:
        headers["Authorization"] = f"Bearer {sms_api_key}"
        headers["apiKey"] = sms_api_key

    payload = {
        "to": phone,
        "message": message,
    }
    if sms_sender_id:
        payload["from"] = sms_sender_id

    response = requests.post(sms_url, json=payload, headers=headers, timeout=10)
    response.raise_for_status()
    return True


def notify_tenant_payment_and_receipt(payment, invoice, receipt=None):
    """Send one SMS confirming payment and receipt location, plus the PDF receipt email."""
    try:
        send_payment_received_sms(payment, invoice, receipt=receipt)
    except Exception:
        pass

    if receipt is not None:
        try:
            send_receipt_email_with_pdf(receipt)
        except Exception:
            pass