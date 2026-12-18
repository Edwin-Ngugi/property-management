from decimal import Decimal
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.mail import send_mail
from django.db.models import DecimalField, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from .access import management_access_required

from properties.models import RentInvoice, Tenant
from .models import Notification
from .views import management_access_required


def _send_reminder_email(to_email: str, subject: str, body_text: str) -> tuple[bool, str]:
    """Sends a rent reminder email via Django's configured email backend."""
    recipient = (to_email or "").strip()
    if not recipient:
        return False, "No email address on file."

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or getattr(
        settings, "EMAIL_HOST_USER", ""
    )
    if not from_email:
        return False, "DEFAULT_FROM_EMAIL is not configured."

    try:
        sent_count = send_mail(
            subject=subject,
            message=body_text,
            from_email=from_email,
            recipient_list=[recipient],
            fail_silently=False,
        )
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


def _invoice_balance(inv: RentInvoice) -> Decimal:
    """Computes outstanding balance on a RentInvoice instance."""
    if hasattr(inv, "remaining_balance") and inv.remaining_balance is not None:
        return Decimal(str(inv.remaining_balance))
    if hasattr(inv, "balance") and inv.balance is not None:
        return Decimal(str(inv.balance))
    due = Decimal(str(getattr(inv, "amount_due", None) or "0.00"))
    paid = Decimal(str(getattr(inv, "amount_paid", None) or "0.00"))
    return due - paid


@require_POST
@management_access_required
def send_arrears_reminder_view(request, tenant_id):
    """
    Sends a rent arrears reminder via Email to the specified tenant.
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

    unit_obj = first_inv.lease.unit if getattr(first_inv, "lease", None) else None
    prop_obj = getattr(unit_obj, "property", None)
    property_name = getattr(prop_obj, "name", None) or "PropertyPro"
    unit_number = getattr(unit_obj, "unit_number", "") or ""
    unit_phrase = f" (Unit {unit_number})" if unit_number else ""

    if target_invoice:
        inv_ref = target_invoice.invoice_number or f"INV-{target_invoice.id}"
        due_str = (
            target_invoice.due_date.strftime("%d %b %Y")
            if target_invoice.due_date
            else "ASAP"
        )
        summary_text = (
            f"Dear {tenant_name}, reminder that invoice {inv_ref} for {property_name}{unit_phrase} "
            f"has an outstanding balance of KSh {total_balance:,.2f} (Due: {due_str}). "
            f"Kindly clear at your earliest convenience."
        )
        subject = f"Rent Payment Reminder — {inv_ref} ({property_name}{unit_phrase})"
        email_body = (
            f"Dear {tenant_name},\n\n"
            f"This is a friendly reminder regarding your rent balance for {property_name}{unit_phrase}:\n"
            f"- Invoice: {inv_ref}\n"
            f"- Due Date: {due_str}\n"
            f"- Outstanding Balance: KSh {total_balance:,.2f}\n\n"
            f"Please arrange payment at your earliest convenience. Contact property management if you have already paid.\n\n"
            f"Regards,\n{property_name} Management"
        )
    else:
        invoice_refs = ", ".join(
            i.invoice_number or f"INV-{i.id}" for i in invoices_to_cite
        )
        summary_text = (
            f"Dear {tenant_name}, you have a total outstanding rent balance of KSh {total_balance:,.2f} "
            f"across {len(invoices_to_cite)} invoice(s) ({invoice_refs}) for {property_name}{unit_phrase}. "
            f"Kindly settle at your earliest convenience."
        )
        subject = f"Rent Balance Reminder — {property_name}{unit_phrase}"
        email_body = (
            f"Dear {tenant_name},\n\n"
            f"This is a friendly reminder that your account for {property_name}{unit_phrase} has a total "
            f"outstanding balance of KSh {total_balance:,.2f} across {len(invoices_to_cite)} open invoice(s) "
            f"({invoice_refs}).\n\n"
            f"Please arrange payment at your earliest convenience. Contact property management if you have already paid.\n\n"
            f"Regards,\n{property_name} Management"
        )

    if active_user:
        Notification.objects.create(
            user=active_user,
            title=subject,
            message=summary_text,
            notification_type="rent_due",
        )

    email_ok, email_info = _send_reminder_email(tenant_email, subject, email_body)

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