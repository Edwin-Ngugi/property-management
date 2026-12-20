import logging
from io import BytesIO

from django.conf import settings
from django.core.mail import EmailMessage
from django.template import TemplateDoesNotExist
from django.template.loader import render_to_string
from django.utils import timezone

from properties.models import Payment, Receipt

logger = logging.getLogger(__name__)

try:
    from weasyprint import HTML  # type: ignore

    WEASYPRINT_AVAILABLE = True
except Exception:
    HTML = None
    WEASYPRINT_AVAILABLE = False

try:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas as reportlab_canvas

    REPORTLAB_AVAILABLE = True
except Exception:
    A4 = None
    reportlab_canvas = None
    REPORTLAB_AVAILABLE = False


def _resolve_receipt_and_payment(
    payment_id=None,
    receipt_id=None,
    payment=None,
    receipt=None,
):
    receipt_qs = Receipt.objects.select_related(
        "payment",
        "tenant",
        "tenant__user",
        "invoice",
        "invoice__lease",
        "invoice__lease__tenant",
        "invoice__lease__tenant__user",
        "invoice__lease__unit",
        "invoice__lease__unit__property",
        "invoice__lease__unit__property__company",
    )

    if receipt is not None and getattr(receipt, "pk", None):
        receipt = receipt_qs.filter(pk=receipt.pk).first() or receipt
    elif receipt_id is not None:
        receipt = receipt_qs.filter(pk=receipt_id).first()
    elif payment is not None and getattr(payment, "pk", None):
        receipt = receipt_qs.filter(payment_id=payment.pk).first()
    elif payment_id is not None:
        receipt = receipt_qs.filter(payment_id=payment_id).first()

    if payment is not None and getattr(payment, "pk", None):
        payment = (
            Payment.objects.select_related(
                "tenant",
                "tenant__user",
                "invoice",
                "invoice__lease",
                "invoice__lease__tenant",
                "invoice__lease__tenant__user",
                "invoice__lease__unit",
                "invoice__lease__unit__property",
                "invoice__lease__unit__property__company",
            )
            .filter(pk=payment.pk)
            .first()
            or payment
        )
    elif payment_id is not None:
        payment = (
            Payment.objects.select_related(
                "tenant",
                "tenant__user",
                "invoice",
                "invoice__lease",
                "invoice__lease__tenant",
                "invoice__lease__tenant__user",
                "invoice__lease__unit",
                "invoice__lease__unit__property",
                "invoice__lease__unit__property__company",
            )
            .filter(pk=payment_id)
            .first()
        )
    elif receipt is not None and getattr(receipt, "payment_id", None):
        payment = receipt.payment

    return receipt, payment


def _render_receipt_pdf_fallback(context):
    """Pure-Python fallback PDF so receipts still attach if WeasyPrint/template is unavailable."""
    if not REPORTLAB_AVAILABLE or reportlab_canvas is None:
        return None

    receipt = context["receipt"]
    invoice = context["invoice"]
    unit = context["unit"]
    prop = context["property"]
    payment = context["payment"]

    buffer = BytesIO()
    pdf = reportlab_canvas.Canvas(buffer, pagesize=A4)
    _, height = A4

    y = height - 60
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(50, y, context["company_name"])

    y -= 24
    pdf.setFont("Helvetica-Bold", 13)
    pdf.drawString(50, y, f"OFFICIAL PAYMENT RECEIPT: {receipt.receipt_number}")

    y -= 30
    pdf.setFont("Helvetica", 11)
    lines = [
        f"Issued At: {timezone.localtime(receipt.issued_at).strftime('%Y-%m-%d %H:%M')}",
        f"Tenant: {context['tenant_name']}",
        f"Property: {prop.name}",
        f"Unit: {unit.unit_number}",
        f"Invoice Number: {invoice.invoice_number}",
        f"Charge Type: {invoice.get_charge_type_display()}",
        f"Amount Paid: KSh {receipt.amount_paid:,.2f}",
        f"Invoice Total: KSh {receipt.invoice_total:,.2f}",
        f"Invoice Balance: KSh {invoice.balance:,.2f}",
        f"Payment Method: {receipt.get_payment_method_display()}",
        f"Transaction Reference: {receipt.transaction_reference or payment.transaction_reference or '-'}",
    ]
    for line in lines:
        pdf.drawString(50, y, line)
        y -= 20

    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def _render_receipt_pdf(context):
    if WEASYPRINT_AVAILABLE and HTML is not None:
        try:
            pdf_html = render_to_string("management/pdf/tenant_receipt_pdf.html", context)
            buffer = BytesIO()
            HTML(string=pdf_html).write_pdf(target=buffer)
            pdf_bytes = buffer.getvalue()
            if pdf_bytes:
                return pdf_bytes
        except TemplateDoesNotExist:
            logger.debug("PDF receipt template management/pdf/tenant_receipt_pdf.html not found.")
        except Exception:
            logger.exception("Failed to render PDF receipt with WeasyPrint; trying fallback.")

    try:
        return _render_receipt_pdf_fallback(context)
    except Exception:
        logger.exception("Failed to render fallback PDF receipt.")
        return None


def _render_receipt_email_html(context):
    try:
        return render_to_string("management/emails/tenant_receipt_email.html", context)
    except TemplateDoesNotExist:
        receipt = context["receipt"]
        invoice = context["invoice"]
        unit = context["unit"]
        prop = context["property"]
        tenant_name = context["tenant_name"]
        return (
            f"<p>Dear {tenant_name},</p>"
            f"<p>We have received your payment and issued receipt "
            f"<strong>{receipt.receipt_number}</strong> for invoice "
            f"<strong>{invoice.invoice_number}</strong> ({prop.name}, Unit {unit.unit_number}).</p>"
            f"<ul>"
            f"<li><strong>Amount Paid:</strong> KSh {receipt.amount_paid:,.2f}</li>"
            f"<li><strong>Invoice Total:</strong> KSh {receipt.invoice_total:,.2f}</li>"
            f"<li><strong>Payment Method:</strong> {receipt.get_payment_method_display()}</li>"
            f"<li><strong>Reference:</strong> {receipt.transaction_reference or '-'}</li>"
            f"</ul>"
            f"<p>Thank you,<br>{context['company_name']}</p>"
        )


def notify_tenant_payment_and_receipt(
    payment_id=None,
    receipt_id=None,
    payment=None,
    receipt=None,
    raise_on_error=False,
    require_pdf=False,
):
    """
    Sends the payment receipt email with a PDF attachment to the tenant's user email.
    Returns True if sent, False if skipped or failed (unless raise_on_error=True).
    """
    receipt, payment = _resolve_receipt_and_payment(
        payment_id=payment_id,
        receipt_id=receipt_id,
        payment=payment,
        receipt=receipt,
    )

    if receipt is None or payment is None:
        logger.warning(
            "Skipping receipt notification: missing receipt (%s) or payment (%s).",
            receipt_id or getattr(receipt, "pk", None),
            payment_id or getattr(payment, "pk", None),
        )
        return False

    invoice = receipt.invoice
    lease = invoice.lease
    unit = lease.unit
    prop = unit.property
    company = getattr(prop, "company", None)
    tenant = receipt.tenant or lease.tenant
    user = getattr(tenant, "user", None)
    tenant_email = (getattr(user, "email", "") or "").strip()

    if not tenant_email:
        logger.info(
            "Skipping receipt %s notification: tenant %s has no email address.",
            receipt.receipt_number,
            getattr(tenant, "pk", None),
        )
        return False

    tenant_name = (
        (user.get_full_name() if user and hasattr(user, "get_full_name") else "")
        or getattr(user, "username", "")
        or str(tenant)
    )
    company_name = (
        getattr(company, "name", None)
        or getattr(settings, "COMPANY_NAME", "Property Management")
    )

    context = {
        "receipt": receipt,
        "payment": payment,
        "invoice": invoice,
        "lease": lease,
        "tenant": tenant,
        "tenant_name": tenant_name,
        "unit": unit,
        "property": prop,
        "company": company,
        "company_name": company_name,
        "sent_at": timezone.now(),
    }

    subject = (
        f"Payment Receipt {receipt.receipt_number} - "
        f"{prop.name} (Unit {unit.unit_number})"
    )
    sender_email = (
        getattr(settings, "DEFAULT_FROM_EMAIL", None)
        or getattr(company, "email", None)
        or "noreply@propertymanager.com"
    )
    html_body = _render_receipt_email_html(context)

    try:
        pdf_bytes = _render_receipt_pdf(context)
        if require_pdf and not pdf_bytes:
            raise RuntimeError(
                f"Could not generate PDF attachment for receipt {receipt.receipt_number}."
            )

        email = EmailMessage(
            subject=subject,
            body=html_body,
            from_email=sender_email,
            to=[tenant_email],
        )
        email.content_subtype = "html"

        if pdf_bytes:
            safe_unit = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in str(unit.unit_number))
            filename = f"{receipt.receipt_number}_{safe_unit}.pdf"
            email.attach(
                filename=filename,
                content=pdf_bytes,
                mimetype="application/pdf",
            )

        email.send(fail_silently=False)
        logger.info(
            "Sent receipt %s to %s for invoice %s (pdf_attached=%s).",
            receipt.receipt_number,
            tenant_email,
            invoice.invoice_number,
            bool(pdf_bytes),
        )
        return True
    except Exception:
        logger.exception(
            "Failed to send receipt %s to %s.",
            receipt.receipt_number,
            tenant_email,
        )
        if raise_on_error:
            raise
        return False