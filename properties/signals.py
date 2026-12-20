from decimal import Decimal
from datetime import timedelta
import logging

from django.db import IntegrityError, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from properties.models import Lease, Receipt, RentInvoice
from properties.receipt_notifications import notify_tenant_payment_and_receipt

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Lease)
def auto_generate_initial_invoice(sender, instance, created, **kwargs):
    """
    Automatically creates the initial RentInvoice when a new ACTIVE Lease is created.
    """
    if not created or instance.status != Lease.Status.ACTIVE:
        return

    today = timezone.localdate()
    first_of_month = today.replace(day=1)

    existing_invoice = RentInvoice.objects.filter(
        lease=instance,
        billing_month=first_of_month,
        charge_type=RentInvoice.ChargeType.RENT,
    ).exists()

    if existing_invoice:
        return

    unit_number = instance.unit.unit_number if instance.unit_id else instance.tenant_id
    base_number = f"INV-{unit_number}-{today:%Y%m}-{instance.pk}"
    invoice_number = base_number
    if RentInvoice.objects.filter(invoice_number=invoice_number).exists():
        invoice_number = f"{base_number}-{instance.tenant_id}"

    try:
        RentInvoice.objects.create(
            lease=instance,
            invoice_number=invoice_number,
            billing_month=first_of_month,
            charge_type=RentInvoice.ChargeType.RENT,
            amount_due=instance.monthly_rent,
            amount_paid=Decimal("0.00"),
            due_date=today + timedelta(days=5),
            status=RentInvoice.Status.UNPAID,
        )
    except IntegrityError:
        logger.warning(
            "Skipped duplicate initial invoice for lease %s (%s).",
            instance.pk,
            first_of_month,
        )


@receiver(post_save, sender=Receipt)
def auto_send_receipt_notification(sender, instance, created, **kwargs):
    """
    Automatically sends the tenant payment receipt (email/PDF) after a new Receipt commits.
    """
    if not created:
        return

    receipt_id = instance.pk
    payment_id = instance.payment_id

    def _send_after_commit():
        try:
            notify_tenant_payment_and_receipt(
                payment_id=payment_id,
                receipt_id=receipt_id,
            )
        except Exception:
            logger.exception(
                "Failed to send automatic receipt notification for receipt %s (payment %s).",
                receipt_id,
                payment_id,
            )

    transaction.on_commit(_send_after_commit)