from datetime import date, datetime, timedelta
import csv
from decimal import Decimal, InvalidOperation
import io
import json

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.db import IntegrityError, transaction
from collections import Counter
from django.core.paginator import Paginator
from .reminders import send_arrears_reminder_view
from django.db.models import (
    Case,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    Prefetch,
    Q,
    Sum,
    Value,
    When,
)
from django.views.decorators.http import require_POST
from django.db.models.functions import Coalesce
from django.http import FileResponse, HttpResponse
from django.middleware.csrf import rotate_token
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.generic import TemplateView

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import (
    HRFlowable,
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from properties.models import (
    EquityTransactionLog,
    Expense,
    Lease,
    Payment,
    Property,
    RentInvoice,
    TaxObligation,
    Tenant,
    Unit,
    UnitType,
    VacationRequest,
    issue_receipt_for_paid_invoice,
    sync_property_mri_obligation,
)
from properties.receipt_notifications import notify_tenant_payment_and_receipt
from properties.services import generate_monthly_invoices
from tenants.models import MaintenanceRequest
from .access import (
    MANAGEMENT_ROLES,
    is_management_user,
    management_access_required,
)
from .forms import BulkInvoiceGenerationForm, SingleInvoiceForm
from .models import Notification
from .reports.financial_reports import generate_financial_report

try:
    from weasyprint import HTML
    WEASYPRINT_AVAILABLE = True
except ImportError:
    WEASYPRINT_AVAILABLE = False


# =========================================================
# MANAGEMENT ACCESS MIXIN & DASHBOARD CLASS
# =========================================================


class ManagementRequiredMixin(UserPassesTestMixin):
    """Ensures only Management/Company Staff can access management views."""
    login_url = "management-login"

    def test_func(self):
        return is_management_user(self.request.user)

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return redirect(self.login_url)

        logout(self.request)
        messages.error(self.request, "Access denied. Management credentials required.")
        return redirect(self.login_url)


class ManagementDashboardView(LoginRequiredMixin, ManagementRequiredMixin, TemplateView):
    template_name = "management/dashboard.html"
    login_url = "management-login"


# =========================================================
# AUTHENTICATION VIEWS
# =========================================================


@ensure_csrf_cookie
def management_login_view(request):
    if request.user.is_authenticated:
        if is_management_user(request.user):
            return redirect("management-dashboard")
        logout(request)
        messages.warning(request, "Your account lacks management permissions.")

    session_expired = request.GET.get("expired") == "1"

    if request.method == "POST":
        username_input = (request.POST.get("username") or "").strip()
        password_input = request.POST.get("password") or ""

        user = authenticate(request, username=username_input, password=password_input)

        if user is not None:
            if is_management_user(user):
                login(request, user)
                rotate_token(request)

                if not request.POST.get("remember_me"):
                    request.session.set_expiry(0)

                next_url = request.GET.get("next")
                if next_url and next_url.startswith("/"):
                    return redirect(next_url)
                return redirect("management-dashboard")

            messages.error(request, "Access restricted to management personnel only.")
        else:
            messages.error(
                request,
                "Invalid credentials. Please check your username and password.",
            )

        return render(
            request,
            "management/login.html",
            {"session_expired": False},
        )

    storage = get_messages(request)
    for _ in storage:
        pass

    return render(
        request,
        "management/login.html",
        {"session_expired": session_expired},
    )


def management_logout_view(request):
    logout(request)
    return redirect("management-login")


# =========================================================
# QUERYSET SCOPING
# =========================================================


def get_company(request):
    return getattr(request.user, "company", None)


def get_accessible_properties(request):
    user = request.user
    company = get_company(request)

    if not company:
        return Property.objects.none()

    properties = Property.objects.filter(company=company)
    role = str(getattr(user, "role", "")).upper()

    if role in {"ADMIN", "COMPANY_ADMIN", "ACCOUNTANT"} or user.is_staff or user.is_superuser:
        return properties

    if role in {"MANAGER", "PROPERTY_MANAGER", "CARETAKER", "STAFF"}:
        return properties.filter(staff_assignments__user=user).distinct()

    return Property.objects.none()


def _date_lookup_prefix(model_cls, field_name):
    """Return field_name or field_name__date depending on DateField vs DateTimeField."""
    try:
        field = model_cls._meta.get_field(field_name)
        internal_type = field.get_internal_type()
        if internal_type == "DateTimeField":
            return f"{field_name}__date"
    except Exception:
        pass
    return field_name


# =========================================================
# DASHBOARD
# =========================================================


@management_access_required
def management_dashboard(request):
    """
    Main Maskani Pro management dashboard.
    Focuses on aggregate business performance metrics, optional property filtering,
    and occupancy rate analytics.
    """
    user = request.user
    company = getattr(user, "company", None)
    accessible_properties = get_accessible_properties(request).order_by("name")

    selected_property_id = (request.GET.get("property") or "").strip()
    selected_property = None
    if selected_property_id.isdigit():
        selected_property = accessible_properties.filter(pk=int(selected_property_id)).first()

    scoped_properties = (
        accessible_properties.filter(pk=selected_property.pk)
        if selected_property
        else accessible_properties
    )

    if company is None or not accessible_properties.exists():
        context = {
            "properties": accessible_properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "rental_income": Decimal("0.00"),
            "outstanding_rent": Decimal("0.00"),
            "collection_rate": Decimal("0.00"),
            "expected_rent": Decimal("0.00"),
            "overdue_amount": Decimal("0.00"),
            "total_expenses": Decimal("0.00"),
            "net_income": Decimal("0.00"),
            "net_operating_income": Decimal("0.00"),
            "noi": Decimal("0.00"),
            "pending_payment_count": 0,
            "monthly_labels": [],
            "monthly_income": [],
            "occupancy_rate": Decimal("0.00"),
            "occupied_units": 0,
            "total_units": 0,
            "vacant_units": 0,
            "occupancy_labels": [],
            "occupancy_rates": [],
            "overdue_invoice_count": 0,
            "partial_invoice_count": 0,
            "recent_payments": [],
        }
        return render(request, "management/dashboard.html", context)

    invoices = RentInvoice.objects.filter(lease__unit__property__in=scoped_properties)
    leases = Lease.objects.filter(unit__property__in=scoped_properties)
    payments = Payment.objects.filter(
        invoice__lease__unit__property__in=scoped_properties,
        status=Payment.Status.COMPLETED if hasattr(Payment, "Status") else "COMPLETED",
    )
    expenses = Expense.objects.filter(property__in=scoped_properties)
    units_qs = Unit.objects.filter(property__in=scoped_properties)

    today = timezone.localdate()

    rental_income = payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    total_expenses = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    net_income = rental_income - total_expenses

    expected_rent = (
        leases.filter(status=Lease.Status.ACTIVE).aggregate(total=Sum("monthly_rent"))["total"]
        or Decimal("0.00")
    )

    balance_expr = ExpressionWrapper(
        F("amount_due") - Coalesce(F("amount_paid"), Decimal("0.00")),
        output_field=DecimalField(),
    )

    outstanding_rent = (
        invoices.annotate(balance=balance_expr)
        .filter(balance__gt=0)
        .aggregate(total=Sum("balance"))["total"]
        or Decimal("0.00")
    )

    total_due = invoices.aggregate(total=Sum("amount_due"))["total"] or Decimal("0.00")
    collection_rate = (
        min((rental_income / total_due) * Decimal("100"), Decimal("100.00"))
        if total_due > Decimal("0.00")
        else Decimal("0.00")
    )

    overdue_invoices = invoices.filter(
        Q(status=RentInvoice.Status.OVERDUE)
        | Q(
            due_date__lt=today,
            status__in=[RentInvoice.Status.UNPAID, RentInvoice.Status.PARTIAL],
        )
    )

    overdue_amount = (
        overdue_invoices.annotate(balance=balance_expr)
        .filter(balance__gt=0)
        .aggregate(total=Sum("balance"))["total"]
        or Decimal("0.00")
    )

    overdue_invoice_count = overdue_invoices.count()
    partial_invoice_count = invoices.filter(status=RentInvoice.Status.PARTIAL).count()
    pending_payment_count = Payment.objects.filter(
        invoice__lease__unit__property__in=scoped_properties,
        status="PENDING",
    ).count()

    recent_payments = payments.select_related(
        "invoice__lease__tenant__user",
        "invoice__lease__unit__property",
    ).order_by("-id")[:6]

    total_units = units_qs.count()
    occupied_units = (
        leases.filter(status=Lease.Status.ACTIVE).values("unit_id").distinct().count()
    )
    vacant_units = max(total_units - occupied_units, 0)
    occupancy_rate = (
        min((Decimal(occupied_units) / Decimal(total_units)) * Decimal("100"), Decimal("100.00"))
        if total_units > 0
        else Decimal("0.00")
    )

    first_month = today.replace(day=1)
    months = []
    current = first_month
    for _ in range(6):
        months.append(current)
        if current.month == 1:
            current = current.replace(year=current.year - 1, month=12)
        else:
            current = current.replace(month=current.month - 1)
    months.reverse()

    monthly_labels = []
    monthly_income = []
    occupancy_rates = []
    lease_records = list(leases.values("unit_id", "start_date", "end_date"))

    for month in months:
        if month.month == 12:
            next_month = month.replace(year=month.year + 1, month=1, day=1)
        else:
            next_month = month.replace(month=month.month + 1, day=1)

        month_income = (
            payments.filter(
                payment_date__year=month.year,
                payment_date__month=month.month,
            ).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        monthly_labels.append(month.strftime("%b"))
        monthly_income.append(float(month_income))

        occ_unit_ids = {
            ls["unit_id"]
            for ls in lease_records
            if ls["unit_id"]
            and ls["start_date"]
            and ls["start_date"] < next_month
            and (ls["end_date"] is None or ls["end_date"] >= month)
        }
        month_occ = (
            min((len(occ_unit_ids) / total_units) * 100.0, 100.0)
            if total_units > 0
            else 0.0
        )
        occupancy_rates.append(round(month_occ, 1))

    context = {
        "properties": accessible_properties,
        "selected_property": selected_property,
        "selected_property_id": selected_property_id,
        "rental_income": rental_income,
        "total_expenses": total_expenses,
        "net_income": net_income,
        "net_operating_income": net_income,
        "noi": net_income,
        "outstanding_rent": outstanding_rent,
        "collection_rate": round(collection_rate, 2),
        "expected_rent": expected_rent,
        "overdue_amount": overdue_amount,
        "pending_payment_count": pending_payment_count,
        "overdue_invoice_count": overdue_invoice_count,
        "partial_invoice_count": partial_invoice_count,
        "monthly_labels": monthly_labels,
        "monthly_income": monthly_income,
        "occupancy_rate": round(occupancy_rate, 2),
        "occupied_units": occupied_units,
        "total_units": total_units,
        "vacant_units": vacant_units,
        "occupancy_labels": monthly_labels,
        "occupancy_rates": occupancy_rates,
        "recent_payments": recent_payments,
    }
    return render(request, "management/dashboard.html", context)


# =========================================================
# PROPERTIES & UNITS
# =========================================================


from decimal import Decimal
from django.db.models import Count, Q
from django.shortcuts import render


@management_access_required
def management_properties(request):
    search_query = (request.GET.get("search") or "").strip()

    properties_qs = (
        get_accessible_properties(request)
        .annotate(unit_count=Count("units", distinct=True))
        .prefetch_related("units")
        .order_by("name")
    )

    if search_query:
        properties_qs = properties_qs.filter(
            Q(name__icontains=search_query)
            | Q(city__icontains=search_query)
            | Q(address__icontains=search_query)
        )

    unit_type_choices = dict(UnitType.choices)
    properties = list(properties_qs)
    total_potential_income = Decimal("0.00")

    for prop in properties:
        units = list(prop.units.all())
        rents = [
            u.monthly_rent
            for u in units
            if getattr(u, "monthly_rent", None) is not None
        ]
        prop.display_min_rent = min(rents) if rents else None
        total_potential_income += sum(rents, Decimal("0.00"))

        counts = {}
        for u in units:
            code = getattr(u, "unit_type", None) or "OTHER"
            counts[code] = counts.get(code, 0) + 1

        prop.unit_types_summary_data = [
            {
                "unit_type": code,
                "label": unit_type_choices.get(
                    code, str(code).replace("_", " ").title()
                ),
                "count": count,
            }
            for code, count in sorted(
                counts.items(), key=lambda item: item[1], reverse=True
            )
        ]

    return render(
        request,
        "management/property_list.html",
        {
            "properties": properties,
            "total_properties": len(properties),
            "total_potential_income": total_potential_income,
            "search_query": search_query,
        },
    )


@management_access_required
def property_detail(request, pk):
    properties = get_accessible_properties(request)
    property_obj = get_object_or_404(properties, pk=pk)
    units = property_obj.units.order_by("unit_number")

    invoices = (
        RentInvoice.objects.filter(lease__unit__property=property_obj)
        .select_related("lease__tenant__user", "lease__unit", "lease__unit__property")
        .order_by("-billing_month", "-created_at")
    )

    unit_type_counts = (
        units.values("unit_type")
        .annotate(count=Count("id"))
        .order_by("unit_type")
    )
    display_map = (
        dict(Unit.UnitType.choices)
        if hasattr(Unit, "UnitType") and hasattr(Unit.UnitType, "choices")
        else {}
    )
    type_summary = [
        {
            "label": display_map.get(
                item["unit_type"],
                str(item["unit_type"]).replace("_", " ").title() if item["unit_type"] else "Standard",
            ),
            "count": item["count"],
        }
        for item in unit_type_counts
    ]

    return render(
        request,
        "management/property_detail.html",
        {
            "property": property_obj,
            "units": units,
            "invoices": invoices,
            "type_summary": type_summary,
        },
    )


@management_access_required
def management_units(request):
    properties = get_accessible_properties(request)
    units = (
        Unit.objects.filter(property__in=properties)
        .select_related("property")
        .order_by("property__name", "unit_number")
    )
    return render(request, "management/units.html", {"units": units})


# =========================================================
# TENANTS & VACATED RECORDS
# =========================================================


def _build_tenant_queryset(properties, company):
    invoice_balance_expr = ExpressionWrapper(
        F("leases__invoices__amount_due")
        - Coalesce(
            F("leases__invoices__amount_paid"),
            Value(Decimal("0.00")),
            output_field=DecimalField(),
        ),
        output_field=DecimalField(),
    )

    scope_filter = Q(leases__unit__property__in=properties) | Q(unit__property__in=properties)
    if company is not None:
        scope_filter = scope_filter | Q(company=company)

    return (
        Tenant.objects.filter(scope_filter)
        .select_related("user", "company", "unit", "unit__property")
        .prefetch_related(
            Prefetch(
                "leases",
                queryset=Lease.objects.select_related("unit", "unit__property").order_by(
                    "-start_date", "-id"
                ),
            ),
            "leases__invoices",
        )
        .annotate(
            calculated_balance=Coalesce(
                Sum(
                    invoice_balance_expr,
                    filter=Q(
                        leases__invoices__status__in=[
                            RentInvoice.Status.UNPAID,
                            RentInvoice.Status.PARTIAL,
                            RentInvoice.Status.OVERDUE,
                        ]
                    ),
                ),
                Value(Decimal("0.00")),
                output_field=DecimalField(),
            )
        )
        .distinct()
    )


@management_access_required
def management_tenants(request):
    properties = get_accessible_properties(request)
    company = get_company(request)
    base_tenants = _build_tenant_queryset(properties, company)

    search_query = request.GET.get("search", "").strip()
    selected_property = request.GET.get("property", "")
    selected_balance = request.GET.get("balance_status", "")
    selected_occupancy = request.GET.get("occupancy", "all").strip().upper()

    filtered_qs = base_tenants

    if search_query:
        filtered_qs = filtered_qs.filter(
            Q(user__first_name__icontains=search_query)
            | Q(user__last_name__icontains=search_query)
            | Q(user__username__icontains=search_query)
            | Q(user__email__icontains=search_query)
            | Q(phone__icontains=search_query)
            | Q(next_of_kin_phone__icontains=search_query)
            | Q(national_id__icontains=search_query)
            | Q(kra_pin__icontains=search_query)
            | Q(employer_name__icontains=search_query)
            | Q(leases__unit__unit_number__icontains=search_query)
            | Q(unit__unit_number__icontains=search_query)
        ).distinct()

    if selected_property:
        filtered_qs = filtered_qs.filter(
            Q(leases__unit__property_id=selected_property)
            | Q(unit__property_id=selected_property)
        ).distinct()

    if selected_balance == "has_balance":
        filtered_qs = filtered_qs.filter(calculated_balance__gt=0)
    elif selected_balance == "clear":
        filtered_qs = filtered_qs.filter(calculated_balance__lte=0)

    vacated_qs = filtered_qs.filter(
        Q(occupancy_status=Tenant.OccupancyStatus.VACATED)
        | Q(vacated_at__isnull=False)
    ).order_by("-vacated_at", "-updated_at")

    if selected_occupancy == Tenant.OccupancyStatus.VACATED:
        tenants_display = vacated_qs
    elif selected_occupancy == Tenant.OccupancyStatus.ACTIVE:
        tenants_display = filtered_qs.exclude(
            Q(occupancy_status=Tenant.OccupancyStatus.VACATED)
            | Q(vacated_at__isnull=False)
        )
    else:
        tenants_display = filtered_qs

    total_tenants = tenants_display.count()
    total_with_balance = tenants_display.filter(calculated_balance__gt=0).count()
    total_balance_amount = (
        tenants_display.aggregate(total=Sum("calculated_balance"))["total"]
        or Decimal("0.00")
    )

    return render(
        request,
        "management/tenant_list.html",
        {
            "tenants": tenants_display,
            "vacated_tenants": vacated_qs,
            "properties": properties,
            "search_query": search_query,
            "selected_property": selected_property,
            "selected_balance": selected_balance,
            "selected_occupancy": selected_occupancy if selected_occupancy in {"ACTIVE", "VACATED"} else "all",
            "total_tenants": total_tenants,
            "total_with_balance": total_with_balance,
            "total_balance_amount": total_balance_amount,
        },
    )


@management_access_required
def management_vacation_requests(request):
    user_company = getattr(request.user, "company", None)
    vacate_requests = VacationRequest.objects.select_related(
        "tenant", "tenant__user", "lease", "lease__unit", "lease__unit__property"
    )
    if user_company:
        vacate_requests = vacate_requests.filter(lease__unit__property__company=user_company)

    status_filter = request.GET.get("status", "").strip().upper()
    if status_filter in VacationRequest.Status.values:
        vacate_requests = vacate_requests.filter(status=status_filter)

    search_query = request.GET.get("q", "").strip()
    if search_query:
        vacate_requests = vacate_requests.filter(
            Q(tenant__user__first_name__icontains=search_query)
            | Q(tenant__user__last_name__icontains=search_query)
            | Q(tenant__phone__icontains=search_query)
            | Q(lease__unit__unit_number__icontains=search_query)
            | Q(lease__unit__property__name__icontains=search_query)
        )

    base_queryset = VacationRequest.objects.all()
    if user_company:
        base_queryset = base_queryset.filter(lease__unit__property__company=user_company)

    return render(
        request,
        "management/vacation_requests.html",
        {
            "vacate_requests": vacate_requests,
            "pending_count": base_queryset.filter(status=VacationRequest.Status.PENDING).count(),
            "approved_count": base_queryset.filter(status=VacationRequest.Status.APPROVED).count(),
            "selected_status": status_filter,
            "search_query": search_query,
        },
    )


@management_access_required
def process_vacation_request(request, pk):
    properties = get_accessible_properties(request)
    vacation_req = get_object_or_404(
        VacationRequest.objects.select_related("tenant", "lease", "lease__unit"),
        pk=pk,
        lease__unit__property__in=properties,
    )

    if request.method == "POST":
        action = request.POST.get("action")
        admin_notes = request.POST.get("admin_notes", "").strip()
        now = timezone.now()

        with transaction.atomic():
            vacation_req.admin_notes = admin_notes
            vacation_req.reviewed_at = now

            if action == "approve":
                vacation_req.status = VacationRequest.Status.APPROVED
                vacation_req.save()

                tenant = vacation_req.tenant
                lease = vacation_req.lease
                unit = lease.unit if lease else tenant.unit

                active_leases = Lease.objects.filter(tenant=tenant, status=Lease.Status.ACTIVE)
                for active_lease in active_leases:
                    active_lease.status = Lease.Status.TERMINATED
                    if not active_lease.end_date or active_lease.end_date > vacation_req.vacate_date:
                        active_lease.end_date = vacation_req.vacate_date
                    active_lease.save(update_fields=["status", "end_date", "updated_at"])

                if lease and lease.status != Lease.Status.TERMINATED:
                    lease.status = Lease.Status.TERMINATED
                    if not lease.end_date or lease.end_date > vacation_req.vacate_date:
                        lease.end_date = vacation_req.vacate_date
                    lease.save(update_fields=["status", "end_date", "updated_at"])

                if unit is not None:
                    has_other_active = Lease.objects.filter(
                        unit=unit, status=Lease.Status.ACTIVE
                    ).exists()
                    if not has_other_active:
                        unit.status = Unit.Status.VACANT
                        unit.save(update_fields=["status"])

                tenant.unit = None
                tenant.occupancy_status = Tenant.OccupancyStatus.VACATED
                tenant.vacated_at = now
                tenant.save(update_fields=["unit", "occupancy_status", "vacated_at", "updated_at"])

                messages.success(
                    request,
                    f"Vacation request for {tenant} approved. Lease terminated, unit is VACANT, and tenant record is archived.",
                )

            elif action == "reject":
                vacation_req.status = VacationRequest.Status.REJECTED
                vacation_req.save()
                messages.info(request, f"Vacation request for {vacation_req.tenant} rejected.")

    return redirect("management_vacation_requests")


@management_access_required
def property_analysis_list_view(request):
    properties = (
        get_accessible_properties(request)
        .annotate(
            unit_count=Count("units"),
            occupied_unit_count=Count(
                "units",
                filter=Q(units__leases__status=Lease.Status.ACTIVE),
                distinct=True,
            ),
        )
        .order_by("name")
    )

    for property_obj in properties:
        total_units = property_obj.unit_count or 0
        occupied_units = property_obj.occupied_unit_count or 0
        property_obj.occupancy_rate = (
            round((occupied_units / total_units) * 100, 2) if total_units > 0 else 0
        )

    return render(request, "management/property_analysis_list.html", {"properties": properties})


@management_access_required
def management_send_reminder(request, tenant_id):
    return send_arrears_reminder_view(request, tenant_id)


# =========================================================
# PAYMENTS
# =========================================================


@management_access_required
def management_payments(request):
    properties = get_accessible_properties(request)
    payments = (
        Payment.objects.filter(invoice__lease__unit__property__in=properties)
        .select_related(
            "invoice",
            "invoice__lease",
            "invoice__lease__tenant",
            "invoice__lease__tenant__user",
            "invoice__lease__unit",
            "invoice__lease__unit__property",
        )
        .order_by("-payment_date")
    )

    property_filter = (request.GET.get("property", "") or "").strip()
    selected_property = None
    if property_filter.isdigit():
        selected_property = properties.filter(pk=int(property_filter)).first()
        if selected_property:
            payments = payments.filter(invoice__lease__unit__property=selected_property)

    status_filter = request.GET.get("status", "ALL")
    search_query = request.GET.get("search", "").strip()

    if status_filter != "ALL":
        payments = payments.filter(status=status_filter)

    if search_query:
        payments = payments.filter(
            Q(reference_number__icontains=search_query)
            | Q(invoice__invoice_number__icontains=search_query)
            | Q(invoice__lease__tenant__user__username__icontains=search_query)
            | Q(invoice__lease__tenant__user__first_name__icontains=search_query)
            | Q(invoice__lease__tenant__user__last_name__icontains=search_query)
        )

    total_received = (
        payments.filter(status=Payment.Status.COMPLETED).aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )

    return render(
        request,
        "management/payment_list.html",
        {
            "payments": payments,
            "properties": properties,
            "selected_property": selected_property,
            "has_properties": properties.exists(),
            "selected_status": status_filter,
            "search_query": search_query,
            "total_received": total_received,
        },
    )

@management_access_required
def management_leases(request):
    properties = get_accessible_properties(request)
    leases = (
        Lease.objects.filter(unit__property__in=properties)
        .select_related(
            "tenant",
            "tenant__user",
            "unit",
            "unit__property",
        )
        .order_by("-start_date", "-id")
    )

    property_filter = (request.GET.get("property", "") or "").strip()
    selected_property = None
    if property_filter.isdigit():
        selected_property = properties.filter(pk=int(property_filter)).first()
        if selected_property:
            leases = leases.filter(unit__property=selected_property)

    status_filter = (request.GET.get("status", "ALL") or "ALL").strip().upper()
    valid_statuses = {choice[0] for choice in Lease.Status.choices} if hasattr(Lease, "Status") else set()
    if status_filter != "ALL" and (not valid_statuses or status_filter in valid_statuses):
        leases = leases.filter(status=status_filter)

    search_query = (request.GET.get("search", "") or "").strip()
    if search_query:
        leases = leases.filter(
            Q(unit__unit_number__icontains=search_query)
            | Q(unit__property__name__icontains=search_query)
            | Q(tenant__user__first_name__icontains=search_query)
            | Q(tenant__user__last_name__icontains=search_query)
            | Q(tenant__user__username__icontains=search_query)
            | Q(tenant__user__email__icontains=search_query)
        )

    return render(
        request,
        "management/lease_list.html",
        {
            "leases": leases,
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": str(selected_property.id) if selected_property else "",
            "selected_status": status_filter,
            "search_query": search_query,
            "active_nav": "leases",
        },
    )


@management_access_required
def management_lease_detail(request, lease_id):
    properties = get_accessible_properties(request)
    lease = get_object_or_404(
        Lease.objects.select_related(
            "tenant",
            "tenant__user",
            "unit",
            "unit__property",
            "unit__property__company",
        ).prefetch_related("invoices"),
        pk=lease_id,
        unit__property__in=properties,
    )

    invoices = lease.invoices.order_by("-created_at")

    return render(
        request,
        "management/lease_detail.html",
        {
            "lease": lease,
            "invoices": invoices,
            "active_nav": "leases",
        },
    )    


# =========================================================
# WATER READINGS & MAINTENANCE
# =========================================================


def _parse_billing_month(raw_value):
    today = timezone.localdate()
    default_month = date(today.year, today.month, 1)
    if not raw_value:
        return default_month

    cleaned = raw_value.strip()
    for fmt in ("%Y-%m-%d", "%Y-%m"):
        try:
            parsed = datetime.strptime(cleaned, fmt).date()
            return date(parsed.year, parsed.month, 1)
        except ValueError:
            continue
    return default_month


@management_access_required
def property_water_readings_view(request, pk):
    accessible_properties = get_accessible_properties(request)
    property_obj = get_object_or_404(accessible_properties, pk=pk)

    water_mode = str(getattr(property_obj, "water_billing_mode", "") or "").upper()
    rate_per_unit = Decimal(str(getattr(property_obj, "water_rate_per_unit", None) or "0.00"))

    if water_mode == "INCLUDED_IN_RENT":
        messages.warning(
            request,
            f"{property_obj.name} is set to 'Included in Rent'. Separate water meter invoices are not generated for this property.",
        )
        return redirect("property-detail", pk=property_obj.pk)

    today = timezone.localdate()
    raw_month = request.POST.get("billing_month") or request.GET.get("billing_month")
    billing_month = _parse_billing_month(raw_month)

    raw_due_date = (request.POST.get("due_date") or request.GET.get("due_date") or "").strip()
    try:
        due_date = (
            datetime.strptime(raw_due_date, "%Y-%m-%d").date()
            if raw_due_date
            else date(billing_month.year, billing_month.month, min(5, 28))
        )
    except ValueError:
        due_date = date(billing_month.year, billing_month.month, min(5, 28))

    active_leases = (
        Lease.objects.filter(unit__property=property_obj, status=Lease.Status.ACTIVE)
        .select_related("unit", "tenant", "tenant__user")
        .order_by("unit__unit_number", "id")
    )

    prior_water_invoices = (
        RentInvoice.objects.filter(
            lease__in=active_leases,
            charge_type=RentInvoice.ChargeType.WATER,
            current_reading__isnull=False,
        )
        .order_by("lease_id", "-billing_month", "-id")
    )
    last_reading_by_lease = {}
    for inv in prior_water_invoices:
        if inv.lease_id not in last_reading_by_lease:
            last_reading_by_lease[inv.lease_id] = Decimal(str(inv.current_reading))

    existing_month_invoices = {
        inv.lease_id: inv
        for inv in RentInvoice.objects.filter(
            lease__in=active_leases,
            charge_type=RentInvoice.ChargeType.WATER,
            billing_month=billing_month,
        )
    }

    submitted_currents = {}
    validation_errors = []

    if request.method == "POST":
        created_count = 0
        skipped_count = 0
        initial_status = (
            RentInvoice.Status.OVERDUE if due_date < today else RentInvoice.Status.UNPAID
        )
        rows_to_create = []

        for lease in active_leases:
            prev_default = last_reading_by_lease.get(lease.id, Decimal("0.00"))
            raw_prev = (request.POST.get(f"prev_{lease.id}") or "").strip()
            raw_curr = (request.POST.get(f"curr_{lease.id}") or "").strip()

            if raw_curr:
                submitted_currents[lease.id] = raw_curr
            if raw_curr == "" or lease.id in existing_month_invoices:
                skipped_count += 1
                continue

            try:
                prev_val = Decimal(raw_prev) if raw_prev != "" else prev_default
                curr_val = Decimal(raw_curr)
            except InvalidOperation:
                validation_errors.append(
                    f"Unit {lease.unit.unit_number}: invalid number format entered."
                )
                continue

            if prev_val < Decimal("0.00") or curr_val < Decimal("0.00"):
                validation_errors.append(
                    f"Unit {lease.unit.unit_number}: meter readings cannot be negative."
                )
                continue

            if curr_val < prev_val:
                validation_errors.append(
                    f"Unit {lease.unit.unit_number}: current reading ({curr_val}) cannot be less than previous reading ({prev_val})."
                )
                continue

            units_consumed = (curr_val - prev_val).quantize(Decimal("0.01"))
            amount_due = (units_consumed * rate_per_unit).quantize(Decimal("0.01"))
            invoice_number = (
                f"WTR-{lease.unit.unit_number}-{billing_month.strftime('%Y%m')}-{lease.id}"
            )

            rows_to_create.append({
                "lease": lease,
                "previous_reading": prev_val,
                "current_reading": curr_val,
                "units_consumed": units_consumed,
                "amount_due": amount_due,
                "invoice_number": invoice_number,
            })

        if validation_errors:
            for err in validation_errors:
                messages.error(request, err)
        else:
            with transaction.atomic():
                for item in rows_to_create:
                    try:
                        RentInvoice.objects.create(
                            lease=item["lease"],
                            billing_month=billing_month,
                            charge_type=RentInvoice.ChargeType.WATER,
                            invoice_number=item["invoice_number"],
                            previous_reading=item["previous_reading"],
                            current_reading=item["current_reading"],
                            units_consumed=item["units_consumed"],
                            due_date=due_date,
                            amount_due=item["amount_due"],
                            amount_paid=Decimal("0.00"),
                            status=initial_status,
                        )
                        created_count += 1
                    except IntegrityError:
                        skipped_count += 1

            messages.success(
                request,
                f"Water readings saved for {property_obj.name} ({billing_month.strftime('%b %Y')}): "
                f"{created_count} water invoice(s) created, {skipped_count} skipped.",
            )
            return redirect(
                f"{request.path}?billing_month={billing_month.strftime('%Y-%m-%d')}&due_date={due_date.strftime('%Y-%m-%d')}"
            )

    reading_rows = []
    for lease in active_leases:
        prev_val = last_reading_by_lease.get(lease.id, Decimal("0.00"))
        existing_inv = existing_month_invoices.get(lease.id)
        tenant_name = (
            lease.tenant.user.get_full_name() or lease.tenant.user.username
            if lease.tenant and getattr(lease.tenant, "user", None)
            else str(lease.tenant or "—")
        )
        reading_rows.append({
            "lease": lease,
            "unit_number": lease.unit.unit_number,
            "tenant_name": tenant_name,
            "previous_reading": prev_val,
            "submitted_current": submitted_currents.get(lease.id, ""),
            "existing_invoice": existing_inv,
        })

    return render(
        request,
        "management/property_water_readings.html",
        {
            "property": property_obj,
            "rate_per_unit": rate_per_unit,
            "billing_month_value": billing_month.strftime("%Y-%m-%d"),
            "billing_month_label": billing_month.strftime("%B %Y"),
            "due_date_value": due_date.strftime("%Y-%m-%d"),
            "reading_rows": reading_rows,
            "active_nav": "properties",
        },
    )


@management_access_required
def management_maintenance_list(request):
    properties = get_accessible_properties(request)
    status_filter = request.GET.get("status", "").strip().upper()
    category_filter = request.GET.get("category", "").strip().upper()

    requests_qs = (
        MaintenanceRequest.objects.filter(unit__property__in=properties)
        .select_related("tenant", "unit", "unit__property")
        .order_by("-reported_at")
    )

    if status_filter:
        requests_qs = requests_qs.filter(status=status_filter)
    if category_filter:
        requests_qs = requests_qs.filter(category=category_filter)

    return render(
        request,
        "management/maintenance.html",
        {
            "maintenance_requests": requests_qs,
            "selected_status": status_filter,
            "selected_category": category_filter,
            "status_choices": (
                MaintenanceRequest.Status.choices
                if hasattr(MaintenanceRequest, "Status")
                else []
            ),
            "category_choices": (
                MaintenanceRequest.Category.choices
                if hasattr(MaintenanceRequest, "Category")
                else []
            ),
        },
    )


@management_access_required
def management_update_maintenance_status(request, pk):
    properties = get_accessible_properties(request)
    if request.method == "POST":
        req = get_object_or_404(MaintenanceRequest, pk=pk, unit__property__in=properties)
        new_status = request.POST.get("status", "").strip().upper()

        valid_statuses = {choice[0] for choice in MaintenanceRequest.Status.choices}
        if new_status in valid_statuses:
            req.status = new_status
            req.save()
            messages.success(
                request,
                f"Maintenance request #{req.id} updated to {req.get_status_display()}.",
            )
        else:
            messages.error(request, "Invalid status selected.")

    return redirect("management-maintenance")


@management_access_required
def management_maintenance_detail(request, pk):
    properties = get_accessible_properties(request)
    maintenance_request = get_object_or_404(
        MaintenanceRequest.objects.select_related("unit", "unit__property", "tenant", "tenant__user"),
        pk=pk,
        unit__property__in=properties,
    )

    if request.method == "POST":
        new_status = request.POST.get("status")
        if new_status in dict(
            MaintenanceRequest.Status.choices
            if hasattr(MaintenanceRequest, "Status")
            else []
        ):
            maintenance_request.status = new_status
            maintenance_request.save()
            messages.success(
                request,
                f"Maintenance request status updated to {maintenance_request.get_status_display()}.",
            )
            return redirect("management-maintenance-detail", pk=pk)

    return render(
        request,
        "management/maintenance_detail.html",
        {"request_item": maintenance_request},
    )


# =========================================================
# EXPENSES & LEASES
# =========================================================


@management_access_required
def management_expense_create(request, property_id=None):
    properties = get_accessible_properties(request).order_by("name")
    property_obj = (
        get_object_or_404(properties, pk=property_id) if property_id else properties.first()
    )
    active_property = property_obj

    if request.method == "POST":
        target_property_id = (request.POST.get("property") or property_id or "").strip()
        selected_property = (
            get_object_or_404(properties, pk=int(target_property_id))
            if str(target_property_id).isdigit()
            else property_obj
        )
        active_property = selected_property

        title = (request.POST.get("title") or "").strip()
        raw_amount = (request.POST.get("amount") or "").strip()
        category = (request.POST.get("category") or Expense.Category.OTHER).strip().upper()
        funding_source_input = (request.POST.get("funding_source") or "").strip().upper()
        status_input = (request.POST.get("status") or Expense.Status.PAID).strip().upper()
        expense_date = (request.POST.get("expense_date") or "").strip() or timezone.localdate()
        description = (request.POST.get("description") or "").strip()
        vendor = (request.POST.get("vendor") or "").strip()
        reference_number = (request.POST.get("reference_number") or "").strip()
        notes = (request.POST.get("notes") or "").strip()
        unit_id_raw = (request.POST.get("unit") or "").strip()
        lease_id_raw = (request.POST.get("related_lease") or "").strip()

        if selected_property is None:
            messages.error(request, "No accessible property found for this expense.")
            return redirect("management-expenses")

        try:
            amount_val = Decimal(raw_amount)
        except Exception:
            messages.error(request, "Please enter a valid expense amount.")
            amount_val = None

        unit_obj = (
            Unit.objects.filter(pk=int(unit_id_raw), property=selected_property).first()
            if unit_id_raw.isdigit()
            else None
        )
        lease_obj = (
            Lease.objects.filter(pk=int(lease_id_raw), unit__property=selected_property).first()
            if lease_id_raw.isdigit()
            else None
        )

        valid_categories = {choice[0] for choice in Expense.Category.choices}
        if category not in valid_categories:
            category = Expense.Category.OTHER

        valid_funding = {choice[0] for choice in Expense.FundingSource.choices}
        valid_statuses = {choice[0] for choice in Expense.Status.choices}
        if status_input not in valid_statuses:
            status_input = Expense.Status.PAID

        if amount_val is not None:
            try:
                resolved_funding = (
                    funding_source_input
                    if funding_source_input in valid_funding
                    else (
                        Expense.FundingSource.DEPOSIT
                        if category == Expense.Category.TENANT_DAMAGE
                        else Expense.FundingSource.OPERATING_RENT
                    )
                )
                expense = Expense(
                    property=selected_property,
                    unit=unit_obj,
                    related_lease=lease_obj,
                    title=title,
                    amount=amount_val,
                    category=category,
                    funding_source=resolved_funding,
                    expense_date=expense_date,
                    status=status_input,
                    vendor=vendor,
                    reference_number=reference_number,
                    description=description,
                    notes=notes,
                    created_by=request.user,
                )
                expense.save()
                messages.success(
                    request,
                    f"Expense of KSh {expense.amount:,.2f} logged for {selected_property.name} ({expense.get_funding_source_display()}).",
                )
                return redirect("property-analysis-detail", pk=selected_property.id)
            except ValidationError as exc:
                error_msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                messages.error(request, error_msg)
            except Exception as exc:
                messages.error(request, f"Could not save expense: {exc}")

    units_qs = (
        Unit.objects.filter(property=active_property).order_by("unit_number")
        if active_property
        else Unit.objects.none()
    )
    leases_qs = (
        Lease.objects.filter(unit__property=active_property)
        .select_related("tenant__user", "unit")
        .order_by("-start_date", "-id")
        if active_property
        else Lease.objects.none()
    )

    return render(
        request,
        "management/expense_form.html",
        {
            "properties": properties,
            "selected_property": active_property,
            "units": units_qs,
            "leases": leases_qs,
            "category_choices": Expense.Category.choices,
            "funding_choices": Expense.FundingSource.choices,
            "status_choices": Expense.Status.choices,
            "active_nav": "expenses",
        },
    )


@management_access_required
def management_expenses(request, property_id=None):
    properties = get_accessible_properties(request)
    expenses = (
        Expense.objects.filter(property__in=properties)
        .select_related("property", "unit", "related_lease__tenant__user", "created_by")
        .order_by("-expense_date", "-created_at")
    )

    category_filter = request.GET.get("category", "ALL")
    funding_filter = request.GET.get("funding_source", "ALL").strip().upper()
    selected_property = request.GET.get("property", "")
    search_query = request.GET.get("search", "").strip()

    if category_filter != "ALL":
        expenses = expenses.filter(category=category_filter)
    if funding_filter in {choice[0] for choice in Expense.FundingSource.choices}:
        expenses = expenses.filter(funding_source=funding_filter)
    if selected_property:
        expenses = expenses.filter(property_id=selected_property)
    if search_query:
        expenses = expenses.filter(
            Q(title__icontains=search_query)
            | Q(description__icontains=search_query)
            | Q(vendor__icontains=search_query)
            | Q(property__name__icontains=search_query)
        )

    total_expense_amount = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    operating_expense_amount = (
        expenses.filter(funding_source=Expense.FundingSource.OPERATING_RENT).aggregate(
            total=Sum("amount")
        )["total"]
        or Decimal("0.00")
    )
    deposit_deduction_amount = (
        expenses.filter(funding_source=Expense.FundingSource.DEPOSIT).aggregate(
            total=Sum("amount")
        )["total"]
        or Decimal("0.00")
    )

    return render(
        request,
        "management/expense_list.html",
        {
            "expenses": expenses,
            "properties": properties,
            "category_choices": Expense.Category.choices,
            "funding_choices": Expense.FundingSource.choices,
            "selected_category": category_filter,
            "selected_funding_source": funding_filter,
            "selected_property": selected_property,
            "search_query": search_query,
            "total_expense_amount": total_expense_amount,
            "operating_expense_amount": operating_expense_amount,
            "deposit_deduction_amount": deposit_deduction_amount,
        },
    )


@management_access_required
def management_leases(request):
    properties = get_accessible_properties(request)
    leases = (
        Lease.objects.filter(unit__property__in=properties)
        .select_related(
            "tenant",
            "tenant__user",
            "unit",
            "unit__property",
        )
        .order_by("-start_date", "-id")
    )

    property_filter = (request.GET.get("property", "") or "").strip()
    selected_property = None
    if property_filter.isdigit():
        selected_property = properties.filter(pk=int(property_filter)).first()
        if selected_property:
            leases = leases.filter(unit__property=selected_property)

    status_filter = (request.GET.get("status", "ALL") or "ALL").strip().upper()
    valid_statuses = {choice[0] for choice in Lease.Status.choices} if hasattr(Lease, "Status") else set()
    if status_filter != "ALL" and (not valid_statuses or status_filter in valid_statuses):
        leases = leases.filter(status=status_filter)

    search_query = (request.GET.get("search", "") or "").strip()
    if search_query:
        leases = leases.filter(
            Q(unit__unit_number__icontains=search_query)
            | Q(unit__property__name__icontains=search_query)
            | Q(tenant__user__first_name__icontains=search_query)
            | Q(tenant__user__last_name__icontains=search_query)
            | Q(tenant__user__username__icontains=search_query)
            | Q(tenant__user__email__icontains=search_query)
        )

    return render(
        request,
        "management/lease_list.html",
        {
            "leases": leases,
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": str(selected_property.id) if selected_property else "",
            "selected_status": status_filter,
            "search_query": search_query,
            "active_nav": "leases",
        },
    )


@management_access_required
def management_lease_detail(request, lease_id):
    properties = get_accessible_properties(request)
    lease = get_object_or_404(
        Lease.objects.select_related(
            "tenant",
            "tenant__user",
            "unit",
            "unit__property",
            "unit__property__company",
        ).prefetch_related("invoices"),
        pk=lease_id,
        unit__property__in=properties,
    )

    invoices = lease.invoices.order_by("-created_at")

    return render(
        request,
        "management/lease_detail.html",
        {
            "lease": lease,
            "invoices": invoices,
            "active_nav": "leases",
        },
    )


# =========================================================
# FINANCIAL ANALYSIS, RECEIPTS & INVOICES
# =========================================================


@management_access_required
def property_financial_analysis_view(request, property_id):
    properties = get_accessible_properties(request)
    property_obj = get_object_or_404(properties, pk=property_id)

    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    today = timezone.localdate()

    completed_val = (
        Payment.Status.COMPLETED if hasattr(Payment, "Status") else "COMPLETED"
    )
    base_payments = Payment.objects.filter(
        invoice__lease__unit__property=property_obj, status=completed_val
    )
    base_expenses = Expense.objects.filter(property=property_obj)

    invoices = RentInvoice.objects.filter(lease__unit__property=property_obj)
    payments = base_payments
    expenses = base_expenses
    leases = Lease.objects.filter(unit__property=property_obj)

    pay_date_lookup = _date_lookup_prefix(Payment, "payment_date")
    if start_date:
        invoices = invoices.filter(due_date__gte=start_date)
        payments = payments.filter(**{f"{pay_date_lookup}__gte": start_date})
        expenses = expenses.filter(expense_date__gte=start_date)
    if end_date:
        invoices = invoices.filter(due_date__lte=end_date)
        payments = payments.filter(**{f"{pay_date_lookup}__lte": end_date})
        expenses = expenses.filter(expense_date__lte=end_date)

    total_expected = invoices.aggregate(total=Sum("amount_due"))["total"] or Decimal("0.00")
    total_collected = payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    total_expenses = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

    balance_expr = ExpressionWrapper(
        F("amount_due") - Coalesce(F("amount_paid"), Decimal("0.00")),
        output_field=DecimalField(),
    )

    outstanding_balance = (
        RentInvoice.objects.filter(lease__unit__property=property_obj)
        .annotate(calculated_balance=balance_expr)
        .filter(calculated_balance__gt=0)
        .aggregate(total=Sum("calculated_balance"))["total"]
        or Decimal("0.00")
    )
    total_pending = (
        invoices.filter(status__in=[RentInvoice.Status.UNPAID, RentInvoice.Status.PARTIAL])
        .annotate(calculated_balance=balance_expr)
        .filter(calculated_balance__gt=0)
        .aggregate(total=Sum("calculated_balance"))["total"]
        or Decimal("0.00")
    )
    total_overdue = (
        invoices.filter(
            Q(status=RentInvoice.Status.OVERDUE)
            | Q(
                due_date__lt=today,
                status__in=[RentInvoice.Status.UNPAID, RentInvoice.Status.PARTIAL],
            )
        )
        .annotate(calculated_balance=balance_expr)
        .filter(calculated_balance__gt=0)
        .aggregate(total=Sum("calculated_balance"))["total"]
        or Decimal("0.00")
    )

    pending_invoices_qs = (
        invoices.filter(
            status__in=[
                RentInvoice.Status.UNPAID,
                RentInvoice.Status.PARTIAL,
                RentInvoice.Status.OVERDUE,
            ]
        )
        .annotate(calculated_balance=balance_expr)
        .filter(calculated_balance__gt=0)
        .select_related("lease__tenant", "lease__unit")
        .order_by("due_date")[:10]
    )

    pending_invoices = [
        {
            "tenant_name": (
                inv.lease.tenant.get_full_name()
                if hasattr(inv.lease.tenant, "get_full_name")
                else str(inv.lease.tenant)
            ),
            "unit_number": inv.lease.unit.unit_number,
            "charge_type_label": inv.get_charge_type_display(),
            "due_date": inv.due_date,
            "amount_due": inv.calculated_balance,
            "is_overdue": inv.due_date < today or inv.status == RentInvoice.Status.OVERDUE,
        }
        for inv in pending_invoices_qs
    ]

    net_income = total_collected - total_expenses
    expense_ratio = (
        (total_expenses / total_collected * Decimal("100"))
        if total_collected > Decimal("0.00")
        else Decimal("0.00")
    )
    collection_rate = (
        min((total_collected / total_expected * Decimal("100")), Decimal("100.00"))
        if total_expected > Decimal("0.00")
        else Decimal("0.00")
    )
    net_profit_margin = (
        (net_income / total_collected * Decimal("100"))
        if total_collected > Decimal("0.00")
        else Decimal("0.00")
    )

    total_units = property_obj.units.count()
    occupied_units = (
        leases.filter(status=Lease.Status.ACTIVE).values("unit_id").distinct().count()
    )
    vacant_units = max(total_units - occupied_units, 0)
    occupancy_rate = (
        (Decimal(occupied_units) / Decimal(total_units) * Decimal("100"))
        if total_units > 0
        else Decimal("0.00")
    )

    expense_categories = (
        expenses.values("category").annotate(total=Sum("amount")).order_by("-total")
    )
    category_label_map = dict(Expense.Category.choices)
    expense_category_labels = [
        category_label_map.get(item["category"], str(item["category"]).replace("_", " ").title())
        for item in expense_categories
    ]
    expense_category_data = [float(item["total"]) for item in expense_categories]

    payment_methods = (
        payments.values("method").annotate(total=Sum("amount")).order_by("-total")
    )
    payment_method_labels = [item["method"] for item in payment_methods]
    payment_method_values = [float(item["total"]) for item in payment_methods]

    current_month = today.replace(day=1)
    months = []
    for _ in range(12):
        months.append(current_month)
        current_month = (
            current_month.replace(year=current_month.year - 1, month=12)
            if current_month.month == 1
            else current_month.replace(month=current_month.month - 1)
        )
    months.reverse()

    monthly_labels, monthly_revenue, monthly_expenses, monthly_profit = [], [], [], []
    for month in months:
        revenue = (
            base_payments.filter(
                payment_date__year=month.year, payment_date__month=month.month
            ).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        m_expenses = (
            base_expenses.filter(
                expense_date__year=month.year, expense_date__month=month.month
            ).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        monthly_labels.append(month.strftime("%b %Y"))
        monthly_revenue.append(float(revenue))
        monthly_expenses.append(float(m_expenses))
        monthly_profit.append(float(revenue - m_expenses))

    recent_expenses = expenses.select_related("created_by").order_by(
        "-expense_date", "-created_at"
    )[:10]

    return render(
        request,
        "management/finacial_analysis.html",
        {
            "property": property_obj,
            "start_date": start_date,
            "end_date": end_date,
            "total_expected": total_expected,
            "total_collected": total_collected,
            "outstanding_balance": outstanding_balance,
            "total_pending": total_pending,
            "total_overdue": total_overdue,
            "overdue_amount": total_overdue,
            "total_expenses": total_expenses,
            "net_income": net_income,
            "net_operating_income": net_income,
            "noi": net_income,
            "expense_ratio": round(expense_ratio, 2),
            "profit_margin": round(net_profit_margin, 2),
            "net_profit_margin": round(net_profit_margin, 2),
            "collection_rate": round(collection_rate, 2),
            "occupancy_rate": round(occupancy_rate, 2),
            "total_units": total_units,
            "occupied_units": occupied_units,
            "vacant_units": vacant_units,
            "chart_labels": json.dumps(monthly_labels),
            "chart_income": json.dumps(monthly_revenue),
            "chart_expenses": json.dumps(monthly_expenses),
            "chart_net_income": json.dumps(monthly_profit),
            "expense_category_labels": json.dumps(expense_category_labels),
            "expense_category_data": json.dumps(expense_category_data),
            "payment_method_labels": json.dumps(payment_method_labels),
            "payment_method_values": json.dumps(payment_method_values),
            "pending_invoices": pending_invoices,
            "recent_expenses": recent_expenses,
            "expenses": recent_expenses,
        },
    )


@management_access_required
@require_POST
def send_tenant_receipt_view(request, payment_id):
    accessible_properties = get_accessible_properties(request)
    payment = get_object_or_404(
        Payment.objects.select_related(
            "invoice",
            "invoice__lease",
            "invoice__lease__tenant",
            "invoice__lease__tenant__user",
            "invoice__lease__unit",
            "invoice__lease__unit__property",
            "receipt",
        ),
        pk=payment_id,
        invoice__lease__unit__property__in=accessible_properties,
    )

    tenant = payment.invoice.lease.tenant
    unit = payment.invoice.lease.unit
    tenant_email = (getattr(tenant.user, "email", "") or "").strip()

    if not tenant_email:
        tenant_name = tenant.user.get_full_name() or tenant.user.username
        messages.error(
            request,
            f"Unable to send receipt: {tenant_name} does not have an email address configured.",
        )
        return redirect("management-payment-detail", payment_id=payment.id)

    receipt = getattr(payment, "receipt", None) or issue_receipt_for_paid_invoice(
        payment, payment.invoice
    )
    if not receipt:
        messages.error(
            request,
            "Receipt can only be sent after the invoice is marked PAID.",
        )
        return redirect("management-payment-detail", payment_id=payment.id)

    try:
        sent = notify_tenant_payment_and_receipt(
            payment=payment,
            receipt=receipt,
            raise_on_error=True,
        )
        if sent:
            messages.success(
                request,
                f"Receipt {receipt.receipt_number} sent to {tenant_email} for Unit {unit.unit_number}.",
            )
        else:
            messages.warning(
                request,
                f"Receipt {receipt.receipt_number} was not sent (missing email or receipt).",
            )
    except Exception as exc:
        messages.error(request, f"An error occurred while dispatching the receipt: {exc}")

    return redirect("management-payment-detail", payment_id=payment.id)


@management_access_required
def invoice_list_view(request):
    accessible_properties = get_accessible_properties(request)
    invoices = (
        RentInvoice.objects.filter(lease__unit__property__in=accessible_properties)
        .select_related("lease__tenant", "lease__unit", "lease__unit__property")
        .order_by("-created_at")
    )

    selected_property = None
    property_param = (request.GET.get("property") or "").strip()
    if property_param.isdigit():
        selected_property = get_object_or_404(accessible_properties, pk=int(property_param))
        invoices = invoices.filter(lease__unit__property=selected_property)

    charge_type_param = (request.GET.get("charge_type") or "ALL").strip().upper()
    valid_charge_types = {choice[0] for choice in RentInvoice.ChargeType.choices}
    if charge_type_param in valid_charge_types:
        invoices = invoices.filter(charge_type=charge_type_param)

    return render(
        request,
        "management/invoice_list.html",
        {
            "invoices": invoices,
            "properties": accessible_properties,
            "charge_type_choices": RentInvoice.ChargeType.choices,
            "selected_charge_type": charge_type_param,
            "property": selected_property,
            "selected_property": selected_property,
            "active_nav": "properties" if selected_property else "invoices",
        },
    )


@management_access_required
def generate_single_invoice_view(request):
    accessible_properties = get_accessible_properties(request)
    property_param = (request.GET.get("property") or request.POST.get("property") or "").strip()

    raw_category = (
        request.POST.get("invoice_category") or request.GET.get("category") or "RENT"
    ).strip().upper()
    initial_category = "UTILITY" if raw_category == "UTILITY" else "RENT"

    initial_charge_type = (
        request.POST.get("charge_type")
        or request.GET.get("charge_type")
        or ("WATER" if initial_category == "UTILITY" else "RENT")
    ).strip().upper()

    if request.method == "POST":
        form = SingleInvoiceForm(request.POST, user_properties=accessible_properties)
        if form.is_valid():
            invoice = form.save(commit=False)
            invoice.amount_paid = Decimal("0.00")
            invoice.save()
            messages.success(
                request,
                f"{invoice.get_charge_type_display()} invoice created for Unit {invoice.lease.unit.unit_number}.",
            )
            target_prop_id = property_param or str(invoice.lease.unit.property_id)
            if property_param:
                return redirect(f"{reverse('management-invoices-list')}?property={target_prop_id}")
            return redirect("management-invoices-list")
    else:
        initial = {"property": int(property_param)} if property_param.isdigit() else {}
        form = SingleInvoiceForm(user_properties=accessible_properties, initial=initial)

    return render(
        request,
        "management/invoice_create_single.html",
        {
            "form": form,
            "selected_property_id": property_param,
            "initial_category": initial_category,
            "initial_charge_type": initial_charge_type,
        },
    )


@management_access_required
def generate_bulk_invoices_view(request):
    accessible_properties = get_accessible_properties(request)
    property_param = (request.GET.get("property") or request.POST.get("property") or "").strip()

    raw_category = (
        request.POST.get("invoice_category") or request.GET.get("category") or "RENT"
    ).strip().upper()
    initial_category = "UTILITY" if raw_category == "UTILITY" else "RENT"

    initial_charge_type = (
        request.POST.get("charge_type") or request.GET.get("charge_type") or "WATER"
    ).strip().upper()
    initial_flat_amount = (
        request.POST.get("flat_amount") or request.GET.get("flat_amount") or ""
    ).strip()

    if request.method == "POST":
        form = BulkInvoiceGenerationForm(request.POST, user_properties=accessible_properties)
        if form.is_valid():
            property_obj = form.cleaned_data["property"]
            try:
                result = generate_monthly_invoices(
                    billing_month=form.cleaned_data["billing_date"],
                    property_obj=property_obj,
                    due_date=form.cleaned_data["due_date"],
                )
                messages.success(
                    request,
                    f"Invoice generation completed for {property_obj.name}. "
                    f"{result['created']} invoice(s) created; {result['skipped']} already existed.",
                )
            except Exception as exc:
                messages.error(request, f"Invoice generation failed: {exc}")

            if property_param:
                return redirect(f"{reverse('management-invoices-list')}?property={property_obj.pk}")
            return redirect("management-invoices-list")
    else:
        initial = {"property": int(property_param)} if property_param.isdigit() else {}
        form = BulkInvoiceGenerationForm(user_properties=accessible_properties, initial=initial)

    return render(
        request,
        "management/invoice_create_bulk.html",
        {
            "form": form,
            "selected_property_id": property_param,
            "initial_category": initial_category,
            "initial_charge_type": initial_charge_type,
            "initial_flat_amount": initial_flat_amount,
        },
    )


@management_access_required
def invoice_detail(request, pk):
    properties = get_accessible_properties(request)
    invoice = get_object_or_404(
        RentInvoice.objects.select_related("lease__unit__property", "lease__tenant__user"),
        pk=pk,
        lease__unit__property__in=properties,
    )

    property_param = (request.GET.get("property") or "").strip()
    from_property = (
        properties.filter(pk=int(property_param)).first() if property_param.isdigit() else None
    )
    if from_property is None and request.GET.get("from_property") == "1":
        from_property = invoice.lease.unit.property

    return render(
        request,
        "management/invoice_detail.html",
        {
            "invoice": invoice,
            "payments": invoice.payments.all().order_by("-created_at"),
            "balance_remaining": invoice.balance,
            "from_property": from_property,
            "active_nav": "properties" if from_property else "invoices",
        },
    )


# =========================================================
# KRA MRI & STATEMENTS REPORTS
# =========================================================


def _can_remit_kra_tax(user):
    if not user or not user.is_authenticated:
        return False
    role = str(getattr(user, "role", "")).upper()
    return bool(
        user.is_superuser
        or user.is_staff
        or role in {"ADMIN", "COMPANY_ADMIN", "ACCOUNTANT"}
    )


@management_access_required
def kra_mri_report_view(request):
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()
    period = _parse_billing_month(request.POST.get("month") or request.GET.get("month"))

    selected_property_id = (
        request.POST.get("property") or request.GET.get("property") or ""
    ).strip()
    status_filter = (request.GET.get("status") or "ALL").strip().upper()

    scoped_properties = properties
    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            scoped_properties = properties.filter(pk=selected_property.pk)

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip().lower()
        if action == "sync":
            for prop in scoped_properties:
                sync_property_mri_obligation(prop, period)
            messages.success(request, f"Synced KRA MRI accruals for {period.strftime('%B %Y')}.")
        elif action == "mark_remitted":
            if not _can_remit_kra_tax(request.user):
                messages.error(
                    request,
                    "Only Admin, Company Admin, or Accountant roles can record KRA remittances.",
                )
            else:
                obligation_id = (request.POST.get("obligation_id") or "").strip()
                prn_number = (request.POST.get("prn_number") or "").strip()
                notes = (request.POST.get("notes") or "").strip()
                if obligation_id.isdigit():
                    obligation = get_object_or_404(
                        TaxObligation, pk=int(obligation_id), property__in=properties
                    )
                    if not prn_number:
                        messages.error(
                            request,
                            "Enter the iTax/eRITS Payment Registration Number (PRN) before marking as remitted.",
                        )
                    else:
                        obligation.status = TaxObligation.Status.REMITTED
                        obligation.prn_number = prn_number
                        obligation.remitted_at = timezone.now()
                        if notes:
                            obligation.notes = notes
                        obligation.save(
                            update_fields=["status", "prn_number", "remitted_at", "notes", "updated_at"]
                        )
                        messages.success(
                            request,
                            f"Marked {obligation.property.name} ({period.strftime('%b %Y')}) as remitted (PRN: {prn_number}).",
                        )

        redirect_url = f"{reverse('management-kra-mri-report')}?month={period.strftime('%Y-%m')}"
        if selected_property:
            redirect_url += f"&property={selected_property.pk}"
        return redirect(redirect_url)

    obligations_by_prop = {
        ob.property_id: ob
        for ob in TaxObligation.objects.filter(
            property__in=scoped_properties, period_month=period
        ).select_related("property")
    }

    rows = []
    total_gross = total_tax = total_net = total_accrued_tax = total_remitted_tax = Decimal("0.00")

    for prop in scoped_properties:
        obligation = obligations_by_prop.get(prop.pk) or sync_property_mri_obligation(prop, period)
        if obligation is None:
            continue
        if status_filter in {TaxObligation.Status.ACCRUED, TaxObligation.Status.REMITTED} and obligation.status != status_filter:
            continue

        gross = obligation.gross_rent_collected or Decimal("0.00")
        tax_amt = obligation.tax_amount or Decimal("0.00")
        net_amt = max(gross - tax_amt, Decimal("0.00"))
        rate_pct = (Decimal(str(obligation.tax_rate or "0.0750")) * Decimal("100")).quantize(Decimal("0.01"))

        total_gross += gross
        total_tax += tax_amt
        total_net += net_amt
        if obligation.status == TaxObligation.Status.REMITTED:
            total_remitted_tax += tax_amt
        else:
            total_accrued_tax += tax_amt

        rows.append({
            "obligation": obligation,
            "property": prop,
            "gross_rent": gross,
            "tax_rate_pct": rate_pct,
            "tax_amount": tax_amt,
            "net_rent": net_amt,
            "status": obligation.status,
            "status_display": obligation.get_status_display(),
            "prn_number": obligation.prn_number,
            "remitted_at": obligation.remitted_at,
        })

    history_obligations = (
        TaxObligation.objects.filter(property__in=scoped_properties)
        .select_related("property")
        .order_by("-period_month")
    )
    history_buckets = {}
    for ob in history_obligations:
        bucket = history_buckets.setdefault(
            ob.period_month,
            {
                "period": ob.period_month,
                "month_value": ob.period_month.strftime("%Y-%m"),
                "gross_rent": Decimal("0.00"),
                "tax_amount": Decimal("0.00"),
                "accrued_amount": Decimal("0.00"),
                "remitted_amount": Decimal("0.00"),
            },
        )
        ob_gross = ob.gross_rent_collected or Decimal("0.00")
        ob_tax = ob.tax_amount or Decimal("0.00")
        bucket["gross_rent"] += ob_gross
        bucket["tax_amount"] += ob_tax
        if ob.status == TaxObligation.Status.REMITTED:
            bucket["remitted_amount"] += ob_tax
        else:
            bucket["accrued_amount"] += ob_tax

    monthly_history = []
    hist_total_gross = hist_total_tax = hist_total_pending = hist_total_remitted = hist_total_net = Decimal("0.00")
    for m_period in sorted(history_buckets.keys(), reverse=True):
        bucket = history_buckets[m_period]
        m_net = max(bucket["gross_rent"] - bucket["tax_amount"], Decimal("0.00"))
        bucket["net_rent"] = m_net
        bucket["status"] = (
            "REMITTED" if bucket["tax_amount"] > 0 and bucket["accrued_amount"] == 0
            else ("ACCRUED" if bucket["accrued_amount"] > 0 else "EMPTY")
        )
        hist_total_gross += bucket["gross_rent"]
        hist_total_tax += bucket["tax_amount"]
        hist_total_pending += bucket["accrued_amount"]
        hist_total_remitted += bucket["remitted_amount"]
        hist_total_net += m_net
        monthly_history.append(bucket)

    if (request.GET.get("export") or "").strip().lower() == "xlsx":
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill

        is_single_property = selected_property is not None
        next_month_year = period.year + (1 if period.month == 12 else 0)
        next_month = 1 if period.month == 12 else period.month + 1
        filing_deadline = date(next_month_year, next_month, 20)
        slug = (
            "".join(ch if ch.isalnum() else "_" for ch in selected_property.name.strip().lower()).strip("_")[:24]
            if is_single_property
            else "all_properties"
        )

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "KRA MRI Report"

        headers = ["Period"]
        if not is_single_property:
            headers.extend(["Property", "City"])
        headers.extend([
            "Gross Rent (KSh)", "Rate (%)", "MRI Due (KSh)", "Net Rent (KSh)",
            "Pending (KSh)", "Remitted (KSh)", "Status", "PRN", "Remitted At", "Notes",
        ])
        col_count = len(headers)

        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=col_count)
        ws["A1"] = "PROPERTY — KRA MONTHLY RENTAL INCOME (MRI) REPORT"
        ws["A1"].font = Font(bold=True, size=13, color="FFFFFF")
        ws["A1"].fill = PatternFill("solid", fgColor="1E3A8A")
        ws["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[1].height = 26

        meta_rows = [
            ("Scope", selected_property.name if is_single_property else "All Accessible Properties"),
            ("Period", period.strftime("%B %Y")),
            ("KRA Deadline", filing_deadline.strftime("%Y-%m-%d")),
            ("Generated", timezone.localtime().strftime("%Y-%m-%d %H:%M EAT")),
        ]
        if is_single_property:
            meta_rows.insert(1, ("Location", getattr(selected_property, "city", None) or "—"))
            meta_rows.insert(2, ("Address", getattr(selected_property, "address", None) or "—"))

        for idx, (label, val) in enumerate(meta_rows, start=2):
            ws.cell(row=idx, column=1, value=label).font = Font(bold=True)
            ws.cell(row=idx, column=2, value=val)

        header_row = len(meta_rows) + 3
        header_fill = PatternFill("solid", fgColor="E2E8F0")
        for c_idx, h in enumerate(headers, start=1):
            cell = ws.cell(row=header_row, column=c_idx, value=h)
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="right" if "KSh" in h or "(%)" in h else "left")

        numeric_start_col = 2 if is_single_property else 4
        numeric_end_col = numeric_start_col + 5
        curr_row = header_row + 1

        for row in rows:
            ob = row["obligation"]
            is_remitted = row["status"] == TaxObligation.Status.REMITTED
            vals = [period.strftime("%Y-%m")]
            if not is_single_property:
                vals.extend([row["property"].name, getattr(row["property"], "city", None) or ""])
            vals.extend([
                float(row["gross_rent"]),
                float(row["tax_rate_pct"]),
                float(row["tax_amount"]),
                float(row["net_rent"]),
                float(Decimal("0.00") if is_remitted else row["tax_amount"]),
                float(row["tax_amount"] if is_remitted else Decimal("0.00")),
                row["status_display"],
                row["prn_number"] or "",
                row["remitted_at"].strftime("%Y-%m-%d %H:%M") if row["remitted_at"] else "",
                ob.notes or "",
            ])
            for c_idx, v in enumerate(vals, start=1):
                cell = ws.cell(row=curr_row, column=c_idx, value=v)
                if numeric_start_col <= c_idx <= numeric_end_col:
                    cell.number_format = "#,##0.00"
            curr_row += 1

        if rows:
            total_vals = ["TOTAL"]
            if not is_single_property:
                total_vals.extend(["", ""])
            total_vals.extend([
                float(total_gross), None, float(total_tax), float(total_net),
                float(total_accrued_tax), float(total_remitted_tax), "", "", "", "",
            ])
            total_fill = PatternFill("solid", fgColor="F1F5F9")
            for c_idx, v in enumerate(total_vals, start=1):
                cell = ws.cell(row=curr_row, column=c_idx, value=v)
                cell.font = Font(bold=True)
                cell.fill = total_fill
                if isinstance(v, float):
                    cell.number_format = "#,##0.00"

        ws.freeze_panes = f"A{header_row + 1}"
        for col in ws.columns:
            col_letter = openpyxl.utils.get_column_letter(col[0].column)
            max_len = max((len(str(c.value or "")) for c in col[header_row - 1 :]), default=10)
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 36)

        ws_hist = wb.create_sheet(title="Monthly History")
        hist_headers = ["Month", "Gross Rent (KSh)", "MRI Due (KSh)", "Pending (KSh)", "Remitted (KSh)", "Net Rent (KSh)", "Status"]
        ws_hist.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(hist_headers))
        ws_hist["A1"] = "PROPERTY — KRA MRI MONTHLY HISTORY"
        ws_hist["A1"].font = Font(bold=True, size=13, color="FFFFFF")
        ws_hist["A1"].fill = PatternFill("solid", fgColor="1E3A8A")
        ws_hist["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws_hist.row_dimensions[1].height = 26
        ws_hist["A2"] = "Scope"
        ws_hist["A2"].font = Font(bold=True)
        ws_hist["B2"] = selected_property.name if is_single_property else "All Accessible Properties"

        hist_header_row = 4
        for c_idx, h in enumerate(hist_headers, start=1):
            cell = ws_hist.cell(row=hist_header_row, column=c_idx, value=h)
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="right" if "KSh" in h else "left")

        h_row = hist_header_row + 1
        for hitem in monthly_history:
            status_label = (
                "Remitted" if hitem["status"] == "REMITTED"
                else ("Accrued" if hitem["status"] == "ACCRUED" else "No Rent")
            )
            hvals = [
                hitem["month_value"],
                float(hitem["gross_rent"]),
                float(hitem["tax_amount"]),
                float(hitem["accrued_amount"]),
                float(hitem["remitted_amount"]),
                float(hitem["net_rent"]),
                status_label,
            ]
            for c_idx, v in enumerate(hvals, start=1):
                cell = ws_hist.cell(row=h_row, column=c_idx, value=v)
                if 2 <= c_idx <= 6:
                    cell.number_format = "#,##0.00"
            h_row += 1

        if monthly_history:
            htotal_vals = [
                "TOTAL", float(hist_total_gross), float(hist_total_tax),
                float(hist_total_pending), float(hist_total_remitted), float(hist_total_net), "",
            ]
            total_fill = PatternFill("solid", fgColor="F1F5F9")
            for c_idx, v in enumerate(htotal_vals, start=1):
                cell = ws_hist.cell(row=h_row, column=c_idx, value=v)
                cell.font = Font(bold=True)
                cell.fill = total_fill
                if isinstance(v, float):
                    cell.number_format = "#,##0.00"

        ws_hist.freeze_panes = f"A{hist_header_row + 1}"
        for col in ws_hist.columns:
            col_letter = openpyxl.utils.get_column_letter(col[0].column)
            max_len = max((len(str(c.value or "")) for c in col[hist_header_row - 1 :]), default=10)
            ws_hist.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 32)

        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        response = HttpResponse(
            out.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="kra_mri_{slug}_{period.strftime("%Y_%m")}.xlsx"'
        return response

    return render(
        request,
        "management/kra_mri_report.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "selected_status": status_filter,
            "period": period,
            "month_value": period.strftime("%Y-%m"),
            "rows": rows,
            "monthly_history": monthly_history,
            "total_gross": total_gross,
            "total_tax": total_tax,
            "total_net": total_net,
            "total_accrued_tax": total_accrued_tax,
            "total_remitted_tax": total_remitted_tax,
            "can_remit_tax": _can_remit_kra_tax(request.user),
            "today": today,
            "active_nav": "reports",
            "active_report": "kra-mri",
        },
    )


def _parse_iso_date(value: str, fallback):
    if not value:
        return None, ""
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
        return parsed, parsed.strftime("%Y-%m-%d")
    except ValueError:
        return fallback, fallback.strftime("%Y-%m-%d") if fallback else ""


def _export_format(request) -> str:
    return (request.GET.get("format") or request.GET.get("export") or "").strip().lower()


@management_access_required
def tenant_statement_view(request):
    properties = get_accessible_properties(request)
    company = get_company(request)
    tenants = _build_tenant_queryset(properties, company).order_by(
        "user__first_name", "user__last_name", "user__username"
    )

    selected_property_id = (request.GET.get("property") or "").strip()
    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            tenants = tenants.filter(
                Q(leases__unit__property=selected_property)
                | Q(unit__property=selected_property)
            ).distinct()

    tenant_id = (request.GET.get("tenant") or "").strip()
    has_start_param = "start_date" in request.GET
    has_end_param = "end_date" in request.GET
    start_date_str = (request.GET.get("start_date") or "").strip()
    end_date_str = (request.GET.get("end_date") or "").strip()
    export_format = _export_format(request)

    selected_tenant = tenants.filter(pk=int(tenant_id)).first() if tenant_id.isdigit() else None

    ledger_entries = []
    opening_balance = total_billed = total_paid = closing_balance = Decimal("0.00")
    active_or_latest_lease = None
    registered_date = None
    start_date = None
    end_date = None

    if selected_tenant:
        today = timezone.localdate()
        tenant_leases = (
            Lease.objects.filter(tenant=selected_tenant, unit__property__in=properties)
            .select_related("unit", "unit__property")
            .order_by("-start_date", "-id")
        )
        active_or_latest_lease = (
            tenant_leases.filter(status=Lease.Status.ACTIVE).first() or tenant_leases.first()
        )

        candidate_dates = []
        if getattr(selected_tenant, "created_at", None):
            dt = selected_tenant.created_at
            candidate_dates.append(dt.date() if hasattr(dt, "date") else dt)
        if selected_tenant.user and getattr(selected_tenant.user, "date_joined", None):
            dt = selected_tenant.user.date_joined
            candidate_dates.append(dt.date() if hasattr(dt, "date") else dt)
        earliest_lease = tenant_leases.order_by("start_date").first()
        if earliest_lease and earliest_lease.start_date:
            candidate_dates.append(earliest_lease.start_date)

        registered_date = min(candidate_dates) if candidate_dates else today

        if not has_start_param:
            start_date_str = registered_date.strftime("%Y-%m-%d")
        if not has_end_param:
            end_date_str = today.strftime("%Y-%m-%d")

        start_date, start_date_str = _parse_iso_date(start_date_str, registered_date)
        end_date, end_date_str = _parse_iso_date(end_date_str, today)

        invoices_qs = RentInvoice.objects.filter(
            lease__tenant=selected_tenant, lease__unit__property__in=properties
        ).select_related("lease__unit", "lease__unit__property")

        completed_val = Payment.Status.COMPLETED if hasattr(Payment, "Status") else "COMPLETED"
        payments_qs = Payment.objects.filter(
            invoice__lease__tenant=selected_tenant,
            invoice__lease__unit__property__in=properties,
            status=completed_val,
        ).select_related("invoice", "invoice__lease__unit", "invoice__lease__unit__property")

        pay_date_lookup = _date_lookup_prefix(Payment, "payment_date")

        if start_date and start_date > registered_date:
            prior_invoices = invoices_qs.filter(
                Q(billing_month__lt=start_date) | Q(billing_month__isnull=True, created_at__date__lt=start_date)
            )
            prior_payments = payments_qs.filter(**{f"{pay_date_lookup}__lt": start_date})
            prior_billed = prior_invoices.aggregate(total=Sum("amount_due"))["total"] or Decimal("0.00")
            prior_paid = prior_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            opening_balance = prior_billed - prior_paid

        if start_date:
            invoices_qs = invoices_qs.filter(
                Q(billing_month__gte=start_date) | Q(billing_month__isnull=True, created_at__date__gte=start_date)
            )
            payments_qs = payments_qs.filter(**{f"{pay_date_lookup}__gte": start_date})
        if end_date:
            invoices_qs = invoices_qs.filter(
                Q(billing_month__lte=end_date) | Q(billing_month__isnull=True, created_at__date__lte=end_date)
            )
            payments_qs = payments_qs.filter(**{f"{pay_date_lookup}__lte": end_date})

        raw_events = []
        for inv in invoices_qs:
            tx_date = inv.billing_month or (inv.created_at.date() if inv.created_at else today)
            prop_obj = inv.lease.unit.property if inv.lease and inv.lease.unit else None
            prop_label = prop_obj.name if prop_obj else "—"
            unit_label = inv.lease.unit.unit_number if inv.lease and inv.lease.unit else "—"
            month_label = inv.billing_month.strftime("%b %Y") if inv.billing_month else ""
            charge_label = inv.get_charge_type_display() if hasattr(inv, "get_charge_type_display") else "Billing"
            extra_meter = f" [{inv.units_consumed:g} units]" if inv.is_water_invoice and inv.units_consumed is not None else ""
            raw_events.append({
                "date": tx_date,
                "sort_order": 0,
                "id": inv.id,
                "reference": getattr(inv, "invoice_number", None) or f"INV-{inv.id}",
                "type": "Invoice",
                "description": f"{charge_label} ({month_label}) — {prop_label} / Unit {unit_label}{extra_meter}".strip(),
                "debit": inv.amount_due or Decimal("0.00"),
                "credit": Decimal("0.00"),
            })

        for pay in payments_qs:
            tx_date = pay.payment_date.date() if hasattr(pay.payment_date, "date") else pay.payment_date
            ref = getattr(pay, "reference_number", None) or getattr(pay, "mpesa_receipt_number", None) or f"PAY-{pay.id}"
            inv_ref = getattr(pay.invoice, "invoice_number", None) or f"INV-{pay.invoice_id}"
            method = getattr(pay, "method", "") or "Payment"
            lease_obj = getattr(pay.invoice, "lease", None) if pay.invoice else None
            unit_obj = getattr(lease_obj, "unit", None) if lease_obj else None
            prop_obj = getattr(unit_obj, "property", None) if unit_obj else None
            loc_parts = []
            if prop_obj and prop_obj.name:
                loc_parts.append(prop_obj.name)
            if unit_obj and unit_obj.unit_number:
                loc_parts.append(f"Unit {unit_obj.unit_number}")
            loc_suffix = f" ({' / '.join(loc_parts)})" if loc_parts else ""
            raw_events.append({
                "date": tx_date,
                "sort_order": 1,
                "id": pay.id,
                "reference": ref,
                "type": "Payment",
                "description": f"{method} Payment against {inv_ref}{loc_suffix}",
                "debit": Decimal("0.00"),
                "credit": pay.amount or Decimal("0.00"),
            })

        raw_events.sort(key=lambda item: (item["date"], item["sort_order"], item["id"]))
        running = opening_balance
        for event in raw_events:
            running += event["debit"] - event["credit"]
            total_billed += event["debit"]
            total_paid += event["credit"]
            event["running_balance"] = running
            ledger_entries.append(event)
        closing_balance = running

        if export_format == "pdf":
            tenant_name = (
                selected_tenant.user.get_full_name() or selected_tenant.user.username
                if getattr(selected_tenant, "user", None)
                else str(selected_tenant)
            )
            lease_unit = active_or_latest_lease.unit if active_or_latest_lease else None
            lease_prop = lease_unit.property if lease_unit else None
            prop_name = lease_prop.name if lease_prop else (selected_property.name if selected_property else "—")
            unit_num = lease_unit.unit_number if lease_unit else "—"

            period_part = (
                f" | Period: {start_date_str or 'Start'} to {end_date_str or 'Present'}"
                if (start_date_str or end_date_str)
                else ""
            )
            subtitle = f"Tenant: {tenant_name} | Property: {prop_name} | Unit: {unit_num}{period_part}"

            headers = ["Date", "Reference", "Type", "Description", "Debit (KES)", "Credit (KES)", "Balance (KES)"]
            pdf_rows = [
                [
                    e["date"].strftime("%d %b %Y") if hasattr(e["date"], "strftime") else "—",
                    e["reference"],
                    e["type"],
                    e["description"],
                    f"{e['debit']:,.2f}" if e["debit"] else "—",
                    f"{e['credit']:,.2f}" if e["credit"] else "—",
                    f"{e['running_balance']:,.2f}",
                ]
                for e in ledger_entries
            ]
            safe_slug = "".join(c if c.isalnum() else "_" for c in tenant_name).strip("_") or f"tenant_{selected_tenant.pk}"
            return render_report_pdf_response(
                request,
                filename=f"tenant_statement_{safe_slug}.pdf",
                title="Tenant Account Statement",
                subtitle=subtitle,
                template_name="management/pdf/tenant_statement_pdf.html",
                context={
                    "selected_tenant": selected_tenant,
                    "tenant_name": tenant_name,
                    "property_name": prop_name,
                    "unit_number": unit_num,
                    "active_or_latest_lease": active_or_latest_lease,
                    "registered_date": registered_date,
                    "start_date": start_date_str,
                    "end_date": end_date_str,
                    "opening_balance": opening_balance,
                    "ledger_entries": ledger_entries,
                    "total_billed": total_billed,
                    "total_paid": total_paid,
                    "closing_balance": closing_balance,
                },
                headers=headers,
                rows=pdf_rows,
                orientation="portrait",
                inline=request.GET.get("download") != "1",
            )

    return render(
        request,
        "management/reports/tenant_statement.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "tenants": tenants,
            "selected_property_id": selected_property_id,
            "selected_tenant": selected_tenant,
            "active_or_latest_lease": active_or_latest_lease,
            "registered_date": registered_date,
            "start_date": start_date_str,
            "end_date": end_date_str,
            "opening_balance": opening_balance,
            "ledger_entries": ledger_entries,
            "total_billed": total_billed,
            "total_paid": total_paid,
            "closing_balance": closing_balance,
            "active_nav": "reports",
            "active_report": "tenant-statement",
        },
    )


@management_access_required
def property_statement_view(request):
    properties = get_accessible_properties(request).order_by("name")
    property_id = (request.GET.get("property") or "").strip()
    has_start_param = "start_date" in request.GET
    has_end_param = "end_date" in request.GET
    start_date_str = (request.GET.get("start_date") or "").strip()
    end_date_str = (request.GET.get("end_date") or "").strip()
    export_format = _export_format(request)

    selected_property = properties.filter(pk=int(property_id)).first() if property_id.isdigit() else None

    ledger_entries = []
    opening_balance = total_collections = total_expenses = net_cash_flow = closing_balance = total_invoiced = period_uncollected = Decimal("0.00")
    property_start_date = None
    unit_summary = {"total": 0, "occupied": 0, "vacant": 0}

    if selected_property:
        today = timezone.localdate()
        completed_val = Payment.Status.COMPLETED if hasattr(Payment, "Status") else "COMPLETED"
        base_payments = Payment.objects.filter(
            invoice__lease__unit__property=selected_property, status=completed_val
        ).select_related("invoice", "invoice__lease__unit", "invoice__lease__tenant__user")
        base_expenses = Expense.objects.filter(property=selected_property).select_related("created_by")
        base_invoices = RentInvoice.objects.filter(lease__unit__property=selected_property)

        candidate_dates = []
        if getattr(selected_property, "created_at", None):
            dt = selected_property.created_at
            candidate_dates.append(dt.date() if hasattr(dt, "date") else dt)
        earliest_lease = Lease.objects.filter(unit__property=selected_property).order_by("start_date").first()
        if earliest_lease and earliest_lease.start_date:
            candidate_dates.append(earliest_lease.start_date)
        earliest_payment = base_payments.order_by("payment_date").first()
        if earliest_payment and earliest_payment.payment_date:
            dt = earliest_payment.payment_date
            candidate_dates.append(dt.date() if hasattr(dt, "date") else dt)
        earliest_expense = base_expenses.order_by("expense_date").first()
        if earliest_expense and earliest_expense.expense_date:
            candidate_dates.append(earliest_expense.expense_date)

        property_start_date = min(candidate_dates) if candidate_dates else today
        if not has_start_param:
            start_date_str = property_start_date.strftime("%Y-%m-%d")
        if not has_end_param:
            end_date_str = today.strftime("%Y-%m-%d")

        start_date, start_date_str = _parse_iso_date(start_date_str, property_start_date)
        end_date, end_date_str = _parse_iso_date(end_date_str, today)

        payments_qs = base_payments
        expenses_qs = base_expenses
        invoices_qs = base_invoices
        pay_date_lookup = _date_lookup_prefix(Payment, "payment_date")

        if start_date and start_date > property_start_date:
            prior_in = base_payments.filter(**{f"{pay_date_lookup}__lt": start_date}).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            prior_out = base_expenses.filter(expense_date__lt=start_date).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            opening_balance = prior_in - prior_out

        if start_date:
            payments_qs = payments_qs.filter(**{f"{pay_date_lookup}__gte": start_date})
            expenses_qs = expenses_qs.filter(expense_date__gte=start_date)
            invoices_qs = invoices_qs.filter(
                Q(billing_month__gte=start_date) | Q(billing_month__isnull=True, created_at__date__gte=start_date)
            )
        if end_date:
            payments_qs = payments_qs.filter(**{f"{pay_date_lookup}__lte": end_date})
            expenses_qs = expenses_qs.filter(expense_date__lte=end_date)
            invoices_qs = invoices_qs.filter(
                Q(billing_month__lte=end_date) | Q(billing_month__isnull=True, created_at__date__lte=end_date)
            )

        raw_events = []
        for pay in payments_qs:
            tx_date = pay.payment_date.date() if hasattr(pay.payment_date, "date") else pay.payment_date
            ref = getattr(pay, "reference_number", None) or getattr(pay, "mpesa_receipt_number", None) or f"PAY-{pay.id}"
            unit_num = pay.invoice.lease.unit.unit_number if pay.invoice and pay.invoice.lease and pay.invoice.lease.unit else "—"
            tenant_obj = pay.invoice.lease.tenant if pay.invoice and pay.invoice.lease else None
            tenant_name = (
                tenant_obj.user.get_full_name() or tenant_obj.user.username
                if tenant_obj and getattr(tenant_obj, "user", None)
                else str(tenant_obj or "Tenant")
            )
            raw_events.append({
                "date": tx_date,
                "sort_order": 0,
                "id": pay.id,
                "reference": ref,
                "type": "Income",
                "category": getattr(pay, "method", "") or "Rent",
                "description": f"Collection — Unit {unit_num} ({tenant_name})",
                "credit": pay.amount or Decimal("0.00"),
                "debit": Decimal("0.00"),
            })

        for exp in expenses_qs:
            tx_date = exp.expense_date or (exp.created_at.date() if getattr(exp, "created_at", None) else today)
            cat_label = exp.get_category_display() if hasattr(exp, "get_category_display") else str(exp.category or "Expense").replace("_", " ").title()
            funding_label = exp.get_funding_source_display() if hasattr(exp, "get_funding_source_display") else str(exp.funding_source or "")
            desc_parts = [p for p in (getattr(exp, "title", None), getattr(exp, "description", None)) if p]
            if funding_label:
                desc_parts.append(f"[{funding_label}]")
            raw_events.append({
                "date": tx_date,
                "sort_order": 1,
                "id": exp.id,
                "reference": f"EXP-{exp.id}",
                "type": "Expense",
                "category": cat_label,
                "description": " — ".join(desc_parts) if desc_parts else f"{cat_label} Expense",
                "credit": Decimal("0.00"),
                "debit": exp.amount or Decimal("0.00"),
            })

        raw_events.sort(key=lambda item: (item["date"], item["sort_order"], item["id"]))
        running = opening_balance
        for event in raw_events:
            running += event["credit"] - event["debit"]
            total_collections += event["credit"]
            total_expenses += event["debit"]
            event["running_balance"] = running
            ledger_entries.append(event)

        net_cash_flow = total_collections - total_expenses
        closing_balance = running
        total_invoiced = invoices_qs.aggregate(total=Sum("amount_due"))["total"] or Decimal("0.00")
        period_uncollected = max(total_invoiced - total_collections, Decimal("0.00"))

        total_units = selected_property.units.count()
        occupied_units = (
            Lease.objects.filter(unit__property=selected_property, status=Lease.Status.ACTIVE)
            .values("unit_id")
            .distinct()
            .count()
        )
        unit_summary = {"total": total_units, "occupied": occupied_units, "vacant": max(total_units - occupied_units, 0)}

        if export_format == "pdf":
            headers = ["Date", "Ref", "Type", "Category", "Description", "Inflow (KES)", "Outflow (KES)", "Balance (KES)"]
            pdf_rows = [
                [
                    e["date"].strftime("%d %b %Y") if hasattr(e["date"], "strftime") else "—",
                    e["reference"],
                    e["type"],
                    e["category"],
                    e["description"],
                    f"{e['credit']:,.2f}" if e["credit"] else "—",
                    f"{e['debit']:,.2f}" if e["debit"] else "—",
                    f"{e['running_balance']:,.2f}",
                ]
                for e in ledger_entries
            ]
            safe_slug = "".join(c if c.isalnum() else "_" for c in selected_property.name).strip("_") or f"property_{selected_property.pk}"
            return render_report_pdf_response(
                request,
                filename=f"property_statement_{safe_slug}.pdf",
                title="Property Cash-Flow Statement",
                subtitle=f"Property: {selected_property.name} | Period: {start_date_str} to {end_date_str}",
                template_name="management/pdf/property_statement_pdf.html",
                context={
                    "selected_property": selected_property,
                    "property_start_date": property_start_date,
                    "start_date": start_date_str,
                    "end_date": end_date_str,
                    "opening_balance": opening_balance,
                    "ledger_entries": ledger_entries,
                    "total_collections": total_collections,
                    "total_expenses": total_expenses,
                    "net_cash_flow": net_cash_flow,
                    "closing_balance": closing_balance,
                    "total_invoiced": total_invoiced,
                    "period_uncollected": period_uncollected,
                    "unit_summary": unit_summary,
                },
                headers=headers,
                rows=pdf_rows,
                orientation="landscape",
                inline=request.GET.get("download") != "1",
            )

    return render(
        request,
        "management/reports/property_statement.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "property_start_date": property_start_date,
            "start_date": start_date_str,
            "end_date": end_date_str,
            "opening_balance": opening_balance,
            "ledger_entries": ledger_entries,
            "total_collections": total_collections,
            "total_expenses": total_expenses,
            "net_cash_flow": net_cash_flow,
            "closing_balance": closing_balance,
            "total_invoiced": total_invoiced,
            "period_uncollected": period_uncollected,
            "unit_summary": unit_summary,
            "active_nav": "reports",
            "active_report": "property-statements",
        },
    )


import csv
from django.http import HttpResponse


@management_access_required
def arrears_report_view(request):
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()

    balance_expr = ExpressionWrapper(
        F("amount_due") - Coalesce(F("amount_paid"), Value(Decimal("0.00")), output_field=DecimalField()),
        output_field=DecimalField(),
    )

    invoices_qs = (
        RentInvoice.objects.filter(lease__unit__property__in=properties)
        .exclude(status=RentInvoice.Status.PAID)
        .annotate(remaining_balance=balance_expr)
        .filter(remaining_balance__gt=0)
        .select_related("lease", "lease__tenant", "lease__tenant__user", "lease__unit", "lease__unit__property")
        .order_by("due_date", "lease__unit__property__name", "lease__unit__unit_number")
    )

    selected_property_id = (request.GET.get("property") or "").strip()
    selected_property = None
    selected_occupancy = (request.GET.get("occupancy") or "ALL").strip().upper()
    selected_aging = (request.GET.get("aging") or "ALL").strip().upper()
    search_query = (request.GET.get("search") or "").strip()
    export_format = _export_format(request)

    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            invoices_qs = invoices_qs.filter(lease__unit__property=selected_property)
    if selected_occupancy == "VACATED":
        invoices_qs = invoices_qs.filter(
            Q(lease__tenant__occupancy_status=Tenant.OccupancyStatus.VACATED)
            | Q(lease__tenant__vacated_at__isnull=False)
        )
    elif selected_occupancy == "ACTIVE":
        invoices_qs = invoices_qs.exclude(
            Q(lease__tenant__occupancy_status=Tenant.OccupancyStatus.VACATED)
            | Q(lease__tenant__vacated_at__isnull=False)
        )
    if search_query:
        invoices_qs = invoices_qs.filter(
            Q(lease__tenant__user__first_name__icontains=search_query)
            | Q(lease__tenant__user__last_name__icontains=search_query)
            | Q(lease__tenant__user__username__icontains=search_query)
            | Q(lease__tenant__phone__icontains=search_query)
            | Q(lease__unit__unit_number__icontains=search_query)
            | Q(lease__unit__property__name__icontains=search_query)
        )

    aging_summary = {
        "current": Decimal("0.00"),
        "days_1_30": Decimal("0.00"),
        "days_31_60": Decimal("0.00"),
        "days_61_90": Decimal("0.00"),
        "days_90_plus": Decimal("0.00"),
    }
    arrears_rows = []
    total_billed_on_arrears = total_paid_on_arrears = total_arrears = total_overdue = Decimal("0.00")
    affected_tenant_ids = set()

    for inv in invoices_qs:
        due = inv.due_date or today
        days_overdue = (today - due).days
        if days_overdue <= 0:
            bucket_key, bucket_label = "CURRENT", "Current (Not Due)"
            aging_summary["current"] += inv.remaining_balance
        elif days_overdue <= 30:
            bucket_key, bucket_label = "1_30", f"{days_overdue}d (1-30 Days)"
            aging_summary["days_1_30"] += inv.remaining_balance
        elif days_overdue <= 60:
            bucket_key, bucket_label = "31_60", f"{days_overdue}d (31-60 Days)"
            aging_summary["days_31_60"] += inv.remaining_balance
        elif days_overdue <= 90:
            bucket_key, bucket_label = "61_90", f"{days_overdue}d (61-90 Days)"
            aging_summary["days_61_90"] += inv.remaining_balance
        else:
            bucket_key, bucket_label = "90_PLUS", f"{days_overdue}d (90+ Days)"
            aging_summary["days_90_plus"] += inv.remaining_balance

        if selected_aging == "OVERDUE" and days_overdue <= 0:
            continue
        if selected_aging in {"CURRENT", "1_30", "31_60", "61_90", "90_PLUS"} and bucket_key != selected_aging:
            continue

        tenant_obj = inv.lease.tenant
        is_vacated = (
            getattr(tenant_obj, "occupancy_status", "") == Tenant.OccupancyStatus.VACATED
            or getattr(tenant_obj, "vacated_at", None) is not None
        )
        tenant_name = (
            tenant_obj.user.get_full_name() or tenant_obj.user.username
            if getattr(tenant_obj, "user", None)
            else str(tenant_obj)
        )
        amt_due = inv.amount_due or Decimal("0.00")
        amt_paid = inv.amount_paid or Decimal("0.00")
        bal = inv.remaining_balance

        total_billed_on_arrears += amt_due
        total_paid_on_arrears += amt_paid
        total_arrears += bal
        if days_overdue > 0:
            total_overdue += bal
        affected_tenant_ids.add(tenant_obj.pk)

        unit_obj = inv.lease.unit if inv.lease else None
        prop_obj = unit_obj.property if unit_obj else None

        arrears_rows.append({
            "invoice": inv,
            "invoice_ref": getattr(inv, "invoice_number", None) or f"INV-{inv.id}",
            "charge_type_label": inv.get_charge_type_display() if hasattr(inv, "get_charge_type_display") else "Billing",
            "tenant": tenant_obj,
            "tenant_name": tenant_name,
            "tenant_phone": getattr(tenant_obj, "phone", "") or "—",
            "is_vacated": is_vacated,
            "property_obj": prop_obj,
            "property_name": prop_obj.name if prop_obj else "—",
            "unit_number": unit_obj.unit_number if unit_obj else "—",
            "billing_month": inv.billing_month,
            "due_date": due,
            "days_overdue": max(days_overdue, 0),
            "bucket_key": bucket_key,
            "bucket_label": bucket_label,
            "amount_due": amt_due,
            "amount_paid": amt_paid,
            "balance": bal,
        })

    if export_format == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="arrears_aging_report.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "Tenant", "Occupancy", "Phone", "Property", "Unit",
            "Invoice #", "Type", "Billing Month", "Due Date",
            "Aging", "Billed (KES)", "Paid (KES)", "Balance (KES)",
        ])
        for r in arrears_rows:
            writer.writerow([
                r["tenant_name"],
                "Vacated" if r["is_vacated"] else "Active",
                r["tenant_phone"],
                r["property_name"],
                r["unit_number"],
                r["invoice_ref"],
                r["charge_type_label"],
                r["billing_month"].strftime("%Y-%m") if r["billing_month"] else "",
                r["due_date"].strftime("%Y-%m-%d") if hasattr(r["due_date"], "strftime") else "",
                r["bucket_label"],
                f"{r['amount_due']:.2f}",
                f"{r['amount_paid']:.2f}",
                f"{r['balance']:.2f}",
            ])
        return response

    if export_format == "pdf":
        prop_scope = selected_property.name if selected_property else "All Accessible Properties"
        headers = ["Tenant", "Phone", "Property", "Unit", "Invoice #", "Type", "Due Date", "Aging", "Due", "Paid", "Balance"]
        pdf_rows = [
            [
                r["tenant_name"] + (" (Vacated)" if r["is_vacated"] else ""),
                r["tenant_phone"],
                r["property_name"],
                r["unit_number"],
                r["invoice_ref"],
                r["charge_type_label"],
                r["due_date"].strftime("%d %b %Y") if hasattr(r["due_date"], "strftime") else "—",
                r["bucket_label"],
                f"{r['amount_due']:,.2f}",
                f"{r['amount_paid']:,.2f}",
                f"{r['balance']:,.2f}",
            ]
            for r in arrears_rows
        ]
        return render_report_pdf_response(
            request,
            filename="arrears_aging_report.pdf",
            title="Arrears & Aging Report",
            subtitle=f"As of {today.strftime('%d %b %Y')} | Property: {prop_scope} | Aging: {selected_aging} | Occupancy: {selected_occupancy}",
            template_name="management/pdf/arrears_report_pdf.html",
            context={
                "today": today,
                "selected_property": selected_property,
                "property_name": prop_scope if selected_property else None,
                "selected_occupancy": selected_occupancy,
                "selected_aging": selected_aging,
                "arrears_rows": arrears_rows,
                "aging_summary": aging_summary,
                "total_billed_on_arrears": total_billed_on_arrears,
                "total_paid_on_arrears": total_paid_on_arrears,
                "total_arrears": total_arrears,
                "total_overdue": total_overdue,
                "affected_tenants_count": len(affected_tenant_ids),
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    return render(
        request,
        "management/reports/arrears_report.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "selected_occupancy": selected_occupancy,
            "selected_aging": selected_aging,
            "search_query": search_query,
            "arrears_rows": arrears_rows,
            "aging_summary": aging_summary,
            "total_billed_on_arrears": total_billed_on_arrears,
            "total_paid_on_arrears": total_paid_on_arrears,
            "total_arrears": total_arrears,
            "total_overdue": total_overdue,
            "affected_tenants_count": len(affected_tenant_ids),
            "today": today,
            "active_nav": "reports",
            "active_report": "arrears",
        },
    )


@management_access_required
def expenses_report_view(request):
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()

    expenses_qs = (
        Expense.objects.filter(property__in=properties)
        .select_related("property", "unit", "related_lease__tenant__user", "created_by")
        .order_by("-expense_date", "-created_at", "-id")
    )

    selected_property_id = (request.GET.get("property") or "").strip()
    selected_category = (request.GET.get("category") or "ALL").strip().upper()
    selected_funding = (request.GET.get("funding_source") or "ALL").strip().upper()
    start_date_str = (request.GET.get("start_date") or "").strip()
    end_date_str = (request.GET.get("end_date") or "").strip()
    search_query = (request.GET.get("search") or "").strip()
    export_format = _export_format(request)

    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            expenses_qs = expenses_qs.filter(property=selected_property)
    if selected_category and selected_category != "ALL":
        expenses_qs = expenses_qs.filter(category__iexact=selected_category)
    if selected_funding in {choice[0] for choice in Expense.FundingSource.choices}:
        expenses_qs = expenses_qs.filter(funding_source=selected_funding)
    if start_date_str:
        _, start_date_str = _parse_iso_date(start_date_str, None)
        if start_date_str:
            expenses_qs = expenses_qs.filter(expense_date__gte=start_date_str)
    if end_date_str:
        _, end_date_str = _parse_iso_date(end_date_str, None)
        if end_date_str:
            expenses_qs = expenses_qs.filter(expense_date__lte=end_date_str)
    if search_query:
        expenses_qs = expenses_qs.filter(
            Q(title__icontains=search_query)
            | Q(description__icontains=search_query)
            | Q(category__icontains=search_query)
            | Q(vendor__icontains=search_query)
            | Q(property__name__icontains=search_query)
            | Q(created_by__first_name__icontains=search_query)
            | Q(created_by__last_name__icontains=search_query)
            | Q(created_by__username__icontains=search_query)
        )

    expense_rows = []
    total_expenses = operating_rent_total = deposit_deduction_total = month_to_date_expenses = Decimal("0.00")
    category_totals = {}
    property_totals = {}
    month_start = today.replace(day=1)
    category_label_map = dict(Expense.Category.choices)

    for exp in expenses_qs:
        amt = exp.amount or Decimal("0.00")
        exp_date = exp.expense_date or (exp.created_at.date() if getattr(exp, "created_at", None) else today)
        raw_cat = (getattr(exp, "category", None) or "OTHER").strip().upper()
        cat_label = category_label_map.get(raw_cat, raw_cat.replace("_", " ").title() or "Other")
        funding_label = exp.get_funding_source_display() if hasattr(exp, "get_funding_source_display") else str(exp.funding_source or "OPERATING_RENT")
        prop_obj = exp.property
        prop_name = prop_obj.name if prop_obj else "—"
        recorded_by = (
            exp.created_by.get_full_name() or exp.created_by.username
            if getattr(exp, "created_by", None)
            else "—"
        )

        total_expenses += amt
        if exp.funding_source == Expense.FundingSource.DEPOSIT:
            deposit_deduction_total += amt
        else:
            operating_rent_total += amt
        if month_start <= exp_date <= today:
            month_to_date_expenses += amt

        category_totals[cat_label] = category_totals.get(cat_label, Decimal("0.00")) + amt
        property_totals[prop_name] = property_totals.get(prop_name, Decimal("0.00")) + amt

        expense_rows.append({
            "expense": exp,
            "expense_ref": f"EXP-{exp.id}",
            "expense_date": exp_date,
            "property_obj": prop_obj,
            "property_name": prop_name,
            "category_label": cat_label,
            "funding_source": exp.funding_source,
            "funding_label": funding_label,
            "title": getattr(exp, "title", "") or "—",
            "description": getattr(exp, "description", "") or "—",
            "recorded_by": recorded_by,
            "amount": amt,
        })

    expense_count = len(expense_rows)
    average_expense = (total_expenses / Decimal(expense_count)) if expense_count > 0 else Decimal("0.00")
    category_breakdown = [
        {
            "label": label,
            "amount": amt,
            "percentage": (amt / total_expenses * Decimal("100")) if total_expenses > 0 else Decimal("0.00"),
        }
        for label, amt in sorted(category_totals.items(), key=lambda item: item[1], reverse=True)
    ]
    property_breakdown = [
        {
            "name": name,
            "amount": amt,
            "percentage": (amt / total_expenses * Decimal("100")) if total_expenses > 0 else Decimal("0.00"),
        }
        for name, amt in sorted(property_totals.items(), key=lambda item: item[1], reverse=True)
    ]

    if export_format == "pdf":
        headers = ["Ref", "Date", "Property", "Category", "Funding", "Title", "Description", "Recorded By", "Amount (KES)"]
        pdf_rows = [
            [
                r["expense_ref"],
                r["expense_date"].strftime("%d %b %Y") if hasattr(r["expense_date"], "strftime") else "—",
                r["property_name"],
                r["category_label"],
                r["funding_label"],
                r["title"],
                r["description"],
                r["recorded_by"],
                f"{r['amount']:,.2f}",
            ]
            for r in expense_rows
        ]
        period_label = f"{start_date_str or 'All'} to {end_date_str or today.strftime('%Y-%m-%d')}"
        return render_report_pdf_response(
            request,
            filename="expenses_report.pdf",
            title="Property Expenses Report",
            subtitle=f"Period: {period_label} | Category: {selected_category} | Funding: {selected_funding}",
            template_name="management/pdf/expenses_report_pdf.html",
            context={
                "today": today,
                "selected_property": selected_property,
                "selected_category": selected_category,
                "selected_funding_source": selected_funding,
                "start_date": start_date_str,
                "end_date": end_date_str,
                "expense_rows": expense_rows,
                "expense_count": expense_count,
                "total_expenses": total_expenses,
                "operating_rent_total": operating_rent_total,
                "deposit_deduction_total": deposit_deduction_total,
                "month_to_date_expenses": month_to_date_expenses,
                "average_expense": average_expense,
                "category_breakdown": category_breakdown,
                "property_breakdown": property_breakdown,
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    return render(
        request,
        "management/reports/expenses_report.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "category_options": [{"value": str(code).upper(), "label": str(label)} for code, label in Expense.Category.choices],
            "funding_choices": Expense.FundingSource.choices,
            "selected_property_id": selected_property_id,
            "selected_category": selected_category,
            "selected_funding_source": selected_funding,
            "start_date": start_date_str,
            "end_date": end_date_str,
            "search_query": search_query,
            "expense_rows": expense_rows,
            "expense_count": expense_count,
            "total_expenses": total_expenses,
            "operating_rent_total": operating_rent_total,
            "deposit_deduction_total": deposit_deduction_total,
            "month_to_date_expenses": month_to_date_expenses,
            "average_expense": average_expense,
            "category_breakdown": category_breakdown,
            "property_breakdown": property_breakdown,
            "today": today,
            "active_nav": "reports",
            "active_report": "expenses",
        },
    )


@management_access_required
def month_on_month_report_view(request):
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()

    selected_property_id = (request.GET.get("property") or "").strip()
    selected_year_str = (request.GET.get("year") or "").strip()
    months_back_str = (request.GET.get("months") or "12").strip()
    quick_range = (request.GET.get("range") or "").strip().lower()
    export_format = _export_format(request)

    scoped_properties = properties
    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            scoped_properties = properties.filter(pk=selected_property.pk)

    completed_val = Payment.Status.COMPLETED if hasattr(Payment, "Status") else "COMPLETED"
    invoices_qs = RentInvoice.objects.filter(lease__unit__property__in=scoped_properties)
    payments_qs = Payment.objects.filter(invoice__lease__unit__property__in=scoped_properties, status=completed_val)
    expenses_qs = Expense.objects.filter(property__in=scoped_properties)
    leases_qs = Lease.objects.filter(unit__property__in=scoped_properties)

    years_set = {today.year}
    for dt in invoices_qs.exclude(billing_month__isnull=True).values_list("billing_month", flat=True):
        years_set.add(dt.year)
    for dt in payments_qs.exclude(payment_date__isnull=True).values_list("payment_date", flat=True):
        years_set.add(dt.date().year if hasattr(dt, "date") else dt.year)
    for dt in expenses_qs.exclude(expense_date__isnull=True).values_list("expense_date", flat=True):
        years_set.add(dt.year)
    available_years = sorted(years_set, reverse=True)

    month_starts = []
    if quick_range == "ytd":
        selected_year_str = ""
        cursor = today.replace(month=1, day=1)
        end_month = today.replace(day=1)
        while cursor <= end_month:
            month_starts.append(cursor)
            cursor = cursor.replace(year=cursor.year + 1, month=1, day=1) if cursor.month == 12 else cursor.replace(month=cursor.month + 1, day=1)
    elif selected_year_str.isdigit():
        year_val = int(selected_year_str)
        month_starts = [today.replace(year=year_val, month=m, day=1) for m in range(1, 13)]
    else:
        try:
            months_count = int(months_back_str)
        except ValueError:
            months_count = 12
        if months_count not in {6, 12, 24}:
            months_count = 12
            months_back_str = "12"
        cursor = today.replace(day=1)
        for _ in range(months_count):
            month_starts.append(cursor)
            cursor = cursor.replace(year=cursor.year - 1, month=12, day=1) if cursor.month == 1 else cursor.replace(month=cursor.month - 1, day=1)
        month_starts.reverse()

    total_units = Unit.objects.filter(property__in=scoped_properties).count()
    invoice_records = list(invoices_qs.values("billing_month", "created_at", "amount_due"))
    payment_records = list(payments_qs.values("payment_date", "created_at", "amount"))
    expense_records = list(expenses_qs.values("expense_date", "created_at", "amount"))
    lease_records = list(leases_qs.values("unit_id", "start_date", "end_date"))

    mom_rows = []
    prev_collected = prev_net_income = None
    total_billed_all = total_collected_all = total_uncollected_all = total_expenses_all = total_net_income_all = Decimal("0.00")
    attention_months_count = deficit_months_count = 0

    for m_start in month_starts:
        next_month = m_start.replace(year=m_start.year + 1, month=1, day=1) if m_start.month == 12 else m_start.replace(month=m_start.month + 1, day=1)
        billed = sum(
            (inv["amount_due"] or Decimal("0.00"))
            for inv in invoice_records
            if (ref := inv["billing_month"] or (inv["created_at"].date() if hasattr(inv["created_at"], "date") else inv["created_at"]))
            and m_start <= ref < next_month
        )
        collected = sum(
            (pay["amount"] or Decimal("0.00"))
            for pay in payment_records
            if (raw_p := pay["payment_date"] or pay["created_at"])
            and (p_date := raw_p.date() if hasattr(raw_p, "date") else raw_p)
            and m_start <= p_date < next_month
        )
        expenses_amt = sum(
            (exp["amount"] or Decimal("0.00"))
            for exp in expense_records
            if (raw_e := exp["expense_date"] or exp["created_at"])
            and (e_date := raw_e.date() if hasattr(raw_e, "date") else raw_e)
            and m_start <= e_date < next_month
        )

        net_income = collected - expenses_amt
        uncollected = max(billed - collected, Decimal("0.00"))
        collection_rate = min((collected / billed * Decimal("100")), Decimal("100.00")) if billed > 0 else Decimal("0.00")
        expense_ratio = (expenses_amt / collected * Decimal("100")) if collected > 0 else (Decimal("100.00") if expenses_amt > 0 else Decimal("0.00"))

        occ_unit_ids = {
            ls["unit_id"]
            for ls in lease_records
            if ls["unit_id"] and ls["start_date"] and ls["start_date"] < next_month and (ls["end_date"] is None or ls["end_date"] >= m_start)
        }
        occupancy_rate = min((Decimal(len(occ_unit_ids)) / Decimal(total_units) * Decimal("100")), Decimal("100.00")) if total_units > 0 else Decimal("0.00")

        if prev_collected is not None:
            mom_diff = collected - prev_collected
            mom_pct = ((collected - prev_collected) / prev_collected) * Decimal("100") if prev_collected > 0 else (Decimal("100.00") if collected > 0 else Decimal("0.00"))
        else:
            mom_diff = mom_pct = None
        net_mom_diff = (net_income - prev_net_income) if prev_net_income is not None else None

        has_activity = billed > 0 or collected > 0 or expenses_amt > 0
        if net_income < 0:
            status_code, status_label, status_class = "DEFICIT", "Net Deficit", "bg-danger-subtle text-danger border-danger-subtle"
            attention_months_count += 1
            deficit_months_count += 1
        elif billed > 0 and collection_rate < Decimal("85.00"):
            status_code, status_label, status_class = "LOW_COLLECTION", "Follow Up Arrears", "bg-warning-subtle text-dark border-warning-subtle"
            attention_months_count += 1
        elif collected > 0 and expense_ratio > Decimal("35.00"):
            status_code, status_label, status_class = "HIGH_EXPENSE", "Review Expenses", "bg-info-subtle text-dark border-info-subtle"
            attention_months_count += 1
        elif has_activity:
            status_code, status_label, status_class = "HEALTHY", "Healthy", "bg-success-subtle text-success border-success-subtle"
        else:
            status_code, status_label, status_class = "IDLE", "No Activity", "bg-light text-muted border"

        total_billed_all += billed
        total_collected_all += collected
        total_uncollected_all += uncollected
        total_expenses_all += expenses_amt
        total_net_income_all += net_income

        mom_rows.append({
            "month_start": m_start,
            "month_label": m_start.strftime("%b %Y"),
            "billed": billed,
            "collected": collected,
            "uncollected": uncollected,
            "expenses": expenses_amt,
            "net_income": net_income,
            "collection_rate": round(collection_rate, 1),
            "expense_ratio": round(expense_ratio, 1),
            "occupancy_rate": round(occupancy_rate, 1),
            "mom_diff": mom_diff,
            "mom_pct": round(mom_pct, 1) if mom_pct is not None else None,
            "net_mom_diff": net_mom_diff,
            "status_code": status_code,
            "status_label": status_label,
            "status_class": status_class,
        })
        prev_collected = collected
        prev_net_income = net_income

    months_count_actual = len(mom_rows)
    avg_monthly_collected = (total_collected_all / Decimal(months_count_actual)) if months_count_actual > 0 else Decimal("0.00")
    avg_monthly_expenses = (total_expenses_all / Decimal(months_count_actual)) if months_count_actual > 0 else Decimal("0.00")
    overall_collection_rate = min((total_collected_all / total_billed_all * Decimal("100")), Decimal("100.00")) if total_billed_all > 0 else Decimal("0.00")
    overall_expense_ratio = (total_expenses_all / total_collected_all * Decimal("100")) if total_collected_all > 0 else Decimal("0.00")
    active_rows = [r for r in mom_rows if r["collected"] > 0 or r["expenses"] > 0 or r["billed"] > 0]
    display_rows = list(reversed(mom_rows))

    if export_format == "pdf":
        headers = ["Month", "Billed", "Collected", "Uncollected", "Expenses", "Net Income", "Coll. %", "Exp. %", "Occ. %", "Status"]
        pdf_rows = [
            [
                r["month_label"],
                f"{r['billed']:,.2f}",
                f"{r['collected']:,.2f}",
                f"{r['uncollected']:,.2f}",
                f"{r['expenses']:,.2f}",
                f"{r['net_income']:,.2f}",
                f"{r['collection_rate']}%",
                f"{r['expense_ratio']}%",
                f"{r['occupancy_rate']}%",
                r["status_label"],
            ]
            for r in display_rows
        ]
        scope_label = selected_property.name if selected_property else "All Properties"
        return render_report_pdf_response(
            request,
            filename="month_on_month_report.pdf",
            title="Month-on-Month Performance Report",
            subtitle=f"Scope: {scope_label} | Months: {months_count_actual}",
            template_name="management/pdf/month_on_month_pdf.html",
            context={
                "today": today,
                "selected_property": selected_property,
                "mom_rows": display_rows,
                "total_billed": total_billed_all,
                "total_collected": total_collected_all,
                "total_uncollected": total_uncollected_all,
                "total_expenses": total_expenses_all,
                "total_net_income": total_net_income_all,
                "overall_collection_rate": round(overall_collection_rate, 1),
                "overall_expense_ratio": round(overall_expense_ratio, 1),
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    return render(
        request,
        "management/reports/month_on_month_report.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "available_years": available_years,
            "selected_year": selected_year_str,
            "months_filter": months_back_str,
            "quick_range": quick_range,
            "mom_rows": display_rows,
            "chart_labels": json.dumps([r["month_label"] for r in mom_rows]),
            "chart_billed": json.dumps([float(r["billed"]) for r in mom_rows]),
            "chart_collected": json.dumps([float(r["collected"]) for r in mom_rows]),
            "chart_uncollected": json.dumps([float(r["uncollected"]) for r in mom_rows]),
            "chart_expenses": json.dumps([float(r["expenses"]) for r in mom_rows]),
            "chart_net_income": json.dumps([float(r["net_income"]) for r in mom_rows]),
            "chart_collection_rate": json.dumps([float(r["collection_rate"]) for r in mom_rows]),
            "chart_expense_ratio": json.dumps([float(r["expense_ratio"]) for r in mom_rows]),
            "chart_occupancy": json.dumps([float(r["occupancy_rate"]) for r in mom_rows]),
            "total_billed": total_billed_all,
            "total_collected": total_collected_all,
            "total_uncollected": total_uncollected_all,
            "total_expenses": total_expenses_all,
            "total_net_income": total_net_income_all,
            "avg_monthly_collected": avg_monthly_collected,
            "avg_monthly_expenses": avg_monthly_expenses,
            "overall_collection_rate": round(overall_collection_rate, 1),
            "overall_expense_ratio": round(overall_expense_ratio, 1),
            "best_collection_month": max(active_rows, key=lambda r: r["collected"]) if active_rows else None,
            "peak_expense_month": max(active_rows, key=lambda r: r["expenses"]) if active_rows else None,
            "attention_months_count": attention_months_count,
            "deficit_months_count": deficit_months_count,
            "today": today,
            "active_nav": "reports",
            "active_report": "month-on-month",
        },
    )


@management_access_required
def year_on_year_report_view(request):
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()

    selected_property_id = (request.GET.get("property") or "").strip()
    compare_mode = (request.GET.get("mode") or "full").strip().lower()
    if compare_mode not in {"full", "ytd"}:
        compare_mode = "full"
    export_format = _export_format(request)

    scoped_properties = properties
    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            scoped_properties = properties.filter(pk=selected_property.pk)

    completed_val = Payment.Status.COMPLETED if hasattr(Payment, "Status") else "COMPLETED"
    invoices_qs = RentInvoice.objects.filter(lease__unit__property__in=scoped_properties)
    payments_qs = Payment.objects.filter(invoice__lease__unit__property__in=scoped_properties, status=completed_val)
    expenses_qs = Expense.objects.filter(property__in=scoped_properties)
    leases_qs = Lease.objects.filter(unit__property__in=scoped_properties)

    invoice_records = list(invoices_qs.values("billing_month", "created_at", "amount_due"))
    payment_records = list(payments_qs.values("payment_date", "created_at", "amount"))
    expense_records = list(expenses_qs.values("expense_date", "created_at", "amount"))
    lease_records = list(leases_qs.values("unit_id", "start_date", "end_date"))

    years_set = {today.year, today.year - 1}
    for inv in invoice_records:
        ref = inv["billing_month"] or (inv["created_at"].date() if hasattr(inv["created_at"], "date") else inv["created_at"])
        if ref:
            years_set.add(ref.year)
    for pay in payment_records:
        raw_p = pay["payment_date"] or pay["created_at"]
        p_date = raw_p.date() if hasattr(raw_p, "date") else raw_p
        if p_date:
            years_set.add(p_date.year)
    for exp in expense_records:
        raw_e = exp["expense_date"] or exp["created_at"]
        e_date = raw_e.date() if hasattr(raw_e, "date") else raw_e
        if e_date:
            years_set.add(e_date.year)

    sorted_years = sorted(years_set)
    total_units = Unit.objects.filter(property__in=scoped_properties).count()
    seasonality_by_year = {yr: [0.0] * 12 for yr in sorted_years}

    yoy_rows = []
    prev_collected = prev_net_income = prev_expenses = None
    grand_billed = grand_collected = grand_uncollected = grand_expenses = grand_net_income = Decimal("0.00")

    for yr in sorted_years:
        year_start = today.replace(year=yr, month=1, day=1)
        if compare_mode == "ytd":
            try:
                cutoff_inclusive = today.replace(year=yr)
            except ValueError:
                cutoff_inclusive = today.replace(year=yr, day=28)
            period_end_exclusive = cutoff_inclusive + timedelta(days=1)
            months_evaluated = today.month
        else:
            period_end_exclusive = today.replace(year=yr + 1, month=1, day=1)
            months_evaluated = 12

        billed = sum(
            (inv["amount_due"] or Decimal("0.00"))
            for inv in invoice_records
            if (ref := inv["billing_month"] or (inv["created_at"].date() if hasattr(inv["created_at"], "date") else inv["created_at"]))
            and year_start <= ref < period_end_exclusive
        )
        collected = Decimal("0.00")
        for pay in payment_records:
            raw_p = pay["payment_date"] or pay["created_at"]
            p_date = raw_p.date() if hasattr(raw_p, "date") else raw_p
            if p_date and year_start <= p_date < period_end_exclusive:
                amt = pay["amount"] or Decimal("0.00")
                collected += amt
                seasonality_by_year[yr][p_date.month - 1] += float(amt)
        expenses_amt = sum(
            (exp["amount"] or Decimal("0.00"))
            for exp in expense_records
            if (raw_e := exp["expense_date"] or exp["created_at"])
            and (e_date := raw_e.date() if hasattr(raw_e, "date") else raw_e)
            and year_start <= e_date < period_end_exclusive
        )

        net_income = collected - expenses_amt
        uncollected = max(billed - collected, Decimal("0.00"))
        collection_rate = min((collected / billed * Decimal("100")), Decimal("100.00")) if billed > 0 else Decimal("0.00")
        expense_ratio = (expenses_amt / collected * Decimal("100")) if collected > 0 else (Decimal("100.00") if expenses_amt > 0 else Decimal("0.00"))
        profit_margin = (net_income / collected * Decimal("100")) if collected > 0 else Decimal("0.00")

        occ_rates = []
        for m in range(1, months_evaluated + 1):
            m_start = today.replace(year=yr, month=m, day=1)
            m_next = today.replace(year=yr + 1, month=1, day=1) if m == 12 else today.replace(year=yr, month=m + 1, day=1)
            occ_units = {
                ls["unit_id"]
                for ls in lease_records
                if ls["unit_id"] and ls["start_date"] and ls["start_date"] < m_next and (ls["end_date"] is None or ls["end_date"] >= m_start)
            }
            occ_rates.append(min((Decimal(len(occ_units)) / Decimal(total_units) * Decimal("100")), Decimal("100.00")) if total_units > 0 else Decimal("0.00"))
        avg_occupancy = (sum(occ_rates) / Decimal(len(occ_rates))) if occ_rates else Decimal("0.00")

        if prev_collected is not None:
            rev_yoy_diff = collected - prev_collected
            rev_yoy_pct = ((collected - prev_collected) / prev_collected) * Decimal("100") if prev_collected > 0 else (Decimal("100.00") if collected > 0 else Decimal("0.00"))
        else:
            rev_yoy_diff = rev_yoy_pct = None
        if prev_net_income is not None:
            noi_yoy_diff = net_income - prev_net_income
            noi_yoy_pct = ((net_income - prev_net_income) / abs(prev_net_income)) * Decimal("100") if abs(prev_net_income) > 0 else (Decimal("100.00") if net_income > 0 else Decimal("0.00"))
        else:
            noi_yoy_diff = noi_yoy_pct = None
        exp_yoy_diff = (expenses_amt - prev_expenses) if prev_expenses is not None else None

        has_activity = billed > 0 or collected > 0 or expenses_amt > 0
        if net_income < 0:
            signal_label, signal_class = "Net Deficit", "bg-danger-subtle text-danger border-danger-subtle"
        elif rev_yoy_pct is not None and rev_yoy_pct < 0 and has_activity:
            signal_label, signal_class = "Revenue Contraction", "bg-warning-subtle text-dark border-warning-subtle"
        elif billed > 0 and collection_rate < Decimal("85.00"):
            signal_label, signal_class = "Arrears Drag", "bg-warning-subtle text-dark border-warning-subtle"
        elif collected > 0 and expense_ratio > Decimal("35.00"):
            signal_label, signal_class = "High Expense Ratio", "bg-info-subtle text-dark border-info-subtle"
        elif has_activity:
            signal_label, signal_class = "Growth / Healthy", "bg-success-subtle text-success border-success-subtle"
        else:
            signal_label, signal_class = "No Activity", "bg-light text-muted border"

        grand_billed += billed
        grand_collected += collected
        grand_uncollected += uncollected
        grand_expenses += expenses_amt
        grand_net_income += net_income

        yoy_rows.append({
            "year": yr,
            "is_current_year": yr == today.year,
            "billed": billed,
            "collected": collected,
            "uncollected": uncollected,
            "expenses": expenses_amt,
            "net_income": net_income,
            "collection_rate": round(collection_rate, 1),
            "expense_ratio": round(expense_ratio, 1),
            "profit_margin": round(profit_margin, 1),
            "avg_occupancy": round(avg_occupancy, 1),
            "rev_yoy_diff": rev_yoy_diff,
            "rev_yoy_pct": round(rev_yoy_pct, 1) if rev_yoy_pct is not None else None,
            "noi_yoy_diff": noi_yoy_diff,
            "noi_yoy_pct": round(noi_yoy_pct, 1) if noi_yoy_pct is not None else None,
            "exp_yoy_diff": exp_yoy_diff,
            "signal_label": signal_label,
            "signal_class": signal_class,
        })
        prev_collected, prev_net_income, prev_expenses = collected, net_income, expenses_amt

    overall_collection_rate = min((grand_collected / grand_billed * Decimal("100")), Decimal("100.00")) if grand_billed > 0 else Decimal("0.00")
    overall_expense_ratio = (grand_expenses / grand_collected * Decimal("100")) if grand_collected > 0 else Decimal("0.00")
    active_yr_rows = [r for r in yoy_rows if r["collected"] > 0 or r["expenses"] > 0 or r["billed"] > 0]
    display_rows = list(reversed(yoy_rows))

    if export_format == "pdf":
        headers = ["Year", "Billed", "Collected", "Uncollected", "Expenses", "Net Income", "Coll. %", "Exp. %", "Margin %", "Occ. %", "Signal"]
        pdf_rows = [
            [
                str(r["year"]),
                f"{r['billed']:,.2f}",
                f"{r['collected']:,.2f}",
                f"{r['uncollected']:,.2f}",
                f"{r['expenses']:,.2f}",
                f"{r['net_income']:,.2f}",
                f"{r['collection_rate']}%",
                f"{r['expense_ratio']}%",
                f"{r['profit_margin']}%",
                f"{r['avg_occupancy']}%",
                r["signal_label"],
            ]
            for r in display_rows
        ]
        scope_label = selected_property.name if selected_property else "All Properties"
        return render_report_pdf_response(
            request,
            filename="year_on_year_report.pdf",
            title="Year-on-Year Performance Report",
            subtitle=f"Scope: {scope_label} | Mode: {compare_mode.upper()}",
            template_name="management/pdf/year_on_year_pdf.html",
            context={
                "today": today,
                "selected_property": selected_property,
                "compare_mode": compare_mode,
                "yoy_rows": display_rows,
                "grand_billed": grand_billed,
                "grand_collected": grand_collected,
                "grand_uncollected": grand_uncollected,
                "grand_expenses": grand_expenses,
                "grand_net_income": grand_net_income,
                "overall_collection_rate": round(overall_collection_rate, 1),
                "overall_expense_ratio": round(overall_expense_ratio, 1),
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    palette = ["rgb(108, 117, 125)", "rgb(217, 119, 6)", "rgb(25, 135, 84)", "rgb(13, 110, 253)"]
    seasonality_datasets = [
        {
            "label": str(yr),
            "data": seasonality_by_year[yr],
            "borderColor": palette[idx % len(palette)],
            "backgroundColor": palette[idx % len(palette)],
            "borderWidth": 2.5 if yr == today.year else 1.75,
            "tension": 0.25,
            "fill": False,
        }
        for idx, yr in enumerate(sorted_years[-4:])
    ]

    return render(
        request,
        "management/reports/year_on_year_report.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "compare_mode": compare_mode,
            "yoy_rows": display_rows,
            "current_yr_row": next((r for r in yoy_rows if r["year"] == today.year), None),
            "prior_yr_row": next((r for r in yoy_rows if r["year"] == today.year - 1), None),
            "best_noi_year": max(active_yr_rows, key=lambda r: r["net_income"]) if active_yr_rows else None,
            "highest_collection_year": max(active_yr_rows, key=lambda r: r["collected"]) if active_yr_rows else None,
            "grand_billed": grand_billed,
            "grand_collected": grand_collected,
            "grand_uncollected": grand_uncollected,
            "grand_expenses": grand_expenses,
            "grand_net_income": grand_net_income,
            "overall_collection_rate": round(overall_collection_rate, 1),
            "overall_expense_ratio": round(overall_expense_ratio, 1),
            "chart_years": json.dumps([str(r["year"]) for r in yoy_rows]),
            "chart_billed": json.dumps([float(r["billed"]) for r in yoy_rows]),
            "chart_collected": json.dumps([float(r["collected"]) for r in yoy_rows]),
            "chart_expenses": json.dumps([float(r["expenses"]) for r in yoy_rows]),
            "chart_net_income": json.dumps([float(r["net_income"]) for r in yoy_rows]),
            "chart_collection_rate": json.dumps([float(r["collection_rate"]) for r in yoy_rows]),
            "chart_expense_ratio": json.dumps([float(r["expense_ratio"]) for r in yoy_rows]),
            "chart_occupancy": json.dumps([float(r["avg_occupancy"]) for r in yoy_rows]),
            "seasonality_labels": json.dumps(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]),
            "seasonality_datasets": json.dumps(seasonality_datasets),
            "today": today,
            "active_nav": "reports",
            "active_report": "year-on-year",
        },
    )


@management_access_required
def property_grouping_report_view(request):
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()

    group_by = (request.GET.get("group_by") or "category").strip().lower()
    if group_by not in {"category", "city", "unit_type"}:
        group_by = "category"

    selected_property_id = (request.GET.get("property") or "").strip()
    start_date_str = (request.GET.get("start_date") or "").strip()
    end_date_str = (request.GET.get("end_date") or "").strip()
    quick_range = (request.GET.get("range") or "").strip().lower()
    export_format = _export_format(request)

    if quick_range == "ytd":
        start_date_str, end_date_str = today.replace(month=1, day=1).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")
    elif quick_range == "12m":
        start_date_str, end_date_str = (today - timedelta(days=365)).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")
    elif quick_range == "mtd":
        start_date_str, end_date_str = today.replace(day=1).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")

    start_date, start_date_str = _parse_iso_date(start_date_str, None)
    end_date, end_date_str = _parse_iso_date(end_date_str, None)

    scoped_properties = properties
    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            scoped_properties = properties.filter(pk=selected_property.pk)

    completed_val = Payment.Status.COMPLETED if hasattr(Payment, "Status") else "COMPLETED"
    category_choices = dict(Property._meta.get_field("category").choices)
    unit_type_choices = dict(Unit._meta.get_field("unit_type").choices)

    props_list = list(scoped_properties)
    prop_map = {p.pk: p for p in props_list}
    units_list = list(Unit.objects.filter(property__in=scoped_properties).select_related("property"))
    active_occupied_unit_ids = set(
        Lease.objects.filter(unit__property__in=scoped_properties, status=Lease.Status.ACTIVE).values_list("unit_id", flat=True)
    )

    invoices_qs = RentInvoice.objects.filter(lease__unit__property__in=scoped_properties).select_related("lease__unit", "lease__unit__property")
    payments_qs = Payment.objects.filter(invoice__lease__unit__property__in=scoped_properties, status=completed_val).select_related("invoice__lease__unit", "invoice__lease__unit__property")
    expenses_qs = Expense.objects.filter(property__in=scoped_properties).select_related("property")
    pay_date_lookup = _date_lookup_prefix(Payment, "payment_date")

    if start_date:
        invoices_qs = invoices_qs.filter(Q(billing_month__gte=start_date) | Q(billing_month__isnull=True, created_at__date__gte=start_date))
        payments_qs = payments_qs.filter(Q(**{f"{pay_date_lookup}__gte": start_date}) | Q(payment_date__isnull=True, created_at__date__gte=start_date))
        expenses_qs = expenses_qs.filter(expense_date__gte=start_date)
    if end_date:
        invoices_qs = invoices_qs.filter(Q(billing_month__lte=end_date) | Q(billing_month__isnull=True, created_at__date__lte=end_date))
        payments_qs = payments_qs.filter(Q(**{f"{pay_date_lookup}__lte": end_date}) | Q(payment_date__isnull=True, created_at__date__lte=end_date))
        expenses_qs = expenses_qs.filter(expense_date__lte=end_date)

    def _resolve_property_group(prop):
        if group_by == "city":
            raw_city = (prop.city or "").strip()
            return (raw_city.lower() if raw_city else "unspecified"), (raw_city.title() if raw_city else "Unspecified City")
        raw_cat = (prop.category or "OTHER").strip().upper()
        return raw_cat, category_choices.get(raw_cat, raw_cat.replace("_", " ").title())

    def _resolve_unit_group(unit):
        if group_by == "unit_type":
            raw_ut = (unit.unit_type or "OTHER").strip().upper()
            return raw_ut, unit_type_choices.get(raw_ut, raw_ut.replace("_", " ").title())
        return _resolve_property_group(unit.property)

    buckets = {}

    def _ensure_bucket(key, label):
        return buckets.setdefault(key, {
            "key": key,
            "label": label,
            "property_ids": set(),
            "total_units": 0,
            "occupied_units": 0,
            "vacant_units": 0,
            "monthly_rent_potential": Decimal("0.00"),
            "billed": Decimal("0.00"),
            "collected": Decimal("0.00"),
            "expenses": Decimal("0.00"),
            "expenses_estimated": False,
        })

    for prop in props_list:
        if group_by in {"category", "city"}:
            g_key, g_label = _resolve_property_group(prop)
            _ensure_bucket(g_key, g_label)["property_ids"].add(prop.pk)

    for unit in units_list:
        g_key, g_label = _resolve_unit_group(unit)
        b = _ensure_bucket(g_key, g_label)
        b["property_ids"].add(unit.property_id)
        b["total_units"] += 1
        b["monthly_rent_potential"] += unit.monthly_rent or Decimal("0.00")
        if unit.pk in active_occupied_unit_ids or unit.status == Unit.Status.OCCUPIED:
            b["occupied_units"] += 1
        else:
            b["vacant_units"] += 1

    for inv in invoices_qs:
        unit = inv.lease.unit if inv.lease else None
        if unit:
            g_key, g_label = _resolve_unit_group(unit)
            _ensure_bucket(g_key, g_label)["billed"] += inv.amount_due or Decimal("0.00")

    for pay in payments_qs:
        unit = pay.invoice.lease.unit if (pay.invoice and pay.invoice.lease) else None
        if unit:
            g_key, g_label = _resolve_unit_group(unit)
            _ensure_bucket(g_key, g_label)["collected"] += pay.amount or Decimal("0.00")

    if group_by in {"category", "city"}:
        for exp in expenses_qs:
            prop = prop_map.get(exp.property_id)
            if prop:
                g_key, g_label = _resolve_property_group(prop)
                _ensure_bucket(g_key, g_label)["expenses"] += exp.amount or Decimal("0.00")
    else:
        prop_unit_counts = {}
        prop_unit_type_counts = {}
        for unit in units_list:
            prop_unit_counts[unit.property_id] = prop_unit_counts.get(unit.property_id, 0) + 1
            ut_key, ut_label = _resolve_unit_group(unit)
            _ensure_bucket(ut_key, ut_label)
            prop_unit_type_counts.setdefault(unit.property_id, {})
            prop_unit_type_counts[unit.property_id][ut_key] = prop_unit_type_counts[unit.property_id].get(ut_key, 0) + 1

        for exp in expenses_qs:
            amt = exp.amount or Decimal("0.00")
            total_p_units = prop_unit_counts.get(exp.property_id, 0)
            if total_p_units > 0:
                for ut_key, count_in_prop in prop_unit_type_counts.get(exp.property_id, {}).items():
                    buckets[ut_key]["expenses"] += (Decimal(count_in_prop) / Decimal(total_p_units)) * amt
                    buckets[ut_key]["expenses_estimated"] = True

    group_rows = []
    total_units_all = total_occupied_all = total_vacant_all = 0
    total_potential_all = total_billed_all = total_collected_all = total_uncollected_all = total_expenses_all = total_net_income_all = Decimal("0.00")

    for b in buckets.values():
        t_units, occ_units, vac_units = b["total_units"], b["occupied_units"], b["vacant_units"]
        billed, collected = b["billed"], b["collected"]
        expenses_amt = b["expenses"].quantize(Decimal("0.01"))
        uncollected = max(billed - collected, Decimal("0.00"))
        net_income = collected - expenses_amt

        occupancy_rate = min((Decimal(occ_units) / Decimal(t_units) * Decimal("100")), Decimal("100.00")) if t_units > 0 else Decimal("0.00")
        collection_rate = min((collected / billed * Decimal("100")), Decimal("100.00")) if billed > 0 else Decimal("0.00")
        expense_ratio = (expenses_amt / collected * Decimal("100")) if collected > 0 else (Decimal("100.00") if expenses_amt > 0 else Decimal("0.00"))
        rev_per_unit = (collected / Decimal(t_units)) if t_units > 0 else Decimal("0.00")

        if net_income < 0:
            signal_label, signal_class = "Net Deficit", "bg-danger-subtle text-danger border-danger-subtle"
        elif t_units > 0 and occupancy_rate < Decimal("75.00"):
            signal_label, signal_class = "High Vacancy", "bg-warning-subtle text-dark border-warning-subtle"
        elif billed > 0 and collection_rate < Decimal("85.00"):
            signal_label, signal_class = "Arrears Risk", "bg-warning-subtle text-dark border-warning-subtle"
        elif collected > 0 and expense_ratio > Decimal("35.00"):
            signal_label, signal_class = "High Cost Ratio", "bg-info-subtle text-dark border-info-subtle"
        elif t_units > 0 or billed > 0 or collected > 0:
            signal_label, signal_class = "Strong Performer", "bg-success-subtle text-success border-success-subtle"
        else:
            signal_label, signal_class = "No Activity", "bg-light text-muted border"

        total_units_all += t_units
        total_occupied_all += occ_units
        total_vacant_all += vac_units
        total_potential_all += b["monthly_rent_potential"]
        total_billed_all += billed
        total_collected_all += collected
        total_uncollected_all += uncollected
        total_expenses_all += expenses_amt
        total_net_income_all += net_income

        group_rows.append({
            "key": b["key"],
            "label": b["label"],
            "property_count": len(b["property_ids"]),
            "total_units": t_units,
            "occupied_units": occ_units,
            "vacant_units": vac_units,
            "occupancy_rate": round(occupancy_rate, 1),
            "monthly_rent_potential": b["monthly_rent_potential"],
            "billed": billed,
            "collected": collected,
            "uncollected": uncollected,
            "expenses": expenses_amt,
            "expenses_estimated": b["expenses_estimated"],
            "expense_ratio": round(expense_ratio, 1),
            "net_income": net_income,
            "collection_rate": round(collection_rate, 1),
            "rev_per_unit": rev_per_unit,
            "signal_label": signal_label,
            "signal_class": signal_class,
            "revenue_share": Decimal("0.0"),
        })

    for row in group_rows:
        if total_collected_all > 0:
            row["revenue_share"] = round((row["collected"] / total_collected_all) * Decimal("100"), 1)
    group_rows.sort(key=lambda r: (r["collected"], r["total_units"]), reverse=True)

    overall_occupancy = min((Decimal(total_occupied_all) / Decimal(total_units_all) * Decimal("100")), Decimal("100.00")) if total_units_all > 0 else Decimal("0.00")
    overall_collection_rate = min((total_collected_all / total_billed_all * Decimal("100")), Decimal("100.00")) if total_billed_all > 0 else Decimal("0.00")
    overall_expense_ratio = (total_expenses_all / total_collected_all * Decimal("100")) if total_collected_all > 0 else Decimal("0.00")
    overall_rev_per_unit = (total_collected_all / Decimal(total_units_all)) if total_units_all > 0 else Decimal("0.00")

    group_by_labels = {"category": "Property Category", "city": "City / Location", "unit_type": "Unit Type"}
    group_by_label = group_by_labels[group_by]

    if export_format == "pdf":
        headers = [group_by_label, "Props", "Units", "Occ. %", "Billed", "Collected", "Expenses", "Net Income", "Coll. %", "Rev/Unit", "Share %", "Signal"]
        pdf_rows = [
            [
                r["label"],
                str(r["property_count"]),
                f"{r['occupied_units']}/{r['total_units']}",
                f"{r['occupancy_rate']}%",
                f"{r['billed']:,.2f}",
                f"{r['collected']:,.2f}",
                f"{r['expenses']:,.2f}" + ("*" if r["expenses_estimated"] else ""),
                f"{r['net_income']:,.2f}",
                f"{r['collection_rate']}%",
                f"{r['rev_per_unit']:,.2f}",
                f"{r['revenue_share']}%",
                r["signal_label"],
            ]
            for r in group_rows
        ]
        scope_label = selected_property.name if selected_property else "All Properties"
        period_label = f"{start_date_str or 'All'} to {end_date_str or today.strftime('%Y-%m-%d')}"
        return render_report_pdf_response(
            request,
            filename=f"property_grouping_{group_by}.pdf",
            title=f"Property Grouping Report ({group_by_label})",
            subtitle=f"Scope: {scope_label} | Period: {period_label}",
            template_name="management/pdf/property_grouping_pdf.html",
            context={
                "today": today,
                "selected_property": selected_property,
                "group_by": group_by,
                "group_by_label": group_by_label,
                "start_date": start_date_str,
                "end_date": end_date_str,
                "group_rows": group_rows,
                "total_properties_count": len(props_list),
                "total_units": total_units_all,
                "total_occupied": total_occupied_all,
                "total_vacant": total_vacant_all,
                "total_potential": total_potential_all,
                "total_billed": total_billed_all,
                "total_collected": total_collected_all,
                "total_uncollected": total_uncollected_all,
                "total_expenses": total_expenses_all,
                "total_net_income": total_net_income_all,
                "overall_occupancy": round(overall_occupancy, 1),
                "overall_collection_rate": round(overall_collection_rate, 1),
                "overall_expense_ratio": round(overall_expense_ratio, 1),
                "overall_rev_per_unit": overall_rev_per_unit,
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    return render(
        request,
        "management/reports/property_grouping_report.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "group_by": group_by,
            "group_by_label": group_by_label,
            "start_date": start_date_str,
            "end_date": end_date_str,
            "quick_range": quick_range,
            "group_rows": group_rows,
            "top_noi_group": max(group_rows, key=lambda r: r["net_income"]) if group_rows else None,
            "lowest_occ_group": min([r for r in group_rows if r["total_units"] > 0], key=lambda r: r["occupancy_rate"]) if any(r["total_units"] > 0 for r in group_rows) else None,
            "total_properties_count": len(props_list),
            "total_units": total_units_all,
            "total_occupied": total_occupied_all,
            "total_vacant": total_vacant_all,
            "total_potential": total_potential_all,
            "total_billed": total_billed_all,
            "total_collected": total_collected_all,
            "total_uncollected": total_uncollected_all,
            "total_expenses": total_expenses_all,
            "total_net_income": total_net_income_all,
            "overall_occupancy": round(overall_occupancy, 1),
            "overall_collection_rate": round(overall_collection_rate, 1),
            "overall_expense_ratio": round(overall_expense_ratio, 1),
            "overall_rev_per_unit": overall_rev_per_unit,
            "chart_labels": json.dumps([r["label"] for r in group_rows]),
            "chart_collected": json.dumps([float(r["collected"]) for r in group_rows]),
            "chart_expenses": json.dumps([float(r["expenses"]) for r in group_rows]),
            "chart_net_income": json.dumps([float(r["net_income"]) for r in group_rows]),
            "chart_occupancy": json.dumps([float(r["occupancy_rate"]) for r in group_rows]),
            "chart_collection_rate": json.dumps([float(r["collection_rate"]) for r in group_rows]),
            "chart_rev_per_unit": json.dumps([float(r["rev_per_unit"]) for r in group_rows]),
            "today": today,
            "active_nav": "reports",
            "active_report": "property-grouping",
        },
    )


@management_access_required
def deleted_tenants_report_view(request):
    properties = get_accessible_properties(request).order_by("name")
    company = get_company(request)
    today = timezone.localdate()

    selected_property_id = (request.GET.get("property") or "").strip()
    condition_filter = (request.GET.get("condition") or "ALL").strip().upper()
    start_date_str = (request.GET.get("start_date") or "").strip()
    end_date_str = (request.GET.get("end_date") or "").strip()
    search_query = (request.GET.get("search") or "").strip()
    export_format = _export_format(request)

    start_date, start_date_str = _parse_iso_date(start_date_str, None)
    end_date, end_date_str = _parse_iso_date(end_date_str, None)

    scoped_properties = properties
    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            scoped_properties = properties.filter(pk=selected_property.pk)

    scope_filter = Q(leases__unit__property__in=scoped_properties) | Q(unit__property__in=scoped_properties)
    if company is not None and not selected_property:
        scope_filter = scope_filter | Q(company=company)

    vacated_tenants_qs = (
        Tenant.objects.filter(scope_filter)
        .filter(Q(occupancy_status=Tenant.OccupancyStatus.VACATED) | Q(vacated_at__isnull=False))
        .select_related("user", "company", "unit", "unit__property")
        .prefetch_related(
            Prefetch("leases", queryset=Lease.objects.select_related("unit", "unit__property").order_by("-end_date", "-start_date", "-id")),
            "leases__invoices",
            "vacation_requests",
        )
        .order_by("-vacated_at", "-updated_at", "-id")
        .distinct()
    )

    if search_query:
        vacated_tenants_qs = vacated_tenants_qs.filter(
            Q(user__first_name__icontains=search_query)
            | Q(user__last_name__icontains=search_query)
            | Q(user__username__icontains=search_query)
            | Q(phone__icontains=search_query)
            | Q(national_id__icontains=search_query)
            | Q(leases__unit__unit_number__icontains=search_query)
            | Q(leases__unit__property__name__icontains=search_query)
            | Q(unit__unit_number__icontains=search_query)
        ).distinct()

    maint_qs = MaintenanceRequest.objects.filter(unit__property__in=scoped_properties).select_related("tenant", "tenant__user", "unit", "unit__property").order_by("-reported_at", "-id")
    maint_by_tenant, maint_by_unit = {}, {}
    for m_req in maint_qs:
        if getattr(m_req, "tenant_id", None):
            maint_by_tenant.setdefault(m_req.tenant_id, []).append(m_req)
        if getattr(m_req, "unit_id", None):
            maint_by_unit.setdefault(m_req.unit_id, []).append(m_req)

    deposit_damage_expenses = list(
        Expense.objects.filter(
            property__in=scoped_properties,
            category=Expense.Category.TENANT_DAMAGE,
            funding_source=Expense.FundingSource.DEPOSIT,
        ).select_related("property", "unit", "related_lease").order_by("-expense_date", "-id")
    )

    damage_keywords = {
        "damage", "damaged", "broken", "crack", "cracked", "leak", "leaking",
        "hole", "burn", "burnt", "stain", "flood", "fire", "structural",
        "vandal", "shatter", "dent", "faulty", "electrical", "plumbing", "repair",
    }

    def _is_damage_related(text_blob):
        low = (text_blob or "").lower()
        return any(kw in low for kw in damage_keywords)

    tenant_rows = []
    total_vacated_count = damage_flagged_count = clean_exit_count = open_repairs_count = 0
    total_damage_expenses = total_unsettled_balance = Decimal("0.00")
    scoped_prop_ids = {p.pk for p in scoped_properties}

    for t in vacated_tenants_qs:
        tenant_leases = [ls for ls in t.leases.all() if ls.unit and ls.unit.property_id in scoped_prop_ids]
        tenant_lease_ids = {ls.pk for ls in tenant_leases}
        latest_lease = tenant_leases[0] if tenant_leases else None
        last_unit = latest_lease.unit if (latest_lease and latest_lease.unit) else t.unit
        last_property = last_unit.property if (last_unit and last_unit.property) else None

        if t.vacated_at:
            vacate_date_val = t.vacated_at.date() if hasattr(t.vacated_at, "date") else t.vacated_at
        elif latest_lease and latest_lease.end_date:
            vacate_date_val = latest_lease.end_date
        elif getattr(t, "updated_at", None):
            vacate_date_val = t.updated_at.date() if hasattr(t.updated_at, "date") else t.updated_at
        else:
            vacate_date_val = None

        if start_date and vacate_date_val and vacate_date_val < start_date:
            continue
        if end_date and vacate_date_val and vacate_date_val > end_date:
            continue

        tenant_name = t.user.get_full_name() or t.user.username if getattr(t, "user", None) else str(t)
        v_reqs = list(t.vacation_requests.all())
        exit_notes = []
        for vr in v_reqs:
            if vr.admin_notes:
                exit_notes.append(vr.admin_notes.strip())
            if vr.reason:
                exit_notes.append(f"Vacate Reason: {vr.reason.strip()}")

        seen_maint_ids, combined_maint = set(), []
        for m_item in maint_by_tenant.get(t.pk, []):
            if m_item.pk not in seen_maint_ids:
                seen_maint_ids.add(m_item.pk)
                combined_maint.append(m_item)

        lease_unit_ids = {ls.unit_id for ls in tenant_leases if ls.unit_id}
        if t.unit_id:
            lease_unit_ids.add(t.unit_id)
        lease_start_dates = [ls.start_date for ls in tenant_leases if ls.start_date]
        earliest_stay = min(lease_start_dates) if lease_start_dates else None
        latest_stay_end = vacate_date_val or today

        for u_id in lease_unit_ids:
            for m_item in maint_by_unit.get(u_id, []):
                if m_item.pk in seen_maint_ids:
                    continue
                rep_date = m_item.reported_at.date() if hasattr(m_item.reported_at, "date") else m_item.reported_at
                within_stay = True
                if earliest_stay and rep_date and rep_date < earliest_stay:
                    within_stay = False
                if latest_stay_end and rep_date and rep_date > (latest_stay_end + timedelta(days=30)):
                    within_stay = False
                if within_stay:
                    seen_maint_ids.add(m_item.pk)
                    combined_maint.append(m_item)

        damage_history_items = []
        open_issues_count = 0
        tenant_damage_expense = Decimal("0.00")

        for m_item in combined_maint:
            title_txt = getattr(m_item, "title", "") or getattr(m_item, "subject", "") or ""
            desc_txt = getattr(m_item, "description", "") or ""
            cat_txt = str(getattr(m_item, "category", "") or "General").replace("_", " ").title()
            status_raw = str(getattr(m_item, "status", "") or "").upper()
            status_label = m_item.get_status_display() if hasattr(m_item, "get_status_display") else status_raw.replace("_", " ").title()
            rep_date = m_item.reported_at.date() if hasattr(m_item, "reported_at") and m_item.reported_at else None
            is_damage = _is_damage_related(f"{cat_txt} {title_txt} {desc_txt}")
            is_open = status_raw not in {"RESOLVED", "COMPLETED", "CLOSED", "CANCELLED"}
            if is_open:
                open_issues_count += 1
            summary_line = title_txt or desc_txt or f"{cat_txt} Request"
            if desc_txt and title_txt and desc_txt.lower() not in title_txt.lower():
                summary_line = f"{title_txt} — {desc_txt}"
            damage_history_items.append({
                "source": "Maintenance Request",
                "date": rep_date,
                "category": cat_txt,
                "description": summary_line,
                "status": status_label,
                "is_open": is_open,
                "is_damage": is_damage,
                "cost": None,
            })

        for vr in v_reqs:
            if _is_damage_related(f"{vr.reason or ''} {vr.admin_notes or ''}"):
                vr_date = vr.reviewed_at.date() if getattr(vr, "reviewed_at", None) and hasattr(vr.reviewed_at, "date") else vr.vacate_date
                damage_history_items.append({
                    "source": "Exit / Handover Note",
                    "date": vr_date,
                    "category": "Handover Inspection",
                    "description": vr.admin_notes.strip() if vr.admin_notes else vr.reason.strip(),
                    "status": vr.get_status_display() if hasattr(vr, "get_status_display") else vr.status,
                    "is_open": False,
                    "is_damage": True,
                    "cost": None,
                })

        for exp in deposit_damage_expenses:
            matched = bool(exp.related_lease_id and exp.related_lease_id in tenant_lease_ids) or (
                not exp.related_lease_id and exp.unit_id and exp.unit_id in lease_unit_ids
            )
            if matched:
                exp_amt = exp.amount or Decimal("0.00")
                tenant_damage_expense += exp_amt
                damage_history_items.append({
                    "source": "Move-Out Deposit Deduction",
                    "date": exp.expense_date,
                    "category": "Tenant Damage (Deposit)",
                    "description": exp.title or exp.description or "Move-out damage deduction",
                    "status": exp.get_status_display() if hasattr(exp, "get_status_display") else exp.status,
                    "is_open": False,
                    "is_damage": True,
                    "cost": exp_amt,
                })

        unsettled_balance = Decimal("0.00")
        for ls in tenant_leases:
            for inv in ls.invoices.all():
                if inv.status != RentInvoice.Status.CANCELLED:
                    unsettled_balance += max((inv.amount_due or Decimal("0.00")) - (inv.amount_paid or Decimal("0.00")), Decimal("0.00"))

        has_any_damage = any(item["is_damage"] for item in damage_history_items) or tenant_damage_expense > 0
        damage_count = sum(1 for item in damage_history_items if item["is_damage"])

        if open_issues_count > 0:
            condition_label, condition_class = "Open Repairs", "bg-danger-subtle text-danger border-danger-subtle"
            condition_summary = exit_notes[0] if exit_notes else (damage_history_items[0]["description"] if damage_history_items else f"{open_issues_count} open maintenance/repair item(s) recorded.")
        elif has_any_damage:
            condition_label, condition_class = "Damage Recorded", "bg-warning-subtle text-dark border-warning-subtle"
            condition_summary = exit_notes[0] if exit_notes else damage_history_items[0]["description"]
        else:
            condition_label, condition_class = "Clean / No Damage", "bg-success-subtle text-success border-success-subtle"
            condition_summary = exit_notes[0] if exit_notes else "No move-out deposit deductions or damage incidents recorded."

        if condition_filter == "DAMAGE" and not (has_any_damage or open_issues_count > 0):
            continue
        if condition_filter == "OPEN_REPAIRS" and open_issues_count == 0:
            continue
        if condition_filter == "CLEAN" and (has_any_damage or open_issues_count > 0):
            continue
        if condition_filter == "UNSETTLED" and unsettled_balance <= 0:
            continue

        security_deposit = latest_lease.security_deposit if latest_lease else Decimal("0.00")
        total_vacated_count += 1
        if has_any_damage or open_issues_count > 0:
            damage_flagged_count += 1
        else:
            clean_exit_count += 1
        if open_issues_count > 0:
            open_repairs_count += 1
        total_damage_expenses += tenant_damage_expense
        total_unsettled_balance += unsettled_balance

        tenant_rows.append({
            "tenant_id": t.pk,
            "tenant_name": tenant_name,
            "phone": getattr(t, "phone", "") or "—",
            "property_name": last_property.name if last_property else "—",
            "unit_number": last_unit.unit_number if last_unit else "—",
            "vacated_date": vacate_date_val,
            "security_deposit": security_deposit,
            "damage_expense": tenant_damage_expense,
            "net_deposit_after_damage": security_deposit - tenant_damage_expense,
            "unsettled_balance": unsettled_balance,
            "condition_label": condition_label,
            "condition_class": condition_class,
            "condition_summary": condition_summary,
            "damage_count": damage_count,
            "open_issues_count": open_issues_count,
            "damage_history_items": damage_history_items,
            "exit_notes": exit_notes,
        })

    clean_exit_rate = round((Decimal(clean_exit_count) / Decimal(total_vacated_count) * Decimal("100")), 1) if total_vacated_count > 0 else Decimal("0.0")

    if export_format == "pdf":
        headers = ["Tenant", "Phone", "Property", "Unit", "Vacated", "Deposit", "Damage Cost", "Net Deposit", "Unsettled Bal.", "Condition"]
        pdf_rows = [
            [
                r["tenant_name"],
                r["phone"],
                r["property_name"],
                r["unit_number"],
                r["vacated_date"].strftime("%d %b %Y") if hasattr(r["vacated_date"], "strftime") else "—",
                f"{r['security_deposit']:,.2f}",
                f"{r['damage_expense']:,.2f}",
                f"{r['net_deposit_after_damage']:,.2f}",
                f"{r['unsettled_balance']:,.2f}",
                r["condition_label"],
            ]
            for r in tenant_rows
        ]
        scope_label = selected_property.name if selected_property else "All Properties"
        period_label = f"{start_date_str or 'All'} to {end_date_str or today.strftime('%Y-%m-%d')}"
        return render_report_pdf_response(
            request,
            filename="vacated_tenants_report.pdf",
            title="Vacated / Deleted Tenants Exit Report",
            subtitle=f"Scope: {scope_label} | Period: {period_label} | Condition: {condition_filter}",
            template_name="management/pdf/deleted_tenants_pdf.html",
            context={
                "today": today,
                "selected_property": selected_property,
                "condition_filter": condition_filter,
                "start_date": start_date_str,
                "end_date": end_date_str,
                "tenant_rows": tenant_rows,
                "total_vacated_count": total_vacated_count,
                "damage_flagged_count": damage_flagged_count,
                "clean_exit_count": clean_exit_count,
                "open_repairs_count": open_repairs_count,
                "clean_exit_rate": clean_exit_rate,
                "total_damage_expenses": total_damage_expenses,
                "total_unsettled_balance": total_unsettled_balance,
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    return render(
        request,
        "management/reports/deleted_tenants_report.html",
        {
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "condition_filter": condition_filter,
            "start_date": start_date_str,
            "end_date": end_date_str,
            "search_query": search_query,
            "tenant_rows": tenant_rows,
            "total_vacated_count": total_vacated_count,
            "damage_flagged_count": damage_flagged_count,
            "clean_exit_count": clean_exit_count,
            "open_repairs_count": open_repairs_count,
            "clean_exit_rate": clean_exit_rate,
            "total_damage_expenses": total_damage_expenses,
            "total_unsettled_balance": total_unsettled_balance,
            "today": today,
            "active_nav": "reports",
            "active_report": "deleted-tenants",
        },
    )


VACATED_LEASE_STATUSES = {"ENDED", "TERMINATED", "EXPIRED", "VACATED"}


def _is_deposit_refunded(lease):
    for attr in ("deposit_refunded", "is_deposit_refunded", "refund_processed", "refunded"):
        if bool(getattr(lease, attr, False)):
            return True
    if hasattr(lease, "vacation_requests"):
        for vr in lease.vacation_requests.all():
            if any(
                bool(getattr(vr, flag, False))
                for flag in ("deposit_refunded", "is_deposit_refunded", "refund_completed", "refunded")
            ):
                return True
            if str(getattr(vr, "status", "") or "").upper() in {"REFUNDED", "COMPLETED", "SETTLED"}:
                return True
    return False


@management_access_required
def report_deposits_view(request):
    properties = get_accessible_properties(request).order_by("name")
    selected_property_id = (request.GET.get("property") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()
    refund_filter = (request.GET.get("refund_status") or "").strip().upper()
    search_query = (request.GET.get("q") or "").strip()
    export_format = _export_format(request)

    leases_qs = (
        Lease.objects.filter(unit__property__in=properties)
        .select_related("unit", "unit__property", "tenant", "tenant__user")
        .order_by("-start_date", "-id")
    )
    if hasattr(Lease, "vacation_requests"):
        leases_qs = leases_qs.prefetch_related("vacation_requests")

    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            leases_qs = leases_qs.filter(unit__property=selected_property)

    if status_filter:
        leases_qs = leases_qs.filter(status__iexact=status_filter)

    if search_query:
        leases_qs = leases_qs.filter(
            Q(unit__unit_number__icontains=search_query)
            | Q(tenant__user__first_name__icontains=search_query)
            | Q(tenant__user__last_name__icontains=search_query)
            | Q(tenant__user__username__icontains=search_query)
        )

    # Pre-aggregate deposit-funded expenses per lease in one query when available
    lease_ids = list(leases_qs.values_list("pk", flat=True))
    deductions_by_lease = {}
    if lease_ids and hasattr(Expense, "related_lease"):
        deductions_by_lease = dict(
            Expense.objects.filter(related_lease_id__in=lease_ids, funding_source="DEPOSIT")
            .values("related_lease_id")
            .annotate(total=Sum("amount"))
            .values_list("related_lease_id", "total")
        )

    rows = []
    total_held = total_deducted = total_balance = Decimal("0.00")
    today = timezone.localdate()

    for lease in leases_qs:
        unit = lease.unit
        water_elec_dep = getattr(unit, "water_electricity_deposit", Decimal("0.00")) or Decimal("0.00")
        one_month_dep = getattr(unit, "one_month_deposit", Decimal("0.00")) or Decimal("0.00")
        held_amount = water_elec_dep + one_month_dep

        if deductions_by_lease:
            deducted_amount = deductions_by_lease.get(lease.pk, Decimal("0.00")) or Decimal("0.00")
        elif hasattr(lease, "expenses"):
            deducted_amount = (
                lease.expenses.filter(funding_source="DEPOSIT").aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
        else:
            deducted_amount = Decimal("0.00")

        net_balance = max(held_amount - deducted_amount, Decimal("0.00"))

        raw_status = str(lease.status or "").upper()
        unit_status = str(getattr(unit, "status", "") or "").upper()
        end_date = getattr(lease, "end_date", None)
        has_vacated = (
            raw_status in VACATED_LEASE_STATUSES
            or unit_status == "VACANT"
            or (end_date is not None and end_date <= today and raw_status != "ACTIVE")
        )

        if has_vacated and net_balance > 0:
            refund_status, refund_badge_type = (
                ("Refunded", "refunded") if _is_deposit_refunded(lease) else ("Not Refunded", "unrefunded")
            )
        elif has_vacated and net_balance == 0:
            refund_status, refund_badge_type = "Settled (KSh 0.00)", "settled"
        else:
            refund_status, refund_badge_type = "Active / Held", "active"

        if refund_filter == "NOT_REFUNDED" and refund_status != "Not Refunded":
            continue
        if refund_filter == "REFUNDED" and refund_status != "Refunded":
            continue

        total_held += held_amount
        total_deducted += deducted_amount
        total_balance += net_balance

        tenant_user = getattr(getattr(lease, "tenant", None), "user", None)
        tenant_name = tenant_user.get_full_name() or tenant_user.username if tenant_user else "Unassigned"

        rows.append({
            "lease": lease,
            "property_name": unit.property.name if unit and unit.property else "—",
            "unit_number": unit.unit_number if unit else "—",
            "tenant_name": tenant_name,
            "status": lease.status,
            "status_display": lease.get_status_display() if hasattr(lease, "get_status_display") else lease.status,
            "water_elec_deposit": water_elec_dep,
            "one_month_deposit": one_month_dep,
            "held_amount": held_amount,
            "deducted_amount": deducted_amount,
            "net_balance": net_balance,
            "has_vacated": has_vacated,
            "refund_status": refund_status,
            "refund_badge_type": refund_badge_type,
        })

    if export_format == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="deposits_report.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "Property", "Unit", "Tenant", "Lease Status", "Water & Elec. Deposit (KES)",
            "1-Month Deposit (KES)", "Held (KES)", "Deducted (KES)", "Net Balance (KES)", "Refund Status",
        ])
        for r in rows:
            writer.writerow([
                r["property_name"],
                r["unit_number"],
                r["tenant_name"],
                r["status_display"],
                f"{r['water_elec_deposit']:.2f}",
                f"{r['one_month_deposit']:.2f}",
                f"{r['held_amount']:.2f}",
                f"{r['deducted_amount']:.2f}",
                f"{r['net_balance']:.2f}",
                r["refund_status"],
            ])
        return response

    if export_format == "pdf":
        headers = [
            "Property", "Unit", "Tenant", "Status", "W&E Dep.",
            "1M Dep.", "Held", "Deducted", "Net Balance", "Refund Status",
        ]
        pdf_rows = [
            [
                r["property_name"],
                r["unit_number"],
                r["tenant_name"],
                r["status_display"],
                f"{r['water_elec_deposit']:,.2f}",
                f"{r['one_month_deposit']:,.2f}",
                f"{r['held_amount']:,.2f}",
                f"{r['deducted_amount']:,.2f}",
                f"{r['net_balance']:,.2f}",
                r["refund_status"],
            ]
            for r in rows
        ]
        scope_label = selected_property.name if selected_property else "All Properties"
        return render_report_pdf_response(
            request,
            filename="deposits_report.pdf",
            title="Security Deposits Report",
            subtitle=f"Scope: {scope_label} | Refund Filter: {refund_filter or 'ALL'}",
            template_name="management/pdf/deposits_report_pdf.html",
            context={
                "today": today,
                "selected_property": selected_property,
                "refund_filter": refund_filter,
                "rows": rows,
                "total_held": total_held,
                "total_deducted": total_deducted,
                "total_balance": total_balance,
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    return render(
        request,
        "management/reports/report_deposits.html",
        {
            "active_nav": "reports",
            "active_report": "deposits",
            "properties": properties,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "status_filter": status_filter,
            "refund_filter": refund_filter,
            "search_query": search_query,
            "rows": rows,
            "total_held": total_held,
            "total_deducted": total_deducted,
            "total_balance": total_balance,
        },
    )


from .access import get_accessible_properties, management_access_required

SETTLED_STATUSES = ("COMPLETED", "PAID", "CONFIRMED", "SUCCESS")
FAILED_STATUSES = ("FAILED", "REVERSED", "CANCELLED")


from xml.sax.saxutils import escape

def _build_reportlab_table_pdf(
    *,
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[str]],
    landscape_mode: bool = True,
) -> bytes:
    """Fallback PDF renderer using ReportLab when WeasyPrint is unavailable."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    page_size = landscape(A4) if landscape_mode else A4
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_size,
        rightMargin=24,
        leftMargin=24,
        topMargin=28,
        bottomMargin=28,
        title=title,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "PdfTitle", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=14, textColor=colors.HexColor("#0f172a")
    )
    sub_style = ParagraphStyle(
        "PdfSub", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, textColor=colors.HexColor("#64748b")
    )
    header_style = ParagraphStyle(
        "PdfHdr", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.5, textColor=colors.whitesmoke
    )
    cell_style = ParagraphStyle(
        "PdfCell", parent=styles["Normal"], fontName="Helvetica", fontSize=7.5, leading=9.5, textColor=colors.HexColor("#0f172a"), wordWrap="CJK"
    )
    cell_num_style = ParagraphStyle(
        "PdfCellNum", parent=cell_style, alignment=2  # TA_RIGHT
    )

    story = [Paragraph(escape(title), title_style)]
    if subtitle:
        story.extend([Spacer(1, 3), Paragraph(escape(subtitle), sub_style)])
    story.append(Spacer(1, 10))

    col_count = max(len(headers), 1)
    usable_width = page_size[0] - 48

    # Weight Description wider and keep Date/Type/Ref compact
    weights = []
    num_cols = set()
    for idx, h in enumerate(headers):
        hl = h.lower()
        if any(k in hl for k in ("debit", "credit", "balance", "amount", "running", "total", "held", "deducted", "expenses", "income", "billed", "collected", "due", "paid")):
            weights.append(1.05)
            num_cols.add(idx)
        elif "description" in hl:
            weights.append(2.4)
        elif "date" in hl:
            weights.append(0.95)
        elif "type" in hl:
            weights.append(0.85)
        else:
            weights.append(1.05)
    weight_sum = sum(weights) or col_count
    col_widths = [usable_width * (w / weight_sum) for w in weights]

    hdr_cells = [
        Paragraph(escape(h), ParagraphStyle("PdfHdrR", parent=header_style, alignment=(2 if i in num_cols else 0)))
        for i, h in enumerate(headers)
    ]
    body_rows = []
    for row in (rows or [["No records match the current filter."]]):
        if len(row) != col_count:
            body_rows.append([Paragraph(escape(str(c)), cell_style) for c in row])
            continue
        body_rows.append([
            Paragraph(escape(str(c)), cell_num_style if i in num_cols else cell_style)
            for i, c in enumerate(row)
        ])

    tbl = Table([hdr_cells] + body_rows, colWidths=col_widths, repeatRows=1)
    style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("PADDING", (0, 0), (-1, -1), 4),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
    ]
    tbl.setStyle(TableStyle(style_cmds))
    story.append(tbl)
    doc.build(story)
    buf.seek(0)
    return buf.getvalue()


def render_report_pdf_response(
    request,
    *,
    filename: str,
    title: str,
    subtitle: str,
    template_name: str,
    context: dict,
    headers: list[str],
    rows: list[list[str]],
    orientation: str = "landscape",
    inline: bool = True,
) -> HttpResponse:
    """Render a server-side PDF via WeasyPrint with ReportLab fallback."""
    enriched = {
        **context,
        "generated_at": timezone.localtime(),
        "orientation": orientation,
        "is_pdf": True,
    }
    html = render_to_string(template_name, enriched, request=request)

    if WEASYPRINT_AVAILABLE:
        pdf_bytes = HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf()
    else:
        pdf_bytes = _build_reportlab_table_pdf(
            title=title,
            subtitle=subtitle,
            headers=headers,
            rows=rows,
            landscape_mode=(orientation == "landscape"),
        )

    disposition = "inline" if inline else "attachment"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    return response


@management_access_required
def report_payment_statement_view(request):
    properties = get_accessible_properties(request).order_by("name")
    selected_property_id = (request.GET.get("property") or "").strip()
    method_filter = (request.GET.get("method") or "").strip().upper()
    # Default statements to settled/completed transactions unless explicitly overridden
    status_filter = (request.GET.get("status") or "COMPLETED").strip().upper()
    date_from = (request.GET.get("date_from") or "").strip()
    date_to = (request.GET.get("date_to") or "").strip()
    search_query = (request.GET.get("q") or "").strip()
    export_format = (request.GET.get("export") or request.GET.get("format") or "").strip().lower()

    payment_fields = {f.name for f in Payment._meta.get_fields()}
    date_field = next(
        (f for f in ("payment_date", "paid_at", "transaction_date", "created_at") if f in payment_fields),
        "id",
    )

    payments_qs = Payment.objects.all()
    rel_paths = []
    if "invoice" in payment_fields:
        payments_qs = payments_qs.filter(invoice__lease__unit__property__in=properties)
        rel_paths.extend([
            "invoice",
            "invoice__lease",
            "invoice__lease__unit",
            "invoice__lease__unit__property",
            "invoice__lease__tenant",
            "invoice__lease__tenant__user",
        ])
    elif "lease" in payment_fields:
        payments_qs = payments_qs.filter(lease__unit__property__in=properties)
        rel_paths.extend([
            "lease",
            "lease__unit",
            "lease__unit__property",
            "lease__tenant",
            "lease__tenant__user",
        ])
    if rel_paths:
        payments_qs = payments_qs.select_related(*rel_paths)

    if selected_property_id.isdigit():
        prop_id = int(selected_property_id)
        if "invoice" in payment_fields:
            payments_qs = payments_qs.filter(invoice__lease__unit__property_id=prop_id)
        elif "lease" in payment_fields:
            payments_qs = payments_qs.filter(lease__unit__property_id=prop_id)

    if method_filter:
        if "payment_method" in payment_fields:
            payments_qs = payments_qs.filter(payment_method__iexact=method_filter)
        elif "method" in payment_fields:
            payments_qs = payments_qs.filter(method__iexact=method_filter)

    if status_filter and status_filter != "ALL" and "status" in payment_fields:
        if status_filter == "COMPLETED":
            payments_qs = payments_qs.filter(status__in=SETTLED_STATUSES)
        elif status_filter == "FAILED":
            payments_qs = payments_qs.filter(status__in=FAILED_STATUSES)
        elif status_filter == "PENDING":
            payments_qs = payments_qs.exclude(status__in=SETTLED_STATUSES + FAILED_STATUSES)
        else:
            payments_qs = payments_qs.filter(status__iexact=status_filter)

    if date_from and date_field != "id":
        lookup = f"{date_field}__date__gte" if date_field in ("paid_at", "created_at") else f"{date_field}__gte"
        payments_qs = payments_qs.filter(**{lookup: date_from})
    if date_to and date_field != "id":
        lookup = f"{date_field}__date__lte" if date_field in ("paid_at", "created_at") else f"{date_field}__lte"
        payments_qs = payments_qs.filter(**{lookup: date_to})

    if search_query:
        q_filter = Q()
        for ref_field in ("reference_number", "reference", "mpesa_receipt_number", "transaction_id"):
            if ref_field in payment_fields:
                q_filter |= Q(**{f"{ref_field}__icontains": search_query})
        if "invoice" in payment_fields:
            q_filter |= Q(invoice__invoice_number__icontains=search_query)
        prefix = "invoice__lease__" if "invoice" in payment_fields else ("lease__" if "lease" in payment_fields else "")
        if prefix:
            q_filter |= (
                Q(**{f"{prefix}unit__unit_number__icontains": search_query})
                | Q(**{f"{prefix}tenant__user__first_name__icontains": search_query})
                | Q(**{f"{prefix}tenant__user__last_name__icontains": search_query})
                | Q(**{f"{prefix}tenant__user__username__icontains": search_query})
            )
        if q_filter:
            payments_qs = payments_qs.filter(q_filter)

    # Order chronologically to compute an accurate running ledger balance
    ordered_payments = list(payments_qs.order_by(date_field, "id"))

    running_collected = Decimal("0.00")
    total_collected = Decimal("0.00")
    total_pending = Decimal("0.00")
    total_failed = Decimal("0.00")
    ledger_rows = []
    dates_seen = []

    for payment in ordered_payments:
        invoice = getattr(payment, "invoice", None)
        lease = getattr(invoice, "lease", None) if invoice else getattr(payment, "lease", None)
        unit = getattr(lease, "unit", None)
        prop = getattr(unit, "property", None)
        tenant_user = getattr(getattr(lease, "tenant", None), "user", None)
        tenant_name = (tenant_user.get_full_name() or tenant_user.username) if tenant_user else "Unassigned"
        amount = getattr(payment, "amount", Decimal("0.00")) or Decimal("0.00")
        raw_status = str(getattr(payment, "status", "COMPLETED") or "COMPLETED").upper()
        tx_date = getattr(payment, date_field, None) if date_field != "id" else None
        if tx_date:
            dates_seen.append(tx_date)

        if raw_status in SETTLED_STATUSES:
            total_collected += amount
            running_collected += amount
            status_badge = "completed"
        elif raw_status in FAILED_STATUSES:
            total_failed += amount
            status_badge = "failed"
        else:
            total_pending += amount
            status_badge = "pending"

        method_display = (
            payment.get_payment_method_display()
            if hasattr(payment, "get_payment_method_display")
            else (
                payment.get_method_display()
                if hasattr(payment, "get_method_display")
                else (getattr(payment, "payment_method", None) or getattr(payment, "method", "—"))
            )
        )
        ref_code = (
            getattr(payment, "mpesa_receipt_number", None)
            or getattr(payment, "reference_number", None)
            or getattr(payment, "reference", None)
            or getattr(payment, "transaction_id", None)
            or "—"
        )
        invoice_number = getattr(invoice, "invoice_number", None) or "—"

        ledger_rows.append({
            "payment": payment,
            "date": tx_date,
            "property_name": prop.name if prop else "—",
            "unit_number": unit.unit_number if unit else "—",
            "tenant_name": tenant_name,
            "invoice_number": invoice_number,
            "reference": ref_code,
            "method": method_display,
            "amount": amount,
            "running_balance": running_collected,
            "status_display": payment.get_status_display() if hasattr(payment, "get_status_display") else raw_status.title(),
            "status_badge": status_badge,
        })

    # Display newest first while preserving chronological running balances
    rows = list(reversed(ledger_rows))

    period_start = date_from or (min(dates_seen).strftime("%d %b %Y") if dates_seen and hasattr(min(dates_seen), "strftime") else "Beginning")
    period_end = date_to or (max(dates_seen).strftime("%d %b %Y") if dates_seen and hasattr(max(dates_seen), "strftime") else "Present")
    statement_period = f"{period_start} — {period_end}"

    if export_format == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="payment_statement.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "Date", "Property", "Unit", "Tenant", "Invoice #",
            "Method", "Reference #", "Status", "Amount (KES)", "Running Settled Balance (KES)",
        ])
        for row in rows:
            date_str = row["date"].strftime("%Y-%m-%d") if hasattr(row["date"], "strftime") else ""
            writer.writerow([
                date_str, row["property_name"], row["unit_number"], row["tenant_name"],
                row["invoice_number"], row["method"], row["reference"], row["status_display"],
                f"{row['amount']:.2f}", f"{row['running_balance']:.2f}",
            ])
        return response

    if export_format == "pdf":
        headers = ["Date", "Property", "Unit", "Tenant", "Invoice #", "Method", "Reference #", "Amount", "Running", "Status"]
        pdf_rows = [
            [
                r["date"].strftime("%d %b %Y") if hasattr(r["date"], "strftime") else "—",
                r["property_name"],
                r["unit_number"],
                r["tenant_name"],
                r["invoice_number"],
                r["method"],
                r["reference"],
                f"{r['amount']:,.2f}",
                f"{r['running_balance']:,.2f}",
                r["status_display"],
            ]
            for r in rows
        ]
        return render_report_pdf_response(
            request,
            filename="payment_statement.pdf",
            title="Payment Statement",
            subtitle=f"Period: {statement_period} | Basis: {status_filter}",
            template_name="management/pdf/payment_statement_pdf.html",
            context={
                "statement_period": statement_period,
                "status_filter": status_filter,
                "total_collected": total_collected,
                "total_pending": total_pending,
                "total_failed": total_failed,
                "payment_count": len(rows),
                "rows": rows,
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    return render(
        request,
        "management/reports/report_payment_statement.html",
        {
            "active_nav": "reports",
            "active_report": "payment-statement",
            "properties": properties,
            "selected_property_id": selected_property_id,
            "method_filter": method_filter,
            "status_filter": status_filter,
            "date_from": date_from,
            "date_to": date_to,
            "search_query": search_query,
            "statement_period": statement_period,
            "rows": rows,
            "payment_count": len(rows),
            "total_collected": total_collected,
            "total_pending": total_pending,
            "total_failed": total_failed,
        },
    )


# =========================================================
# REPORTS & PDF DISPATCH
# =========================================================


@management_access_required
def property_financial_report(request, property_id):
    properties = get_accessible_properties(request)
    property_obj = get_object_or_404(properties, pk=property_id)
    start_date = request.GET.get("start_date") or None
    end_date = request.GET.get("end_date") or None

    try:
        pdf_buffer = generate_financial_report(property_obj, start_date=start_date, end_date=end_date)
        filename = f"Financial_Report_{property_obj.name.replace(' ', '_')}.pdf"
        return FileResponse(pdf_buffer, as_attachment=True, filename=filename)
    except TypeError:
        messages.error(request, "Date filtering is not supported for this report generator.")
        return redirect("property-analysis-detail", property_id=property_obj.pk)
    except Exception as e:
        messages.error(request, f"Failed to generate report: {str(e)}")
        return redirect("property-analysis-detail", property_id=property_obj.pk)


@management_access_required
def generate_financial_pdf(request, property_id):
    properties = get_accessible_properties(request)
    property_obj = get_object_or_404(properties, id=property_id)

    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")

    try:
        expenses = property_obj.expenses.all().order_by("-expense_date", "-created_at")
        invoices = RentInvoice.objects.filter(lease__unit__property=property_obj)
        payments = Payment.objects.filter(invoice__in=invoices)
        property_leases = Lease.objects.filter(unit__property=property_obj)
        units = Unit.objects.filter(property=property_obj)

        date_heading = "All Historical Data"
        if start_date and end_date:
            try:
                s_date = datetime.strptime(start_date, "%Y-%m-%d").date()
                e_date = datetime.strptime(end_date, "%Y-%m-%d").date()
                expenses = expenses.filter(expense_date__range=[s_date, e_date])
                payments = payments.filter(payment_date__range=[s_date, e_date])
                invoices = invoices.filter(created_at__date__range=[s_date, e_date])
                new_tenants_count = property_leases.filter(start_date__range=[s_date, e_date]).values("tenant").distinct().count()
                evacuated_tenants_count = (
                    property_leases.filter(
                        Q(status__iexact="terminated") | Q(status__iexact="ended") | Q(status__iexact="vacated"),
                        end_date__range=[s_date, e_date],
                    )
                    .values("tenant")
                    .distinct()
                    .count()
                )
                date_heading = f"Period: {s_date.strftime('%d %b %Y')} to {e_date.strftime('%d %b %Y')}"
            except ValueError:
                new_tenants_count = property_leases.filter(status__iexact="active").values("tenant").distinct().count()
                evacuated_tenants_count = property_leases.filter(Q(status__iexact="terminated") | Q(status__iexact="ended")).values("tenant").distinct().count()
        else:
            new_tenants_count = property_leases.filter(status__iexact="active").values("tenant").distinct().count()
            evacuated_tenants_count = property_leases.filter(Q(status__iexact="terminated") | Q(status__iexact="ended")).values("tenant").distinct().count()

        collected_rent = payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        total_expenses = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        expected_revenue = invoices.aggregate(total=Sum("amount_due"))["total"] or Decimal("0.00")
        net_income = collected_rent - total_expenses
        outstanding_rent = max(Decimal("0.00"), expected_revenue - collected_rent)
        collection_rate = (collected_rent / expected_revenue * 100) if expected_revenue > 0 else 0.0
        profit_margin = (net_income / collected_rent * 100) if collected_rent > 0 else 0.0

        total_units_count = units.count()
        active_leases = property_leases.filter(status__iexact="active")
        occupied_units_count = active_leases.values("unit").distinct().count()
        occupancy_rate = (occupied_units_count / total_units_count * 100) if total_units_count > 0 else 0.0

        active_lease_units = active_leases.values_list("unit_id", flat=True)
        unit_counts = units.values("unit_type").annotate(
            total_units=Count("id", distinct=True),
            active_tenants=Count("id", filter=Q(id__in=active_lease_units), distinct=True),
        )

        chart_buffer = io.BytesIO()
        fig, ax = plt.subplots(figsize=(6.5, 2.0), dpi=150)
        months = ["Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug"]
        ax.plot(months, [0] * 11 + [float(collected_rent)], marker="o", label="Revenue", color="#2563eb", linewidth=1.5)
        ax.plot(months, [0] * 11 + [float(total_expenses)], marker="o", label="Expenses", color="#f97316", linewidth=1.5)
        ax.set_title("Monthly Revenue vs Operating Expenses", fontsize=9.5, fontweight="bold", pad=6)
        ax.set_ylabel("KSh", fontsize=8)
        ax.tick_params(axis="both", which="major", labelsize=7)
        ax.grid(True, linestyle="--", alpha=0.5)
        ax.legend(fontsize=7.5, loc="upper left")
        plt.tight_layout()
        plt.savefig(chart_buffer, format="png")
        plt.close(fig)
        chart_buffer.seek(0)

        pdf_buffer = io.BytesIO()
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.platypus import HRFlowable, Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

        doc = SimpleDocTemplate(
            pdf_buffer,
            pagesize=letter,
            rightMargin=36,
            leftMargin=36,
            topMargin=36,
            bottomMargin=36,
            title=f"{property_obj.name} - Financial Report",
            author="Maskani Pro Management",
        )
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle("DocTitle", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=16, leading=20, alignment=1, textColor=colors.HexColor("#0f172a"))
        meta_style = ParagraphStyle("DocMeta", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, leading=12, alignment=1, textColor=colors.HexColor("#64748b"))
        section_heading = ParagraphStyle("SecHeading", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=10.5, leading=14, textColor=colors.HexColor("#1e293b"))
        body_style = ParagraphStyle("BodyTextCustom", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, leading=12, textColor=colors.HexColor("#334155"))
        table_cell_style = ParagraphStyle("TableCell", parent=styles["Normal"], fontName="Helvetica", fontSize=8, leading=10, textColor=colors.HexColor("#334155"))

        elements = [
            Table(
                [
                    [Paragraph(f"PROPERTY FINANCIAL & OCCUPANCY REPORT<br/><font color='#475569'>{property_obj.name}</font>", title_style)],
                    [Paragraph(f"<b>Generated:</b> {datetime.now().strftime('%d %b %Y, %H:%M')} &nbsp;|&nbsp; <b>Range:</b> {date_heading}", meta_style)],
                ],
                colWidths=[540],
                style=TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]),
            ),
            Spacer(1, 8),
            HRFlowable(width="100%", thickness=1, color=colors.HexColor("#e2e8f0"), spaceAfter=10),
            Paragraph("Financial Performance & Key Metrics", section_heading),
            Spacer(1, 4),
        ]

        summary_table = Table(
            [
                ["Metric", "Amount (KSh)", "Performance Indicator", "Rate"],
                ["Expected Revenue", f"{expected_revenue:,.2f}", "Collection Rate", f"{collection_rate:.2f}%"],
                ["Collected Rent", f"{collected_rent:,.2f}", "Occupancy Rate", f"{occupancy_rate:.2f}%"],
                ["Outstanding Rent", f"{outstanding_rent:,.2f}", "Profit Margin", f"{profit_margin:.2f}%"],
                ["Operating Expenses", f"{total_expenses:,.2f}", "—", "—"],
                ["Net Operating Income", f"{net_income:,.2f}", "—", "—"],
            ],
            colWidths=[150, 120, 150, 120],
        )
        summary_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("ALIGN", (3, 0), (3, -1), "RIGHT"),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
            ("PADDING", (0, 0), (-1, -1), 4),
            ("BACKGROUND", (0, 5), (1, 5), colors.HexColor("#f1f5f9")),
            ("FONTNAME", (0, 5), (1, 5), "Helvetica-Bold"),
        ]))
        elements.extend([summary_table, Spacer(1, 10), Paragraph("Revenue and Expense Trend", section_heading), Spacer(1, 4), Image(chart_buffer, width=540, height=160), Spacer(1, 10), Paragraph("Occupancy & Property Structure", section_heading), Spacer(1, 4)])

        unit_table_data = [["Unit Type", "Units", "Tenants"]]
        for item in unit_counts:
            u_type = str(item["unit_type"]).replace("_", " ").title() if item["unit_type"] else "Standard"
            unit_table_data.append([u_type, str(item["total_units"]), str(item["active_tenants"])])
        if len(unit_table_data) == 1:
            unit_table_data.append(["No units registered", "0", "0"])

        table_units = Table(unit_table_data, colWidths=[120, 70, 70])
        table_units.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#334155")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))

        table_tenants = Table(
            [
                ["Tenant Activity Metric", "Count"],
                ["New Tenants Onboarded", str(new_tenants_count)],
                ["Tenants Evacuated / Vacated", str(evacuated_tenants_count)],
            ],
            colWidths=[180, 80],
        )
        table_tenants.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#334155")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))

        side_by_side = Table([[table_units, table_tenants]], colWidths=[270, 270])
        side_by_side.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        elements.extend([side_by_side, Spacer(1, 10), Paragraph("Property Expenses Breakdown", section_heading), Spacer(1, 4)])

        category_label_map = dict(Expense.Category.choices)
        expense_table_data = [["Date", "Category / Funding", "Description", "Amount (KSh)"]]
        for exp in expenses:
            exp_date = exp.expense_date.strftime("%d %b %Y") if getattr(exp, "expense_date", None) else "—"
            cat_str = category_label_map.get(exp.category, str(exp.category).replace("_", " ").title() if getattr(exp, "category", None) else "General")
            fund_str = exp.get_funding_source_display() if hasattr(exp, "get_funding_source_display") else str(getattr(exp, "funding_source", "") or "")
            cat_and_fund = Paragraph(f"{cat_str}<br/><font size='7' color='#64748b'>{fund_str}</font>" if fund_str else cat_str, table_cell_style)
            desc = Paragraph(exp.title or exp.description or "—", table_cell_style)
            amount_str = f"{exp.amount:,.2f}" if hasattr(exp, "amount") and exp.amount else "0.00"
            expense_table_data.append([exp_date, cat_and_fund, desc, amount_str])
        if len(expense_table_data) == 1:
            expense_table_data.append(["—", "No recorded expenses", "—", "0.00"])
        expense_table_data.append(["Total Property Expenses", "", "", f"{total_expenses:,.2f}"])

        expense_table = Table(expense_table_data, colWidths=[80, 130, 210, 120])
        expense_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (3, 0), (3, -1), "RIGHT"),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
            ("PADDING", (0, 0), (-1, -1), 4),
            ("SPAN", (0, -1), (2, -1)),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f1f5f9")),
            ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ]))
        elements.extend([
            expense_table,
            Spacer(1, 10),
            Paragraph("Management Summary", section_heading),
            Spacer(1, 4),
            Paragraph(
                f"The property generated <b>KSh {collected_rent:,.2f}</b> in verified collections during "
                f"the reporting period ({date_heading}). Recorded expenses amounted to <b>KSh {total_expenses:,.2f}</b>, "
                f"resulting in a net operating income (NOI) of <b>KSh {net_income:,.2f}</b>. The property achieved a "
                f"collection rate of <b>{collection_rate:.2f}%</b>, an occupancy rate of <b>{occupancy_rate:.2f}%</b>, "
                f"and an overall profit margin of <b>{profit_margin:.2f}%</b>.",
                body_style,
            ),
        ])

        doc.build(elements)
        pdf_buffer.seek(0)
        filename = f"{property_obj.name.replace(' ', '_')}_Financial_Report.pdf"
        disposition = "attachment" if request.GET.get("download") == "1" else "inline"
        response = HttpResponse(pdf_buffer.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
        return response
    except Exception as e:
        messages.error(request, f"Failed to generate the PDF report: {str(e)}")
        return redirect("property-analysis-detail", property_id=property_id)


@management_access_required
def management_utilities_view(request):
    """
    Central overview for all utility bills (Water, Electricity, Garbage, etc.).
    Allows filtering by property, utility type, billing month, and payment status.
    """
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()

    all_charge_choices = list(RentInvoice.ChargeType.choices)
    utility_charge_types = [
        code for code, _ in all_charge_choices
        if code not in {getattr(RentInvoice.ChargeType, "RENT", "RENT"), "DEPOSIT"}
    ]
    utility_choices = [
        (code, label) for code, label in all_charge_choices
        if code in utility_charge_types
    ]

    invoices_qs = (
        RentInvoice.objects.filter(
            lease__unit__property__in=properties,
            charge_type__in=utility_charge_types,
        )
        .select_related(
            "lease",
            "lease__unit",
            "lease__unit__property",
            "lease__tenant",
            "lease__tenant__user",
        )
        .order_by("-billing_month", "-created_at")
    )

    selected_property_id = (request.GET.get("property") or "").strip()
    selected_type = (request.GET.get("charge_type") or "ALL").strip().upper()
    selected_status = (request.GET.get("status") or "ALL").strip().upper()
    raw_month = (request.GET.get("billing_month") or "").strip()
    search_query = (request.GET.get("search") or "").strip()
    export_format = (request.GET.get("export") or request.GET.get("format") or "").strip().lower()

    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            invoices_qs = invoices_qs.filter(lease__unit__property=selected_property)

    if selected_type in utility_charge_types:
        invoices_qs = invoices_qs.filter(charge_type=selected_type)

    if selected_status in {choice[0] for choice in RentInvoice.Status.choices}:
        invoices_qs = invoices_qs.filter(status=selected_status)

    billing_month_value = ""
    if raw_month:
        parsed_month = _parse_billing_month(raw_month)
        invoices_qs = invoices_qs.filter(billing_month=parsed_month)
        billing_month_value = parsed_month.strftime("%Y-%m")

    if search_query:
        invoices_qs = invoices_qs.filter(
            Q(invoice_number__icontains=search_query)
            | Q(lease__unit__unit_number__icontains=search_query)
            | Q(lease__tenant__user__first_name__icontains=search_query)
            | Q(lease__tenant__user__last_name__icontains=search_query)
            | Q(lease__tenant__user__username__icontains=search_query)
        )

    decimal_field = DecimalField(max_digits=12, decimal_places=2)
    zero = Value(Decimal("0.00"))

    balance_expr = ExpressionWrapper(
        F("amount_due") - Coalesce(F("amount_paid"), zero, output_field=decimal_field),
        output_field=decimal_field,
    )

    raw_delta_expr = ExpressionWrapper(
        Coalesce(F("current_reading"), zero, output_field=decimal_field)
        - Coalesce(F("previous_reading"), zero, output_field=decimal_field),
        output_field=decimal_field,
    )

    units_consumed_expr = Coalesce(
        Sum(
            Case(
                When(
                    charge_type=RentInvoice.ChargeType.WATER,
                    current_reading__isnull=False,
                    previous_reading__isnull=False,
                    then=Greatest(raw_delta_expr, zero, output_field=decimal_field),
                ),
                default=zero,
                output_field=decimal_field,
            )
        ),
        zero,
        output_field=decimal_field,
    )

    totals = invoices_qs.aggregate(
        total_billed=Coalesce(Sum("amount_due"), zero, output_field=decimal_field),
        total_collected=Coalesce(Sum("amount_paid"), zero, output_field=decimal_field),
        total_units_consumed=units_consumed_expr,
    )
    total_outstanding = (
        invoices_qs.annotate(balance=balance_expr)
        .filter(balance__gt=0)
        .aggregate(total=Sum("balance"))["total"]
        or Decimal("0.00")
    )

    if export_format == "pdf":
        headers = ["Invoice #", "Property", "Unit", "Tenant", "Type", "Month", "Due", "Paid", "Balance", "Status"]
        pdf_rows = []
        for inv in invoices_qs[:500]:
            amt_due = inv.amount_due or Decimal("0.00")
            amt_paid = inv.amount_paid or Decimal("0.00")
            bal = max(amt_due - amt_paid, Decimal("0.00"))
            tenant_user = getattr(getattr(getattr(inv, "lease", None), "tenant", None), "user", None)
            tenant_name = (tenant_user.get_full_name() or tenant_user.username) if tenant_user else "—"
            pdf_rows.append([
                inv.invoice_number or f"INV-{inv.id}",
                inv.lease.unit.property.name if inv.lease and inv.lease.unit and inv.lease.unit.property else "—",
                inv.lease.unit.unit_number if inv.lease and inv.lease.unit else "—",
                tenant_name,
                inv.get_charge_type_display() if hasattr(inv, "get_charge_type_display") else inv.charge_type,
                inv.billing_month.strftime("%b %Y") if inv.billing_month else "—",
                f"{amt_due:,.2f}",
                f"{amt_paid:,.2f}",
                f"{bal:,.2f}",
                inv.get_status_display() if hasattr(inv, "get_status_display") else inv.status,
            ])
        return render_report_pdf_response(
            request,
            filename="utilities_report.pdf",
            title="Utilities Billing Report",
            subtitle=f"Month: {billing_month_value or 'All'} | Type: {selected_type}",
            template_name="management/pdf/utilities_report_pdf.html",
            context={
                "invoices": invoices_qs[:500],
                "billing_month_value": billing_month_value,
                "selected_type": selected_type,
                "total_billed": totals["total_billed"],
                "total_collected": totals["total_collected"],
                "total_outstanding": total_outstanding,
                "total_units_consumed": totals["total_units_consumed"],
            },
            headers=headers,
            rows=pdf_rows,
            orientation="landscape",
            inline=request.GET.get("download") != "1",
        )

    metered_properties = [
        prop for prop in properties
        if str(getattr(prop, "water_billing_mode", "") or "").upper() != "INCLUDED_IN_RENT"
    ]

    return render(
        request,
        "management/utilities.html",
        {
            "invoices": invoices_qs,
            "properties": properties,
            "metered_properties": metered_properties,
            "utility_choices": utility_choices,
            "status_choices": RentInvoice.Status.choices,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "selected_type": selected_type,
            "selected_status": selected_status,
            "billing_month_value": billing_month_value,
            "search_query": search_query,
            "total_billed": totals["total_billed"],
            "total_collected": totals["total_collected"],
            "total_outstanding": total_outstanding,
            "total_units_consumed": totals["total_units_consumed"],
            "today": today,
            "active_nav": "utilities",
        },
    )

@management_access_required
def invoice_list_view(request):
    """
    Central overview for all invoices (Rent, Water, Electricity, Deposit, etc.).
    Supports filtering by property, charge type, billing month, status (including
    Paid, Partially Paid, Unpaid, Overdue, and combined Open), and search query.
    """
    properties = get_accessible_properties(request).order_by("name")
    today = timezone.localdate()

    charge_type_choices = list(RentInvoice.ChargeType.choices)
    status_choices = list(RentInvoice.Status.choices)
    valid_charge_types = {code for code, _ in charge_type_choices}
    valid_statuses = {code for code, _ in status_choices}

    decimal_field = DecimalField(max_digits=12, decimal_places=2)
    zero = Value(Decimal("0.00"))

    balance_expr = ExpressionWrapper(
        F("amount_due") - Coalesce(F("amount_paid"), zero, output_field=decimal_field),
        output_field=decimal_field,
    )

    base_qs = (
        RentInvoice.objects.filter(lease__unit__property__in=properties)
        .select_related(
            "lease",
            "lease__unit",
            "lease__unit__property",
            "lease__tenant",
            "lease__tenant__user",
        )
        .annotate(annotated_balance=balance_expr)
    )

    selected_property_id = (request.GET.get("property") or "").strip()
    selected_charge_type = (request.GET.get("charge_type") or "ALL").strip().upper()
    selected_status = (request.GET.get("status") or "ALL").strip().upper()
    raw_month = (request.GET.get("billing_month") or "").strip()
    search_query = (request.GET.get("search") or "").strip()

    selected_property = None
    if selected_property_id.isdigit():
        selected_property = properties.filter(pk=int(selected_property_id)).first()
        if selected_property:
            base_qs = base_qs.filter(lease__unit__property=selected_property)

    if selected_charge_type in valid_charge_types:
        base_qs = base_qs.filter(charge_type=selected_charge_type)

    billing_month_value = ""
    if raw_month:
        parsed_month = _parse_billing_month(raw_month)
        if parsed_month:
            base_qs = base_qs.filter(billing_month=parsed_month)
            billing_month_value = parsed_month.strftime("%Y-%m")

    if search_query:
        base_qs = base_qs.filter(
            Q(invoice_number__icontains=search_query)
            | Q(lease__unit__unit_number__icontains=search_query)
            | Q(lease__unit__property__name__icontains=search_query)
            | Q(lease__tenant__user__first_name__icontains=search_query)
            | Q(lease__tenant__user__last_name__icontains=search_query)
            | Q(lease__tenant__user__username__icontains=search_query)
        )

    raw_counts = dict(
        base_qs.values("status").annotate(count=Count("id")).values_list("status", "count")
    )
    status_counts = Counter(raw_counts)

    open_statuses = [
        code for code in ("UNPAID", "PARTIAL", "PARTIALLY_PAID", "OVERDUE") if code in valid_statuses
    ]
    open_count = sum(status_counts.get(code, 0) for code in open_statuses)
    partial_count = sum(
        status_counts.get(code, 0) for code in ("PARTIAL", "PARTIALLY_PAID") if code in valid_statuses
    )

    filtered_qs = base_qs
    if selected_status == "OPEN":
        if open_statuses:
            filtered_qs = filtered_qs.filter(status__in=open_statuses)
    elif selected_status == "PARTIAL_ANY":
        partial_codes = [c for c in ("PARTIAL", "PARTIALLY_PAID") if c in valid_statuses]
        if partial_codes:
            filtered_qs = filtered_qs.filter(status__in=partial_codes)
    elif selected_status in valid_statuses:
        filtered_qs = filtered_qs.filter(status=selected_status)
    else:
        selected_status = "ALL"

    filtered_qs = filtered_qs.order_by("-billing_month", "-created_at", "-id")

    totals = filtered_qs.aggregate(
        total_billed=Coalesce(Sum("amount_due"), zero, output_field=decimal_field),
        total_collected=Coalesce(Sum("amount_paid"), zero, output_field=decimal_field),
        total_outstanding=Coalesce(
            Sum(
                Case(
                    When(annotated_balance__gt=Decimal("0.00"), then=F("annotated_balance")),
                    default=zero,
                    output_field=decimal_field,
                )
            ),
            zero,
            output_field=decimal_field,
        ),
    )

    paginator = Paginator(filtered_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    query_params = request.GET.copy()
    query_params.pop("page", None)
    pagination_query = query_params.urlencode()

    return render(
        request,
        "management/invoice_list.html",
        {
            "invoices": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "pagination_query": pagination_query,
            "total_count": paginator.count,
            "properties": properties,
            "charge_type_choices": charge_type_choices,
            "status_choices": status_choices,
            "selected_property": selected_property,
            "selected_property_id": selected_property_id,
            "selected_charge_type": selected_charge_type,
            "selected_status": selected_status,
            "billing_month_value": billing_month_value,
            "search_query": search_query,
            "status_counts": status_counts,
            "open_count": open_count,
            "partial_count": partial_count,
            "total_billed": totals["total_billed"],
            "total_collected": totals["total_collected"],
            "total_outstanding": totals["total_outstanding"],
            "today": today,
            "active_nav": "invoices",
        },
    )


@management_access_required
def payments_list_view(request):
    accessible_properties = get_accessible_properties(request).order_by("name")

    property_id = (request.GET.get("property") or "").strip()
    method = (request.GET.get("method") or "ALL").strip().upper()
    status_filter = (request.GET.get("status") or "ALL").strip().upper()
    search = (request.GET.get("search") or "").strip()

    payment_fields = {f.name for f in Payment._meta.get_fields()}
    date_field = next(
        (f for f in ("payment_date", "paid_at", "transaction_date", "created_at") if f in payment_fields),
        "id",
    )

    payments_qs = Payment.objects.filter(invoice__lease__unit__property__in=accessible_properties)

    rel_paths = [
        "invoice",
        "invoice__lease",
        "invoice__lease__unit",
        "invoice__lease__unit__property",
        "invoice__lease__tenant",
        "invoice__lease__tenant__user",
    ]
    if "tenant" in payment_fields:
        rel_paths.append("tenant__user")
    payments_qs = payments_qs.select_related(*rel_paths)

    selected_property = None
    if property_id.isdigit():
        selected_property = accessible_properties.filter(pk=int(property_id)).first()
        if selected_property:
            payments_qs = payments_qs.filter(invoice__lease__unit__property=selected_property)

    valid_methods = {choice[0] for choice in Payment.Method.choices} if hasattr(Payment, "Method") else set()
    if method != "ALL" and (not valid_methods or method in valid_methods):
        if "method" in payment_fields:
            payments_qs = payments_qs.filter(method=method)
        elif "payment_method" in payment_fields:
            payments_qs = payments_qs.filter(payment_method=method)

    valid_statuses = {choice[0] for choice in Payment.Status.choices} if hasattr(Payment, "Status") else set()
    if status_filter != "ALL" and (not valid_statuses or status_filter in valid_statuses):
        payments_qs = payments_qs.filter(status=status_filter)

    if search:
        search_q = (
            Q(invoice__invoice_number__icontains=search)
            | Q(invoice__lease__unit__unit_number__icontains=search)
            | Q(invoice__lease__tenant__user__first_name__icontains=search)
            | Q(invoice__lease__tenant__user__last_name__icontains=search)
            | Q(invoice__lease__tenant__user__username__icontains=search)
        )
        for field_name in ("transaction_reference", "reference_number", "mpesa_receipt_number", "phone_number", "notes"):
            if field_name in payment_fields:
                search_q |= Q(**{f"{field_name}__icontains": search})
        payments_qs = payments_qs.filter(search_q)

    payments_qs = payments_qs.order_by(f"-{date_field}", "-id")

    decimal_field = DecimalField(max_digits=12, decimal_places=2)
    zero = Value(Decimal("0.00"))
    equity_filter = Q(status=Payment.Status.COMPLETED)
    if "method" in payment_fields:
        equity_filter &= Q(method=Payment.Method.EQUITY)
    elif "payment_method" in payment_fields:
        equity_filter &= Q(payment_method=Payment.Method.EQUITY)
    else:
        equity_filter = Q(pk__in=[])

    totals = payments_qs.aggregate(
        total_completed=Coalesce(
            Sum("amount", filter=Q(status=Payment.Status.COMPLETED)),
            zero,
            output_field=decimal_field,
        ),
        total_equity=Coalesce(
            Sum("amount", filter=equity_filter),
            zero,
            output_field=decimal_field,
        ),
    )

    # Unmatched Equity callbacks (filter by account_number of accessible properties)
    account_numbers = list(
        accessible_properties.exclude(equity_configuration__isnull=True)
        .values_list("equity_configuration__account_number", flat=True)
    )
    unmatched_qs = EquityTransactionLog.objects.filter(
        status=EquityTransactionLog.Status.UNMATCHED
    ).order_by("-processed_at", "-id")

    role = str(getattr(request.user, "role", "") or "").upper()
    if not (role == "ADMIN" or request.user.is_superuser):
        if account_numbers:
            unmatched_qs = unmatched_qs.filter(account_number__in=account_numbers)
        else:
            unmatched_qs = unmatched_qs.none()

    unmatched_count = unmatched_qs.count()
    unmatched_total = unmatched_qs.aggregate(
        total=Coalesce(Sum("amount"), zero, output_field=decimal_field)
    )["total"]

    open_invoices = (
        RentInvoice.objects.filter(lease__unit__property__in=accessible_properties)
        .exclude(status=RentInvoice.Status.PAID)
        .select_related("lease__unit__property", "lease__tenant__user")
        .order_by("lease__unit__property__name", "lease__unit__unit_number", "due_date")
    )

    paginator = Paginator(payments_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    query_params = request.GET.copy()
    query_params.pop("page", None)
    pagination_query = query_params.urlencode()

    return render(
        request,
        "management/payment_list.html",
        {
            "payments": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "pagination_query": pagination_query,
            "unmatched_logs": unmatched_qs[:50],
            "unmatched_count": unmatched_count,
            "unmatched_total": unmatched_total,
            "open_invoices": open_invoices,
            "properties": accessible_properties,
            "selected_property": selected_property,
            "selected_property_id": property_id,
            "selected_method": method,
            "selected_status": status_filter,
            "search_query": search,
            "total_completed": totals["total_completed"],
            "total_equity": totals["total_equity"],
            "active_nav": "payments",
        },
    )


@management_access_required
@require_POST
def reconcile_equity_log_view(request, log_id):
    accessible_properties = get_accessible_properties(request)
    invoice_id = (request.POST.get("invoice_id") or "").strip()

    if not invoice_id.isdigit():
        messages.error(request, "Please select a valid invoice to allocate this payment.")
        return redirect("management-payments-list")

    try:
        with transaction.atomic():
            log_entry = get_object_or_404(
                EquityTransactionLog.objects.select_for_update(),
                pk=log_id,
                status=EquityTransactionLog.Status.UNMATCHED,
            )
            invoice = get_object_or_404(
                RentInvoice.objects.select_for_update().select_related(
                    "lease__tenant__user",
                    "lease__unit__property__company",
                ),
                pk=int(invoice_id),
                lease__unit__property__in=accessible_properties,
            )

            payment_fields = {f.name for f in Payment._meta.get_fields()}
            defaults = {
                "invoice": invoice,
                "amount": log_entry.amount,
                "status": Payment.Status.COMPLETED,
                "payment_date": timezone.now(),
            }
            if "tenant" in payment_fields:
                defaults["tenant"] = invoice.lease.tenant
            if "method" in payment_fields:
                defaults["method"] = Payment.Method.EQUITY
            elif "payment_method" in payment_fields:
                defaults["payment_method"] = Payment.Method.EQUITY
            if "equity_account_number" in payment_fields:
                defaults["equity_account_number"] = log_entry.account_number
            if "phone_number" in payment_fields:
                defaults["phone_number"] = log_entry.payer_phone
            if "notes" in payment_fields:
                ref_label = log_entry.bill_reference or log_entry.bank_reference
                defaults["notes"] = f"Manually reconciled from Equity log ({ref_label})"

            ref_field = "transaction_reference" if "transaction_reference" in payment_fields else "reference_number"
            payment, created = Payment.objects.get_or_create(
                **{ref_field: log_entry.bank_reference, "defaults": defaults}
            )
            if not created and payment.status != Payment.Status.COMPLETED:
                payment.invoice = invoice
                if "tenant" in payment_fields:
                    payment.tenant = invoice.lease.tenant
                payment.amount = log_entry.amount
                if "method" in payment_fields:
                    payment.method = Payment.Method.EQUITY
                elif "payment_method" in payment_fields:
                    payment.payment_method = Payment.Method.EQUITY
                payment.status = Payment.Status.COMPLETED
                if "equity_account_number" in payment_fields:
                    payment.equity_account_number = log_entry.account_number
                if "phone_number" in payment_fields:
                    payment.phone_number = log_entry.payer_phone
                payment.payment_date = payment.payment_date or timezone.now()
                payment.save()

            invoice.refresh_from_db()
            receipt = issue_receipt_for_paid_invoice(payment, invoice)

            log_entry.invoice = invoice
            log_entry.payment = payment
            log_entry.status = EquityTransactionLog.Status.RECONCILED
            log_entry.notes = (
                f"Manually matched to {invoice.invoice_number}"
                + (f" (Receipt {receipt.receipt_number})" if receipt else "")
            )
            log_entry.processed_at = timezone.now()
            log_entry.save(update_fields=["invoice", "payment", "status", "notes", "processed_at"])

            transaction.on_commit(
                lambda p=payment, i=invoice, r=receipt: notify_tenant_payment_and_receipt(p, i, receipt=r)
            )
    except ValidationError as exc:
        error_msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
        messages.error(request, f"Could not allocate payment: {error_msg}")
        return redirect("management-payments-list")

    messages.success(
        request,
        f"Payment {log_entry.bank_reference} (KES {log_entry.amount}) allocated to {invoice.invoice_number}.",
    )
    return redirect("management-payments-list")

from django.template import TemplateDoesNotExist
from django.db.models.functions import Coalesce, Greatest

DEFAULT_PDF_TEMPLATE = "management/pdf/generic_report_pdf.html"


def render_report_pdf_response(
    request,
    *,
    filename: str,
    title: str,
    subtitle: str,
    template_name: str,
    context: dict,
    headers: list[str],
    rows: list[list[str]],
    orientation: str = "landscape",
    inline: bool = True,
) -> HttpResponse:
    """Render a server-side PDF via WeasyPrint with template and ReportLab fallbacks."""
    enriched = {
        **context,
        "title": title,
        "subtitle": subtitle,
        "headers": headers,
        "rows": rows,
        "generated_at": timezone.localtime(),
        "orientation": orientation,
        "is_pdf": True,
    }
    html = None
    if WEASYPRINT_AVAILABLE:
        try:
            html = render_to_string(template_name, enriched, request=request)
        except TemplateDoesNotExist:
            try:
                html = render_to_string(DEFAULT_PDF_TEMPLATE, enriched, request=request)
            except TemplateDoesNotExist:
                html = None

    if WEASYPRINT_AVAILABLE and html is not None:
        base_url = request.build_absolute_uri("/") if request else None
        pdf_bytes = HTML(string=html, base_url=base_url).write_pdf()
    else:
        pdf_bytes = _build_reportlab_table_pdf(
            title=title,
            subtitle=subtitle,
            headers=headers,
            rows=rows,
            landscape_mode=(orientation == "landscape"),
        )

    disposition = "inline" if inline else "attachment"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    return response
