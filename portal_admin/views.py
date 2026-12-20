from datetime import timedelta
from decimal import Decimal
from django import forms
from django.db import transaction, models
from django.utils import timezone
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import TemplateView, ListView, DetailView, View
from django.contrib import messages
from django.contrib.admin import AdminSite
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.views import LoginView
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from collections import Counter
from django.core.paginator import Paginator
from .reminders import send_arrears_reminder_view

# Relative import matching properties.models.py
from properties.models import (
    Property,
    Unit,
    UnitType,
    PropertyCategory,
    Company,
    Lease,
    RentInvoice,
    Payment,
    VacationRequest,
    Tenant,
)
from .forms import PropertyForm

User = get_user_model()


# ==========================================
# UNIT RESET / CLEANUP HELPER
# ==========================================

def reset_unit_to_vacant(unit_obj, delete_tenant_user=True):
    """
    Removes all payments, invoices, vacation requests, leases, and tenant records
    associated with a unit when it transitions from OCCUPIED to VACANT (or is wiped
    before deletion).
    """
    with transaction.atomic():
        leases = Lease.objects.filter(unit=unit_obj).select_related("tenant__user")
        tenant_ids = list(leases.values_list("tenant_id", flat=True).distinct())

        # Also catch any Tenant directly linked to unit_obj via Tenant.unit FK
        direct_tenants = Tenant.objects.filter(unit=unit_obj)
        for t in direct_tenants:
            if t.id not in tenant_ids:
                tenant_ids.append(t.id)

        # 1. Delete Payments tied to invoices of these leases (or directly to these tenants)
        invoices = RentInvoice.objects.filter(lease__in=leases)
        Payment.objects.filter(invoice__in=invoices).delete()
        if tenant_ids:
            Payment.objects.filter(tenant_id__in=tenant_ids).delete()

        # 2. Delete RentInvoices
        invoices.delete()

        # 3. Delete VacationRequests
        VacationRequest.objects.filter(lease__in=leases).delete()

        # 4. Delete Leases (unblocks Lease.unit PROTECT constraint)
        leases.delete()

        # 5. Delete Tenant profiles (and non-staff User accounts if they have no other leases)
        for tenant in Tenant.objects.filter(id__in=tenant_ids).select_related("user"):
            if not Lease.objects.filter(tenant=tenant).exists():
                user = tenant.user
                tenant.delete()
                if (
                    delete_tenant_user
                    and user
                    and not user.is_staff
                    and not user.is_superuser
                ):
                    user.delete()

        # 6. Ensure unit status is saved as VACANT
        if unit_obj.status != Unit.Status.VACANT:
            unit_obj.status = Unit.Status.VACANT
            unit_obj.save(update_fields=["status"])


# ==========================================
# AUTHENTICATION & PERMISSIONS
# ==========================================

class StaffRequiredMixin(UserPassesTestMixin):
    """Mixin to ensure only staff members can access admin portal views."""
    def test_func(self):
        return self.request.user.is_authenticated and (self.request.user.is_staff or self.request.user.is_superuser)

    def handle_no_permission(self):
        # Prevent repeating identical flash messages across redirects
        storage = messages.get_messages(self.request)
        msg_text = "You do not have admin permissions to access this area."
        
        if not any(msg_text in str(m) for m in storage):
            messages.error(self.request, msg_text)
            
        return redirect('admin-login')


@method_decorator(ensure_csrf_cookie, name='dispatch')
class AdminLoginView(LoginView):
    template_name = "portal_admin/login.html"
    redirect_authenticated_user = False  # Disable default auto-redirect to break loop

    def dispatch(self, request, *args, **kwargs):
        # Handle already logged-in users attempting to hit the login page
        if request.user.is_authenticated:
            if request.user.is_superuser:
                return redirect("admin_dashboard")
            else:
                # Logged-in non-superuser (e.g., Accountant, Manager, Tenant)
                logout(request)
                messages.error(request, "Access denied. Only superusers can access this portal.")
                return redirect("admin-login")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        user = form.get_user()
        
        # Explicitly enforce superuser check on authentication
        if not user.is_superuser:
            messages.error(self.request, "Access denied. Only superusers can access this portal.")
            return redirect("admin-login")
        
        return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy("admin_dashboard")


class SecureAdminSite(AdminSite):
    def has_permission(self, request):
        user = request.user
        if not user.is_authenticated:
            return False
            
        user_role = str(getattr(user, "role", "")).upper()
        # Require SUPERUSER status OR explicit ADMIN role (excluding ACCOUNTANT)
        return user.is_active and (user.is_superuser or user_role == "ADMIN")


# Use SecureAdminSite instead of default admin site
admin_site = SecureAdminSite(name='secure_admin')


# ==========================================
# PROPERTY REGISTRATION & SYSTEM ASSET VIEWS
# ==========================================

class AdminAddPropertyView(LoginRequiredMixin, StaffRequiredMixin, View):
    template_name = "portal_admin/add_property.html"

    def get_context_data(self, form=None):
        return {
            "form": form or PropertyForm(),
            "unit_types": UnitType.choices,
        }

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, self.get_context_data())

    def post(self, request, *args, **kwargs):
        form = PropertyForm(request.POST, request.FILES)
        selected_types = request.POST.getlist("unit_type[]")

        if not selected_types:
            messages.error(request, "Please select at least one unit type.")
            return render(request, self.template_name, self.get_context_data(form=form))

        if form.is_valid():
            try:
                with transaction.atomic():
                    new_property = form.save(commit=False)
                    new_property.company = getattr(request.user, "company", None)
                    new_property.save()

                    unit_counts = request.POST.getlist("unit_count[]")
                    monthly_rents = request.POST.getlist("monthly_rent[]")
                    water_elec_deposits = request.POST.getlist("water_electricity_deposit[]")
                    one_month_deposits = request.POST.getlist("one_month_deposit[]")
                    total_units = 0

                    for idx, u_type in enumerate(selected_types):
                        raw_count = unit_counts[idx] if idx < len(unit_counts) else None
                        raw_rent = monthly_rents[idx] if idx < len(monthly_rents) else None
                        raw_water_elec = water_elec_deposits[idx] if idx < len(water_elec_deposits) else "0"
                        raw_one_month = one_month_deposits[idx] if idx < len(one_month_deposits) else "0"

                        if not raw_count or not raw_rent:
                            continue

                        count = int(raw_count)
                        rent = Decimal(raw_rent)
                        water_elec_dep = Decimal(raw_water_elec or "0")
                        one_month_dep = Decimal(raw_one_month or "0")
                        prefix = u_type.split("_")[0][:3].upper()

                        units_to_create = [
                            Unit(
                                property=new_property,
                                unit_number=f"{prefix}-{i:03d}",
                                unit_type=u_type,
                                monthly_rent=rent,
                                water_electricity_deposit=water_elec_dep,
                                one_month_deposit=one_month_dep,
                                status=Unit.Status.VACANT,
                            )
                            for i in range(1, count + 1)
                        ]

                        Unit.objects.bulk_create(units_to_create)
                        total_units += count

                    if total_units == 0:
                        raise ValueError("No valid unit counts or rent values were provided for the selected types.")

                    messages.success(
                        request,
                        f"Property '{new_property.name}' successfully registered with {total_units} units."
                    )
                    return redirect("admin_properties_list")

            except Exception as e:
                messages.error(request, f"Save failed: {str(e)}")

        return render(request, self.template_name, self.get_context_data(form=form))


class AdminPropertyListView(LoginRequiredMixin, StaffRequiredMixin, ListView):
    """Lists all registered property assets in the system."""
    model = Property
    template_name = "portal_admin/property_list.html"
    context_object_name = "properties"
    paginate_by = 15

    def get_queryset(self):
        queryset = Property.objects.select_related("company").annotate(
            total_units=models.Count("units")
        ).order_by("-created_at")

        search_query = self.request.GET.get("q", "").strip()
        if search_query:
            queryset = queryset.filter(
                models.Q(name__icontains=search_query) |
                models.Q(city__icontains=search_query) |
                models.Q(company__name__icontains=search_query)
            )
        return queryset


class AdminPropertyDetailView(LoginRequiredMixin, StaffRequiredMixin, DetailView):
    model = Property
    template_name = "portal_admin/property_detail.html"
    context_object_name = "property"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        prop = self.get_object()
        
        context["unit_summary"] = prop.get_unit_types_summary()
        context["units"] = prop.units.all().order_by("unit_number")
        context["total_units"] = prop.units.count()
        context["vacant_units"] = prop.units.filter(status=Unit.Status.VACANT).count()
        context["occupied_units"] = prop.units.filter(status=Unit.Status.OCCUPIED).count()

        # Potential revenue from ALL units:
        context["total_potential_rent"] = prop.units.aggregate(
            total=models.Sum("monthly_rent")
        )["total"] or 0.0

        # Actual revenue from OCCUPIED units only:
        context["est_occupied_rent"] = prop.units.filter(
            status=Unit.Status.OCCUPIED
        ).aggregate(
            total=models.Sum("monthly_rent")
        )["total"] or 0.0

        return context


class PropertyEditForm(forms.ModelForm):
    class Meta:
        model = Property
        fields = [
            "name",
            "category",
            "address",
            "city",
            "water_billing_mode",
            "water_rate_per_unit",
            "description",
            "image",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "category": forms.Select(attrs={"class": "form-select"}),
            "address": forms.TextInput(attrs={"class": "form-control"}),
            "city": forms.TextInput(attrs={"class": "form-control"}),
            "water_billing_mode": forms.Select(attrs={"class": "form-select"}),
            "water_rate_per_unit": forms.NumberInput(
                attrs={"class": "form-control", "step": "0.01", "min": "0"}
            ),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
            "image": forms.ClearableFileInput(attrs={"class": "form-control"}),
        }


def _build_unit_type_rows(property_obj):
    """Builds unit type rows pre-populated with existing counts, rents, and deposits."""
    existing_units = property_obj.units.all().order_by("id")
    existing_map = {}

    for unit in existing_units:
        if unit.unit_type not in existing_map:
            existing_map[unit.unit_type] = {
                "count": 0,
                "rent": unit.monthly_rent,
                "water_electricity_deposit": unit.water_electricity_deposit,
                "one_month_deposit": unit.one_month_deposit,
            }
        existing_map[unit.unit_type]["count"] += 1

    rows = []
    for code, label in UnitType.choices:
        data = existing_map.get(code)
        rows.append({
            "code": code,
            "label": label,
            "checked": data is not None,
            "count": data["count"] if data else "",
            "rent": f"{data['rent']:.2f}" if data and data["rent"] is not None else "",
            "water_electricity_deposit": (
                f"{data['water_electricity_deposit']:.2f}"
                if data and data["water_electricity_deposit"] is not None
                else ""
            ),
            "one_month_deposit": (
                f"{data['one_month_deposit']:.2f}"
                if data and data["one_month_deposit"] is not None
                else ""
            ),
        })
    return rows


@login_required
def admin_property_edit(request, pk):
    property_obj = get_object_or_404(Property, pk=pk)

    if request.method == "POST":
        form = PropertyEditForm(request.POST, request.FILES, instance=property_obj)
        selected_types = request.POST.getlist("unit_type[]")

        if not selected_types:
            messages.error(request, "Please select at least one unit type.")
            return render(
                request,
                "portal_admin/property_edit.html",
                {
                    "form": form,
                    "property": property_obj,
                    "unit_rows": _build_unit_type_rows(property_obj),
                },
            )

        if form.is_valid():
            try:
                with transaction.atomic():
                    updated_property = form.save()

                    unit_counts = request.POST.getlist("unit_count[]")
                    monthly_rents = request.POST.getlist("monthly_rent[]")
                    water_elec_deposits = request.POST.getlist("water_electricity_deposit[]")
                    one_month_deposits = request.POST.getlist("one_month_deposit[]")

                    desired_allocations = {}
                    for idx, u_type in enumerate(selected_types):
                        raw_count = unit_counts[idx] if idx < len(unit_counts) else None
                        raw_rent = monthly_rents[idx] if idx < len(monthly_rents) else None
                        raw_water_elec = water_elec_deposits[idx] if idx < len(water_elec_deposits) else "0"
                        raw_one_month = one_month_deposits[idx] if idx < len(one_month_deposits) else "0"

                        if raw_count and raw_rent:
                            desired_allocations[u_type] = {
                                "count": int(raw_count),
                                "rent": Decimal(raw_rent),
                                "water_electricity_deposit": Decimal(raw_water_elec or "0"),
                                "one_month_deposit": Decimal(raw_one_month or "0"),
                            }

                    if not desired_allocations:
                        raise ValueError("Please provide valid unit counts and rent values for selected types.")

                    # 1. Remove vacant units for unchecked unit types (wiping any residual history on vacant units)
                    unchecked_units = updated_property.units.exclude(unit_type__in=desired_allocations.keys())
                    occupied_unchecked = unchecked_units.filter(status=Unit.Status.OCCUPIED).count()
                    if occupied_unchecked > 0:
                        raise ValueError(
                            f"Cannot remove unit types that still have {occupied_unchecked} occupied unit(s)."
                        )

                    vacant_unchecked = list(unchecked_units.filter(status=Unit.Status.VACANT))
                    for v_unit in vacant_unchecked:
                        reset_unit_to_vacant(v_unit)
                    unchecked_units.filter(status=Unit.Status.VACANT).delete()

                    # 2. Sync each selected unit type
                    for u_type, spec in desired_allocations.items():
                        target_count = spec["count"]
                        target_rent = spec["rent"]
                        target_water_elec = spec["water_electricity_deposit"]
                        target_one_month = spec["one_month_deposit"]

                        existing_qs = updated_property.units.filter(unit_type=u_type).order_by("id")
                        current_count = existing_qs.count()

                        # Update monthly rent and deposits on existing units of this type
                        existing_qs.update(
                            monthly_rent=target_rent,
                            water_electricity_deposit=target_water_elec,
                            one_month_deposit=target_one_month,
                        )

                        if target_count > current_count:
                            # Add new vacant units continuing numbering
                            to_add = target_count - current_count
                            prefix = u_type.split("_")[0][:3].upper()
                            new_units = [
                                Unit(
                                    property=updated_property,
                                    unit_number=f"{prefix}-{current_count + i:03d}",
                                    unit_type=u_type,
                                    monthly_rent=target_rent,
                                    water_electricity_deposit=target_water_elec,
                                    one_month_deposit=target_one_month,
                                    status=Unit.Status.VACANT,
                                )
                                for i in range(1, to_add + 1)
                            ]
                            Unit.objects.bulk_create(new_units)

                        elif target_count < current_count:
                            # Delete excess vacant units (cleaning any residual history first)
                            to_remove = current_count - target_count
                            vacant_qs = existing_qs.filter(status=Unit.Status.VACANT).order_by("-id")
                            if vacant_qs.count() < to_remove:
                                raise ValueError(
                                    f"Cannot reduce '{u_type}' to {target_count} because too many units are currently occupied."
                                )
                            units_to_delete = list(vacant_qs[:to_remove])
                            for v_unit in units_to_delete:
                                reset_unit_to_vacant(v_unit)
                            Unit.objects.filter(id__in=[u.id for u in units_to_delete]).delete()

                    messages.success(request, "Property details and unit allocations updated successfully.")
                    return redirect("admin_property_detail", pk=updated_property.pk)

            except Exception as e:
                messages.error(request, f"Update failed: {str(e)}")
    else:
        form = PropertyEditForm(instance=property_obj)

    return render(
        request,
        "portal_admin/property_edit.html",
        {
            "form": form,
            "property": property_obj,
            "unit_rows": _build_unit_type_rows(property_obj),
        },
    )


class UnitEditForm(forms.ModelForm):
    class Meta:
        model = Unit
        fields = [
            "unit_number",
            "floor",
            "unit_type",
            "monthly_rent",
            "water_electricity_deposit",
            "one_month_deposit",
            "status",
        ]
        widgets = {
            "unit_number": forms.TextInput(attrs={"class": "form-control"}),
            "floor": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Ground, 1st Floor"}),
            "unit_type": forms.Select(attrs={"class": "form-select"}),
            "monthly_rent": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "water_electricity_deposit": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "one_month_deposit": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "status": forms.Select(attrs={"class": "form-select"}),
        }


@login_required
def admin_unit_edit(request, pk):
    unit_obj = get_object_or_404(Unit.objects.select_related("property"), pk=pk)
    property_obj = unit_obj.property
    previous_status = unit_obj.status

    if request.method == "POST":
        form = UnitEditForm(request.POST, instance=unit_obj)
        if form.is_valid():
            with transaction.atomic():
                updated_unit = form.save()

                if (
                    previous_status == Unit.Status.OCCUPIED
                    and updated_unit.status == Unit.Status.VACANT
                ):
                    reset_unit_to_vacant(updated_unit)
                    messages.warning(
                        request,
                        f"Unit '{updated_unit.unit_number}' marked as Vacant. All linked tenant, lease, invoice, and payment records were deleted.",
                    )
                else:
                    messages.success(
                        request,
                        f"Unit '{updated_unit.unit_number}' updated successfully.",
                    )

            return redirect("admin_property_detail", pk=property_obj.pk)
    else:
        form = UnitEditForm(instance=unit_obj)

    return render(
        request,
        "portal_admin/unit_edit.html",
        {
            "form": form,
            "unit": unit_obj,
            "property": property_obj,
        },
    )

@login_required
def admin_add_unit(request, property_pk):
    property_obj = get_object_or_404(Property, pk=property_pk)

    if request.method == "POST":
        form = UnitEditForm(request.POST)
        if form.is_valid():
            new_unit = form.save(commit=False)
            new_unit.property = property_obj
            new_unit.save()
            messages.success(request, f"Unit '{new_unit.unit_number}' added to {property_obj.name}.")
            return redirect("admin_property_detail", pk=property_obj.pk)
    else:
        form = UnitEditForm(initial={"status": Unit.Status.VACANT})

    return render(
        request,
        "portal_admin/unit_edit.html",
        {
            "form": form,
            "property": property_obj,
            "is_create": True,
        },
    )

# ==========================================
# DASHBOARD & USER MANAGEMENT VIEWS
# ==========================================

class AdminDashboardView(LoginRequiredMixin, StaffRequiredMixin, TemplateView):
    """Main administrative control panel for high-level governance and system logs."""
    template_name = "portal_admin/dashboard.html"
    login_url = "admin-login"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # System Administration & Portfolio High-Level Metrics
        total_properties = Property.objects.count()
        total_users = User.objects.count()
        active_managers_count = User.objects.filter(is_staff=True).count()

        total_units = Unit.objects.count()
        occupied_units = Unit.objects.filter(status=Unit.Status.OCCUPIED).count()
        occupancy_rate = round((occupied_units / total_units * 100), 1) if total_units > 0 else 0.0

        # Construct System Audit & Activity Timeline Feed
        activities = []

        # 1. Recent Property Additions
        recent_props = Property.objects.select_related("company").order_by("-created_at")[:5]
        for prop in recent_props:
            activities.append({
                "timestamp": prop.created_at,
                "type": "Property Created",
                "description": f"Property '{prop.name}' registered under {prop.company.name if prop.company else 'N/A'}.",
                "link": reverse_lazy("admin_property_detail", kwargs={"pk": prop.pk}),
            })

        # 2. Recent User Signups / Registrations
        recent_users = User.objects.order_by("-date_joined")[:5]
        for usr in recent_users:
            activities.append({
                "timestamp": usr.date_joined,
                "type": "User Registered",
                "description": f"New user @{usr.username} joined the portal.",
                "link": reverse_lazy("admin_user_list"),
            })

        # Sort combined system audit timeline by newest first and limit to top 8 entries
        activities = sorted(activities, key=lambda x: x["timestamp"], reverse=True)[:8]

        context.update({
            "total_properties": total_properties,
            "total_users": total_users,
            "active_managers_count": active_managers_count,
            "total_units": total_units,
            "occupied_units": occupied_units,
            "occupancy_rate": occupancy_rate,
            "recent_activities": activities,
        })
        return context


class AdminLogoutView(View):
    """Handles logout strictly for the admin portal."""
    def dispatch(self, request, *args, **kwargs):
        logout(request)
        messages.success(request, "You have been logged out successfully.")
        return redirect("admin-login")        


class AdminUserListView(LoginRequiredMixin, StaffRequiredMixin, ListView):
    """Lists system users with search filtering and role summary counts."""
    model = User
    template_name = "portal_admin/user_list.html"
    context_object_name = "users"
    paginate_by = 15

    def get_queryset(self):
        queryset = User.objects.all().order_by("-date_joined")
        search_query = self.request.GET.get("q", "").strip()
        if search_query:
            queryset = queryset.filter(
                models.Q(username__icontains=search_query) |
                models.Q(email__icontains=search_query) |
                models.Q(first_name__icontains=search_query) |
                models.Q(last_name__icontains=search_query)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["total_users"] = User.objects.count()
        context["staff_count"] = User.objects.filter(is_staff=True).count()
        context["superuser_count"] = User.objects.filter(is_superuser=True).count()
        return context


class AdminAssignRoleView(LoginRequiredMixin, StaffRequiredMixin, View):
    """Handles updating a user's staff/superuser permissions inline."""
    def post(self, request, pk, *args, **kwargs):
        user_to_update = get_object_or_404(User, pk=pk)
        role = request.POST.get("role")

        if role == "superuser":
            user_to_update.is_staff = True
            user_to_update.is_superuser = True
        elif role == "staff":
            user_to_update.is_staff = True
            user_to_update.is_superuser = False
        else:
            # Regular User / Tenant
            user_to_update.is_staff = False
            user_to_update.is_superuser = False

        user_to_update.save()
        messages.success(request, f"Updated permissions for user '{user_to_update.username}'.")
        return redirect("admin_user_list")


@user_passes_test(lambda u: u.is_superuser)
def delete_user(request, pk):
    if request.method == "POST":
        user_to_delete = get_object_or_404(User, pk=pk)
        
        # Prevent self-deletion
        if user_to_delete == request.user:
            messages.error(request, "You cannot delete your own active administrator account.")
            return redirect('admin_user_list')
        
        username = user_to_delete.username
        user_to_delete.delete()
        messages.success(request, f"User '{username}' has been successfully removed from the system.")
        
    return redirect('admin_user_list')