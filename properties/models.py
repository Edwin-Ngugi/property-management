import builtins
from datetime import datetime, time
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import Coalesce
from django.utils import timezone

TWO_PLACES = Decimal("0.01")


class Company(models.Model):
    name = models.CharField(max_length=200)
    email = models.EmailField()
    phone = models.CharField(max_length=20)
    address = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class PropertyCategory(models.TextChoices):
    RESIDENTIAL = "RESIDENTIAL", "Residential"
    COMMERCIAL = "COMMERCIAL", "Commercial"
    MIXED_USE = "MIXED_USE", "Mixed Use"
    INDUSTRIAL = "INDUSTRIAL", "Industrial"


class UnitType(models.TextChoices):
    BEDSITTER = "BEDSITTER", "Bedsitter"
    STUDIO = "STUDIO", "Studio"
    SINGLE_ROOM = "SINGLE_ROOM", "Single Room"
    ONE_BEDROOM = "ONE_BEDROOM", "1 Bedroom"
    TWO_BEDROOM = "TWO_BEDROOM", "2 Bedroom"
    THREE_BEDROOM = "THREE_BEDROOM", "3 Bedroom"
    COMMERCIAL_ROOM = "COMMERCIAL_ROOM", "Commercial Room"
    SHOP = "SHOP", "Shop"
    OFFICE = "OFFICE", "Office"
    WAREHOUSE = "WAREHOUSE", "Warehouse"
    OTHER = "OTHER", "Other"


class Property(models.Model):
    class WaterBillingMode(models.TextChoices):
        INCLUDED_IN_RENT = "INCLUDED_IN_RENT", "Included in Rent (Unmetered)"
        SEPARATE_METERED = "SEPARATE_METERED", "Separate Metered Invoice"

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="properties",
    )

    name = models.CharField(max_length=200)
    image = models.ImageField(upload_to="properties/", blank=True, null=True)
    address = models.TextField()
    city = models.CharField(max_length=100)

    category = models.CharField(
        max_length=30,
        choices=PropertyCategory.choices,
        default=PropertyCategory.RESIDENTIAL,
    )

    water_billing_mode = models.CharField(
        max_length=25,
        choices=WaterBillingMode.choices,
        default=WaterBillingMode.INCLUDED_IN_RENT,
        help_text="Whether water is included in rent or billed via separate tenant meter invoices.",
    )

    water_rate_per_unit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Cost per water unit when billed via separate metered invoice.",
    )

    requires_one_month_deposit = models.BooleanField(
        default=True,
        help_text="Require a one-month rent security deposit on move-in.",
    )

    utility_deposit_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Default combined water & electricity deposit amount for units in this property.",
    )

    mri_enabled = models.BooleanField(
        default=True,
        help_text="Track 7.5% KRA Monthly Rental Income (MRI) tax accruals on collected RENT payments.",
    )

    mri_tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        default=Decimal("0.0750"),
        help_text="MRI tax rate as a decimal (e.g. 0.0750 for 7.5%).",
    )

    description = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    @property
    def bills_water_separately(self):
        return self.water_billing_mode == self.WaterBillingMode.SEPARATE_METERED

    def get_unit_types_summary(self):
    grouped = (
        self.units.values("unit_type")
        .annotate(count=models.Count("id"))
        .order_by("-count")
    )
    choices_dict = dict(UnitType.choices)
    return [
        {
            "unit_type": item["unit_type"],
            "label": choices_dict.get(
                item["unit_type"],
                item["unit_type"] or "Unspecified",
            ),
            "count": item["count"],
        }
        for item in grouped
    ]

    @property
    def min_rent(self):
        return self.units.aggregate(min_val=models.Min("monthly_rent"))["min_val"] or Decimal("0.00")

    def get_default_utility_deposit(self, unit=None):
        """Return effective utility deposit, preferring unit override when > 0, else property default."""
        unit_deposit = (
            Decimal(str(getattr(unit, "water_electricity_deposit", Decimal("0.00")) or Decimal("0.00")))
            if unit is not None
            else Decimal("0.00")
        )
        if unit_deposit > Decimal("0.00"):
            return unit_deposit
        if self.utility_deposit_amount > Decimal("0.00"):
            return self.utility_deposit_amount
        return Decimal("0.00")


class EquityConfiguration(models.Model):
    """Equity Bank / Jenga receiving account and webhook configuration for one property."""

    class Environment(models.TextChoices):
        SANDBOX = "SANDBOX", "Sandbox"
        PRODUCTION = "PRODUCTION", "Production"

    property = models.OneToOneField(
        Property,
        on_delete=models.CASCADE,
        related_name="equity_configuration",
    )
    account_number = models.CharField(max_length=64, db_index=True)
    paybill_number = models.CharField(max_length=32, blank=True)
    account_reference_template = models.CharField(
        max_length=64,
        blank=True,
        help_text=(
            "Optional payment reference format per property, e.g. '{unit_number}' "
            "or '{invoice_number}'. Defaults to '{invoice_number}' when blank."
        ),
    )
    merchant_code = models.CharField(max_length=100, blank=True)
    api_key = models.TextField(blank=True)
    consumer_secret = models.TextField(blank=True)
    environment = models.CharField(
        max_length=12,
        choices=Environment.choices,
        default=Environment.SANDBOX,
    )
    callback_url = models.URLField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def build_account_reference(self, invoice):
        unit_number = ""
        if getattr(invoice, "lease_id", None) and getattr(invoice.lease, "unit_id", None):
            unit_number = invoice.lease.unit.unit_number or ""

        template = (self.account_reference_template or "").strip()
        if not template:
            return invoice.invoice_number

        try:
            rendered = template.format(
                unit_number=unit_number,
                invoice_number=invoice.invoice_number,
                property_id=self.property_id,
            ).strip()
        except (KeyError, ValueError, IndexError):
            rendered = invoice.invoice_number

        return rendered[:40] if rendered else invoice.invoice_number

    @builtins.property
    def has_credentials(self):
        return bool(self.account_number and self.merchant_code and self.consumer_secret)

    def __str__(self):
        return f"{self.property.name} - Equity ({self.account_number})"


class Unit(models.Model):

    class Status(models.TextChoices):
        VACANT = "VACANT", "Vacant"
        OCCUPIED = "OCCUPIED", "Occupied"
        MAINTENANCE = "MAINTENANCE", "Maintenance"
        RESERVED = "RESERVED", "Reserved"

    property = models.ForeignKey(
        Property,
        on_delete=models.CASCADE,
        related_name="units",
    )

    unit_number = models.CharField(max_length=50)
    floor = models.CharField(max_length=50, blank=True)

    unit_type = models.CharField(
        max_length=30,
        choices=UnitType.choices,
        default=UnitType.ONE_BEDROOM,
    )

    monthly_rent = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    water_electricity_deposit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    one_month_deposit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.VACANT,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("property", "unit_number")

    def __str__(self):
        return f"{self.property.name} - {self.unit_number}"


class PropertyOwner(models.Model):
    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="property_owners",
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="owner_profile",
    )

    national_id = models.CharField(
        max_length=50,
        blank=True,
    )

    address = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.user.get_full_name() or self.user.username


class PropertyOwnership(models.Model):
    owner = models.ForeignKey(
        PropertyOwner,
        on_delete=models.CASCADE,
        related_name="ownerships",
    )

    property = models.ForeignKey(
        Property,
        on_delete=models.CASCADE,
        related_name="ownerships",
    )

    ownership_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=100,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("owner", "property")

    def __str__(self):
        return f"{self.owner} - {self.property} ({self.ownership_percentage}%)"


class PropertyStaffAssignment(models.Model):

    class AssignmentRole(models.TextChoices):
        PROPERTY_MANAGER = "PROPERTY_MANAGER", "Property Manager"
        CARETAKER = "CARETAKER", "Caretaker"

    property = models.ForeignKey(
        Property,
        on_delete=models.CASCADE,
        related_name="staff_assignments",
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="property_assignments",
    )

    role = models.CharField(
        max_length=30,
        choices=AssignmentRole.choices,
    )

    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("property", "user", "role")

    def __str__(self):
        return f"{self.user} - {self.property} - {self.role}"


class Tenant(models.Model):

    class EmploymentStatus(models.TextChoices):
        EMPLOYED = "EMPLOYED", "Employed"
        SELF_EMPLOYED = "SELF_EMPLOYED", "Self-Employed"
        UNEMPLOYED = "UNEMPLOYED", "Unemployed"
        STUDENT = "STUDENT", "Student"

    class OccupancyStatus(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        VACATED = "VACATED", "Vacated"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tenant_profile",
    )

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="tenants",
    )

    unit = models.ForeignKey(
        Unit,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tenants",
    )

    unit_type = models.CharField(
        max_length=50,
        choices=UnitType.choices,
        blank=True,
        null=True,
    )

    national_id = models.CharField(
        max_length=50,
        unique=True,
    )

    kra_pin = models.CharField(
        max_length=20,
        blank=True,
        default="",
    )

    employment_status = models.CharField(
        max_length=20,
        choices=EmploymentStatus.choices,
        default=EmploymentStatus.EMPLOYED,
    )

    employer_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
    )

    id_document = models.FileField(
        upload_to="tenant_ids/",
        blank=True,
        null=True,
    )

    phone = models.CharField(
        max_length=20,
    )

    next_of_kin_phone = models.CharField(
        max_length=20,
        blank=True,
        default="",
    )

    emergency_contact_name = models.CharField(
        max_length=100,
        blank=True,
    )

    emergency_contact_phone = models.CharField(
        max_length=20,
        blank=True,
    )

    occupancy_status = models.CharField(
        max_length=20,
        choices=OccupancyStatus.choices,
        default=OccupancyStatus.ACTIVE,
        db_index=True,
    )

    vacated_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        unit_str = self.unit.unit_number if self.unit else "N/A"
        status_label = self.get_occupancy_status_display()
        return f"{self.user.get_full_name() or self.user.username} - Unit {unit_str} ({status_label})"

    @property
    def is_vacated(self):
        return self.occupancy_status == self.OccupancyStatus.VACATED

    def mark_as_vacated(self, vacate_date=None):
        """
        Keeps the tenant, leases, invoices, and payments in the database,
        terminates active leases, frees the current unit, and marks the tenant vacated.
        """
        effective_date = vacate_date or timezone.localdate()
        current_unit = self.unit

        active_leases = self.leases.filter(status="ACTIVE")
        for lease in active_leases:
            lease.status = "TERMINATED"
            if lease.end_date and lease.end_date > effective_date:
                lease.end_date = effective_date
            lease.save(update_fields=["status", "end_date", "updated_at"])

        if current_unit and not current_unit.leases.filter(status="ACTIVE").exists():
            current_unit.status = "VACANT"
            current_unit.save(update_fields=["status"])

        self.unit = None
        self.occupancy_status = self.OccupancyStatus.VACATED
        self.vacated_at = timezone.now()
        self.save(update_fields=["unit", "occupancy_status", "vacated_at", "updated_at"])

    def reactivate_for_unit(self, unit, unit_type=None):
        """
        Reuses an existing vacated tenant record when they return to rent another unit,
        preserving all prior lease, invoice, and payment history.
        """
        self.unit = unit
        self.unit_type = unit_type or (unit.unit_type if unit else self.unit_type)
        self.occupancy_status = self.OccupancyStatus.ACTIVE
        self.vacated_at = None
        self.save(update_fields=["unit", "unit_type", "occupancy_status", "vacated_at", "updated_at"])


class Lease(models.Model):

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        EXPIRED = "EXPIRED", "Expired"
        TERMINATED = "TERMINATED", "Terminated"
        PENDING = "PENDING", "Pending"

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="leases",
    )

    unit = models.ForeignKey(
        Unit,
        on_delete=models.CASCADE,
        related_name="leases",
    )

    start_date = models.DateField()
    end_date = models.DateField()

    monthly_rent = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    security_deposit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0,
    )

    service_charge = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Monthly service charge fee allocated to shared services and overheads.",
    )

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        if self.end_date and self.start_date and self.end_date <= self.start_date:
            raise ValidationError("Lease end date must be after the start date.")

        if self.tenant_id and self.unit_id:
            if self.tenant.company_id != self.unit.property.company_id:
                raise ValidationError("Tenant and unit must belong to the same company.")

        if self.status == self.Status.ACTIVE:
            existing = Lease.objects.filter(
                unit=self.unit,
                status=self.Status.ACTIVE,
            ).exclude(pk=self.pk)

            if existing.exists():
                raise ValidationError("This unit already has an active lease.")

            tenant_active_lease = Lease.objects.filter(
                tenant=self.tenant,
                status=self.Status.ACTIVE,
            ).exclude(pk=self.pk)

            if tenant_active_lease.exists():
                raise ValidationError("This tenant already has an active lease.")

    def __str__(self):
        return f"{self.tenant} - {self.unit.property.name} {self.unit.unit_number}"


class VacationRequest(models.Model):

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending Review"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        CANCELLED = "CANCELLED", "Cancelled"

    lease = models.ForeignKey(
        Lease,
        on_delete=models.CASCADE,
        related_name="vacation_requests",
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="vacation_requests",
    )

    vacate_date = models.DateField()
    reason = models.TextField()

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )

    admin_notes = models.TextField(blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        if self.vacate_date and self.vacate_date < timezone.localdate():
            raise ValidationError("The proposed vacate date cannot be in the past.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Vacation Request ({self.status}) - {self.tenant} for {self.vacate_date}"


class RentInvoice(models.Model):

    class Status(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIAL = "PARTIAL", "Partially Paid"
        PAID = "PAID", "Paid"
        OVERDUE = "OVERDUE", "Overdue"
        CANCELLED = "CANCELLED", "Cancelled"

    class ChargeType(models.TextChoices):
        RENT = "RENT", "Monthly Rent"
        WATER = "WATER", "Water Bill"
        SERVICE_CHARGE = "SERVICE_CHARGE", "Service Charge"
        OTHER = "OTHER", "Other"

    lease = models.ForeignKey(
        Lease,
        on_delete=models.CASCADE,
        related_name="invoices",
    )

    charge_type = models.CharField(
        max_length=20,
        choices=ChargeType.choices,
        default=ChargeType.RENT,
        db_index=True,
    )

    invoice_number = models.CharField(
        max_length=50,
        unique=True,
    )

    billing_month = models.DateField(
        help_text="Use the first day of the billing month.",
    )

    due_date = models.DateField()

    previous_reading = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    current_reading = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    amount_due = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    amount_paid = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0,
    )

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.UNPAID,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-billing_month"]
        constraints = [
            models.UniqueConstraint(
                fields=["lease", "billing_month", "charge_type"],
                name="unique_invoice_per_lease_month_charge_type",
            )
        ]

    @property
    def tenant(self):
        return self.lease.tenant

    @property
    def unit(self):
        return self.lease.unit

    @property
    def property_obj(self):
        return self.lease.unit.property

    @property
    def company(self):
        return self.lease.unit.property.company

    @property
    def amount(self):
        return self.amount_due

    @property
    def balance(self):
        balance = self.amount_due - self.amount_paid
        return max(balance, Decimal("0.00"))

    @property
    def units_consumed(self):
        if self.previous_reading is not None and self.current_reading is not None:
            return max(self.current_reading - self.previous_reading, Decimal("0.00"))
        return None

    @property
    def is_water_invoice(self):
        return self.charge_type == self.ChargeType.WATER

    @property
    def is_service_charge(self):
        return self.charge_type == self.ChargeType.SERVICE_CHARGE

    @property
    def is_fully_paid(self):
        return self.amount_paid >= self.amount_due

    @property
    def is_partially_paid(self):
        return 0 < self.amount_paid < self.amount_due

    @property
    def is_overdue(self):
        if self.status in {self.Status.PAID, self.Status.CANCELLED}:
            return False

        return self.due_date < timezone.localdate() and self.balance > 0

    def get_equity_account_reference(self):
        equity_config = getattr(self.property_obj, "equity_configuration", None)
        if equity_config is not None:
            return equity_config.build_account_reference(self)
        return self.invoice_number

    def update_status(self):
        if self.status == self.Status.CANCELLED:
            return

        if self.amount_paid >= self.amount_due:
            self.status = self.Status.PAID
        elif self.amount_paid > 0:
            self.status = self.Status.PARTIAL
        elif self.due_date < timezone.localdate():
            self.status = self.Status.OVERDUE
        else:
            self.status = self.Status.UNPAID

        self.save(
            update_fields=[
                "amount_paid",
                "status",
                "updated_at",
            ]
        )

    @property
    def transaction_code(self):
        payment = self.payments.filter(
            status__in=[Payment.Status.COMPLETED, Payment.Status.PARTIAL]
        ).last()

        if payment:
            return payment.transaction_reference or f"PAY-{payment.id}"
        return "NO-TRANSACTION"

    def save(self, *args, **kwargs):
        if self.amount_due < 0:
            raise ValidationError("Invoice amount cannot be negative.")

        if self.amount_paid < 0:
            raise ValidationError("Amount paid cannot be negative.")

        if self.amount_paid > self.amount_due:
            raise ValidationError("Amount paid cannot exceed the invoice amount.")

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.invoice_number} ({self.get_charge_type_display()}) - {self.lease.tenant}"


class Payment(models.Model):

    class Method(models.TextChoices):
        EQUITY = "EQUITY", "Equity Bank"
        BANK = "BANK", "Bank Transfer"
        CASH = "CASH", "Cash"
        OTHER = "OTHER", "Other"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"
        REVERSED = "REVERSED", "Reversed"

    invoice = models.ForeignKey(
        RentInvoice,
        on_delete=models.PROTECT,
        related_name="payments",
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name="payments",
    )

    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    method = models.CharField(
        max_length=20,
        choices=Method.choices,
        default=Method.EQUITY,
    )

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )

    transaction_reference = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
    )

    external_request_id = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
    )

    equity_account_number = models.CharField(
        max_length=64,
        blank=True,
    )

    phone_number = models.CharField(
        max_length=20,
        blank=True,
    )

    payment_date = models.DateTimeField(
        null=True,
        blank=True,
    )

    notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        if self.amount <= 0:
            raise ValidationError("Payment amount must be greater than zero.")

        if self.invoice_id and self.tenant_id:
            if self.invoice.lease.tenant_id != self.tenant_id:
                raise ValidationError("The selected tenant does not belong to this invoice.")

        if self.status != self.Status.COMPLETED:
            return

        existing_payments = Payment.objects.filter(
            invoice=self.invoice,
            status=self.Status.COMPLETED,
        ).exclude(pk=self.pk)

        already_paid = (
            existing_payments.aggregate(
                total=models.Sum("amount")
            )["total"]
            or Decimal("0.00")
        )

        remaining_balance = self.invoice.amount_due - already_paid

        if self.amount > remaining_balance:
            raise ValidationError(
                f"Payment cannot exceed the remaining balance of KSh {remaining_balance}."
            )

    def _effective_period_month(self):
        dt = self.payment_date or self.created_at or timezone.now()
        if timezone.is_aware(dt):
            dt = timezone.localtime(dt)
        return dt.date().replace(day=1)

    def save(self, *args, **kwargs):
        previous_period = None
        previous_property = None
        if self.pk:
            old = (
                Payment.objects.select_related("invoice__lease__unit__property")
                .filter(pk=self.pk)
                .first()
            )
            if old:
                previous_period = old._effective_period_month()
                previous_property = old.invoice.lease.unit.property

        self.full_clean()
        super().save(*args, **kwargs)
        self.update_invoice()

        current_property = self.invoice.lease.unit.property
        current_period = self._effective_period_month()
        sync_property_mri_obligation(current_property, current_period)

        if previous_property and previous_period and (
            previous_property.pk != current_property.pk or previous_period != current_period
        ):
            sync_property_mri_obligation(previous_property, previous_period)

    def update_invoice(self):
        total_paid = (
            Payment.objects.filter(
                invoice=self.invoice,
                status=self.Status.COMPLETED,
            ).aggregate(
                total=models.Sum("amount")
            )["total"]
            or Decimal("0.00")
        )

        self.invoice.amount_paid = total_paid
        self.invoice.update_status()

    def delete(self, *args, **kwargs):
        invoice = self.invoice
        prop = invoice.lease.unit.property
        period = self._effective_period_month()
        super().delete(*args, **kwargs)

        total_paid = (
            Payment.objects.filter(
                invoice=invoice,
                status=Payment.Status.COMPLETED,
            ).aggregate(
                total=models.Sum("amount")
            )["total"]
            or Decimal("0.00")
        )
        invoice.amount_paid = total_paid
        invoice.update_status()
        sync_property_mri_obligation(prop, period)

    def __str__(self):
        return f"{self.invoice.invoice_number} - {self.amount} - {self.tenant} - {self.status}"


class TaxObligation(models.Model):
    """Tracks KRA MRI tax accruals and remittances separately from operating expenses and tenant receipts."""

    class Status(models.TextChoices):
        ACCRUED = "ACCRUED", "Accrued"
        REMITTED = "REMITTED", "Remitted"

    property = models.ForeignKey(
        Property,
        on_delete=models.CASCADE,
        related_name="tax_obligations",
    )
    period_month = models.DateField(
        help_text="First day of the rent collection period, e.g. 2026-12-01.",
    )
    gross_rent_collected = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        default=Decimal("0.0750"),
    )
    tax_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACCRUED,
        db_index=True,
    )
    prn_number = models.CharField(max_length=100, blank=True)
    remitted_at = models.DateTimeField(null=True, blank=True)
    notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-period_month", "property__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["property", "period_month"],
                name="unique_tax_obligation_per_property_month",
            )
        ]

    @builtins.property
    def net_rent_after_tax(self):
        return max(self.gross_rent_collected - self.tax_amount, Decimal("0.00"))

    def __str__(self):
        return f"{self.property.name} - {self.period_month:%Y-%m} ({self.status}: KSh {self.tax_amount:,.2f})"


def _month_bounds(period_month):
    start_date = period_month.replace(day=1)
    if start_date.month == 12:
        next_date = start_date.replace(year=start_date.year + 1, month=1, day=1)
    else:
        next_date = start_date.replace(month=start_date.month + 1, day=1)

    start_dt = datetime.combine(start_date, time.min)
    end_dt = datetime.combine(next_date, time.min)
    if timezone.is_aware(timezone.now()):
        tz = timezone.get_current_timezone()
        start_dt = timezone.make_aware(start_dt, tz)
        end_dt = timezone.make_aware(end_dt, tz)
    return start_date, start_dt, end_dt


def sync_property_mri_obligation(prop, period_month):
    """Idempotently recalculates a property's monthly MRI accrual from COMPLETED RENT payments."""
    if not prop or not getattr(prop, "mri_enabled", True):
        return None

    period_start, start_dt, end_dt = _month_bounds(period_month)

    rent_payments = (
        Payment.objects.filter(
            status=Payment.Status.COMPLETED,
            invoice__charge_type=RentInvoice.ChargeType.RENT,
            invoice__lease__unit__property=prop,
        )
        .annotate(effective_dt=Coalesce("payment_date", "created_at"))
        .filter(effective_dt__gte=start_dt, effective_dt__lt=end_dt)
    )

    gross_rent = rent_payments.aggregate(total=models.Sum("amount"))["total"] or Decimal("0.00")
    rate = Decimal(str(prop.mri_tax_rate or "0.0750"))
    tax_due = (gross_rent * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    obligation, _ = TaxObligation.objects.get_or_create(
        property=prop,
        period_month=period_start,
        defaults={
            "gross_rent_collected": gross_rent,
            "tax_rate": rate,
            "tax_amount": tax_due,
        },
    )
    obligation.gross_rent_collected = gross_rent
    obligation.tax_rate = rate
    obligation.tax_amount = tax_due
    obligation.save(update_fields=["gross_rent_collected", "tax_rate", "tax_amount", "updated_at"])
    return obligation


class EquityTransactionLog(models.Model):
    """Idempotent audit log of incoming Equity Bank / Jenga payment callbacks."""

    class Status(models.TextChoices):
        RECEIVED = "RECEIVED", "Received"
        RECONCILED = "RECONCILED", "Reconciled"
        UNMATCHED = "UNMATCHED", "Unmatched"
        FAILED = "FAILED", "Failed"

    bank_reference = models.CharField(max_length=128, unique=True)
    account_number = models.CharField(max_length=64, blank=True, db_index=True)
    bill_reference = models.CharField(max_length=128, blank=True, db_index=True)
    payer_name = models.CharField(max_length=255, blank=True)
    payer_phone = models.CharField(max_length=32, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    channel = models.CharField(max_length=64, blank=True, default="EQUITY")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RECEIVED,
    )
    invoice = models.ForeignKey(
        RentInvoice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="equity_transaction_logs",
    )
    payment = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="equity_transaction_logs",
    )
    raw_payload = models.JSONField(default=dict)
    notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.bank_reference} ({self.amount}) - {self.status}"


class Receipt(models.Model):
    """Official receipt issued when a payment settles an invoice to PAID."""

    receipt_number = models.CharField(max_length=50, unique=True, db_index=True)
    invoice = models.OneToOneField(
        RentInvoice,
        on_delete=models.PROTECT,
        related_name="receipt",
    )
    payment = models.OneToOneField(
        Payment,
        on_delete=models.PROTECT,
        related_name="receipt",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name="receipts",
    )
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2)
    invoice_total = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method = models.CharField(max_length=20, choices=Payment.Method.choices)
    transaction_reference = models.CharField(max_length=100, blank=True)
    issued_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_at", "-id"]

    def __str__(self):
        return f"{self.receipt_number} - {self.invoice.invoice_number}"


def issue_receipt_for_paid_invoice(payment, invoice):
    """
    Idempotently creates a Receipt once a COMPLETED payment brings `invoice` to PAID.
    Safe to call from webhooks, admin/API actions, or invoice status updates.
    """
    if not payment or not invoice:
        return None
    if payment.status != Payment.Status.COMPLETED:
        return None
    if invoice.status != RentInvoice.Status.PAID:
        return None

    with transaction.atomic():
        locked_invoice = RentInvoice.objects.select_for_update().select_related("lease__tenant").get(pk=invoice.pk)
        if locked_invoice.status != RentInvoice.Status.PAID:
            return None

        existing = Receipt.objects.select_related("invoice", "payment", "tenant").filter(invoice=locked_invoice).first()
        if existing:
            return existing

        last_receipt = Receipt.objects.select_for_update().order_by("-id").first()
        next_num = 1 if last_receipt is None else last_receipt.id + 1
        receipt_number = f"RCT-{next_num:06d}"
        while Receipt.objects.filter(receipt_number=receipt_number).exists():
            next_num += 1
            receipt_number = f"RCT-{next_num:06d}"

        receipt, _ = Receipt.objects.get_or_create(
            invoice=locked_invoice,
            defaults={
                "receipt_number": receipt_number,
                "payment": payment,
                "tenant": locked_invoice.lease.tenant,
                "amount_paid": locked_invoice.amount_paid,
                "invoice_total": locked_invoice.amount_due,
                "payment_method": payment.method,
                "transaction_reference": payment.transaction_reference or f"PAY-{payment.id}",
                "issued_at": payment.payment_date or timezone.now(),
            },
        )
        return receipt


class Expense(models.Model):

    class Category(models.TextChoices):
        REPAIRS = "REPAIRS", "General & Common Repairs"
        MAINTENANCE = "MAINTENANCE", "Routine Maintenance & Services"
        GARBAGE = "GARBAGE", "Garbage & Waste"
        SECURITY = "SECURITY", "Security"
        STAFF = "STAFF", "Staff & Caretaker (Incl. Cleaning)"
        OVERHEADS = "OVERHEADS", "Overheads"
        TENANT_DAMAGE = "TENANT_DAMAGE", "Tenant Damage (Deposit)"
        TAXES = "TAXES", "Taxes & Statutory"
        INSURANCE = "INSURANCE", "Insurance"
        MANAGEMENT = "MANAGEMENT", "Management & Legal"
        MARKETING = "MARKETING", "Marketing"
        OTHER = "OTHER", "Other"

    class FundingSource(models.TextChoices):
        OPERATING_RENT = "OPERATING_RENT", "Rent Revenue (Operating)"
        DEPOSIT = "DEPOSIT", "Security Deposit Deduction (Move-out Only)"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PAID = "PAID", "Paid"
        CANCELLED = "CANCELLED", "Cancelled"

    property = models.ForeignKey(
        Property,
        on_delete=models.CASCADE,
        related_name="expenses",
    )

    unit = models.ForeignKey(
        Unit,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expenses",
        help_text="Optional unit when the repair or expense applies to a specific unit.",
    )

    related_lease = models.ForeignKey(
        Lease,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="charged_expenses",
        help_text="Vacating tenant lease to charge when deducting move-out damage from a security deposit.",
    )

    funding_source = models.CharField(
        max_length=20,
        choices=FundingSource.choices,
        default=FundingSource.OPERATING_RENT,
        db_index=True,
    )

    title = models.CharField(
        max_length=200,
        blank=True,
    )

    category = models.CharField(
        max_length=30,
        choices=Category.choices,
        default=Category.OTHER,
    )

    description = models.TextField(blank=True)

    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    expense_date = models.DateField()

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )

    vendor = models.CharField(
        max_length=200,
        blank=True,
    )

    reference_number = models.CharField(
        max_length=100,
        blank=True,
    )

    notes = models.TextField(blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recorded_property_expenses",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-expense_date", "-created_at"]

    def resolve_default_funding_source(self):
        if self.category == self.Category.TENANT_DAMAGE:
            return self.FundingSource.DEPOSIT
        return self.FundingSource.OPERATING_RENT

    @builtins.property
    def is_deposit_funded(self):
        return self.funding_source == self.FundingSource.DEPOSIT

    @builtins.property
    def is_rent_revenue_funded(self):
        return self.funding_source == self.FundingSource.OPERATING_RENT

    def clean(self):
        if self.amount is not None and self.amount <= 0:
            raise ValidationError("Expense amount must be greater than zero.")

        if self.funding_source == self.FundingSource.DEPOSIT:
            if not self.related_lease_id:
                raise ValidationError(
                    "Please select the related tenant lease for move-out deposit deductions."
                )
            if self.related_lease.status == Lease.Status.ACTIVE:
                raise ValidationError(
                    "Security deposit can only be deducted at move-out (when the lease is terminated or expired). "
                    "Active tenants handle unit repairs independently."
                )

        if self.related_lease_id and self.property_id:
            lease_prop_id = getattr(self.related_lease.unit, "property_id", None)
            if lease_prop_id and lease_prop_id != self.property_id:
                raise ValidationError(
                    "Related lease must belong to the same property as this expense."
                )

        if self.unit_id and self.property_id and self.unit.property_id != self.property_id:
            raise ValidationError(
                "Selected unit must belong to the same property as this expense."
            )

    def save(self, *args, **kwargs):
        if not self.funding_source or (
            self._state.adding and self.funding_source == self.FundingSource.OPERATING_RENT
        ):
            self.funding_source = self.resolve_default_funding_source()

        if self.related_lease_id and not self.unit_id:
            self.unit = self.related_lease.unit

        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        display_name = self.title if self.title else self.category
        return f"{self.property.name} - {display_name} - KSh {self.amount:,.2f}"