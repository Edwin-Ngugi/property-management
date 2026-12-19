from decimal import Decimal
from io import BytesIO
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.mail import EmailMessage
from django.db.models import DecimalField, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from properties.models import RentInvoice, Tenant

from .access import management_access_required
from .models import Notification


def _invoice_balance(inv: RentInvoice) -> Decimal:
    """Computes outstanding balance on a RentInvoice instance."""
    if hasattr(inv, "remaining_balance") and inv.remaining_balance is not None:
        return Decimal(str(inv.remaining_balance))
    if hasattr(inv, "balance") and inv.balance is not None:
        return Decimal(str(inv.balance))
    due = Decimal(str(getattr(inv, "amount_due", None) or "0.00"))
    paid = Decimal(str(getattr(inv, "amount_paid", None) or "0.00"))
    return due - paid


def _invoice_type_label(inv: RentInvoice) -> str:
    """Returns a human-readable invoice/charge type (e.g. Monthly Rent, Water Bill)."""
    display_fn = getattr(inv, "get_invoice_type_display", None)
    if callable(display_fn):
        label = str(display_fn() or "").strip()
        if label:
            return label

    raw_type = str(getattr(inv, "invoice_type", "") or "").strip().lower()
    type_map = {
        "water": "Water Bill",
        "water_bill": "Water Bill",
        "utility": "Utility Bill",
        "utilities": "Utility Bill",
        "deposit": "Security Deposit",
        "rent": "Monthly Rent",
        "monthly_rent": "Monthly Rent",
    }
    if raw_type in type_map:
        return type_map[raw_type]
    if raw_type:
        return raw_type.replace("_", " ").title()
    return "Monthly Rent"


def _invoice_line_description(inv: RentInvoice, inv_ref: str, unit_clean: str) -> str:
    """Builds a charge-aware sub-description for the PDF breakdown table."""
    label_lower = _invoice_type_label(inv).lower()
    unit_part = f"Unit {unit_clean}" if unit_clean else "account"

    if "water" in label_lower:
        prev_read = getattr(inv, "previous_reading", None)
        curr_read = getattr(inv, "current_reading", None)
        units_used = getattr(inv, "units_consumed", None)
        reading_bits = []
        if prev_read is not None and curr_read is not None:
            reading_bits.append(f"{prev_read} -> {curr_read}")
        if units_used is not None:
            reading_bits.append(f"{units_used} units")
        reading_suffix = f" ({', '.join(reading_bits)})" if reading_bits else ""
        return f"{inv_ref} — {unit_part} water consumption charge{reading_suffix}"

    if "deposit" in label_lower:
        return f"{inv_ref} — {unit_part} lease deposit"

    if "utility" in label_lower or "electric" in label_lower or "power" in label_lower:
        return f"{inv_ref} — {unit_part} utility charge"

    return f"{inv_ref} — {unit_part} occupancy fee"


def _format_invoice_period(inv: RentInvoice) -> str:
    """Returns a readable billing period string for an invoice."""
    for attr in ("billing_period", "period_label", "period"):
        val = getattr(inv, attr, None)
        if val:
            return str(val)
    dt = (
        getattr(inv, "billing_date", None)
        or getattr(inv, "created_at", None)
        or getattr(inv, "due_date", None)
    )
    if dt:
        return dt.strftime("%B %Y")
    return "Current Period"


def _build_invoice_pdf_bytes(
    *,
    property_name: str,
    unit_phrase: str,
    tenant_name: str,
    invoices: list,
    total_balance: Decimal,
    single_invoice: bool = False,
    tenant_email: str = "",
    tenant_phone: str = "",
    monthly_rent: Decimal | None = None,
    unit_number: str = "",
) -> bytes:
    """Generates a styled PDF invoice or statement matching the Maskani Pro invoice layout."""
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=32,
        leftMargin=32,
        topMargin=32,
        bottomMargin=32,
    )

    base_styles = getSampleStyleSheet()
    brand_title = ParagraphStyle(
        "BrandTitle",
        parent=base_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=16,
        leading=20,
        textColor=colors.HexColor("#2563eb"),
    )
    brand_sub = ParagraphStyle(
        "BrandSub",
        parent=base_styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12,
        textColor=colors.HexColor("#64748b"),
    )
    doc_type_style = ParagraphStyle(
        "DocTypeStyle",
        parent=base_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=15,
        alignment=2,
        textColor=colors.HexColor("#0f172a"),
    )
    doc_ref_style = ParagraphStyle(
        "DocRefStyle",
        parent=base_styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12,
        alignment=2,
        textColor=colors.HexColor("#475569"),
    )
    meta_label = ParagraphStyle(
        "MetaLabel",
        parent=base_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=10,
        textColor=colors.HexColor("#64748b"),
    )
    meta_val = ParagraphStyle(
        "MetaVal",
        parent=base_styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12.5,
        textColor=colors.HexColor("#0f172a"),
    )
    meta_val_bold = ParagraphStyle(
        "MetaValBold",
        parent=meta_val,
        fontName="Helvetica-Bold",
        fontSize=9.5,
    )
    section_heading = ParagraphStyle(
        "SectionHeading",
        parent=base_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=9.5,
        leading=14,
        textColor=colors.HexColor("#0f172a"),
    )
    desc_title = ParagraphStyle(
        "DescTitle",
        parent=base_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#0f172a"),
    )
    desc_sub = ParagraphStyle(
        "DescSub",
        parent=base_styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=11,
        textColor=colors.HexColor("#64748b"),
    )
    right_cell = ParagraphStyle(
        "RightCell",
        parent=base_styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=9,
        leading=12,
        alignment=2,
        textColor=colors.HexColor("#0f172a"),
    )
    footer_note = ParagraphStyle(
        "FooterNote",
        parent=base_styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12.5,
        textColor=colors.HexColor("#64748b"),
    )

    first_inv = invoices[0] if invoices else None
    doc_label = "INVOICE" if single_invoice else "STATEMENT"
    if single_invoice and first_inv:
        ref_code = first_inv.invoice_number or f"INV-{first_inv.id}"
        type_text = _invoice_type_label(first_inv)
        status_badge = getattr(first_inv, "get_status_display", None)
        status_text = status_badge() if callable(status_badge) else "Unpaid"
    else:
        ref_code = f"STMT-{timezone.localdate().strftime('%Y%m%d')}"
        type_text = "Balance Statement"
        status_text = "Unpaid"

    left_header = [
        Paragraph("Maskani Pro Management", brand_title),
        Paragraph((property_name or "Maskani Pro").upper(), brand_sub),
    ]
    badge_table = Table(
        [[Paragraph(type_text, desc_title), Paragraph(status_text, desc_sub)]],
        colWidths=[92, 62],
    )
    badge_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#e0f2fe")),
                ("TEXTCOLOR", (0, 0), (0, 0), colors.HexColor("#0369a1")),
                ("BACKGROUND", (1, 0), (1, 0), colors.HexColor("#fee2e2")),
                ("TEXTCOLOR", (1, 0), (1, 0), colors.HexColor("#b91c1c")),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("BOX", (0, 0), (0, 0), 0.5, colors.HexColor("#bae6fd")),
                ("BOX", (1, 0), (1, 0), 0.5, colors.HexColor("#fecaca")),
            ]
        )
    )
    right_header = [
        Paragraph(doc_label, doc_type_style),
        Paragraph(ref_code, doc_ref_style),
        Spacer(1, 4),
        badge_table,
    ]

    header_table = Table([[left_header, right_header]], colWidths=[339, 192])
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("LINEBELOW", (0, 0), (-1, 0), 1, colors.HexColor("#e2e8f0")),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 14),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    unit_clean = unit_number or unit_phrase.strip(" ()")
    billed_lines = [
        Paragraph("BILLED TO", meta_label),
        Spacer(1, 3),
        Paragraph(tenant_name, meta_val_bold),
    ]
    if tenant_email:
        billed_lines.append(Paragraph(tenant_email, meta_val))
    if tenant_phone:
        billed_lines.append(Paragraph(tenant_phone, meta_val))

    prop_lines = [
        Paragraph("PROPERTY &amp; LEASE", meta_label),
        Spacer(1, 3),
        Paragraph((property_name or "Maskani Pro").upper(), meta_val_bold),
    ]
    if unit_clean:
        prop_lines.append(Paragraph(f"Unit Number: <b>{unit_clean}</b>", meta_val))
    if monthly_rent is not None and monthly_rent > 0:
        prop_lines.append(Paragraph(f"Monthly Rent: KSh {monthly_rent:,.2f}", meta_val))

    billing_dt = getattr(first_inv, "billing_date", None) or getattr(first_inv, "created_at", None)
    due_dt = getattr(first_inv, "due_date", None)
    created_dt = getattr(first_inv, "created_at", None) or timezone.localtime()

    dates_lines = [
        Paragraph("INVOICE DATES", meta_label),
        Spacer(1, 3),
        Paragraph(
            f"Billing Date: <b>{billing_dt.strftime('%d %b %Y') if billing_dt else 'N/A'}</b>",
            meta_val,
        ),
        Paragraph(
            f"Due Date: <b>{due_dt.strftime('%d %b %Y') if due_dt else 'ASAP'}</b>",
            meta_val,
        ),
        Paragraph(
            f"Created: {timezone.localtime(created_dt).strftime('%d %b %Y, %H:%M') if hasattr(created_dt, 'tzinfo') and created_dt.tzinfo else created_dt.strftime('%d %b %Y')}",
            meta_val,
        ),
    ]

    meta_table = Table(
        [[billed_lines, prop_lines, dates_lines]],
        colWidths=[177, 177, 177],
    )
    meta_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
            ]
        )
    )

    total_billed = Decimal("0.00")
    total_paid = Decimal("0.00")
    breakdown_rows = [
        [
            Paragraph("Description", meta_label),
            Paragraph("Period", meta_label),
            Paragraph("Amount", ParagraphStyle("AmtHdr", parent=meta_label, alignment=2)),
        ]
    ]

    for inv in invoices:
        inv_ref = inv.invoice_number or f"INV-{inv.id}"
        due_amt = Decimal(str(getattr(inv, "amount_due", None) or "0.00"))
        paid_amt = Decimal(str(getattr(inv, "amount_paid", None) or "0.00"))
        total_billed += due_amt
        total_paid += paid_amt

        line_title = _invoice_type_label(inv)
        sub_desc = _invoice_line_description(inv, inv_ref, unit_clean)

        breakdown_rows.append(
            [
                [
                    Paragraph(line_title, desc_title),
                    Paragraph(sub_desc, desc_sub),
                ],
                Paragraph(_format_invoice_period(inv), meta_val),
                Paragraph(f"KSh {due_amt:,.2f}", right_cell),
            ]
        )

    breakdown_table = Table(breakdown_rows, colWidths=[281, 130, 120])
    breakdown_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f1f5f9")),
                ("LINEBELOW", (0, 0), (-1, 0), 1, colors.HexColor("#cbd5e1")),
                ("LINEBELOW", (0, 1), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )

    balance_style = ParagraphStyle(
        "BalanceStyle",
        parent=meta_val_bold,
        alignment=2,
        textColor=colors.HexColor("#dc2626"),
    )
    summary_rows = [
        [
            Paragraph("Total Billed:", meta_val),
            Paragraph(f"KSh {total_billed:,.2f}", right_cell),
        ],
        [
            Paragraph("Total Paid:", meta_val),
            Paragraph(
                f"KSh {total_paid:,.2f}",
                ParagraphStyle(
                    "PaidStyle",
                    parent=meta_val,
                    alignment=2,
                    textColor=colors.HexColor("#15803d"),
                ),
            ),
        ],
        [
            Paragraph("Balance Due:", meta_val_bold),
            Paragraph(f"KSh {total_balance:,.2f}", balance_style),
        ],
    ]
    summary_table = Table(summary_rows, colWidths=[115, 115])
    summary_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
                ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#cbd5e1")),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    summary_wrapper = Table([["", summary_table]], colWidths=[301, 230])
    summary_wrapper.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    elements = [
        header_table,
        Spacer(1, 16),
        meta_table,
        Spacer(1, 18),
        Paragraph("Billing Breakdown", section_heading),
        Spacer(1, 6),
        breakdown_table,
        Spacer(1, 14),
        summary_wrapper,
        Spacer(1, 18),
        Paragraph(
            "Please arrange payment at your earliest convenience. "
            "Contact property management if you have already settled this balance.",
            footer_note,
        ),
    ]

    doc.build(elements)
    buffer.seek(0)
    return buffer.getvalue()


def _send_reminder_email(
    to_email: str,
    subject: str,
    body_text: str,
    pdf_bytes: bytes | None = None,
    pdf_filename: str = "invoice.pdf",
) -> tuple[bool, str]:
    """Sends a reminder email via Django's configured email backend with optional PDF."""
    recipient = (to_email or "").strip()
    if not recipient:
        return False, "No email address on file."

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or getattr(
        settings, "EMAIL_HOST_USER", ""
    )
    if not from_email:
        return False, "DEFAULT_FROM_EMAIL is not configured."

    try:
        email = EmailMessage(
            subject=subject,
            body=body_text,
            from_email=from_email,
            to=[recipient],
        )
        if pdf_bytes:
            email.attach(pdf_filename, pdf_bytes, "application/pdf")

        sent_count = email.send(fail_silently=False)
        if sent_count > 0:
            return True, f"Email sent to {recipient}."
        return False, f"Email backend returned 0 sent for {recipient}."
    except Exception as exc:
        return False, f"Email error: {exc}"


def _redirect_to_arrears(request):
    next_url = (request.POST.get("next") or "").strip()
    if next_url.startswith("/"):
        return redirect(next_url)

    query_params = {}
    for key in ("property", "occupancy", "aging", "search"):
        val = (request.POST.get(key) or "").strip()
        if val:
            query_params[key] = val

    base_url = reverse("report-arrears")
    if query_params:
        return redirect(f"{base_url}?{urlencode(query_params)}")
    return redirect(base_url)


def _resolve_tenant(tenant_id):
    """Resolves a Tenant instance by Tenant.pk or linked Tenant.user.pk."""
    tenant_obj = Tenant.objects.filter(pk=tenant_id).select_related("user").first()
    if tenant_obj:
        return tenant_obj
    return get_object_or_404(Tenant.objects.select_related("user"), user__pk=tenant_id)


@require_POST
@management_access_required
def send_arrears_reminder_view(request, tenant_id):
    """
    Sends an invoice/arrears reminder via Email with a PDF invoice/statement attached.
    """
    tenant_obj = _resolve_tenant(tenant_id)
    user_obj = getattr(tenant_obj, "user", None)

    invoice_id_param = (
        request.POST.get("invoice_id") or request.GET.get("invoice") or ""
    ).strip()
    invoice_ref_param = (
        request.POST.get("invoice_ref") or request.GET.get("invoice_ref") or ""
    ).strip()

    balance_expr = ExpressionWrapper(
        F("amount_due")
        - Coalesce(
            F("amount_paid"),
            Value(Decimal("0.00")),
            output_field=DecimalField(),
        ),
        output_field=DecimalField(),
    )

    open_qs = (
        RentInvoice.objects.exclude(status=RentInvoice.Status.PAID)
        .annotate(remaining_balance=balance_expr)
        .filter(remaining_balance__gt=0)
        .select_related(
            "lease",
            "lease__tenant",
            "lease__tenant__user",
            "lease__unit",
            "lease__unit__property",
        )
        .order_by("due_date", "id")
    )

    target_invoice = None
    if invoice_id_param.isdigit():
        target_invoice = open_qs.filter(pk=int(invoice_id_param)).first()

    if not target_invoice and invoice_ref_param:
        target_invoice = open_qs.filter(invoice_number__iexact=invoice_ref_param).first()

    if target_invoice:
        invoices_to_cite = [target_invoice]
    else:
        tenant_q = Q(lease__tenant=tenant_obj)
        if user_obj:
            tenant_q |= Q(lease__tenant__user=user_obj)
        invoices_to_cite = list(open_qs.filter(tenant_q).distinct())

    display_name = (
        (user_obj.get_full_name() or user_obj.username)
        if user_obj
        else (getattr(tenant_obj, "full_name", None) or str(tenant_obj))
    )

    if not invoices_to_cite:
        messages.warning(
            request,
            f"No unpaid invoices found for {display_name}.",
        )
        return _redirect_to_arrears(request)

    total_balance = sum(
        (bal for inv in invoices_to_cite if (bal := _invoice_balance(inv)) > 0),
        Decimal("0.00"),
    )

    if total_balance <= 0:
        messages.info(
            request,
            f"No outstanding balance found for {display_name}.",
        )
        return _redirect_to_arrears(request)

    first_inv = invoices_to_cite[0]
    active_tenant = (
        (first_inv.lease.tenant if first_inv.lease and first_inv.lease.tenant else None)
        or tenant_obj
    )
    active_user = getattr(active_tenant, "user", None) or user_obj

    tenant_name = (
        (active_user.get_full_name() or active_user.username)
        if active_user
        else (getattr(active_tenant, "full_name", None) or display_name)
    )
    tenant_email = (
        (active_user.email if active_user else "")
        or getattr(active_tenant, "email", "")
        or ""
    )
    tenant_phone = (
        getattr(active_tenant, "phone_number", None)
        or getattr(active_tenant, "phone", None)
        or getattr(active_user, "phone_number", None)
        or ""
    )

    lease_obj = getattr(first_inv, "lease", None)
    unit_obj = getattr(lease_obj, "unit", None)
    prop_obj = getattr(unit_obj, "property", None)
    property_name = getattr(prop_obj, "name", None) or "Maskani Pro"
    unit_number = getattr(unit_obj, "unit_number", "") or ""
    unit_phrase = f" (Unit {unit_number})" if unit_number else ""

    raw_rent = getattr(lease_obj, "monthly_rent", None) or getattr(unit_obj, "rent_amount", None)
    monthly_rent = Decimal(str(raw_rent)) if raw_rent is not None else None

    if target_invoice:
        inv_ref = target_invoice.invoice_number or f"INV-{target_invoice.id}"
        charge_label = _invoice_type_label(target_invoice)
        due_str = (
            target_invoice.due_date.strftime("%d %b %Y")
            if target_invoice.due_date
            else "ASAP"
        )
        summary_text = (
            f"Dear {tenant_name}, reminder that {charge_label.lower()} invoice {inv_ref} "
            f"for {property_name}{unit_phrase} has an outstanding balance of "
            f"KSh {total_balance:,.2f} (Due: {due_str}). Kindly clear at your earliest convenience."
        )
        subject = f"{charge_label} Reminder — {inv_ref} ({property_name}{unit_phrase})"
        email_body = (
            f"Dear {tenant_name},\n\n"
            f"This is a friendly reminder regarding your {charge_label.lower()} balance for "
            f"{property_name}{unit_phrase}:\n"
            f"- Invoice: {inv_ref}\n"
            f"- Type: {charge_label}\n"
            f"- Due Date: {due_str}\n"
            f"- Outstanding Balance: KSh {total_balance:,.2f}\n\n"
            f"Your invoice is attached as a PDF ({inv_ref}.pdf).\n"
            f"Please arrange payment at your earliest convenience. Contact property management if you have already paid.\n\n"
            f"Regards,\n{property_name} Management"
        )
        pdf_filename = f"{inv_ref}.pdf"
    else:
        invoice_refs = ", ".join(
            i.invoice_number or f"INV-{i.id}" for i in invoices_to_cite
        )
        charge_types = list(dict.fromkeys(_invoice_type_label(i) for i in invoices_to_cite))
        charges_summary = " & ".join(charge_types) if charge_types else "Balance"
        summary_text = (
            f"Dear {tenant_name}, you have a total outstanding {charges_summary.lower()} balance of "
            f"KSh {total_balance:,.2f} across {len(invoices_to_cite)} invoice(s) ({invoice_refs}) "
            f"for {property_name}{unit_phrase}. Kindly settle at your earliest convenience."
        )
        subject = f"{charges_summary} Reminder — {property_name}{unit_phrase}"
        email_body = (
            f"Dear {tenant_name},\n\n"
            f"This is a friendly reminder that your account for {property_name}{unit_phrase} has a total "
            f"outstanding balance of KSh {total_balance:,.2f} across {len(invoices_to_cite)} open invoice(s) "
            f"({invoice_refs}, covering {charges_summary}).\n\n"
            f"A PDF statement summarizing these invoices is attached.\n"
            f"Please arrange payment at your earliest convenience. Contact property management if you have already paid.\n\n"
            f"Regards,\n{property_name} Management"
        )
        pdf_filename = f"invoice_statement_{tenant_obj.pk}.pdf"

    pdf_bytes = _build_invoice_pdf_bytes(
        property_name=property_name,
        unit_phrase=unit_phrase,
        tenant_name=tenant_name,
        invoices=invoices_to_cite,
        total_balance=total_balance,
        single_invoice=bool(target_invoice),
        tenant_email=tenant_email,
        tenant_phone=str(tenant_phone or ""),
        monthly_rent=monthly_rent,
        unit_number=unit_number,
    )

    if active_user:
        Notification.objects.create(
            user=active_user,
            title=subject,
            message=summary_text,
            notification_type="rent_due",
        )

    email_ok, email_info = _send_reminder_email(
        tenant_email,
        subject,
        email_body,
        pdf_bytes=pdf_bytes,
        pdf_filename=pdf_filename,
    )

    if email_ok:
        messages.success(
            request,
            f"Reminder sent via Email to {tenant_name} ({email_info})",
        )
    else:
        messages.error(
            request,
            f"Could not deliver reminder to {tenant_name}: {email_info}",
        )

    return _redirect_to_arrears(request)