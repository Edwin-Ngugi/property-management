from datetime import timedelta
from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.messages import get_messages
from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.http import JsonResponse
from django.middleware.csrf import rotate_token
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django.views.generic import CreateView
from django.urls import reverse_lazy
from rest_framework import status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from properties.models import (
    EquityConfiguration,
    Lease,
    Payment,
    RentInvoice,
    Tenant,
    Unit,
    VacationRequest,
)
from .forms import TenantSelfRegistrationForm
from .models import MaintenanceRequest
from .serializers import (
    TenantInvoiceSerializer,
    TenantLeaseSerializer,
    TenantPaymentSerializer,
    TenantProfileSerializer,
)

User = get_user_model()


# =========================================================
# HELPER & ACCESS DECORATORS
# =========================================================

def get_tenant(request):
    """Retrieve the Tenant instance associated with the active request user."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return None

    tenant = (
        Tenant.objects
        .select_related("user", "company", "unit", "unit__property")
        .filter(user=user)
        .first()
    )
    if tenant:
        return tenant

    tenant_profile = getattr(user, "tenant_profile", None)
    if isinstance(tenant_profile, Tenant):
        return tenant_profile

    return None


def get_tenant_for_user(user):
    if not user:
        return None
    tenant = (
        Tenant.objects
        .select_related("user", "company", "unit", "unit__property")
        .filter(user=user)
        .first()
    )
    if tenant:
        return tenant
    tenant_profile = getattr(user, "tenant_profile", None)
    return tenant_profile if isinstance(tenant_profile, Tenant) else None


def _is_management_or_staff(user) -> bool:
    role = str(getattr(user, "role", "")).upper()
    return bool(
        getattr(user, "is_staff", False)
        or getattr(user, "is_superuser", False)
        or role in {"ADMIN", "MANAGER", "ACCOUNTANT"}
    )


def _has_tenant_access(user, tenant) -> bool:
    role = str(getattr(user, "role", "")).upper()
    return bool(tenant is not None or role == "TENANT")


def _unit_monthly_rent(unit) -> Decimal:
    if unit is None:
        return Decimal("0.00")
    for attr in ("monthly_rent", "rent_amount", "price"):
        val = getattr(unit, attr, None)
        if val is not None:
            return Decimal(str(val))
    return Decimal("0.00")


def _get_equity_payment_instructions(invoice):
    """Return payment destination details so tenants can pay via M-Pesa/Equity."""
    lease = getattr(invoice, "lease", None)
    unit = getattr(lease, "unit", None) if lease else None
    prop = getattr(unit, "property", None) if unit else None
    equity_config = None
    if prop is not None:
        try:
            equity_config = prop.equity_configuration
        except EquityConfiguration.DoesNotExist:
            equity_config = None

    account_reference = (
        equity_config.build_account_reference(invoice)
        if equity_config and hasattr(equity_config, "build_account_reference")
        else getattr(invoice, "invoice_number", "")
    )

    return {
        "configured": bool(equity_config and equity_config.is_active),
        "account_number": getattr(equity_config, "account_number", "") or "",
        "paybill_number": getattr(equity_config, "paybill_number", "") or "",
        "account_reference": account_reference,
    }


from decimal import Decimal, InvalidOperation


def _to_decimal(value, default=Decimal("0.00")) -> Decimal:
    if value is None or value == "":
        return default
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


def calculate_move_in_charges(lease, unit):
    """
    Calculate required move-in total from:
    - One-month rent deposit (unit override if > 0, else monthly_rent when required)
    - Water & electricity deposit (unit override if > 0, else property fallback if > 0)
    - First monthly rent
    """
    monthly_rent = _to_decimal(getattr(lease, "monthly_rent", None))
    prop = getattr(unit, "property", None) if unit is not None else None

    one_month_deposit = Decimal("0.00")
    if prop is None or bool(getattr(prop, "requires_one_month_deposit", True)):
        unit_one_month = _to_decimal(getattr(unit, "one_month_deposit", None)) if unit is not None else Decimal("0.00")
        one_month_deposit = unit_one_month if unit_one_month > Decimal("0.00") else monthly_rent

    utility_deposit = _to_decimal(getattr(unit, "water_electricity_deposit", None)) if unit is not None else Decimal("0.00")
    if utility_deposit <= Decimal("0.00") and prop is not None:
        raw_utility = getattr(prop, "utility_deposit_amount", None)
        if raw_utility is None:
            raw_utility = getattr(prop, "water_electricity_deposit", None)
        utility_deposit = max(_to_decimal(raw_utility), Decimal("0.00"))

    total_due = one_month_deposit + utility_deposit + monthly_rent

    breakdown = {
        "one_month_deposit": str(one_month_deposit),
        "utility_deposit": str(utility_deposit),
        "monthly_rent": str(monthly_rent),
        "total_due": str(total_due),
        "requires_one_month_deposit": one_month_deposit > Decimal("0.00"),
        "requires_utility_deposit": utility_deposit > Decimal("0.00"),
    }
    return breakdown, total_due


@transaction.atomic
def vacate_tenant_record(tenant: Tenant, vacate_date=None):
    """
    Terminates active leases for a tenant, frees the unit if no other active lease
    exists on it, and marks the tenant as VACATED while keeping all Tenant,
    Lease, RentInvoice, Payment, and VacationRequest records intact.
    """
    effective_date = vacate_date or timezone.localdate()
    if hasattr(effective_date, "date"):
        effective_date = effective_date.date()

    tenant_locked = (
        Tenant.objects
        .select_for_update()
        .select_related("unit", "user")
        .get(pk=tenant.pk)
    )

    units_to_check = set()
    if tenant_locked.unit_id:
        units_to_check.add(tenant_locked.unit)

    active_leases = list(
        Lease.objects
        .select_for_update()
        .select_related("unit")
        .filter(tenant=tenant_locked, status=Lease.Status.ACTIVE)
    )

    for lease in active_leases:
        if lease.unit:
            units_to_check.add(lease.unit)
        lease.status = Lease.Status.TERMINATED
        if not lease.end_date or lease.end_date > effective_date:
            lease.end_date = effective_date
        lease.save(update_fields=["status", "end_date", "updated_at"])

    for unit_obj in units_to_check:
        still_occupied = Lease.objects.filter(
            unit=unit_obj,
            status=Lease.Status.ACTIVE,
        ).exists()
        if not still_occupied:
            unit_obj.status = Unit.Status.VACANT
            unit_obj.save(update_fields=["status"])

    tenant_locked.unit = None
    tenant_locked.occupancy_status = Tenant.OccupancyStatus.VACATED
    tenant_locked.vacated_at = timezone.now()
    tenant_locked.save(update_fields=["unit", "occupancy_status", "vacated_at", "updated_at"])

    return tenant_locked


def get_vacated_tenants_queryset(company=None, search_query: str = ""):
    """
    Retrieve vacated tenant records along with full lease, invoice, and payment history.
    """
    qs = (
        Tenant.objects
        .filter(occupancy_status=Tenant.OccupancyStatus.VACATED)
        .select_related("user", "company", "unit", "unit__property")
        .prefetch_related(
            Prefetch(
                "leases",
                queryset=Lease.objects.select_related("unit", "unit__property")
                .prefetch_related("invoices", "invoices__payments")
                .order_by("-start_date", "-id"),
            ),
            Prefetch(
                "payments",
                queryset=Payment.objects.select_related("invoice", "invoice__lease__unit")
                .order_by("-created_at"),
            ),
            Prefetch(
                "vacation_requests",
                queryset=VacationRequest.objects.select_related("lease__unit")
                .order_by("-created_at"),
            ),
        )
        .order_by("-vacated_at", "-updated_at")
    )

    if company is not None:
        qs = qs.filter(company=company)

    query = (search_query or "").strip()
    if query:
        qs = qs.filter(
            Q(user__first_name__icontains=query)
            | Q(user__last_name__icontains=query)
            | Q(user__email__icontains=query)
            | Q(phone__icontains=query)
            | Q(next_of_kin_phone__icontains=query)
            | Q(national_id__icontains=query)
            | Q(kra_pin__icontains=query)
            | Q(employer_name__icontains=query)
            | Q(leases__unit__unit_number__icontains=query)
            | Q(leases__unit__property__name__icontains=query)
        ).distinct()

    return qs


def tenant_required(view_func):
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("/tenant/login/")

        tenant = get_tenant(request)

        if _is_management_or_staff(request.user) and tenant is None:
            logout(request)
            messages.error(request, "Admins must log into dedicated tenant accounts.")
            return redirect("/tenant/login/")

        if not _has_tenant_access(request.user, tenant):
            logout(request)
            messages.error(request, "This portal is restricted to tenant accounts only.")
            return redirect("/tenant/login/")

        return view_func(request, *args, **kwargs)

    return _wrapped_view


def staff_or_management_required(view_func):
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("/tenant/login/")
        if not _is_management_or_staff(request.user):
            messages.error(request, "You do not have permission to access tenant records.")
            return redirect("/tenant/dashboard/")
        return view_func(request, *args, **kwargs)

    return _wrapped_view


def load_units(request):
    property_id = request.GET.get("property_id")

    if not property_id:
        return JsonResponse({"units": [], "unit_types": []})

    vacant_units = (
        Unit.objects
        .filter(property_id=property_id, status=Unit.Status.VACANT)
        .order_by("unit_number")
    )

    units_data = [
        {
            "id": unit.id,
            "unit_number": unit.unit_number,
            "unit_type": str(unit.unit_type) if unit.unit_type else "",
        }
        for unit in vacant_units
    ]

    property_units = Unit.objects.filter(property_id=property_id)
    unit_types_data = []
    seen_types = set()

    for unit in property_units:
        val = unit.unit_type
        if val and val not in seen_types:
            seen_types.add(val)
            display_label = (
                unit.get_unit_type_display()
                if hasattr(unit, "get_unit_type_display")
                else str(val)
            )
            unit_types_data.append({
                "id": val,
                "name": display_label,
            })

    return JsonResponse({
        "units": units_data,
        "unit_types": unit_types_data,
    })


# =========================================================
# AUTHENTICATION & REGISTRATION VIEWS
# =========================================================

@ensure_csrf_cookie
def tenant_login_page(request):
    storage = get_messages(request)
    for _ in storage:
        pass

    if request.user.is_authenticated:
        tenant = get_tenant(request)
        if _is_management_or_staff(request.user) and tenant is None:
            logout(request)
            return redirect("/tenant/login/")

        if _has_tenant_access(request.user, tenant):
            return redirect("/tenant/dashboard/")

        logout(request)
        return redirect("/tenant/login/")

    if request.method == "POST":
        login_input = (
            request.POST.get("username")
            or request.POST.get("email")
            or request.POST.get("phone", "")
        ).strip()
        password = request.POST.get("password", "")

        if not login_input or not password:
            messages.error(request, "Invalid username or password.")
            return render(request, "tenants/login.html")

        user = authenticate(request, username=login_input, password=password)

        if user is None and "@" in login_input:
            user_obj = User.objects.filter(email__iexact=login_input).first()
            if user_obj:
                user = authenticate(
                    request,
                    username=user_obj.get_username(),
                    password=password,
                )

        if user is None:
            tenant_obj = (
                Tenant.objects
                .select_related("user")
                .filter(phone=login_input)
                .first()
            )
            if tenant_obj and tenant_obj.user:
                user = authenticate(
                    request,
                    username=tenant_obj.user.get_username(),
                    password=password,
                )

        if user is None or not user.is_active:
            messages.error(request, "Invalid username or password.")
            return render(request, "tenants/login.html")

        tenant = get_tenant_for_user(user)
        if _is_management_or_staff(user) and tenant is None:
            messages.error(request, "Invalid username or password.")
            return render(request, "tenants/login.html")

        if not _has_tenant_access(user, tenant):
            messages.error(request, "Invalid username or password.")
            return render(request, "tenants/login.html")

        login(request, user)
        rotate_token(request)
        request.session.set_expiry(0)

        return redirect("/tenant/dashboard/")

    return render(request, "tenants/login.html")


@csrf_exempt
def tenant_logout_view(request):
    if request.user.is_authenticated:
        logout(request)
    messages.success(request, "You have been logged out successfully.")
    return redirect("/tenant/login/")

@method_decorator(ensure_csrf_cookie, name="dispatch")
@method_decorator(staff_or_management_required, name="dispatch")
class TenantRegisterView(CreateView):
    form_class = TenantSelfRegistrationForm
    template_name = "tenants/register.html"
    success_url = reverse_lazy("management-tenants")

    def form_valid(self, form):
        cleaned = form.cleaned_data
        email = (cleaned.get("email") or "").strip().lower()
        unit = cleaned.get("unit") or cleaned.get("unit_obj")
        unit_type = cleaned.get("unit_type") or (unit.unit_type if unit else None)

        with transaction.atomic():
            existing_user = User.objects.filter(email__iexact=email).first()

            if existing_user:
                existing_tenant = get_tenant_for_user(existing_user)
                if existing_tenant:
                    has_active_lease = Lease.objects.filter(
                        tenant=existing_tenant,
                        status=Lease.Status.ACTIVE,
                    ).exists()
                    if has_active_lease or (
                        existing_tenant.occupancy_status == Tenant.OccupancyStatus.ACTIVE
                        and existing_tenant.unit_id is not None
                    ):
                        form.add_error(
                            "email",
                            "A tenant with this email already has an active tenancy.",
                        )
                        return self.form_invalid(form)

                existing_user.first_name = cleaned.get("first_name", existing_user.first_name)
                existing_user.last_name = cleaned.get("last_name", existing_user.last_name)
                update_fields = ["first_name", "last_name"]
                if getattr(existing_user, "role", None) != "TENANT":
                    existing_user.role = "TENANT"
                    update_fields.append("role")
                existing_user.save(update_fields=update_fields)
                user = existing_user
            else:
                base_username = email.split("@")[0][:25] or "tenant"
                username = base_username
                counter = 1
                while User.objects.filter(username=username).exists():
                    username = f"{base_username}{counter}"
                    counter += 1

                user = User.objects.create_user(
                    username=username,
                    email=email,
                    first_name=cleaned.get("first_name", ""),
                    last_name=cleaned.get("last_name", ""),
                    role="TENANT",
                )
                user.set_unusable_password()
                user.save()

            tenant = get_tenant_for_user(user)
            company = (
                getattr(unit, "property", None) and unit.property.company
                or getattr(self.request.user, "company", None)
            )

            if tenant:
                if company and tenant.company_id != company.id:
                    tenant.company = company
                for field_name in (
                    "phone",
                    "national_id",
                    "kra_pin",
                    "employment_status",
                    "employer_name",
                    "emergency_contact_name",
                    "next_of_kin_phone",
                ):
                    if field_name in cleaned and cleaned[field_name] is not None:
                        setattr(tenant, field_name, cleaned[field_name])
                if cleaned.get("id_document"):
                    tenant.id_document = cleaned["id_document"]
                tenant.occupancy_status = Tenant.OccupancyStatus.ACTIVE
                tenant.vacated_at = None
                tenant.save()
                if unit:
                    tenant.reactivate_for_unit(unit, unit_type=unit_type)
            else:
                tenant = Tenant.objects.create(
                    user=user,
                    company=company,
                    unit=unit,
                    unit_type=unit_type,
                    national_id=cleaned.get("national_id", ""),
                    kra_pin=cleaned.get("kra_pin", ""),
                    employment_status=cleaned.get("employment_status", Tenant.EmploymentStatus.EMPLOYED),
                    employer_name=cleaned.get("employer_name", ""),
                    id_document=cleaned.get("id_document"),
                    phone=cleaned.get("phone", ""),
                    next_of_kin_phone=cleaned.get("next_of_kin_phone", ""),
                    emergency_contact_name=cleaned.get("emergency_contact_name", ""),
                    occupancy_status=Tenant.OccupancyStatus.ACTIVE,
                )

            if unit:
                unit.status = Unit.Status.OCCUPIED
                unit.save(update_fields=["status"])

                lease = (
                    Lease.objects
                    .filter(tenant=tenant, unit=unit, status__in=[Lease.Status.ACTIVE, Lease.Status.PENDING])
                    .order_by("-id")
                    .first()
                )
                if not lease:
                    today = timezone.localdate()
                    lease = Lease.objects.create(
                        tenant=tenant,
                        unit=unit,
                        start_date=today,
                        end_date=today.replace(year=today.year + 1),
                        monthly_rent=_unit_monthly_rent(unit),
                        status=Lease.Status.ACTIVE,
                    )

                _, total_due = calculate_move_in_charges(lease, unit)
                today = timezone.localdate()
                billing_month = today.replace(day=1)

                invoice = (
                    RentInvoice.objects
                    .filter(lease=lease, billing_month=billing_month)
                    .order_by("id")
                    .first()
                )
                if invoice:
                    if invoice.amount_due != total_due:
                        invoice.amount_due = total_due
                        invoice.save(update_fields=["amount_due"])
                else:
                    RentInvoice.objects.create(
                        lease=lease,
                        billing_month=billing_month,
                        due_date=today,
                        amount_due=total_due,
                        amount_paid=Decimal("0.00"),
                        status=RentInvoice.Status.UNPAID,
                    )

            self.object = tenant

        messages.success(
            self.request,
            f"Tenant {user.get_full_name() or user.email} has been registered and assigned.",
        )
        return redirect(self.get_success_url())


# =========================================================
# INITIAL REGISTRATION PAYMENT CHECKOUT VIEW
# =========================================================

@tenant_required
@ensure_csrf_cookie
def tenant_registration_checkout_page(request):
    tenant = get_tenant(request)
    invoice_id = request.session.get("registration_invoice_id")

    invoice = None
    if invoice_id:
        invoice = (
            RentInvoice.objects
            .select_related("lease", "lease__unit", "lease__unit__property")
            .filter(id=invoice_id, lease__tenant=tenant)
            .first()
        )

    if not invoice:
        invoice = (
            RentInvoice.objects
            .select_related("lease", "lease__unit", "lease__unit__property")
            .filter(lease__tenant=tenant)
            .exclude(status__in=[RentInvoice.Status.PAID, RentInvoice.Status.CANCELLED])
            .order_by("-id")
            .first()
        )

    if not invoice:
        return redirect("/tenant/dashboard/")

    unit = getattr(getattr(invoice, "lease", None), "unit", None)
    prop = getattr(unit, "property", None) if unit else None
    breakdown, _ = calculate_move_in_charges(invoice.lease, unit)
    payment_instructions = _get_equity_payment_instructions(invoice)

    return render(
        request,
        "tenants/registration_checkout.html",
        {
            "tenant": tenant,
            "invoice": invoice,
            "amount_due": invoice.amount_due,
            "unit": unit,
            "property": prop,
            "move_in_breakdown": breakdown,
            "one_month_deposit": breakdown["one_month_deposit"],
            "utility_deposit": breakdown["utility_deposit"],
            "monthly_rent": breakdown["monthly_rent"],
            "payment_instructions": payment_instructions,
        },
    )


# =========================================================
# TENANT PORTAL HTML VIEWS
# =========================================================

@tenant_required
@ensure_csrf_cookie
def tenant_dashboard_page(request):
    return render(request, "tenants/dashboard.html")


@tenant_required
@ensure_csrf_cookie
def tenant_lease_page(request):
    tenant = get_tenant(request)
    leases = (
        Lease.objects
        .select_related("unit", "unit__property")
        .filter(tenant=tenant)
        .order_by("-start_date", "-id")
    )
    active_lease = leases.filter(status=Lease.Status.ACTIVE).first()
    return render(
        request,
        "tenants/lease.html",
        {
            "tenant": tenant,
            "active_lease": active_lease,
            "leases": leases,
        },
    )


@tenant_required
@ensure_csrf_cookie
def tenant_request_vacate_page(request):
    """Renders the standalone page to request lease vacation."""
    tenant = get_tenant(request)
    active_lease = (
        Lease.objects
        .select_related("unit", "unit__property")
        .filter(tenant=tenant, status=Lease.Status.ACTIVE)
        .order_by("-start_date")
        .first()
    )

    return render(
        request,
        "tenants/request_vacate.html",
        {
            "tenant": tenant,
            "active_lease": active_lease,
        },
    )


@tenant_required
def tenant_request_vacate_submit(request):
    """Processes the submitted vacation request form."""
    if request.method != "POST":
        return redirect("tenant-request-vacate-page")

    tenant = get_tenant(request)
    active_lease = (
        Lease.objects
        .filter(tenant=tenant, status=Lease.Status.ACTIVE)
        .order_by("-start_date")
        .first()
    )

    if not active_lease:
        messages.error(request, "You do not have an active lease to vacate.")
        return redirect("/tenant/lease/")

    vacate_date = request.POST.get("vacate_date")
    reason = request.POST.get("reason", "").strip()

    if not vacate_date or not reason:
        messages.error(request, "Please fill in all required fields.")
        return redirect("tenant-request-vacate-page")

    VacationRequest.objects.create(
        lease=active_lease,
        tenant=tenant,
        vacate_date=vacate_date,
        reason=reason,
        status=VacationRequest.Status.PENDING,
    )

    messages.success(
        request,
        "Your vacation request has been submitted successfully for management review.",
    )
    return redirect("/tenant/lease/")


@require_POST
@staff_or_management_required
def tenant_approve_vacation_view(request, request_id):
    """
    Approves a VacationRequest, terminates the active lease, frees the unit,
    and marks the tenant as VACATED while retaining full historical records.
    """
    vacation_req = get_object_or_404(
        VacationRequest.objects.select_related("tenant", "lease", "lease__unit"),
        pk=request_id,
    )
    admin_notes = request.POST.get("admin_notes", "").strip()

    with transaction.atomic():
        vacation_req.status = VacationRequest.Status.APPROVED
        vacation_req.reviewed_at = timezone.now()
        if admin_notes:
            vacation_req.admin_notes = admin_notes
        vacation_req.save()

        vacate_tenant_record(
            vacation_req.tenant,
            vacate_date=vacation_req.vacate_date,
        )

    messages.success(
        request,
        f"Vacation approved for {vacation_req.tenant}. Lease terminated and tenant record archived as vacated.",
    )
    return redirect("vacated-tenants-list")


@staff_or_management_required
def vacated_tenants_list_view(request):
    """Displays vacated tenants and their historical leases, invoices, and payments."""
    search_query = request.GET.get("q", "").strip()
    company = getattr(request.user, "company", None)
    vacated_tenants = get_vacated_tenants_queryset(
        company=company if not request.user.is_superuser else None,
        search_query=search_query,
    )
    return render(
        request,
        "tenants/vacated_tenants.html",
        {
            "vacated_tenants": vacated_tenants,
            "search_query": search_query,
        },
    )


@tenant_required
@ensure_csrf_cookie
def tenant_payments_page(request):
    return render(request, "tenants/payments.html")


@tenant_required
@ensure_csrf_cookie
def tenant_payment_page(request):
    return render(request, "tenants/tenant_payment.html")


@tenant_required
@ensure_csrf_cookie
def tenant_maintenance_page(request):
    tenant = get_tenant(request)
    maintenance_requests = (
        MaintenanceRequest.objects
        .select_related("tenant", "unit")
        .filter(tenant=tenant)
        .order_by("-reported_at")
    )

    return render(
        request,
        "tenants/maintenance.html",
        {"maintenance_requests": maintenance_requests},
    )


@tenant_required
@ensure_csrf_cookie
def tenant_report_maintenance_page(request):
    tenant = get_tenant(request)

    active_lease = (
        Lease.objects
        .select_related("unit", "unit__property")
        .filter(tenant=tenant, status=Lease.Status.ACTIVE)
        .order_by("-start_date")
        .first()
    )

    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        category = request.POST.get("category", "").strip().upper()
        priority = request.POST.get("priority", "").strip().upper()
        description = request.POST.get("description", "").strip()
        access_notes = request.POST.get("access_notes", "").strip()

        if not title or not category or not priority or not description:
            return render(
                request,
                "tenants/report_maintenance.html",
                {
                    "tenant": tenant,
                    "active_lease": active_lease,
                    "error": "Please complete all required fields.",
                    "form_data": request.POST,
                },
            )

        if not active_lease:
            return render(
                request,
                "tenants/report_maintenance.html",
                {
                    "tenant": tenant,
                    "active_lease": None,
                    "error": "You do not currently have an active lease. Please contact management.",
                },
            )

        valid_categories = {choice[0] for choice in MaintenanceRequest.Category.choices}
        valid_priorities = {choice[0] for choice in MaintenanceRequest.Priority.choices}

        if category not in valid_categories:
            category = MaintenanceRequest.Category.OTHER

        if priority not in valid_priorities:
            priority = MaintenanceRequest.Priority.MEDIUM

        MaintenanceRequest.objects.create(
            tenant=tenant,
            lease=active_lease,
            unit=active_lease.unit,
            title=title,
            category=category,
            priority=priority,
            description=description,
            access_notes=access_notes,
            status=MaintenanceRequest.Status.PENDING,
        )

        messages.success(
            request,
            "Maintenance request submitted successfully. The management team has been notified.",
        )
        return redirect("/tenant/maintenance/")

    return render(
        request,
        "tenants/maintenance_report.html",
        {
            "tenant": tenant,
            "active_lease": active_lease,
        },
    )


# =========================================================
# REST API ENDPOINTS
# =========================================================

class TenantDashboardAPIView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = get_tenant(request)

        if not tenant:
            return Response(
                {"error": "Tenant profile not found for the logged-in user."},
                status=status.HTTP_404_NOT_FOUND,
            )

        active_lease = (
            Lease.objects
            .select_related("unit", "unit__property")
            .filter(tenant=tenant, status=Lease.Status.ACTIVE)
            .order_by("-start_date")
            .first()
        )

        invoices = (
            RentInvoice.objects
            .select_related("lease", "lease__unit", "lease__unit__property")
            .filter(lease__tenant=tenant)
            .order_by("-billing_month", "-id")
        )

        payments = Payment.objects.filter(tenant=tenant)

        total_billed = Decimal(
            str(invoices.aggregate(total=Sum("amount_due"))["total"] or Decimal("0.00"))
        )
        total_paid = Decimal(
            str(
                payments
                .filter(status=Payment.Status.COMPLETED)
                .aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
        )
        outstanding = max(total_billed - total_paid, Decimal("0.00"))

        current_invoice = (
            invoices
            .exclude(status__in=[RentInvoice.Status.PAID, RentInvoice.Status.CANCELLED])
            .first()
        )

        current_invoice_data = None
        if current_invoice:
            inv_lease = getattr(current_invoice, "lease", None)
            inv_unit = getattr(inv_lease, "unit", None) if inv_lease else None
            inv_prop = getattr(inv_unit, "property", None) if inv_unit else None

            invoice_amount_due = Decimal(str(current_invoice.amount_due or 0))
            invoice_amount_paid = Decimal(str(current_invoice.amount_paid or 0))
            invoice_balance = max(invoice_amount_due - invoice_amount_paid, Decimal("0.00"))

            current_invoice_data = {
                "id": current_invoice.id,
                "invoice_number": current_invoice.invoice_number,
                "billing_month": str(current_invoice.billing_month),
                "due_date": str(current_invoice.due_date),
                "amount_due": str(invoice_amount_due),
                "amount_paid": str(invoice_amount_paid),
                "balance": str(invoice_balance),
                "status": current_invoice.status,
                "property_name": inv_prop.name if inv_prop else "-",
                "unit_number": inv_unit.unit_number if inv_unit else "-",
                "payment_instructions": _get_equity_payment_instructions(current_invoice),
            }

        tenant_data = {
            "id": tenant.id,
            "username": tenant.user.username,
            "full_name": tenant.user.get_full_name() or tenant.user.username,
            "first_name": tenant.user.first_name,
            "last_name": tenant.user.last_name,
            "phone": tenant.phone,
            "email": tenant.user.email,
            "national_id": tenant.national_id,
            "kra_pin": getattr(tenant, "kra_pin", ""),
            "employment_status": getattr(tenant, "employment_status", ""),
            "employer_name": getattr(tenant, "employer_name", ""),
            "next_of_kin_phone": getattr(tenant, "next_of_kin_phone", ""),
            "occupancy_status": getattr(tenant, "occupancy_status", Tenant.OccupancyStatus.ACTIVE),
            "vacated_at": tenant.vacated_at.isoformat() if getattr(tenant, "vacated_at", None) else None,
        }

        active_lease_data = None
        if active_lease:
            unit = getattr(active_lease, "unit", None)
            prop = getattr(unit, "property", None) if unit else None

            active_lease_data = {
                "id": active_lease.id,
                "start_date": str(active_lease.start_date),
                "end_date": str(active_lease.end_date) if active_lease.end_date else None,
                "monthly_rent": str(active_lease.monthly_rent),
                "rent_amount": str(active_lease.monthly_rent),
                "status": active_lease.status,
                "unit_number": unit.unit_number if unit else "-",
                "unit_type": getattr(unit, "unit_type", "-"),
                "floor": getattr(unit, "floor", "-"),
                "property_name": prop.name if prop else "-",
                "property_address": prop.address if prop else "-",
                "city": prop.city if prop else "-",
            }

        return Response({
            "tenant": tenant_data,
            "active_lease": active_lease_data,
            "current_invoice": current_invoice_data,
            "summary": {
                "monthly_rent": str(active_lease.monthly_rent) if active_lease else "0.00",
                "total_billed": str(total_billed),
                "total_paid": str(total_paid),
                "outstanding": str(outstanding),
                "invoice_count": invoices.count(),
                "payment_count": payments.count(),
            },
        })


class VacatedTenantsAPIView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not _is_management_or_staff(request.user):
            return Response(
                {"error": "Staff or management permissions required."},
                status=status.HTTP_403_FORBIDDEN,
            )

        search_query = request.query_params.get("q", "").strip()
        company = getattr(request.user, "company", None)
        qs = get_vacated_tenants_queryset(
            company=company if not request.user.is_superuser else None,
            search_query=search_query,
        )

        records = []
        for t in qs:
            past_leases = [
                {
                    "id": lease.id,
                    "property_name": lease.unit.property.name if lease.unit and lease.unit.property else "-",
                    "unit_number": lease.unit.unit_number if lease.unit else "-",
                    "start_date": str(lease.start_date),
                    "end_date": str(lease.end_date) if lease.end_date else None,
                    "monthly_rent": str(lease.monthly_rent),
                    "status": lease.status,
                }
                for lease in t.leases.all()
            ]
            records.append({
                "id": t.id,
                "full_name": t.user.get_full_name() or t.user.username,
                "email": t.user.email,
                "phone": t.phone,
                "next_of_kin_phone": getattr(t, "next_of_kin_phone", ""),
                "national_id": t.national_id,
                "kra_pin": getattr(t, "kra_pin", ""),
                "employment_status": getattr(t, "employment_status", ""),
                "employer_name": getattr(t, "employer_name", ""),
                "vacated_at": t.vacated_at.isoformat() if getattr(t, "vacated_at", None) else None,
                "leases": past_leases,
            })

        return Response({"count": len(records), "vacated_tenants": records})


class TenantProfileAPIView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = get_tenant(request)
        if not tenant:
            return Response(
                {"error": "Tenant profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(TenantProfileSerializer(tenant).data)


class TenantLeaseAPIView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = get_tenant(request)
        if not tenant:
            return Response(
                {"error": "Tenant profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        lease = (
            Lease.objects
            .select_related("unit", "unit__property")
            .filter(tenant=tenant, status=Lease.Status.ACTIVE)
            .first()
        )

        if not lease:
            return Response({
                "message": "No active lease found.",
                "lease": None,
            })

        return Response(TenantLeaseSerializer(lease).data)


class TenantInvoicesAPIView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = get_tenant(request)
        if not tenant:
            return Response(
                {"error": "Tenant profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        invoices = (
            RentInvoice.objects
            .select_related("lease", "lease__unit", "lease__unit__property")
            .prefetch_related(
                Prefetch(
                    "payments",
                    queryset=Payment.objects.filter(status=Payment.Status.COMPLETED),
                )
            )
            .filter(lease__tenant=tenant)
            .order_by("-billing_month")
        )

        return Response(TenantInvoiceSerializer(invoices, many=True).data)


class TenantPaymentsAPIView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = get_tenant(request)
        if not tenant:
            return Response(
                {"error": "Tenant profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        payments = (
            Payment.objects
            .select_related(
                "invoice",
                "invoice__lease",
                "invoice__lease__unit",
                "invoice__lease__unit__property",
            )
            .filter(tenant=tenant)
            .order_by("-created_at")
        )

        return Response(TenantPaymentSerializer(payments, many=True).data)

    def post(self, request):
        """
        Tenants pay directly from their M-Pesa phone menu into the Equity account;
        payments are recorded automatically once they hit the account.
        """
        return Response(
            {
                "detail": (
                    "Portal checkout is disabled. Please pay directly via M-Pesa to the "
                    "property's Equity account; your payment will appear automatically once received."
                )
            },
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )