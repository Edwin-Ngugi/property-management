
import calendar
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from properties.models import Lease, RentInvoice


def generate_monthly_invoices(billing_month=None):
    """
    Generate rent invoices for eligible active leases
    for a specified billing month.

    billing_month must be the first day of the month.
    """

    today = timezone.localdate()

    if billing_month is None:
        billing_month = date(today.year, today.month, 1)

    if billing_month.day != 1:
        raise ValueError("Billing month must be the first day of a month.")

    last_day = calendar.monthrange(
        billing_month.year,
        billing_month.month
    )[1]

    month_end = date(
        billing_month.year,
        billing_month.month,
        last_day
    )

    due_date = date(
        billing_month.year,
        billing_month.month,
        5
    )

    leases = Lease.objects.filter(
        status=Lease.Status.ACTIVE,
        start_date__lte=month_end,
        end_date__gte=billing_month,
    ).select_related(
        "tenant",
        "unit",
        "unit__property",
    )

    created = 0
    existing = 0

    with transaction.atomic():

        for lease in leases:

            invoice_number = (
                f"INV-{lease.unit.unit_number}-"
                f"{billing_month.strftime('%Y%m')}-{lease.id}"
            )

            initial_status = (
                RentInvoice.Status.OVERDUE
                if due_date < today
                else RentInvoice.Status.UNPAID
            )

            invoice, was_created = RentInvoice.objects.get_or_create(
                lease=lease,
                billing_month=billing_month,
                defaults={
                    "invoice_number": invoice_number,
                    "amount_due": lease.monthly_rent,
                    "amount_paid": Decimal("0.00"),
                    "due_date": due_date,
                    "status": initial_status,
                }
            )

            if was_created:
                created += 1
            else:
                existing += 1

    return {
        "billing_month": billing_month,
        "created": created,
        "existing": existing,
        "total_eligible_leases": leases.count(),
    }
