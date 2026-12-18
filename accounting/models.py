from django.conf import settings
from django.db import models
from django.utils import timezone

from properties.models import Property


class EmployeeExpense(models.Model):
    CATEGORY_CHOICES = [
        ("SALARY", "Salary / Wages"),
        ("ALLOWANCE", "Allowance (Transport / Airtime / Meals)"),
        ("REIMBURSEMENT", "Expense Reimbursement"),
        ("MAINTENANCE_ADVANCE", "Site / Maintenance Advance"),
        ("OTHER", "Other Staff Expense"),
    ]

    METHOD_CHOICES = [
        ("MPESA", "M-Pesa"),
        ("BANK", "Bank Transfer"),
        ("CASH", "Cash"),
        ("OTHER", "Other"),
    ]

    STATUS_CHOICES = [
        ("PAID", "Paid"),
        ("PENDING", "Pending Approval / Payout"),
    ]

    reference = models.CharField(max_length=50, unique=True, blank=True)
    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="allocated_expenses",
    )
    property = models.ForeignKey(
        Property,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="employee_expenses",
        help_text="Leave blank for general company-wide overhead.",
    )
    category = models.CharField(max_length=30, choices=CATEGORY_CHOICES, default="SALARY")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default="MPESA")
    transaction_code = models.CharField(max_length=80, blank=True)
    payment_date = models.DateField(default=timezone.localdate)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PAID")
    notes = models.TextField(blank=True)
    allocated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recorded_expenses",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-payment_date", "-id"]

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        super().save(*args, **kwargs)
        if is_new and not self.reference:
            self.reference = f"EXP-{self.payment_date.strftime('%Y%m')}-{self.pk:04d}"
            super().save(update_fields=["reference"])

    def __str__(self):
        return f"{self.reference} - {self.employee} (KSh {self.amount})"