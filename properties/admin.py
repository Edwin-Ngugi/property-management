from django.contrib import admin, messages
from django.db.models.deletion import ProtectedError

from .models import (
    Company,
    EquityConfiguration,
    EquityTransactionLog,
    Expense,
    Lease,
    Payment,
    Property,
    PropertyOwner,
    PropertyOwnership,
    PropertyStaffAssignment,
    RentInvoice,
    Tenant,
    Unit,
    VacationRequest,
)


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = ("name", "email", "phone", "created_at")
    search_fields = ("name", "email", "phone")


class UnitInline(admin.TabularInline):
    model = Unit
    extra = 0
    fields = (
        "unit_number",
        "floor",
        "unit_type",
        "monthly_rent",
        "water_electricity_deposit",
        "one_month_deposit",
        "status",
    )


class EquityConfigurationInline(admin.StackedInline):
    model = EquityConfiguration
    extra = 0
    can_delete = False
    fields = (
        "account_number",
        "paybill_number",
        "account_reference_template",
        "environment",
        "callback_url",
        "is_active",
    )


@admin.register(Property)
class PropertyAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "company",
        "city",
        "category",
        "water_billing_mode",
        "water_rate_per_unit",
        "requires_one_month_deposit",
        #"requires_utility_deposit",
        "utility_deposit_amount",
        "created_at",
    )
    list_filter = (
        "company",
        "category",
        "city",
        "water_billing_mode",
        "requires_one_month_deposit",
        #"requires_utility_deposit",
    )
    search_fields = ("name", "city", "address")
    fieldsets = (
        (
            "Property Details",
            {
                "fields": (
                    "company",
                    "name",
                    "image",
                    "address",
                    "city",
                    "category",
                    "description",
                ),
            },
        ),
        (
            "Utilities & Water Billing",
            {
                "fields": (
                    "water_billing_mode",
                    "water_rate_per_unit",
                ),
            },
        ),
        (
            "Move-In Deposit Settings",
            {
                "fields": (
                    "requires_one_month_deposit",
                    "requires_utility_deposit",
                    "utility_deposit_amount",
                ),
            },
        ),
    )
    inlines = [EquityConfigurationInline, UnitInline]


@admin.register(EquityConfiguration)
class EquityConfigurationAdmin(admin.ModelAdmin):
    list_display = (
        "property",
        "account_number",
        "paybill_number",
        "environment",
        "is_active",
        "updated_at",
    )
    list_filter = ("environment", "is_active")
    search_fields = ("property__name", "account_number", "paybill_number", "merchant_code")
    readonly_fields = ("created_at", "updated_at")


@admin.register(EquityTransactionLog)
class EquityTransactionLogAdmin(admin.ModelAdmin):
    list_display = (
        "bank_reference",
        "account_number",
        "bill_reference",
        "amount",
        "channel",
        "status",
        "invoice",
        "payment",
        "created_at",
    )
    list_filter = ("status", "channel", "created_at")
    search_fields = (
        "bank_reference",
        "account_number",
        "bill_reference",
        "payer_name",
        "payer_phone",
        "invoice__invoice_number",
    )
    readonly_fields = (
        "bank_reference",
        "account_number",
        "bill_reference",
        "payer_name",
        "payer_phone",
        "amount",
        "channel",
        "invoice",
        "payment",
        "raw_payload",
        "notes",
        "created_at",
        "processed_at",
    )


@admin.register(Unit)
class UnitAdmin(admin.ModelAdmin):
    list_display = (
        "unit_number",
        "property",
        "unit_type",
        "monthly_rent",
        "water_electricity_deposit",
        "one_month_deposit",
        "status",
    )
    list_editable = (
        "monthly_rent",
        "water_electricity_deposit",
        "one_month_deposit",
        "status",
    )
    list_filter = ("status", "unit_type", "property__company", "property")
    search_fields = (
        "unit_number",
        "property__name",
    )
    fieldsets = (
        (
            "Unit Details",
            {
                "fields": ("property", "unit_number", "floor", "unit_type", "status"),
            },
        ),
        (
            "Rent & Deposits",
            {
                "fields": ("monthly_rent", "water_electricity_deposit", "one_month_deposit"),
            },
        ),
    )

    def delete_queryset(self, request, queryset):
        try:
            super().delete_queryset(request, queryset)
        except ProtectedError:
            self.message_user(
                request,
                "Cannot delete one or more selected units because they are referenced by existing leases or payments.",
                level=messages.ERROR,
            )


@admin.register(PropertyOwner)
class PropertyOwnerAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "company",
        "national_id",
        "created_at",
    )
    search_fields = (
        "user__username",
        "user__first_name",
        "user__last_name",
        "user__email",
        "national_id",
    )


@admin.register(PropertyOwnership)
class PropertyOwnershipAdmin(admin.ModelAdmin):
    list_display = (
        "owner",
        "property",
        "ownership_percentage",
    )
    list_filter = ("property",)


@admin.register(PropertyStaffAssignment)
class PropertyStaffAssignmentAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "property",
        "role",
        "assigned_at",
    )
    list_filter = ("role", "property")
    search_fields = (
        "user__username",
        "user__first_name",
        "user__last_name",
        "property__name",
    )


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = ("user", "company", "active_property", "active_unit_number", "phone")

    def _active_lease(self, obj):
        return (
            obj.leases.select_related("unit__property")
            .filter(status="ACTIVE")
            .order_by("-id")
            .first()
            or obj.leases.select_related("unit__property").order_by("-id").first()
        )

    @admin.display(description="Property")
    def active_property(self, obj):
        lease = self._active_lease(obj)
        if lease and lease.unit and lease.unit.property:
            return lease.unit.property.name
        if obj.unit and obj.unit.property:
            return obj.unit.property.name
        return "-"

    @admin.display(description="Unit Number")
    def active_unit_number(self, obj):
        lease = self._active_lease(obj)
        if lease and lease.unit:
            return lease.unit.unit_number
        if obj.unit:
            return obj.unit.unit_number
        return "-"


@admin.register(Lease)
class LeaseAdmin(admin.ModelAdmin):
    list_display = (
        "tenant",
        "unit",
        "start_date",
        "end_date",
        "monthly_rent",
        "security_deposit",
        "status",
    )
    list_filter = (
        "status",
        "unit__property",
    )
    search_fields = (
        "tenant__user__username",
        "tenant__user__first_name",
        "tenant__user__last_name",
        "unit__unit_number",
        "unit__property__name",
    )


@admin.register(VacationRequest)
class VacationRequestAdmin(admin.ModelAdmin):
    list_display = (
        "tenant",
        "lease",
        "vacate_date",
        "status",
        "created_at",
    )
    list_filter = ("status", "vacate_date")
    search_fields = (
        "tenant__user__username",
        "tenant__user__first_name",
        "tenant__user__last_name",
    )


@admin.register(RentInvoice)
class RentInvoiceAdmin(admin.ModelAdmin):
    list_display = (
        "invoice_number",
        "get_tenant",
        "billing_month",
        "amount_due",
        "amount_paid",
        "status",
        "due_date",
    )
    list_filter = (
        "status",
        "billing_month",
        "due_date",
    )
    search_fields = (
        "invoice_number",
        "lease__tenant__user__username",
        "lease__tenant__user__first_name",
        "lease__tenant__user__last_name",
    )

    def get_tenant(self, obj):
        return (
            obj.lease.tenant.user.get_full_name()
            or obj.lease.tenant.user.username
        )

    get_tenant.short_description = "Tenant"


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "tenant",
        "invoice",
        "amount",
        "method",
        "status",
        "transaction_reference",
        "equity_account_number",
        "payment_date",
    )
    list_filter = (
        "method",
        "status",
        "payment_date",
    )
    search_fields = (
        "transaction_reference",
        "equity_account_number",
        "tenant__user__username",
        "tenant__user__first_name",
        "tenant__user__last_name",
    )
    readonly_fields = (
        "created_at",
        "updated_at",
    )


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "property",
        "category",
        "amount",
        "expense_date",
        "status",
    )
    list_filter = ("status", "category", "property", "expense_date")
    search_fields = ("title", "property__name", "vendor", "reference_number")