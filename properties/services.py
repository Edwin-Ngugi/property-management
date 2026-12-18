import calendar
from datetime import date, datetime
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import Lease, RentInvoice


def _resolve_billing_period(year=None, month=None, billing_month=None):
    """Normalize (year, month) or a date/datetime billing_month into (year, month, date(year, month, 1))."""
    today = timezone.localdate()

    if billing_month is not None:
        if isinstance(billing_month, datetime):
            billing_month = billing_month.date()
        if isinstance(billing_month, date):
            year = billing_month.year
            month = billing_month.month
        elif isinstance(billing_month, str):
            parsed = date.fromisoformat(billing_month[:10])
            year = parsed.year
            month = parsed.month
        else:
            raise ValueError("billing_month must be a date, datetime, or ISO date string.")

    if year is None and month is None:
        year = today.year
        month = today.month

    if year is None or month is None:
        raise ValueError("Both year and month must be provided.")

    year = int(year)
    month = int(month)

    if not 1 <= month <= 12:
        raise ValueError("Month must be between 1 and 12.")

    return year, month, date(year, month, 1)


def generate_monthly_invoices(
    year=None,
    month=None,
    property_obj=None,
    due_date=None,
    billing_month=None,
):
    """
    Automatically generate monthly rent invoices for eligible active leases.

    Supports calling with either (year, month, ...) or (billing_month=..., ...).
    Returns a dict with:
        - created: number of newly created invoices
        - skipped: number of leases skipped (already invoiced or invoice_number conflict)
        - invoices: list of newly created RentInvoice instances
    """
    today = timezone.localdate()
    year, month, billing_month_date = _resolve_billing_period(
        year=year,
        month=month,
        billing_month=billing_month,
    )

    last_day = calendar.monthrange(year, month)[1]
    month_end = date(year, month, last_day)

    if due_date is None:
        due_date = date(year, month, min(5, last_day))
    elif isinstance(due_date, datetime):
        due_date = due_date.date()
    elif isinstance(due_date, str):
        due_date = date.fromisoformat(due_date[:10])

    if not isinstance(due_date, date):
        raise ValueError("Due date must be a valid date.")

    active_leases = (
        Lease.objects.filter(
            status=Lease.Status.ACTIVE,
            start_date__lte=month_end,
        )
        .filter(Q(end_date__isnull=True) | Q(end_date__gte=billing_month_date))
        .select_related(
            "tenant",
            "unit",
            "unit__property",
        )
    )

    if property_obj is not None:
        active_leases = active_leases.filter(unit__property=property_obj)

    created_invoices = []
    skipped_count = 0

    initial_status = (
        RentInvoice.Status.OVERDUE
        if due_date < today
        else RentInvoice.Status.UNPAID
    )

    with transaction.atomic():
        for lease in active_leases:
            # Skip if a rent invoice for this lease and billing month already exists
            already_exists = RentInvoice.objects.filter(
                lease=lease,
                billing_month=billing_month_date,
                charge_type=RentInvoice.ChargeType.RENT,
            ).exists()

            if already_exists:
                skipped_count += 1
                continue

            base_number = f"INV-{lease.unit.unit_number}-{year}{month:02d}-{lease.id}"
            invoice_number = base_number

            # Avoid IntegrityError if an older/re-created lease reuses the same number
            if RentInvoice.objects.filter(invoice_number=invoice_number).exists():
                invoice_number = f"{base_number}-R"

            try:
                invoice = RentInvoice.objects.create(
                    lease=lease,
                    billing_month=billing_month_date,
                    charge_type=RentInvoice.ChargeType.RENT,
                    invoice_number=invoice_number,
                    due_date=due_date,
                    amount_due=lease.monthly_rent,
                    amount_paid=Decimal("0.00"),
                    status=initial_status,
                )
                created_invoices.append(invoice)
            except IntegrityError:
                skipped_count += 1

    return {
        "created": len(created_invoices),
        "skipped": skipped_count,
        "invoices": created_invoices,
    }


def update_overdue_invoices():
    """
    Mark UNPAID and PARTIAL invoices as OVERDUE when their due_date has passed.
    Paid and cancelled invoices are not affected.

    Returns:
        Number of invoices updated.
    """
    today = timezone.localdate()

    return RentInvoice.objects.filter(
        due_date__lt=today,
        status__in=[
            RentInvoice.Status.UNPAID,
            RentInvoice.Status.PARTIAL,
        ],
    ).update(status=RentInvoice.Status.OVERDUE)

def _get_property_water_mode(property_obj):
    """Return normalized water billing mode for a Property, if configured."""
    for attr in ("water_billing_mode", "water_mode", "billing_mode"):
        val = getattr(property_obj, attr, None)
        if val:
            return str(val).strip().upper()
    return ""


def _resolve_water_amount_and_units(lease, billing_month_date):
    """
    Resolve (amount_due, units_consumed, reading_id) for a lease & billing month.
    Adapts cleanly to metered readings (if a WaterMeterReading model exists) or
    flat-rate / per-unit water settings on Unit/Property.
    """
    unit = lease.unit
    prop = unit.property

    # 1. Check if a WaterMeterReading model exists in properties.models
    water_reading_model = globals().get("WaterMeterReading")
    if water_reading_model is not None:
        reading = (
            water_reading_model.objects.filter(
                Q(lease=lease) | Q(unit=unit),
                billing_month__year=billing_month_date.year,
                billing_month__month=billing_month_date.month,
            )
            .order_by("-billing_month", "-id")
            .first()
        )
        if reading is not None:
            units_val = getattr(reading, "units_consumed", None)
            if units_val is None and hasattr(reading, "current_reading") and hasattr(reading, "previous_reading"):
                cur = getattr(reading, "current_reading", None)
                prev = getattr(reading, "previous_reading", None)
                if cur is not None and prev is not None:
                    units_val = Decimal(str(cur)) - Decimal(str(prev))

            if getattr(reading, "amount_due", None) is not None:
                amt = Decimal(str(reading.amount_due))
            elif getattr(reading, "amount", None) is not None:
                amt = Decimal(str(reading.amount))
            else:
                rate = (
                    getattr(unit, "water_rate_per_unit", None)
                    or getattr(prop, "water_rate_per_unit", None)
                    or getattr(prop, "water_unit_rate", None)
                    or Decimal("0.00")
                )
                amt = (Decimal(str(units_val or 0)) * Decimal(str(rate))).quantize(Decimal("0.01"))

            return amt, units_val, reading.pk

    # 2. Fallback to flat water charge on Lease, Unit, or Property
    for obj, attrs in (
        (lease, ("monthly_water_charge", "water_fee", "flat_water_rate")),
        (unit, ("flat_water_rate", "monthly_water_charge", "water_rate")),
        (prop, ("flat_water_rate", "default_water_charge", "water_rate")),
    ):
        for attr in attrs:
            val = getattr(obj, attr, None)
            if val is not None and Decimal(str(val)) > Decimal("0.00"):
                return Decimal(str(val)).quantize(Decimal("0.01")), None, None

    return Decimal("0.00"), None, None


def generate_monthly_water_invoices(
    year=None,
    month=None,
    property_obj=None,
    due_date=None,
    billing_month=None,
    skip_zero_amount=True,
):
    """
    Generate monthly WATER invoices for eligible active leases.

    Returns a dict with:
        - created: number of newly created water invoices
        - skipped: number of leases skipped
        - invoices: list of newly created RentInvoice instances
    """
    today = timezone.localdate()
    year, month, billing_month_date = _resolve_billing_period(
        year=year,
        month=month,
        billing_month=billing_month,
    )

    last_day = calendar.monthrange(year, month)[1]
    month_end = date(year, month, last_day)

    if due_date is None:
        due_date = date(year, month, min(5, last_day))
    elif isinstance(due_date, datetime):
        due_date = due_date.date()
    elif isinstance(due_date, str):
        due_date = date.fromisoformat(due_date[:10])

    if not isinstance(due_date, date):
        raise ValueError("Due date must be a valid date.")

    active_leases = (
        Lease.objects.filter(
            status=Lease.Status.ACTIVE,
            start_date__lte=month_end,
        )
        .filter(Q(end_date__isnull=True) | Q(end_date__gte=billing_month_date))
        .select_related(
            "tenant",
            "unit",
            "unit__property",
        )
    )

    if property_obj is not None:
        active_leases = active_leases.filter(unit__property=property_obj)

    created_invoices = []
    skipped_count = 0

    initial_status = (
        RentInvoice.Status.OVERDUE
        if due_date < today
        else RentInvoice.Status.UNPAID
    )

    with transaction.atomic():
        for lease in active_leases:
            prop = lease.unit.property
            mode = _get_property_water_mode(prop)

            # Skip if property explicitly disables water billing
            if mode in {"NONE", "EXCLUDED", "DISABLED", "INCLUDED_IN_RENT"}:
                skipped_count += 1
                continue

            already_exists = RentInvoice.objects.filter(
                lease=lease,
                billing_month=billing_month_date,
                charge_type=RentInvoice.ChargeType.WATER,
            ).exists()

            if already_exists:
                skipped_count += 1
                continue

            amount_due, units_consumed, reading_id = _resolve_water_amount_and_units(
                lease, billing_month_date
            )

            if skip_zero_amount and amount_due <= Decimal("0.00"):
                skipped_count += 1
                continue

            base_number = f"WTR-{lease.unit.unit_number}-{year}{month:02d}-{lease.id}"
            invoice_number = base_number
            if RentInvoice.objects.filter(invoice_number=invoice_number).exists():
                invoice_number = f"{base_number}-R"

            invoice_kwargs = {
                "lease": lease,
                "billing_month": billing_month_date,
                "charge_type": RentInvoice.ChargeType.WATER,
                "invoice_number": invoice_number,
                "due_date": due_date,
                "amount_due": amount_due,
                "amount_paid": Decimal("0.00"),
                "status": initial_status,
            }

            # Only pass optional fields if RentInvoice actually defines them
            model_fields = {f.name for f in RentInvoice._meta.get_fields()}
            if units_consumed is not None and "units_consumed" in model_fields:
                invoice_kwargs["units_consumed"] = units_consumed
            if reading_id is not None and "meter_reading_id" in model_fields:
                invoice_kwargs["meter_reading_id"] = reading_id

            try:
                invoice = RentInvoice.objects.create(**invoice_kwargs)
                created_invoices.append(invoice)
            except IntegrityError:
                skipped_count += 1

    return {
        "created": len(created_invoices),
        "skipped": skipped_count,
        "invoices": created_invoices,
    }    