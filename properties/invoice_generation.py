
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import Lease, RentInvoice


def generate_monthly_invoices(billing_month=None, property_obj=None):
    """
    Generate one rent invoice per eligible active lease for a billing month.

    A lease is eligible when it overlaps the billing month.
    Existing invoices and payments are never overwritten.
    """

    today = timezone.localdate()

    if billing_month is None:
        billing_month = today.replace(day=1)
    elif isinstance(billing_month, str):
        year, month = map(int, billing_month.split("-"))
        billing_month = date(year, month, 1)
    else:
        billing_month = billing_month.replace(day=1)

    # Calculate the last day of the billing month.
    if billing_month.month == 12:
        next_month = date(billing_month.year + 1, 1, 1)
    else:
        next_month = date(billing_month.year, billing_month.month + 1, 1)

    month_end = next_month - date.resolution

    due_date = date(billing_month.year, billing_month.month, 5)

    leases = Lease.objects.filter(
        status=Lease.Status.ACTIVE,
        start_date__lte=month_end,
        end_date__gte=billing_month,
    ).select_related("unit", "tenant", "unit__property")

    if property_obj is not None:
        leases = leases.filter(unit__property=property_obj)

    created_count = 0
    skipped_count = 0

    for lease in leases.iterator():
        invoice_number = (
            f"INV-{lease.unit.unit_number}-"
            f"{billing_month:%Y%m}-{lease.pk}"
        )

        initial_status = (
            RentInvoice.Status.OVERDUE
            if due_date < today
            else RentInvoice.Status.UNPAID
        )

        with transaction.atomic():
            _, created = RentInvoice.objects.get_or_create(
                lease=lease,
                billing_month=billing_month,
                defaults={
                    "invoice_number": invoice_number,
                    "amount_due": lease.monthly_rent,
                    "amount_paid": Decimal("0.00"),
                    "due_date": due_date,
                    "status": initial_status,
                },
            )

        if created:
            created_count += 1
        else:
            skipped_count += 1

    return {
        "billing_month": billing_month,
        "created": created_count,
        "skipped": skipped_count,
    }
